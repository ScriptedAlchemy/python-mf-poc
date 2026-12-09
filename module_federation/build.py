"""``federation build``: ``[tool.federation]`` in, ``dist/`` with mf-manifest.json and a source archive out."""

from __future__ import annotations

import fnmatch
import importlib.metadata
import json
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from urllib.parse import quote
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from . import FederationError, __version__
from .config import FederationConfig, SharedSpec, installed_version, load_config, semver_from_pep440
from .container.manifest import Manifest, ManifestRemote, ManifestShared, OwnedModule, SourceArchive, is_relative_file

SKIP_DIRS = {"dist", "build", "__pycache__", "node_modules", "tests"}
BUILD_INFO_MODULE = "__federation__"
SKIP_FILES = {"setup.py", "conftest.py"}
NATIVE_SUFFIXES = {".so", ".pyd", ".dylib", ".dll"}


class BuildError(Exception):
    pass


def _is_venv(path: Path) -> bool:
    return (path / "pyvenv.cfg").is_file()


def discover_modules(root: Path, exclude: list[str], out: Path | None = None) -> dict[str, OwnedModule]:
    """Every importable Python module under the project root."""
    modules: dict[str, OwnedModule] = {}

    def walk(directory: Path, package: tuple[str, ...]) -> None:
        for path in sorted(directory.iterdir()):
            rel = path.relative_to(root).as_posix()
            if path.name.startswith(".") or any(fnmatch.fnmatch(rel, p) for p in exclude):
                continue
            if path.is_dir():
                if path == out or path.name in SKIP_DIRS or not path.name.isidentifier() or path.is_symlink() or _is_venv(path):
                    continue
                child = (*package, path.name)
                dotted = ".".join(child)
                if (path / "__init__.py").is_file():
                    modules[dotted] = OwnedModule(dotted, f"{rel}/__init__.py", True)
                walk(path, child)
            elif path.suffix == ".py" and path.stem.isidentifier() and path.name != "__init__.py":
                if not package and path.name in SKIP_FILES:
                    continue
                dotted = ".".join((*package, path.stem))
                modules.setdefault(dotted, OwnedModule(dotted, rel, False))

    walk(root, ())
    return modules


def _canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _find_distribution(name: str, version: str, paths: list[str] | None = None) -> importlib.metadata.Distribution | None:
    found = importlib.metadata.distributions(path=paths) if paths is not None else importlib.metadata.distributions()
    for dist in found:
        if _canonical(dist.metadata["Name"] or "") == _canonical(name) and dist.version == version:
            return dist
    return None


def vendor(spec: SharedSpec, cache: Path) -> list[tuple[Path, str]]:
    """The files of a pure-Python distribution at exactly ``spec.version``, as ``(source, relative)`` pairs."""
    assert spec.version
    dist = _find_distribution(spec.distribution_name, spec.version)
    if dist is None:
        target = cache / f"{_canonical(spec.distribution_name)}-{spec.version}"
        if not target.is_dir():
            command = [
                sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
                "--no-deps", "--target", str(target), f"{spec.distribution_name}=={spec.version}",
            ]  # fmt: skip
            result = subprocess.run(command, capture_output=True, text=True, check=False)
            if result.returncode != 0:
                shutil.rmtree(target, ignore_errors=True)
                raise BuildError(f"cannot vendor {spec.distribution_name}=={spec.version}: {result.stderr.strip()}")
        dist = _find_distribution(spec.distribution_name, spec.version, [str(target)])
        if dist is None:
            raise BuildError(f"{spec.distribution_name}=={spec.version} installed no distribution metadata")
    files = []
    for entry in dist.files or []:
        parts = entry.parts
        if parts[0].endswith((".dist-info", ".egg-info")) or parts[0] in ("..", "bin") or "__pycache__" in parts:
            continue
        if entry.suffix in NATIVE_SUFFIXES:
            raise BuildError(
                f"{spec.distribution_name} contains a compiled extension ({entry}); a C-extension library "
                'cannot be bundled. Share it as import = "installed" with singleton = true.'
            )
        if not is_relative_file(entry.as_posix()):
            raise BuildError(f"Invalid bundled file {entry!s}")
        files.append((Path(dist.locate_file(entry)), entry.as_posix()))
    return files


def _vendored_modules(files: list[tuple[Path, str]]) -> dict[str, OwnedModule]:
    modules: dict[str, OwnedModule] = {}
    for _, rel in files:
        if not rel.endswith(".py"):
            continue
        dotted = rel.removesuffix(".py").replace("/", ".")
        if dotted.endswith(".__init__"):
            dotted = dotted.removesuffix(".__init__")
            modules[dotted] = OwnedModule(dotted, rel, True)
        else:
            modules[dotted] = OwnedModule(dotted, rel, False)
    return modules


def _check_output(dist: Path) -> str | None:
    if dist.is_symlink() or (dist.exists() and not dist.is_dir()):
        raise BuildError(f"{dist} is not a federation build output or an empty directory")
    if not dist.exists() or not any(dist.iterdir()):
        return None
    manifest_path = dist / "mf-manifest.json"
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest_path.is_symlink() or not data["metaData"]["pluginVersion"]:
            raise ValueError("Missing federation builder version")
        return Manifest.parse(data, str(manifest_path)).archive.file
    except (OSError, KeyError, TypeError, ValueError, FederationError) as exc:
        raise BuildError(f"{dist} is not a federation build output or an empty directory") from exc


@contextmanager
def _publication_lock(dist: Path):
    # All writers lock the same inode, including writers in other processes.
    with dist.with_name(f".{dist.name}.lock").open("a+b") as lock:
        if sys.platform == "win32":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _publish_output(stage: Path, dist: Path, old_archive: str | None) -> None:
    if not dist.exists():
        stage.replace(dist)
        return
    archive, = stage.glob("*.zip")
    archive.replace(dist / archive.name)
    try:
        (stage / "mf-manifest.json").replace(dist / "mf-manifest.json")
    except OSError:
        if archive.name != old_archive:
            (dist / archive.name).unlink()
        raise
    if old_archive and old_archive != archive.name:
        (dist / old_archive).unlink(missing_ok=True)


def build(config: FederationConfig, out: Path | None = None, remotes: dict[str, str] | None = None) -> Path:
    requested = out or config.root / "dist"
    if requested.is_symlink():
        raise BuildError(f"{requested} is not a federation build output or an empty directory")
    dist = requested.resolve()
    if dist == config.root or dist in config.root.parents:
        raise BuildError(f"Cannot replace the source project with build output at {dist}")
    dist.parent.mkdir(parents=True, exist_ok=True)
    with _publication_lock(dist), tempfile.TemporaryDirectory(prefix=f".{dist.name}-", dir=dist.parent) as directory:
        old_archive = _check_output(dist)
        stage = Path(directory) / "output"
        stage.mkdir()
        _write_build(config, stage, dist, remotes)
        _publish_output(stage, dist, old_archive)
    return dist


def _write_build(config: FederationConfig, stage: Path, dist: Path, remotes: dict[str, str] | None) -> None:
    root = config.root
    modules = discover_modules(root, config.exclude, dist)
    sources: dict[str, Path | bytes] = {
        module.file: root / module.file for module in modules.values() if module.file is not None
    }

    shared: list[ManifestShared] = []
    for spec in config.shared.values():
        if spec.import_ == "bundled":
            files = vendor(spec, root / ".federation" / "vendor")
            sources.update((rel, source) for source, rel in files)
            modules.update(_vendored_modules(files))
            if spec.name not in modules:
                raise BuildError(f"{spec.distribution_name}=={spec.version} does not provide the module {spec.name!r}")
            version = semver_from_pep440(spec.version)  # type: ignore[arg-type]
        else:
            version = semver_from_pep440(spec.version) if spec.version else installed_version(spec.name, spec.distribution) or "0"
        shared.append(
            ManifestShared(
                name=spec.name,
                version=version,
                import_=spec.import_,
                singleton=bool(spec.config.get("singleton", False)),
                required_version=spec.config.get("required_version"),
                strict_version=bool(spec.config.get("strict_version", False)),
                eager=bool(spec.config.get("eager", False)),
                share_scope=spec.share_scope or "default",
                distribution=spec.distribution,
            )
        )

    for name in tuple(modules):
        parent = name.rpartition(".")[0]
        while parent:
            modules.setdefault(parent, OwnedModule(parent, None, True))
            parent = parent.rpartition(".")[0]

    shared_info = {s.name: {"version": s.version, "import": s.import_} for s in shared}
    build_info = (
        f'"""Build information written by federation build."""\n\n'
        f"NAME = {config.name!r}\nVERSION = {config.version!r}\nSHARED = {shared_info!r}\n"
    ).encode("utf-8")
    modules[BUILD_INFO_MODULE] = OwnedModule(BUILD_INFO_MODULE, f"{BUILD_INFO_MODULE}.py", False)

    sources[f"{BUILD_INFO_MODULE}.py"] = build_info
    manifest = Manifest(
        id=config.name,
        name=config.name,
        version=config.version,
        share_strategy=config.share_strategy,
        share_scope=config.share_scope,
        exposes=dict(config.exposes),
        shared=shared,
        remotes=[
            ManifestRemote(name=r.name, entry=r.entry, alias=r.alias, share_scope=r.share_scope)
            for r in config.configured_remotes(remotes)
        ],
        archive=_write_archive(stage, config.name, sources),
        modules=modules,
        runtime_plugins=config.runtime_plugins,
    )
    try:
        manifest.validate()
    except ValueError as exc:
        raise BuildError(str(exc)) from exc
    data = manifest.to_json()
    data["metaData"]["pluginVersion"] = __version__
    (stage / "mf-manifest.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _write_archive(directory: Path, name: str, files: dict[str, Path | bytes]) -> SourceArchive:
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        for path, source in sorted(files.items()):
            info = ZipInfo(path, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, source.read_bytes() if isinstance(source, Path) else source, compress_type=ZIP_STORED)
    data = buffer.getbuffer()
    digest = sha256(data).hexdigest()
    stem = quote(name, safe="@")
    if re.fullmatch(r"CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]", stem.split(".", 1)[0].upper()):
        stem = "_" + stem
    file = f"{stem}.{digest[:16]}.zip"
    (directory / file).write_bytes(data)
    return SourceArchive(file, digest, len(data))


def build_project(project: str | Path, out: str | Path | None = None, remotes: dict[str, str] | None = None) -> Path:
    return build(load_config(project), Path(out) if out else None, remotes)

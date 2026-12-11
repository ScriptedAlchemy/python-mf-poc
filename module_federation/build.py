"""``federation build``: ``[tool.federation]`` in, ``dist/`` with mf-manifest.json and a source archive out."""

from __future__ import annotations

import errno
import fnmatch
import importlib.metadata
import importlib.util
import json
import logging
import re
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import asdict
from hashlib import file_digest, sha256
from io import BytesIO
from pathlib import Path
from typing import BinaryIO
from urllib.parse import quote
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from . import FederationError, __version__
from .config import FederationConfig, SharedSpec, _exact_pep440_key, installed_version, load_config, semver_from_pep440
from .container.manifest import Manifest, ManifestRemote, ManifestShared, OwnedModule, SourceArchive, is_relative_file

SKIP_DIRS = {"dist", "build", "__pycache__", "node_modules", "tests"}
BUILD_INFO_MODULE = "__federation__"
SKIP_FILES = {"setup.py", "conftest.py"}
NATIVE_SUFFIXES = {".so", ".pyd", ".dylib", ".dll"}

logger = logging.getLogger(__name__)


class BuildError(Exception):
    pass


def _is_venv(path: Path) -> bool:
    return (path / "pyvenv.cfg").is_file()


def discover_modules(root: Path, exclude: list[str], out: Path | None = None) -> dict[str, OwnedModule]:
    """Every importable Python module under the project root."""
    modules: dict[str, OwnedModule] = {}

    def excluded(path: Path) -> bool:
        rel = path.relative_to(root).as_posix()
        return path.name.startswith(".") or any(fnmatch.fnmatch(rel, pattern) for pattern in exclude)

    def is_module(path: Path, package: tuple[str, ...]) -> bool:
        return (
            path.suffix == ".py" and path.stem.isidentifier() and path.name != "__init__.py"
            and (bool(package) or path.name not in SKIP_FILES) and path.is_file() and not excluded(path)
        )

    def walk(directory: Path, package: tuple[str, ...]) -> None:
        for path in sorted(directory.iterdir()):
            if excluded(path):
                continue
            rel = path.relative_to(root).as_posix()
            if path.is_dir():
                if path == out or path.name in SKIP_DIRS or not path.name.isidentifier() or path.is_symlink() or _is_venv(path):
                    continue
                child = (*package, path.name)
                dotted = ".".join(child)
                initializer = path / "__init__.py"
                if initializer.is_file() and not excluded(initializer):
                    modules[dotted] = OwnedModule(dotted, f"{rel}/__init__.py", True)
                elif is_module(path.with_suffix(".py"), package):
                    continue
                walk(path, child)
            elif is_module(path, package):
                dotted = ".".join((*package, path.stem))
                modules.setdefault(dotted, OwnedModule(dotted, rel, False))

    walk(root, ())
    return modules


def _canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _find_distribution(name: str, version: str, paths: list[str] | None = None) -> importlib.metadata.Distribution | None:
    key = _exact_pep440_key(version)
    if key is None:
        raise BuildError(f"not a PEP 440 version: {version!r}")
    found = importlib.metadata.distributions(path=paths) if paths is not None else importlib.metadata.distributions()
    for dist in found:
        if _canonical(dist.metadata["Name"] or "") == _canonical(name) and _exact_pep440_key(dist.version or "") == key:
            return dist
    return None


def _cached_distribution(spec: SharedSpec, cache: Path) -> importlib.metadata.Distribution:
    """Publish one completed pip installation for all outputs of a project."""
    assert spec.version
    target = cache / f"{_canonical(spec.distribution_name)}-{spec.version}"
    cache.mkdir(parents=True, exist_ok=True)
    with _publication_lock(target):
        dist = _find_distribution(spec.distribution_name, spec.version, [str(target)])
        if dist is not None:
            return dist
        if target.exists() or target.is_symlink():
            raise BuildError(
                f"Cached installation {target} has no metadata for "
                f"{spec.distribution_name}=={spec.version}; inspect this cache entry before rebuilding."
            )
        if importlib.util.find_spec("pip") is None:
            raise BuildError(
                f"bundling {spec.distribution_name}=={spec.version} requires pip in the federation CLI environment. "
                "For a uv tool installation, include --with pip."
            )
        with tempfile.TemporaryDirectory(prefix=f".{target.name}-", dir=cache) as directory:
            stage = Path(directory) / "install"
            command = [
                sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
                "--no-deps", "--target", str(stage), f"{spec.distribution_name}=={spec.version}",
            ]  # fmt: skip
            result = subprocess.run(command, capture_output=True, text=True, check=False)
            if result.returncode != 0:
                raise BuildError(f"cannot vendor {spec.distribution_name}=={spec.version}: {result.stderr.strip()}")
            if _find_distribution(spec.distribution_name, spec.version, [str(stage)]) is None:
                raise BuildError(f"{spec.distribution_name}=={spec.version} installed no distribution metadata")
            stage.replace(target)
        dist = _find_distribution(spec.distribution_name, spec.version, [str(target)])
        if dist is None:
            raise BuildError(f"{spec.distribution_name}=={spec.version} installed no distribution metadata")
        return dist


def vendor(spec: SharedSpec, cache: Path) -> list[tuple[Path | bytes, str]]:
    """The files of a pure-Python distribution at exactly ``spec.version``, as ``(source, relative)`` pairs."""
    assert spec.version
    dist = _find_distribution(spec.distribution_name, spec.version)
    if dist is None:
        dist = _cached_distribution(spec, cache)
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
        source = dist.locate_file(entry)
        files.append((source if isinstance(source, Path) else entry.read_binary(), entry.as_posix()))
    return files


def _vendored_modules(files: list[tuple[Path | bytes, str]]) -> Iterator[OwnedModule]:
    for _, rel in files:
        if not rel.endswith(".py"):
            continue
        parts = rel.removesuffix(".py").split("/")
        package = len(parts) > 1 and parts[-1] == "__init__"
        if package:
            parts.pop()
        if all(part.isidentifier() for part in parts):
            yield OwnedModule(".".join(parts), rel, package)


def _check_output(dist: Path, pending: set[SourceArchive]) -> SourceArchive | None:
    if dist.is_symlink() or (dist.exists() and not dist.is_dir()):
        raise BuildError(f"{dist} is not a federation build output or an empty directory")
    if not dist.exists():
        return None
    entries = list(dist.iterdir())
    manifest_path = dist / "mf-manifest.json"
    try:
        if manifest_path not in entries and all(
            any(path.name == archive.file and _matches_archive(path, archive) for archive in pending) for path in entries
        ):
            return None
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest_path.is_symlink() or not data["metaData"]["pluginVersion"]:
            raise ValueError("Missing federation builder version")
        return Manifest.parse(data, str(manifest_path)).archive
    except (OSError, KeyError, TypeError, ValueError, FederationError) as exc:
        raise BuildError(f"{dist} is not a federation build output or an empty directory") from exc


@contextmanager
def _publication_lock(dist: Path) -> Iterator[BinaryIO]:
    # All writers lock the same inode, including writers in other processes.
    with dist.with_name(f".{dist.name}.lock").open("a+b") as lock:
        if sys.platform == "win32":
            import msvcrt

            lock.seek(0)
            # LK_LOCK gives up after ten attempts. A cold dependency install
            # can take longer, so wait only on nonblocking lock contention.
            while True:
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno != errno.EACCES:
                        raise
                    time.sleep(0.1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)
        yield lock


def _pending_retirements(lock: BinaryIO) -> set[SourceArchive]:
    lock.seek(0)
    pending = set()
    for line in lock:
        if line.strip():
            try:
                archive = SourceArchive(**json.loads(line))
                archive.validate()
            except (AttributeError, TypeError, ValueError):
                continue
            pending.add(archive)
    return pending


def _matches_archive(path: Path, archive: SourceArchive) -> bool:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size != archive.size:
            return False
        with path.open("rb") as source:
            return file_digest(source, "sha256").hexdigest() == archive.sha256
    except FileNotFoundError:
        return False


def _retire_archives(dist: Path, active: str | None, pending: set[SourceArchive], lock: BinaryIO) -> None:
    retry = False
    for archive in pending:
        if archive.file == active:
            continue
        path = dist / archive.file
        try:
            if _matches_archive(path, archive):
                path.unlink(missing_ok=True)
        except OSError:
            retry = True
    if pending and not retry:
        with suppress(OSError):
            lock.truncate(0)


def _publish_output(
    stage: Path, dist: Path, archive: SourceArchive, old_archive: SourceArchive | None,
    pending: set[SourceArchive], lock: BinaryIO,
) -> None:
    if not dist.exists():
        stage.replace(dist)
        return
    target = dist / archive.file
    is_active = old_archive is not None and old_archive.file == archive.file
    already_exists = target.exists() or target.is_symlink()
    if (is_active and old_archive != archive) or (already_exists and not is_active and not _matches_archive(target, archive)):
        raise BuildError(f"Archive output {target} already exists with different contents")

    # Record both possible retirements before writing either publication file.
    for candidate in (old_archive if not is_active else None, archive if not already_exists else None):
        if candidate is not None and candidate not in pending:
            lock.write(f"\n{json.dumps(asdict(candidate))}\n".encode("utf-8"))
            pending.add(candidate)
    lock.flush()
    try:
        if not already_exists or is_active:
            (stage / archive.file).replace(target)
        (stage / "mf-manifest.json").replace(dist / "mf-manifest.json")
    except OSError:
        _retire_archives(dist, old_archive.file if old_archive else None, pending, lock)
        raise


def build(config: FederationConfig, out: Path | None = None, remotes: dict[str, str] | None = None) -> Path:
    requested = out or config.root / "dist"
    if requested.is_symlink():
        raise BuildError(f"{requested} is not a federation build output or an empty directory")
    dist = requested.resolve()
    if dist == config.root or dist in config.root.parents:
        raise BuildError(f"Cannot replace the source project with build output at {dist}")
    dist.parent.mkdir(parents=True, exist_ok=True)
    with _publication_lock(dist) as lock:
        pending = _pending_retirements(lock)
        old_archive = _check_output(dist, pending)
        directory = tempfile.TemporaryDirectory(prefix=f".{dist.name}-", dir=dist.parent)
        try:
            stage = Path(directory.name) / "output"
            stage.mkdir()
            archive = _write_build(config, stage, dist, remotes)
            _publish_output(stage, dist, archive, old_archive, pending, lock)
            _retire_archives(dist, archive.file, pending, lock)
        finally:
            try:
                directory.cleanup()
            except OSError as exc:
                logger.warning("Could not remove build staging directory %s: %s", directory.name, exc)
    return dist


def _write_build(config: FederationConfig, stage: Path, dist: Path, remotes: dict[str, str] | None) -> SourceArchive:
    root = config.root
    modules = discover_modules(root, config.exclude, dist)
    sources: dict[str, Path | bytes] = {
        module.file: root / module.file for module in modules.values() if module.file is not None
    }
    source_owners: dict[str, tuple[str, tuple[object, ...] | None]] = {}
    vendored_files: dict[tuple[str, tuple[object, ...] | None], list[tuple[Path | bytes, str]]] = {}

    shared: list[ManifestShared] = []
    for spec in config.shared.values():
        if spec.import_ == "bundled":
            owner = (_canonical(spec.distribution_name), _exact_pep440_key(spec.version or ""))
            files = vendored_files.get(owner)
            if files is None:
                files = vendor(spec, root / ".federation" / "vendor")
                vendored_files[owner] = files
            for source, rel in files:
                if rel in sources and (source_owners.get(rel) != owner or sources[rel] != source):
                    previous = source_owners.get(rel)
                    provider = previous[0] if previous else "the project"
                    raise BuildError(
                        f"Conflicting archive path {rel!r}: {provider} and {spec.distribution_name}=={spec.version}"
                    )
                sources[rel] = source
                source_owners[rel] = owner
            provided = set()
            for module in _vendored_modules(files):
                previous_module = modules.setdefault(module.name, module)
                if previous_module != module:
                    raise BuildError(
                        f"Conflicting module {module.name!r}: {previous_module.file!r} and {module.file!r}"
                    )
                provided.add(module.name)
            if spec.name not in provided and not any(name.startswith(f"{spec.name}.") for name in provided):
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

    build_info_file = f"{BUILD_INFO_MODULE}.py"
    for rel in sources:
        if rel == build_info_file or rel.startswith(f"{BUILD_INFO_MODULE}/"):
            raise BuildError(f"Archive path {rel!r} conflicts with reserved module {BUILD_INFO_MODULE!r}")
    for name, module in tuple(modules.items()):
        parent = name.rpartition(".")[0]
        while parent:
            package = modules.setdefault(parent, OwnedModule(parent, None, True))
            if not package.package:
                raise BuildError(f"Conflicting module {parent!r}: {package.file!r} shadows {module.file!r}")
            parent = parent.rpartition(".")[0]

    shared_info = {s.name: {"version": s.version, "import": s.import_} for s in shared}
    build_info = (
        f'"""Build information written by federation build."""\n\n'
        f"NAME = {config.name!r}\nVERSION = {config.version!r}\nSHARED = {shared_info!r}\n"
    ).encode("utf-8")
    modules[BUILD_INFO_MODULE] = OwnedModule(BUILD_INFO_MODULE, build_info_file, False)

    sources[build_info_file] = build_info
    for rel in sources:
        parent = rel.rpartition("/")[0]
        while parent:
            if parent in sources:
                raise BuildError(f"Conflicting archive paths {parent!r} and {rel!r}")
            parent = parent.rpartition("/")[0]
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
    return manifest.archive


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

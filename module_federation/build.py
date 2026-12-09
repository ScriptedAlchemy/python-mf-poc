"""``federation build``: ``[tool.federation]`` in, ``dist/`` with mf-manifest.json and sources out."""

from __future__ import annotations

import fnmatch
import importlib.metadata
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import __version__
from .config import FederationConfig, SharedSpec, installed_version, load_config, semver_from_pep440
from .container.manifest import Manifest, ManifestRemote, ManifestShared, OwnedModule

SKIP_DIRS = {"dist", "build", "__pycache__", "node_modules", "tests"}
BUILD_INFO_MODULE = "__federation__"
SKIP_FILES = {"setup.py", "conftest.py"}
NATIVE_SUFFIXES = {".so", ".pyd", ".dylib", ".dll"}


class BuildError(Exception):
    pass


def _is_venv(path: Path) -> bool:
    return (path / "pyvenv.cfg").is_file()


def discover_modules(root: Path, exclude: list[str]) -> dict[str, OwnedModule]:
    """Every importable ``.py`` under the project root: top-level modules and packages with ``__init__.py``."""
    modules: dict[str, OwnedModule] = {}

    def walk(directory: Path, package: tuple[str, ...]) -> None:
        for path in sorted(directory.iterdir()):
            rel = path.relative_to(root).as_posix()
            if path.name.startswith(".") or any(fnmatch.fnmatch(rel, p) for p in exclude):
                continue
            if path.is_dir():
                if path.name in SKIP_DIRS or _is_venv(path) or not (path / "__init__.py").is_file():
                    continue
                dotted = ".".join((*package, path.name))
                modules[dotted] = OwnedModule(dotted, f"{rel}/__init__.py", True)
                walk(path, (*package, path.name))
            elif path.suffix == ".py" and path.name != "__init__.py" and not (not package and path.name in SKIP_FILES):
                dotted = ".".join((*package, path.stem))
                modules[dotted] = OwnedModule(dotted, rel, False)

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


def build(config: FederationConfig, out: Path | None = None, remotes: dict[str, str] | None = None) -> Path:
    root = config.root
    dist = (out or root / "dist").resolve()
    if dist.exists():
        shutil.rmtree(dist)
    dist.mkdir(parents=True)

    modules = discover_modules(root, config.exclude)
    for module in modules.values():
        target = dist / module.file
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / module.file, target)

    shared: list[ManifestShared] = []
    for spec in config.shared.values():
        if spec.import_ == "bundled":
            files = vendor(spec, root / ".federation" / "vendor")
            for source, rel in files:
                target = dist / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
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

    for path, module in config.exposes.items():
        if not path.startswith("./"):
            raise BuildError(f'expose keys look like "./name", got {path!r}')
        if module not in modules:
            raise BuildError(f"Failed to find expose module. #BUILD-001 ({path} -> {module})")

    shared_info = {s.name: {"version": s.version, "import": s.import_} for s in shared}
    (dist / f"{BUILD_INFO_MODULE}.py").write_text(
        f'"""Build information written by federation build."""\n\n'
        f"NAME = {config.name!r}\nVERSION = {config.version!r}\nSHARED = {shared_info!r}\n",
        encoding="utf-8",
    )
    modules[BUILD_INFO_MODULE] = OwnedModule(BUILD_INFO_MODULE, f"{BUILD_INFO_MODULE}.py", False)

    urls = {**config.remotes, **(remotes or {})}
    manifest = Manifest(
        id=config.name,
        name=config.name,
        version=config.version,
        share_strategy=config.share_strategy,
        share_scope=config.share_scope,
        exposes=dict(config.exposes),
        shared=shared,
        remotes=[ManifestRemote(name=name, entry=url) for name, url in urls.items()],
        modules=modules,
    )
    data = manifest.to_json()
    data["metaData"]["pluginVersion"] = __version__
    (dist / "mf-manifest.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return dist


def build_project(project: str | Path, out: str | Path | None = None, remotes: dict[str, str] | None = None) -> Path:
    return build(load_config(project), Path(out) if out else None, remotes)

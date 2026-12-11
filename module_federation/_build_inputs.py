"""Map project source layouts onto importable, archive-relative paths."""

from __future__ import annotations

import fnmatch
from pathlib import Path

from .config import FederationConfig
from .container.manifest import OwnedModule

SKIP_DIRS = {"dist", "build", "__pycache__", "node_modules", "tests"}
SKIP_FILES = {"setup.py", "conftest.py"}
NATIVE_SUFFIXES = {".so", ".pyd", ".dylib", ".dll"}


class InputError(ValueError):
    pass


def is_native_file(path: str | Path) -> bool:
    file = Path(path)
    return file.suffix.lower() in NATIVE_SUFFIXES or ".so." in file.name.lower()


def _is_venv(path: Path) -> bool:
    return (path / "pyvenv.cfg").is_file()


def _is_generated_facade(path: Path) -> bool:
    try:
        return (path / ".federation-generated").read_text(encoding="utf-8") == "module-federation typed facade v1\n"
    except (OSError, UnicodeError):
        return False


def _excluded(path: Path, root: Path, patterns: list[str], prefix: str, project: Path | None) -> bool:
    relative = path.relative_to(root).as_posix()
    logical = f"{prefix}/{relative}" if prefix else relative
    original = path.relative_to(project).as_posix() if project is not None and path.is_relative_to(project) else relative
    return path.name.startswith(".") or any(
        fnmatch.fnmatch(logical, pattern) or fnmatch.fnmatch(original, pattern) for pattern in patterns
    )


def discover_modules(
    root: Path, exclude: list[str], out: Path | None = None, *, prefix: str = "", project: Path | None = None
) -> dict[str, OwnedModule]:
    """Every importable Python module under one source root, with CPython's package precedence."""
    modules: dict[str, OwnedModule] = {}

    def excluded(path: Path) -> bool:
        return _excluded(path, root, exclude, prefix, project)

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
                if (
                    path == out or path.name in SKIP_DIRS or not path.name.isidentifier() or path.is_symlink()
                    or _is_venv(path) or _is_generated_facade(path)
                ):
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


def project_sources(config: FederationConfig, out: Path) -> tuple[dict[str, OwnedModule], dict[str, Path | bytes]]:
    """Normalize source roots and explicit package directories without changing ``sys.path``."""
    modules: dict[str, OwnedModule] = {}
    sources: dict[str, Path | bytes] = {}
    roots = [("", directory) for directory in config.source_roots or []]
    roots.extend(config.packages.items())

    def add_source(relative: str, source: Path) -> None:
        previous = sources.setdefault(relative, source)
        if previous != source:
            raise InputError(f"Conflicting archive path {relative!r}: {previous!r} and {source!r}")

    def add_module(module: OwnedModule, source: Path | None) -> None:
        previous = modules.setdefault(module.name, module)
        if previous != module:
            raise InputError(f"Conflicting module {module.name!r}: {previous.file!r} and {module.file!r}")
        if module.file is not None and source is not None:
            add_source(module.file, source)

    for package, directory in roots:
        root = (config.root / directory).resolve()
        if not root.is_dir():
            raise InputError(f"Source directory {directory!r} does not exist or is not a directory: {root}")
        prefix = package.replace(".", "/")
        if root != config.root and root.is_relative_to(config.root) and any(
            fnmatch.fnmatch(root.relative_to(config.root).as_posix(), pattern) for pattern in config.exclude
        ):
            continue

        def excluded(path: Path) -> bool:
            return _excluded(path, root, config.exclude, prefix, config.root)

        if package:
            if any(fnmatch.fnmatch(prefix, pattern) for pattern in config.exclude):
                continue
            initializer = root / "__init__.py"
            file = f"{prefix}/__init__.py" if initializer.is_file() and not excluded(initializer) else None
            add_module(OwnedModule(package, file, True), initializer if file else None)
        for module in discover_modules(root, config.exclude, out, prefix=prefix, project=config.root).values():
            assert module.file is not None
            name = f"{package}.{module.name}" if package else module.name
            relative = f"{prefix}/{module.file}" if prefix else module.file
            add_module(OwnedModule(name, relative, module.package), root / module.file)

        def assets(current: Path) -> None:
            for path in sorted(current.iterdir()):
                if excluded(path):
                    continue
                if path.is_dir():
                    if path == out or path.name in SKIP_DIRS or path.is_symlink() or _is_venv(path) or _is_generated_facade(path):
                        continue
                    assets(path)
                    continue
                if not path.is_file():
                    continue
                relative = path.relative_to(root).as_posix()
                logical = f"{prefix}/{relative}" if prefix else relative
                if path.suffix == ".pyi" or path.name == "py.typed" or any(
                    fnmatch.fnmatch(logical, pattern) for pattern in config.include
                ):
                    if is_native_file(path):
                        raise InputError(
                            f"{path} is a compiled extension or native library and cannot be bundled. "
                            'Install it in the host and share it with import = "installed", singleton = true.'
                        )
                    add_source(logical, path)

        assets(root)
    return modules, sources

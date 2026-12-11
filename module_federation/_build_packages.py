"""Optional build-backend and pip-resolver integration, used only while building."""

from __future__ import annotations

import importlib.metadata
import importlib.util
import json
import re
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from hashlib import sha256
from pathlib import Path

from ._build_inputs import InputError
from ._packaging import DistributionInput, distribution_files, read_wheel
from .config import FederationConfig, _exact_pep440_key


def _canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _constraints(paths: list[Path]) -> dict[str, str]:
    """Nested local constraint files participate in the resolution cache identity."""
    contents: dict[str, str] = {}

    def read(path: Path) -> None:
        path = path.resolve()
        key = str(path)
        if key in contents:
            return
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise InputError(f"Cannot read pip constraint file {path}: {exc}") from exc
        contents[key] = text
        for line in text.splitlines():
            if not line.lstrip().startswith(("-c", "--constraint", "-r", "--requirement")):
                continue
            words = shlex.split(line, comments=True)
            if not words:
                continue
            option, separator, value = words[0].partition("=")
            if option.startswith(("-c", "-r")) and not option.startswith("--") and len(option) > 2:
                option, value, separator = option[:2], option[2:], "="
            if option in ("-c", "--constraint", "-r", "--requirement"):
                include = value if separator else (words[1] if len(words) == 2 else "")
                if not include or "://" in include:
                    raise InputError(f"Nested constraints in {path} must name local files")
                read(path.parent / include)

    for path in paths:
        read(path)
    return contents


def _resolved_distributions(target: Path, expected: list[tuple[str, str]]) -> list[importlib.metadata.Distribution]:
    found = sorted(importlib.metadata.distributions(path=[str(target)]), key=lambda dist: _canonical(dist.metadata["Name"] or ""))
    identities: dict[str, tuple[object, ...] | None] = {}
    for dist in found:
        name, version = dist.metadata["Name"], dist.version
        if not name or not version or _exact_pep440_key(version) is None:
            raise InputError(f"Resolved installation {target} has invalid Name/Version metadata")
        canonical = _canonical(name)
        if canonical in identities:
            raise InputError(f"Resolved installation {target} contains duplicate distribution {name!r}")
        identities[canonical] = _exact_pep440_key(version)
    for name, version in expected:
        if identities.get(_canonical(name)) != _exact_pep440_key(version):
            raise InputError(f"Resolved installation has no exact distribution metadata for {name}=={version}")
    return found


def _resolve(
    config: FederationConfig, wheels: list[Path], wheel_inputs: list[DistributionInput],
    lock: Callable[[Path], AbstractContextManager],
) -> list[DistributionInput]:
    roots = {
        (_canonical(spec.distribution_name), spec.version)
        for spec in config.shared.values() if spec.import_ == "bundled" and spec.version is not None
    }
    constraints = [(config.root / file).resolve() for file in config.constraints]
    expected = [*sorted(roots), *((item.name, item.version) for item in wheel_inputs)]
    if not expected:
        return []
    host_versions = {
        _canonical(spec.distribution_name): spec.version
        for spec in config.shared.values() if spec.import_ == "installed" and spec.version
    }
    for name, version in config.installed_requirements.items():
        if version != "*":
            canonical = _canonical(name)
            previous = host_versions.setdefault(canonical, version)
            if _exact_pep440_key(previous) != _exact_pep440_key(version):
                raise InputError(f"Installed share and installedRequirements disagree about {name!r}")
    inputs = {
        "requirements": sorted(roots),
        "wheels": sorted((path.name, sha256(path.read_bytes()).hexdigest()) for path in wheels),
        "constraints": _constraints(constraints),
        "python": list(sys.version_info[:3]),
        "platform": sys.platform,
        "implementation": sys.implementation.name,
        "installedVersions": host_versions,
    }
    key = sha256(json.dumps(inputs, sort_keys=True).encode("utf-8")).hexdigest()
    cache = config.root / ".federation" / "resolved"
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / key
    installed = {
        _canonical(spec.distribution_name) for spec in config.shared.values() if spec.import_ == "installed"
    } | {_canonical(name) for name in config.installed_requirements}
    installed -= {name for name, _ in roots}

    def packages(path: Path) -> tuple[list[DistributionInput], list[dict[str, str]]]:
        dists = _resolved_distributions(path, expected)
        records = [{"name": dist.metadata["Name"], "version": dist.version} for dist in dists]
        for record in records:
            requested = host_versions.get(_canonical(record["name"]))
            if requested and _exact_pep440_key(record["version"]) != _exact_pep440_key(requested):
                raise InputError(f"Dependency resolution does not match installed prerequisite {record['name']}=={requested}")
        bundled = [distribution_files(dist) for dist in dists if _canonical(dist.metadata["Name"]) not in installed]
        return bundled, records

    with lock(target):
        if target.exists() or target.is_symlink():
            try:
                recorded = json.loads((target / ".federation-resolution.json").read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise InputError(f"Cached dependency resolution {target} is incomplete; inspect this entry before rebuilding: {exc}") from exc
            bundled, identities = packages(target)
            if recorded != identities:
                raise InputError(f"Cached dependency resolution {target} differs from its completed distribution identities; inspect this entry before rebuilding")
            return bundled
        if importlib.util.find_spec("pip") is None:
            raise InputError("bundleDependencies requires pip in the federation CLI environment; for uv tool installs, include --with pip")
        with tempfile.TemporaryDirectory(prefix=f".{key}-", dir=cache) as directory:
            stage = Path(directory) / "install"
            command = [
                sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--no-compile",
                "--ignore-installed", "--target", str(stage),
            ]
            for path in constraints:
                command.extend(("--constraint", str(path)))
            if host_versions:
                host_constraints = Path(directory) / "installed-constraints.txt"
                host_constraints.write_text(
                    "".join(f"{name}=={version}\n" for name, version in sorted(host_versions.items())), encoding="utf-8"
                )
                command.extend(("--constraint", str(host_constraints)))
            command.extend(f"{name}=={version}" for name, version in sorted(roots))
            command.extend(str(path) for path in wheels)
            result = subprocess.run(command, capture_output=True, text=True, check=False)
            if result.returncode != 0:
                raise InputError(f"Cannot resolve bundled dependencies with pip: {result.stderr.strip()}")
            _, identities = packages(stage)
            (stage / ".federation-resolution.json").write_text(json.dumps(identities, sort_keys=True) + "\n", encoding="utf-8")
            stage.replace(target)
        bundled, _ = packages(target)
        return bundled


def package_inputs(
    config: FederationConfig, lock: Callable[[Path], AbstractContextManager]
) -> list[DistributionInput]:
    """Use curated wheel contents directly, or resolve their transitive closure with pip."""
    wheels = [(config.root / path).resolve() for path in config.wheels]
    with tempfile.TemporaryDirectory(prefix="federation-wheels-") if config.build_backend else nullcontext() as directory:
        if config.build_backend:
            assert directory is not None
            if importlib.util.find_spec("build") is None:
                raise InputError(
                    "buildBackend requires the optional build frontend. Install module-federation[build] "
                    "in the CLI environment, or provide prebuilt wheels."
                )
            command = [sys.executable, "-m", "build", "--wheel", "--outdir", directory, str(config.root)]
            result = subprocess.run(command, capture_output=True, text=True, check=False)
            if result.returncode != 0:
                raise InputError(f"Python build backend failed: {result.stderr.strip() or result.stdout.strip()}")
            built = list(Path(directory).glob("*.whl"))
            if len(built) != 1:
                raise InputError("Python build backend must produce exactly one wheel")
            wheels.extend(built)
        inputs = [read_wheel(path) for path in wheels]
        if config.bundle_dependencies:
            return _resolve(config, wheels, inputs, lock)
        return inputs

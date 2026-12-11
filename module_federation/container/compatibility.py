"""Explicit interpreter and installed-distribution prerequisites for artifacts."""

from __future__ import annotations

import importlib.metadata
import re
import sys

from ..config import _exact_pep440_key

CAPABILITIES = frozenset({
    "python-source-v1", "private-imports", "share-scopes", "release-identity",
    "package-resources", "distribution-metadata",
    "typed-contracts",
})
_CLAUSE = re.compile(r"(>=|<=|==|!=|~=|>|<)\s*(\d+(?:\.\d+){0,2})(\.\*)?")


def interpreter_constraints(specifier: str) -> list[tuple[str, tuple[int, ...], bool]]:
    """Parse release constraints; unsupported syntax is rejected, never guessed.

    Interpreter prerequisites use numeric Python release versions, comma
    intersections, compatible releases, and equality/inequality wildcards.
    They are not a replacement for a build-time package dependency resolver.
    """
    if not isinstance(specifier, str) or not specifier.strip():
        raise ValueError("requiresPython must be a non-empty interpreter release constraint")
    result = []
    for clause in specifier.split(","):
        match = _CLAUSE.fullmatch(clause.strip())
        if match is None:
            raise ValueError(f"Unsupported requiresPython clause {clause!r}; use numeric release constraints such as >=3.11,<4")
        operator, release, wildcard = match.groups()
        parts = tuple(int(part) for part in release.split("."))
        if wildcard and operator not in ("==", "!=") or operator == "~=" and len(parts) < 2:
            raise ValueError(f"Invalid requiresPython clause {clause!r}")
        result.append((operator, parts, bool(wildcard)))
    return result


def python_satisfies(specifier: str, version: tuple[int, ...] | None = None) -> bool:
    actual = tuple((version or tuple(sys.version_info[:3]))[:3])
    actual += (0,) * (3 - len(actual))
    for operator, parts, wildcard in interpreter_constraints(specifier):
        wanted = parts + (0,) * (3 - len(parts))
        if wildcard:
            matches = actual[:len(parts)] == parts
            matches = matches if operator == "==" else not matches
        elif operator == "~=":
            prefix = parts[:-1]
            matches = actual >= wanted and actual[:len(prefix)] == prefix
        else:
            matches = {
                ">=": actual >= wanted, ">": actual > wanted,
                "<=": actual <= wanted, "<": actual < wanted,
                "==": actual == wanted, "!=": actual != wanted,
            }[operator]
        if not matches:
            return False
    return True


def validate_prerequisites(
    requires_python: str | None,
    required_capabilities: tuple[str, ...] | list[str],
    installed_requirements: dict[str, str],
) -> None:
    if requires_python is not None:
        interpreter_constraints(requires_python)
    if not isinstance(required_capabilities, (tuple, list)) or any(
        not isinstance(name, str) or not name for name in required_capabilities
    ):
        raise ValueError("requiredCapabilities must contain non-empty strings")
    if not isinstance(installed_requirements, dict):
        raise ValueError("installedRequirements must map distribution names to exact versions or '*'")
    for name, version in installed_requirements.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(version, str):
            raise ValueError("installedRequirements must map distribution names to exact versions or '*'")
        if version != "*" and _exact_pep440_key(version) is None:
            raise ValueError(f"Installed prerequisite {name!r} needs an exact PEP 440 version or '*', got {version!r}")


def check_environment(
    requires_python: str | None,
    required_capabilities: tuple[str, ...],
    installed_requirements: dict[str, str],
) -> None:
    validate_prerequisites(requires_python, required_capabilities, installed_requirements)
    if requires_python is not None and not python_satisfies(requires_python):
        actual = ".".join(map(str, sys.version_info[:3]))
        raise ValueError(f"Remote requires Python {requires_python}; this interpreter is {actual}")
    unsupported = sorted(set(required_capabilities) - CAPABILITIES)
    if unsupported:
        raise ValueError(f"Remote requires unsupported federation capabilities: {', '.join(unsupported)}")
    for name, expected in installed_requirements.items():
        try:
            actual = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError as exc:
            raise ValueError(f"Remote requires installed distribution {name!r} ({expected}); provision it before loading") from exc
        if expected != "*" and _exact_pep440_key(actual) != _exact_pep440_key(expected):
            raise ValueError(f"Remote requires installed {name}=={expected}; this interpreter has {actual}")

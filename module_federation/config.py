"""Parse ``[tool.federation]`` from pyproject.toml or federation.toml."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    import tomli as tomllib  # type: ignore


@dataclass
class SharedSpec:
    version: str
    required_version: str | None = None
    singleton: bool = True
    eager: bool = False
    module: str | None = None


@dataclass
class FederationConfig:
    name: str
    version: str = "0.0.0"
    exposes: dict[str, str] = field(default_factory=dict)
    shared: dict[str, SharedSpec] = field(default_factory=dict)
    remotes: dict[str, str] = field(default_factory=dict)
    root: Path = field(default_factory=Path.cwd)

    @property
    def federation_dir(self) -> Path:
        return self.root / ".federation"


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _parse_shared(raw: dict[str, Any]) -> dict[str, SharedSpec]:
    out: dict[str, SharedSpec] = {}
    for name, meta in (raw or {}).items():
        if isinstance(meta, str):
            out[name] = SharedSpec(version=meta, module=name)
            continue
        if not isinstance(meta, dict):
            raise TypeError(f"shared.{name} must be a table or version string")
        version = str(meta.get("version") or meta.get("Version") or "0.0.0")
        req = meta.get("requiredVersion", meta.get("required_version"))
        out[name] = SharedSpec(
            version=version,
            required_version=None if req is None else str(req),
            singleton=_as_bool(meta.get("singleton"), True),
            eager=_as_bool(meta.get("eager"), False),
            module=str(meta["module"]) if meta.get("module") else name,
        )
    return out


def parse_tool_table(table: dict[str, Any], *, root: Path) -> FederationConfig:
    if not table.get("name"):
        raise ValueError("[tool.federation] requires name")
    exposes = {str(k): str(v) for k, v in dict(table.get("exposes") or {}).items()}
    remotes = {str(k): str(v) for k, v in dict(table.get("remotes") or {}).items()}
    return FederationConfig(
        name=str(table["name"]),
        version=str(table.get("version") or "0.0.0"),
        exposes=exposes,
        shared=_parse_shared(dict(table.get("shared") or {})),
        remotes=remotes,
        root=root.resolve(),
    )


def find_config_file(start: Path | None = None) -> Path:
    start = (start or Path.cwd()).resolve()
    for base in [start, *start.parents]:
        for name in ("pyproject.toml", "federation.toml"):
            candidate = base / name
            if not candidate.is_file():
                continue
            if name == "federation.toml":
                return candidate
            data = tomllib.loads(candidate.read_text(encoding="utf-8"))
            if "federation" in (data.get("tool") or {}):
                return candidate
        if base.parent == base:
            break
    raise FileNotFoundError(
        "no pyproject.toml with [tool.federation] (or federation.toml) found"
    )


def load_config(path: str | Path | None = None) -> FederationConfig:
    if path is None:
        cfg_path = find_config_file()
    else:
        cfg_path = Path(path).resolve()
    data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    root = cfg_path.parent
    if cfg_path.name == "federation.toml":
        table = data.get("federation") or data
    else:
        table = (data.get("tool") or {}).get("federation")
        if not table:
            raise ValueError(f"{cfg_path} has no [tool.federation]")
    return parse_tool_table(dict(table), root=root)


def resolve_module_file(root: Path, module: str) -> Path:
    """Map import-ish module path to a .py file under *root*."""
    rel = module.replace(".", "/")
    candidates = [
        root / f"{rel}.py",
        root / rel / "__init__.py",
        root / "src" / f"{rel}.py",
        root / "src" / rel / "__init__.py",
    ]
    for c in candidates:
        if c.is_file():
            return c
    raise FileNotFoundError(
        f"cannot resolve module {module!r} under {root} (tried {[str(c) for c in candidates]})"
    )

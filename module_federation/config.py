"""``[tool.federation]`` parsing and the Python conveniences the runtime leaves out.

The runtime port treats a share without ``get`` exactly as JS does (an erroring
placeholder). Here a share configured with ``import = "installed"`` gets a
getter that imports the package installed in this process, and its version is
the installed distribution's version, normalized from PEP 440 to semver.
"""

from __future__ import annotations

import importlib
import importlib.metadata
import importlib.util
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .runtime.types import Remote, Shared, UserOptions

ImportMode = Literal["installed", "bundled", False]

_PEP440 = re.compile(
    r"^\s*v?(?:\d+!)?(?P<release>\d+(?:\.\d+)*)"
    r"(?:[-_.]?(?P<pre>a|b|c|rc|alpha|beta|pre|preview)[-_.]?(?P<pre_n>\d*))?"
    r"(?:-\d+|[-_.]?(?:post|rev|r)[-_.]?\d*)?"
    r"(?:[-_.]?(?P<dev>dev)[-_.]?(?P<dev_n>\d*))?"
    r"(?:\+[a-z0-9]+(?:[-_.][a-z0-9]+)*)?\s*$",
    re.IGNORECASE,
)
_PRE = {"a": "a", "alpha": "a", "b": "b", "beta": "b", "c": "rc", "rc": "rc", "pre": "rc", "preview": "rc"}


def semver_from_pep440(version: str) -> str:
    """``2.7`` -> ``2.7.0``, ``1.2.3.4`` -> ``1.2.3``, ``2.0rc1`` -> ``2.0.0-rc.1``,
    ``1.0.dev3`` -> ``1.0.0-dev.3``; epoch, post and local parts are dropped."""
    match = _PEP440.match(version)
    if not match:
        raise ValueError(f"not a PEP 440 version: {version!r}")
    release = [int(p) for p in match["release"].split(".")][:3]
    release += [0] * (3 - len(release))
    tags = []
    if match["pre"]:
        tags += [_PRE[match["pre"].lower()], str(int(match["pre_n"] or 0))]
    if match["dev"]:
        tags += ["dev", str(int(match["dev_n"] or 0))]
    core = ".".join(map(str, release))
    return f"{core}-{'.'.join(tags)}" if tags else core


def installed_version(import_name: str, distribution: str | None = None) -> str | None:
    """Semver of the distribution that provides ``import_name`` here, or None if it is not installed."""
    if importlib.util.find_spec(import_name) is None:
        return None
    names = [distribution] if distribution else importlib.metadata.packages_distributions().get(import_name, [import_name])
    for name in names:
        try:
            return semver_from_pep440(importlib.metadata.version(name))
        except importlib.metadata.PackageNotFoundError:
            continue
    return None


def share_config_from_wire(table: dict[str, Any]) -> dict[str, Any]:
    """``requiredVersion`` / ``strictVersion`` (MF wire keys) to ShareConfig fields."""
    config: dict[str, Any] = {}
    for wire, attr in (
        ("singleton", "singleton"),
        ("requiredVersion", "required_version"),
        ("strictVersion", "strict_version"),
        ("eager", "eager"),
    ):
        if wire in table and table[wire] is not None:
            config[attr] = table[wire]
    return config


def share_installed(
    import_name: str,
    *,
    distribution: str | None = None,
    version: str | None = None,
    share_scope: str | list[str] | None = None,
    **share_config: Any,
) -> Shared:
    """A share that provides the package installed in this process.

    When the package is not installed the share has no getter, so this process
    only consumes it.
    """
    real = installed_version(import_name, distribution)
    getter = (lambda: (lambda: importlib.import_module(import_name))) if real else None
    return Shared(version=version or real, get=getter, share_config=share_config, scope=share_scope)


@dataclass
class SharedSpec:
    name: str
    import_: ImportMode = "installed"
    version: str | None = None
    distribution: str | None = None
    share_scope: str | list[str] | None = None
    config: dict[str, Any] = field(default_factory=dict)

    @property
    def distribution_name(self) -> str:
        return self.distribution or self.name


@dataclass
class FederationConfig:
    name: str
    root: Path
    version: str = "0.0.0"
    share_strategy: str = "version-first"
    share_scope: str | list[str] = "default"
    exposes: dict[str, str] = field(default_factory=dict)
    remotes: dict[str, str] = field(default_factory=dict)
    shared: dict[str, SharedSpec] = field(default_factory=dict)
    exclude: list[str] = field(default_factory=list)

    def user_options(self, remotes: dict[str, str] | None = None, plugins: list[Any] | None = None) -> UserOptions:
        """Options for a host process: remotes from config (overridable) and installed shares."""
        urls = {**self.remotes, **(remotes or {})}
        shared = {
            spec.name: share_installed(
                spec.name, distribution=spec.distribution, share_scope=spec.share_scope, **spec.config
            )
            if spec.import_ == "installed"
            else Shared(version=spec.version, share_config=spec.config, scope=spec.share_scope)
            for spec in self.shared.values()
        }
        return UserOptions(
            name=self.name,
            version=self.version,
            remotes=[Remote(name=name, entry=url) for name, url in urls.items()],
            shared=shared,
            share_strategy=self.share_strategy,  # type: ignore[arg-type]
            plugins=plugins,
        )


def _parse_shared(name: str, raw: Any) -> SharedSpec:
    if isinstance(raw, str):
        raw = {"requiredVersion": raw}
    if not isinstance(raw, dict):
        raise TypeError(f"[tool.federation.shared.{name}] must be a table or a version range")
    mode = raw.get("import", "installed")
    if mode not in ("installed", "bundled", False):
        raise ValueError(f'shared.{name}.import must be "installed", "bundled" or false, not {mode!r}')
    if mode == "bundled" and not raw.get("version"):
        raise ValueError(f"shared.{name}: a bundled share needs the version to vendor")
    return SharedSpec(
        name=name,
        import_=mode,
        version=raw.get("version"),
        distribution=raw.get("distribution"),
        share_scope=raw.get("shareScope"),
        config=share_config_from_wire(raw),
    )


def parse_table(table: dict[str, Any], root: Path) -> FederationConfig:
    if not table.get("name"):
        raise ValueError("[tool.federation] requires name")
    return FederationConfig(
        name=str(table["name"]),
        root=root.resolve(),
        version=str(table.get("version", "0.0.0")),
        share_strategy=table.get("shareStrategy", "version-first"),
        share_scope=table.get("shareScope", "default"),
        exposes={str(k): str(v) for k, v in (table.get("exposes") or {}).items()},
        remotes={str(k): str(v) for k, v in (table.get("remotes") or {}).items()},
        shared={str(k): _parse_shared(str(k), v) for k, v in (table.get("shared") or {}).items()},
        exclude=list(table.get("exclude") or []),
    )


def load_config(path: str | Path) -> FederationConfig:
    """Reads ``[tool.federation]`` from a pyproject.toml, or a directory containing one."""
    path = Path(path)
    if path.is_dir():
        path = path / "pyproject.toml"
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    table = (data.get("tool") or {}).get("federation")
    if not table:
        raise ValueError(f"{path} has no [tool.federation] table")
    return parse_table(table, path.parent)

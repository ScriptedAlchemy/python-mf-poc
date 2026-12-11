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
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from difflib import get_close_matches
from pathlib import Path
from typing import Any, Literal

from ._locations import resolve_entry
from .runtime.plugin import instantiate_plugin
from .runtime.types import Remote, ShareArgs, UserOptions

ImportMode = Literal["installed", "bundled", False]

_PEP440 = re.compile(
    r"v?(?:(?P<epoch>[0-9]+)!)?(?P<release>[0-9]+(?:\.[0-9]+)*)"
    r"(?:[-_.]?(?P<pre>alpha|beta|preview|pre|rc|a|b|c)[-_.]?(?P<pre_n>[0-9]*))?"
    r"(?:-(?P<post_hyphen>[0-9]+)|[-_.]?(?:post|rev|r)[-_.]?(?P<post_n>[0-9]*))?"
    r"(?:[-_.]?(?P<dev>dev)[-_.]?(?P<dev_n>[0-9]*))?"
    r"(?:\+(?P<local>[a-z0-9]+(?:[-_.][a-z0-9]+)*))?",
    re.IGNORECASE | re.ASCII,
)
_PRE = {"a": "a", "alpha": "a", "b": "b", "beta": "b", "c": "rc", "rc": "rc", "pre": "rc", "preview": "rc"}


FEDERATION_FIELDS = {
    "name", "version", "shareStrategy", "shareScope", "exposes", "remotes", "shared", "exclude", "runtimePlugins",
    "sourceRoots", "packages", "include", "wheels", "buildBackend", "bundleDependencies", "constraints", "compression",
    "manifestVersion", "requiresPython", "requiredCapabilities", "installedRequirements",
}
REMOTE_FIELDS = {"entry", "alias", "shareScope"}
SHARE_CONFIG_FIELDS = {"singleton", "requiredVersion", "strictVersion", "eager"}
SHARED_FIELDS = SHARE_CONFIG_FIELDS | {"import", "version", "distribution", "shareScope"}


def reject_unknown_fields(table: dict[str, Any], fields: set[str], where: str) -> None:
    for key in table:
        if key not in fields:
            closest = get_close_matches(key, sorted(fields), n=1, cutoff=0)[0]
            raise ValueError(f"{where} has unknown field {key!r}. Did you mean {closest!r}?")


def _nonempty_string(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{where} must be a non-empty string")
    return value


@dataclass(frozen=True)
class PluginReference:
    reference: str
    options: dict[str, Any] | None = None

    @property
    def module(self) -> str:
        return self.reference.partition(":")[0]

    def to_wire(self) -> str | list[Any]:
        return self.reference if self.options is None else [self.reference, self.options]


def parse_runtime_plugins(value: Any, where: str) -> list[PluginReference]:
    if not isinstance(value, list):
        raise ValueError(f"{where} must be a list")
    specs = []
    for index, item in enumerate(value):
        reference, options = item, None
        if isinstance(item, (list, tuple)) and len(item) == 2 and isinstance(item[1], dict):
            reference, options = item
        if isinstance(reference, str):
            module, _, attribute = reference.partition(":")
            if all(part.isidentifier() for part in [*module.split("."), *attribute.split(".")]):
                specs.append(PluginReference(reference, options))
                continue
        raise ValueError(f"{where}[{index}] must be a module:attribute string or [module:attribute, options table]")
    return specs


def resolve_runtime_plugins(
    specs: list[PluginReference], import_module: Callable[[str], Any] = importlib.import_module
) -> list[Any]:
    plugins = []
    for spec in specs:
        module, _, attribute = spec.reference.partition(":")
        target = import_module(module)
        for part in attribute.split("."):
            target = getattr(target, part)
        plugins.append(instantiate_plugin(target, spec.options))
    return plugins


def semver_from_pep440(version: str) -> str:
    """``2.7`` -> ``2.7.0``, ``1.2.3.4`` -> ``1.2.3``, ``2.0rc1`` -> ``2.0.0-rc.1``,
    ``1.0.dev3`` -> ``1.0.0-dev.3``; epoch, post and local parts are dropped."""
    match = _PEP440.fullmatch(version.strip())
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


def _exact_pep440_key(version: str) -> tuple[object, ...] | None:
    match = _PEP440.fullmatch(version.strip())
    if match is None:
        return None
    release = [int(part) for part in match["release"].split(".")]
    while release and release[-1] == 0:
        release.pop()
    pre = match["pre"]
    post = match["post_hyphen"] or match["post_n"]
    dev = match["dev_n"]
    local = re.split(r"[-_.]", match["local"].lower()) if match["local"] else []
    return (
        int(match["epoch"] or 0),
        tuple(release),
        (_PRE[pre.lower()], int(match["pre_n"] or 0)) if pre else None,
        None if post is None else int(post or 0),
        None if dev is None else int(dev or 0),
        tuple(int(part) if part.isdigit() else part for part in local),
    )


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
) -> ShareArgs:
    """A share that provides the package installed in this process.

    When the package is not installed the share has no getter, so this process
    only consumes it.
    """
    real = installed_version(import_name, distribution)
    getter = (lambda: (lambda: importlib.import_module(import_name))) if real else None
    return ShareArgs(version=version or real, get=getter, share_config=share_config, scope=share_scope)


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
    remotes: dict[str, str | Remote] = field(default_factory=dict)
    shared: dict[str, SharedSpec] = field(default_factory=dict)
    exclude: list[str] = field(default_factory=list)
    runtime_plugins: list[PluginReference] = field(default_factory=list)
    source_roots: list[str] | None = None
    packages: dict[str, str] = field(default_factory=dict)
    include: list[str] = field(default_factory=list)
    wheels: list[str] = field(default_factory=list)
    build_backend: bool = False
    bundle_dependencies: bool = False
    constraints: list[str] = field(default_factory=list)
    compression: Literal["stored", "deflated"] = "stored"
    manifest_version: int = 0
    requires_python: str | None = None
    required_capabilities: list[str] = field(default_factory=list)
    installed_requirements: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.source_roots is None:
            self.source_roots = [] if self.packages or self.wheels or self.build_backend else ["."]

    def configured_remotes(self, overrides: dict[str, str] | None = None) -> list[Remote]:
        configured = {
            name: replace(value) if isinstance(value, Remote) else Remote(name, value)
            for name, value in self.remotes.items()
        }
        for name, entry in (overrides or {}).items():
            configured[name] = replace(configured[name], entry=entry) if name in configured else Remote(name, entry)
        return list(configured.values())

    def resolved_remotes(self, overrides: dict[str, str] | None = None) -> list[Remote]:
        """Manifest entries for a local consumer. Builds retain deployment-relative entries."""
        remotes = self.configured_remotes(overrides)
        for remote in remotes:
            if remote.type in (None, "manifest") and isinstance(remote.entry, str):
                remote.entry = resolve_entry(str(self.root / "pyproject.toml"), remote.entry)
        return remotes

    def user_options(self, remotes: dict[str, str] | None = None, plugins: list[Any] | None = None) -> UserOptions:
        """Options for a host process: remotes from config (overridable) and installed shares."""
        shared = {
            spec.name: share_installed(
                spec.name, distribution=spec.distribution, share_scope=spec.share_scope, **spec.config
            )
            if spec.import_ == "installed"
            else ShareArgs(version=spec.version, share_config=spec.config, scope=spec.share_scope)
            for spec in self.shared.values()
        }
        return UserOptions(
            name=self.name,
            version=self.version,
            remotes=self.resolved_remotes(remotes),
            shared=shared,
            share_strategy=self.share_strategy,  # type: ignore[arg-type]
            plugins=[*(plugins or []), *resolve_runtime_plugins(self.runtime_plugins)],
        )


def _parse_shared(name: str, raw: Any) -> SharedSpec:
    where = f"shared.{name}"
    if isinstance(raw, str):
        raw = {"requiredVersion": raw}
    if not isinstance(raw, dict):
        raise ValueError(f"[tool.federation.shared.{name}] must be a table or a version range")
    reject_unknown_fields(raw, SHARED_FIELDS, f"[tool.federation.shared.{name}]")
    for key in ("version", "distribution"):
        if key in raw and not isinstance(raw[key], str):
            raise ValueError(f"{where}.{key} must be a string")
    for key in ("singleton", "strictVersion", "eager"):
        if key in raw and not isinstance(raw[key], bool):
            raise ValueError(f"{where}.{key} must be a boolean")
    required = raw.get("requiredVersion", False)
    if required is not False and not isinstance(required, str):
        raise ValueError(f"{where}.requiredVersion must be a version range or false")
    _check_share_scope(raw, where)
    mode = raw.get("import", "installed")
    if mode is not False and mode not in ("installed", "bundled"):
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


def _check_share_scope(table: dict[str, Any], where: str) -> None:
    if "shareScope" in table:
        scope = table["shareScope"]
        if not isinstance(scope, str) and not (isinstance(scope, list) and all(isinstance(key, str) for key in scope)):
            raise ValueError(f"{where}.shareScope must be a string or list of strings")


def _parse_remote(name: str, value: Any) -> str | Remote:
    where = f"[tool.federation.remotes.{name}]"
    _nonempty_string(name, "[tool.federation.remotes] name")
    if isinstance(value, str):
        return _nonempty_string(value, f"{where}.entry")
    if not isinstance(value, dict):
        raise ValueError(f"{where} must be an entry string or table")
    reject_unknown_fields(value, REMOTE_FIELDS, where)
    _check_share_scope(value, where)
    if "alias" in value:
        _nonempty_string(value["alias"], f"{where}.alias")
    entry = _nonempty_string(value.get("entry"), f"{where}.entry")
    return Remote(name, entry, alias=value.get("alias"), share_scope=value.get("shareScope"))


def parse_table(table: dict[str, Any], root: Path) -> FederationConfig:
    if not isinstance(table, dict):
        raise ValueError("[tool.federation] must be a table")
    reject_unknown_fields(table, FEDERATION_FIELDS, "[tool.federation]")
    for section in ("remotes", "exposes", "shared", "packages", "installedRequirements"):
        if section in table and not isinstance(table[section], dict):
            raise ValueError(f"[tool.federation.{section}] must be a table")
    _check_share_scope(table, "[tool.federation]")
    if table.get("shareStrategy", "version-first") not in ("version-first", "loaded-first"):
        raise ValueError("[tool.federation].shareStrategy must be version-first or loaded-first")
    if "exclude" in table and not (isinstance(table["exclude"], list) and all(isinstance(p, str) for p in table["exclude"])):
        raise ValueError("[tool.federation].exclude must be a list of patterns")
    for key in ("sourceRoots", "include", "wheels", "constraints", "requiredCapabilities"):
        if key in table and not (
            isinstance(table[key], list) and all(isinstance(value, str) and value.strip() for value in table[key])
        ):
            raise ValueError(f"[tool.federation].{key} must be a list of non-empty strings")
    for key in ("buildBackend", "bundleDependencies"):
        if key in table and not isinstance(table[key], bool):
            raise ValueError(f"[tool.federation].{key} must be a boolean")
    if table.get("compression", "stored") not in ("stored", "deflated"):
        raise ValueError('[tool.federation].compression must be "stored" or "deflated"')
    if type(table.get("manifestVersion", 0)) is not int or table.get("manifestVersion", 0) not in (0, 1):
        raise ValueError("[tool.federation].manifestVersion must be 0 or 1")
    if "requiresPython" in table:
        _nonempty_string(table["requiresPython"], "[tool.federation].requiresPython")
    for name, directory in table.get("packages", {}).items():
        if not isinstance(name, str) or not all(part.isidentifier() for part in name.split(".")):
            raise ValueError(f"[tool.federation.packages] has invalid import name {name!r}")
        _nonempty_string(directory, f"[tool.federation.packages].{name}")
    for name, requirement in table.get("installedRequirements", {}).items():
        _nonempty_string(name, "[tool.federation.installedRequirements] distribution")
        _nonempty_string(requirement, f"[tool.federation.installedRequirements].{name}")
        if requirement != "*" and _exact_pep440_key(requirement) is None:
            raise ValueError(f"installedRequirements.{name} must be an exact PEP 440 version or '*'")
    if table.get("constraints") and not table.get("bundleDependencies", False):
        raise ValueError("[tool.federation].constraints requires bundleDependencies = true")
    if not table.get("name"):
        raise ValueError("[tool.federation] requires name")
    name = _nonempty_string(table["name"], "[tool.federation].name")
    version = _nonempty_string(table.get("version", "0.0.0"), "[tool.federation].version")
    exposes = {
        _nonempty_string(key, "[tool.federation.exposes] name"): _nonempty_string(
            value, f"[tool.federation.exposes].{key}"
        )
        for key, value in table.get("exposes", {}).items()
    }
    return FederationConfig(
        name=name,
        root=root.resolve(),
        version=version,
        share_strategy=table.get("shareStrategy", "version-first"),
        share_scope=table.get("shareScope", "default"),
        exposes=exposes,
        remotes={k: _parse_remote(k, v) for k, v in (table.get("remotes") or {}).items()},
        shared={str(k): _parse_shared(str(k), v) for k, v in (table.get("shared") or {}).items()},
        exclude=list(table.get("exclude") or []),
        runtime_plugins=parse_runtime_plugins(table.get("runtimePlugins", []), "[tool.federation].runtimePlugins"),
        source_roots=list(table["sourceRoots"]) if "sourceRoots" in table else None,
        packages=dict(table.get("packages", {})),
        include=list(table.get("include", [])),
        wheels=list(table.get("wheels", [])),
        build_backend=table.get("buildBackend", False),
        bundle_dependencies=table.get("bundleDependencies", False),
        constraints=list(table.get("constraints", [])),
        compression=table.get("compression", "stored"),
        manifest_version=table.get("manifestVersion", 0),
        requires_python=table.get("requiresPython"),
        required_capabilities=list(table.get("requiredCapabilities", [])),
        installed_requirements=dict(table.get("installedRequirements", {})),
    )


def load_config(path: str | Path) -> FederationConfig:
    """Reads ``[tool.federation]`` from a pyproject.toml, or a directory containing one."""
    path = Path(path)
    if path.is_dir():
        path = path / "pyproject.toml"
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    tool = data.get("tool", {})
    if not isinstance(tool, dict):
        raise ValueError("[tool] must be a table")
    table = tool.get("federation")
    if table is None:
        raise ValueError(f"{path} has no [tool.federation] table")
    return parse_table(table, path.parent)

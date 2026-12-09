"""SDK manifest fields and the Python archive and module tables."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, Literal

from ..config import PluginReference, parse_runtime_plugins, reject_unknown_fields, resolve_runtime_plugins

from ..runtime.errors import RUNTIME_013, coded_error

if TYPE_CHECKING:
    from ..runtime.types import UserOptions
    from .container import Container


ImportMode = Literal["installed", "bundled", False]


_TOP = {"id", "name", "metaData", "shared", "remotes", "exposes", "python"}
_META = {
    "name", "type", "globalName", "publicPath", "getPublicPath", "ssrPublicPath", "buildInfo",
    "remoteEntry", "ssrRemoteEntry", "types", "pluginVersion", "shareStrategy", "shareScope",
}
_BUILD_INFO = {"buildVersion", "buildName", "hash", "target", "plugins", "excludePlugins"}
_ROWS = {
    "shared": {
        "id", "name", "version", "singleton", "requiredVersion", "strictVersion", "eager", "shareScope",
        "import", "distribution", "hash", "assets", "layer", "fallback", "fallbackName", "fallbackType",
    },
    "remotes": {"federationContainerName", "moduleName", "alias", "entry", "version", "shareScope"},
    "exposes": {"id", "name", "path", "module", "assets", "layer", "requiredShared"},
}


def _validate_fields(data: dict[str, Any]) -> None:
    reject_unknown_fields(data, _TOP, "manifest")
    meta = data["metaData"]
    reject_unknown_fields(meta, _META, "manifest.metaData")
    reject_unknown_fields(meta["buildInfo"], _BUILD_INFO, "manifest.metaData.buildInfo")
    if "remoteEntry" in meta:
        reject_unknown_fields(meta["remoteEntry"], {"name", "path", "type"}, "manifest.metaData.remoteEntry")
    python = data["python"]
    if "archive" not in python:
        raise ValueError("Missing Python source archive. Rebuild the remote with federation build.")
    reject_unknown_fields(python, {"archive", "modules", "runtimePlugins"}, "manifest.python")
    reject_unknown_fields(python["archive"], {"file", "sha256", "size"}, "manifest.python.archive")
    for index, module in enumerate(python["modules"]):
        reject_unknown_fields(module, {"name", "file", "package"}, f"manifest.python.modules[{index}]")
    for section, keys in _ROWS.items():
        for index, row in enumerate(data[section]):
            where = f"manifest.{section}[{index}]"
            reject_unknown_fields(row, keys, where)
            if "assets" in row:
                reject_unknown_fields(row["assets"], {"js", "css"}, f"{where}.assets")
                for kind, asset in row["assets"].items():
                    reject_unknown_fields(asset, {"sync", "async"}, f"{where}.assets.{kind}")


def initialize_container_options(container: Container, options: UserOptions) -> None:
    try:
        options.plugins = [*(options.plugins or []), *resolve_runtime_plugins(container.manifest.runtime_plugins, container.scope.require)]
        container.instance.init_options(options)
    except BaseException:
        container.scope.dispose()
        raise


def is_relative_file(file: str) -> bool:
    path = PurePosixPath(file)
    return bool(path.parts) and not path.is_absolute() and ".." not in path.parts and not any(c in file for c in ":\\\0")


@dataclass(frozen=True)
class SourceArchive:
    file: str
    sha256: str
    size: int

    def validate(self) -> None:
        if not re.fullmatch(r"[0-9a-f]{64}", self.sha256):
            raise ValueError("Invalid source archive SHA-256")
        if (
            not self.file.endswith(f".{self.sha256[:16]}.zip")
            or not is_relative_file(self.file)
            or any(c in self.file for c in '/<>"|?*')
        ):
            raise ValueError(f"Invalid source archive file {self.file!r}")
        if type(self.size) is not int or self.size <= 0:
            raise ValueError("Invalid source archive size")


@dataclass(frozen=True)
class OwnedModule:
    name: str
    file: str | None
    package: bool


@dataclass(frozen=True)
class ManifestShared:
    name: str
    version: str
    import_: ImportMode
    singleton: bool = False
    required_version: str | Literal[False] | None = None
    strict_version: bool = False
    eager: bool = False
    share_scope: str | list[str] = "default"
    distribution: str | None = None

    def share_config(self) -> dict[str, Any]:
        config: dict[str, Any] = {
            "singleton": self.singleton,
            "strict_version": self.strict_version,
            "eager": self.eager,
        }
        if self.required_version is not None:
            config["required_version"] = self.required_version
        return config


@dataclass(frozen=True)
class ManifestRemote:
    name: str
    entry: str
    alias: str | None = None
    share_scope: str | list[str] | None = None


@dataclass(frozen=True)
class Manifest:
    id: str
    name: str
    version: str
    share_strategy: str
    share_scope: str | list[str]
    exposes: dict[str, str]
    shared: list[ManifestShared]
    remotes: list[ManifestRemote]
    archive: SourceArchive
    modules: dict[str, OwnedModule] = field(default_factory=dict)
    runtime_plugins: list[PluginReference] = field(default_factory=list)

    def validate(self) -> None:
        self.archive.validate()
        for plugin in self.runtime_plugins:
            if plugin.module not in self.modules:
                raise ValueError(f"runtimePlugins reference {plugin.reference!r} is not an owned module")
        for name, module in self.modules.items():
            if not all(part.isidentifier() for part in name.split(".")):
                raise ValueError(f"Invalid module name {name!r}")
            if not isinstance(module.package, bool):
                raise ValueError(f"Invalid package flag for {name!r}")
            if module.file is None:
                if not module.package:
                    raise ValueError(f"Module {name!r} requires a source file")
            elif not is_relative_file(module.file):
                raise ValueError(f"Invalid module file {module.file!r}")
            parent = name.rpartition(".")[0]
            if parent and (parent not in self.modules or not self.modules[parent].package):
                raise ValueError(f"Missing parent package {parent!r} for {name!r}")
        for expose, module in self.exposes.items():
            if expose != "." and (
                not expose.startswith("./") or any(part in ("", ".", "..") for part in expose[2:].split("/"))
            ):
                raise ValueError(f"Invalid expose {expose!r}")
            if module not in self.modules:
                raise ValueError(f"Failed to find expose module. #BUILD-001 ({expose} -> {module})")

    @classmethod
    def parse(cls, data: Any, where: str) -> Manifest:
        try:
            _validate_fields(data)
            meta = data["metaData"]
            module_rows = data["python"]["modules"]
            modules = {m["name"]: OwnedModule(m["name"], m["file"], m["package"]) for m in module_rows}
            if len(modules) != len(module_rows):
                raise ValueError("Duplicate owned module names")
            manifest = cls(
                id=data["id"],
                name=data["name"],
                version=meta["buildInfo"]["buildVersion"],
                share_strategy=meta.get("shareStrategy", "version-first"),
                share_scope=meta.get("shareScope", "default"),
                exposes={e["path"]: e["module"] for e in data["exposes"]},
                shared=[
                    ManifestShared(
                        name=s["name"],
                        version=s["version"],
                        import_=s["import"],
                        singleton=s.get("singleton", False),
                        required_version=s.get("requiredVersion"),
                        strict_version=s.get("strictVersion", False),
                        eager=s.get("eager", False),
                        share_scope=s.get("shareScope", "default"),
                        distribution=s.get("distribution"),
                    )
                    for s in data["shared"]
                ],
                remotes=[
                    ManifestRemote(
                        name=r["federationContainerName"], entry=r["entry"], alias=r.get("alias"), share_scope=r.get("shareScope")
                    )
                    for r in data["remotes"]
                ],
                archive=SourceArchive(**data["python"]["archive"]),
                modules=modules,
                runtime_plugins=parse_runtime_plugins(data["python"].get("runtimePlugins", []), "manifest.python.runtimePlugins"),
            )
            manifest.validate()
            return manifest
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            coded_error(RUNTIME_013, {"manifestUrl": where}, f"{type(exc).__name__}: {exc}")

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "metaData": {
                "name": self.name,
                "type": "app",
                "globalName": self.name,
                "publicPath": "auto",
                "buildInfo": {"buildVersion": self.version, "buildName": self.name},
                "remoteEntry": {"name": "mf-manifest.json", "path": "", "type": "python"},
                "shareStrategy": self.share_strategy,
                "shareScope": self.share_scope,
            },
            "shared": [
                {
                    "id": f"{self.name}:{s.name}",
                    "name": s.name,
                    "version": s.version,
                    "singleton": s.singleton,
                    "requiredVersion": s.required_version,
                    "strictVersion": s.strict_version,
                    "eager": s.eager,
                    "shareScope": s.share_scope,
                    "import": s.import_,
                    "distribution": s.distribution,
                    "hash": "",
                    "assets": {"js": {"sync": [], "async": []}, "css": {"sync": [], "async": []}},
                }
                for s in self.shared
            ],
            "remotes": [
                {
                    "federationContainerName": r.name,
                    "moduleName": "*",
                    "alias": r.alias or r.name,
                    "entry": r.entry,
                    **({"shareScope": r.share_scope} if r.share_scope is not None else {}),
                }
                for r in self.remotes
            ],
            "exposes": [
                {
                    "id": f"{self.name}:{path.removeprefix('./')}",
                    "name": path.removeprefix("./"),
                    "path": path,
                    "module": module,
                    "assets": {"js": {"sync": [], "async": []}, "css": {"sync": [], "async": []}},
                }
                for path, module in self.exposes.items()
            ],
            "python": {
                "archive": {"file": self.archive.file, "sha256": self.archive.sha256, "size": self.archive.size},
                **({"runtimePlugins": [spec.to_wire() for spec in self.runtime_plugins]} if self.runtime_plugins else {}),
                "modules": [
                    {"name": m.name, "file": m.file, "package": m.package}
                    for m in sorted(self.modules.values(), key=lambda m: m.name)
                ]
            },
        }

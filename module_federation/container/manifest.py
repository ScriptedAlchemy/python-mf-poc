"""mf-manifest.json for a Python container.

Follows ``@module-federation/sdk`` ``Manifest`` (``id``, ``name``, ``metaData``,
``shared[]``, ``remotes[]``, ``exposes[]``) where fields map, and adds one
Python table, ``python.modules``: every module the container owns, so its import
scope knows ownership without probing the server.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from ..runtime.errors import RUNTIME_013, coded_error

ImportMode = Literal["installed", "bundled", False]


@dataclass(frozen=True)
class OwnedModule:
    name: str
    file: str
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
    modules: dict[str, OwnedModule] = field(default_factory=dict)

    @classmethod
    def parse(cls, data: Any, where: str) -> Manifest:
        try:
            meta = data["metaData"]
            python = data["python"]
            return cls(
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
                modules={m["name"]: OwnedModule(m["name"], m["file"], bool(m["package"])) for m in python["modules"]},
            )
        except (KeyError, TypeError) as exc:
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
                "modules": [
                    {"name": m.name, "file": m.file, "package": m.package}
                    for m in sorted(self.modules.values(), key=lambda m: m.name)
                ]
            },
        }

"""A Python container: the RemoteEntryExports built from an mf-manifest.json.

Like every JS container, it owns its own ModuleFederation instance (the
bundler runtime's ``__webpack_require__.federation.instance``). ``init`` is a
port of webpack-bundler-runtime ``initContainerEntry``, and importing a shared
package from container code is a port of ``consumes.ts``.
"""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from types import ModuleType
from typing import Any

from ..config import installed_version, semver_from_pep440
from ..runtime.core import ModuleFederation
from ..runtime.errors import RUNTIME_003, RUNTIME_008, RUNTIME_012, RUNTIME_013, coded_error
from ..runtime.global_state import federation_lock, set_global_federation_instance
from ..runtime.share_utils import array_options
from ..runtime.types import (
    DEFAULT_SCOPE,
    Factory,
    InitScope,
    InitToken,
    LoadShareExtraOptions,
    Remote,
    RemoteEntryInitOptions,
    RemoteInfo,
    Shared,
    ShareScope,
    SharedGetter,
    UserOptions,
)
from .manifest import Manifest, ManifestShared, initialize_container_options
from .scope import ContainerScope
from .source import Source, fetch_text, is_url

MANIFEST_PLUGIN_NAME = "python-manifest-loader"


class Container:
    def __init__(self, manifest: Manifest, source: Source) -> None:
        self.manifest = manifest
        self.name = manifest.name
        self.source = source
        self._consumes = {s.name: s for s in manifest.shared}
        self._providers: dict[str, SharedGetter] = {}
        provided: dict[str, Shared] = {}
        for share in manifest.shared:
            provider = self._provider(share)
            if provider is not None:
                version, getter = provider
                self._providers[share.name] = getter
                provided[share.name] = Shared(
                    version=version, get=getter, share_config=share.share_config(), scope=share.share_scope
                )
        options = UserOptions(
            name=manifest.name,
            id=f"{manifest.name}@{manifest.version}",
            version=manifest.version,
            remotes=[
                Remote(name=r.name, alias=r.alias, entry=source.resolve_entry(r.entry), share_scope=r.share_scope)
                for r in manifest.remotes
            ],
            shared=provided,
            share_strategy=manifest.share_strategy,  # type: ignore[arg-type]
            plugins=[manifest_plugin()],
        )
        self.instance = ModuleFederation(UserOptions(name=options.name, id=options.id))
        self.scope = ContainerScope(
            manifest.name,
            manifest.modules,
            lambda file: source.read(file, RUNTIME_008),
            self.instance,
            set(self._consumes),
            self._consume,
        )
        self._init_tokens: dict[str, InitToken] = {}
        self._consumed: dict[str, ModuleType] = {}
        initialize_container_options(self, options)
        set_global_federation_instance(self.instance)

    @property
    def exposes(self) -> list[str]:
        return list(self.manifest.exposes)

    def _provider(self, share: ManifestShared) -> tuple[str, SharedGetter] | None:
        if share.import_ == "installed":
            version = installed_version(share.name, share.distribution)
            if version is None:
                return None
            name = share.name
            return version, lambda: (lambda: importlib.import_module(name))
        if share.import_ == "bundled":
            name = share.name
            return semver_from_pep440(share.version), lambda: (lambda: self.scope.require(name))
        return None

    def init(
        self,
        share_scope: ShareScope,
        init_scope: InitScope | None = None,
        remote_entry_init_options: RemoteEntryInitOptions | None = None,
    ) -> None:
        with federation_lock:
            instance = self.instance
            instance.init_options(UserOptions(name=instance.options.name, remotes=[]))
            host_keys = remote_entry_init_options.share_scope_keys if remote_entry_init_options else None
            host_map = remote_entry_init_options.share_scope_map if remote_entry_init_options else None
            own_key = self.manifest.share_scope
            if not isinstance(own_key, list):
                key = own_key or DEFAULT_SCOPE
                if isinstance(host_keys, list) and host_map is not None:
                    for host_key in host_keys:
                        if host_map.get(host_key) is None:
                            host_map[host_key] = {}
                        instance.init_share_scope_map(host_key, host_map[host_key], host_map)
                else:
                    instance.init_share_scope_map(key, share_scope, host_map or {})
                keys = [key]
            else:
                for key in own_key:
                    if not host_keys or host_map is None:
                        instance.init_share_scope_map(key, share_scope, host_map or {})
                        continue
                    if host_map.get(key) is None:
                        host_map[key] = {}
                    instance.init_share_scope_map(key, host_map[key], host_map)
                keys = list(own_key)
            additional = []
            if host_map is not None:
                declared = dict.fromkeys(
                    key for name in self._providers for key in array_options(self._consumes[name].share_scope)
                )
                for key in declared:
                    if key in keys or (isinstance(host_keys, list) and key not in host_keys):
                        continue
                    if not isinstance(host_keys, list) or isinstance(own_key, list):
                        instance.init_share_scope_map(key, host_map.setdefault(key, {}), host_map)
                    additional.append(key)

            init_scope = init_scope if init_scope is not None else []
            for key in [*keys, *additional]:
                # __webpack_require__.I: its own init token guards against init cycles
                token = self._init_tokens.get(key)
                if token is None:
                    token = self._init_tokens[key] = InitToken(from_=instance.name)
                if any(t is token for t in init_scope):
                    continue
                init_scope.append(token)
                instance.initialize_sharing(
                    key, init_scope=init_scope, strategy=instance.options.share_strategy, from_="build",
                    context={"share_scope_dispatch": "declared"} if key in additional else None,
                )

    def get(self, expose: str) -> Factory | None:
        local = self.manifest.exposes.get(expose) or self.manifest.exposes.get(f"./{expose}")
        if local is None:
            return None
        return lambda: self.scope.require(local)

    def _consume(self, pkg_name: str) -> ModuleType:
        """consumes.ts: ask the share scope, fall back to this container's own provider."""
        consumed = self._consumed.get(pkg_name)
        if consumed is not None:
            return consumed
        with federation_lock:
            consumed = self._consumed.get(pkg_name)
            if consumed is not None:
                return consumed
            share = self._consumes[pkg_name]
            getter = self._providers.get(pkg_name)
            config = share.share_config()
            if getter is None:
                config.setdefault("required_version", False)
            custom = {
                "scope": share.share_scope if isinstance(share.share_scope, list) else [share.share_scope],
                "share_config": config,
                "strategy": self.instance.options.share_strategy,
            }
            factory = self.instance.load_share(
                pkg_name,
                LoadShareExtraOptions(custom_share_info=custom, context={"trigger": "build", "module_id": pkg_name}),
            )
            if factory is False:
                if getter is None:
                    coded_error(RUNTIME_012, {"shareKey": pkg_name})
                factory = getter()
            module = factory()
            self._consumed[pkg_name] = module
            return module

    def dispose(self) -> None:
        self.scope.dispose()


def load_container(
    location: str,
    origin: ModuleFederation,
    remote_info: RemoteInfo | None = None,
    resource_context: dict[str, Any] | None = None,
) -> Container:
    """Fetches an mf-manifest.json (URL or path) through ``origin``'s fetch hook and builds its container."""
    args = {"manifestUrl": location, "moduleName": remote_info.name if remote_info else None, "hostName": origin.name}
    if is_url(location):
        text = fetch_text(location, origin, remote_info, RUNTIME_003, args, "manifest", resource_context)
    else:
        try:
            text = Path(location.removeprefix("file://")).read_text(encoding="utf-8")
        except OSError as exc:
            coded_error(RUNTIME_003, args, f"{type(exc).__name__}: {exc}", retry_entry=True)
    try:
        data = json.loads(text)
    except ValueError as exc:
        coded_error(RUNTIME_013, {"manifestUrl": location}, f"{type(exc).__name__}: {exc}")
    return Container(Manifest.parse(data, location), Source.for_manifest(location, origin, remote_info, resource_context))


def manifest_plugin() -> dict[str, Any]:
    """The runtime plugin that loads ``type="manifest"`` remotes as Python containers."""

    def before_register_remote(args: dict[str, Any]) -> None:
        remote: Remote = args["remote"]
        if not remote.type:
            remote.type = "manifest"

    def load_entry(args: dict[str, Any]) -> Container | None:
        info: RemoteInfo = args["remote_info"]
        if info.type != "manifest" or not isinstance(info.entry, str):
            return None
        return load_container(info.entry, args["origin"], info, args.get("resource_context"))

    return {"name": MANIFEST_PLUGIN_NAME, "before_register_remote": before_register_remote, "load_entry": load_entry}

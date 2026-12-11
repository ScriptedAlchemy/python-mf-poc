"""A Python container: the RemoteEntryExports built from an mf-manifest.json.

Like every JS container, it owns its own ModuleFederation instance (the
bundler runtime's ``__webpack_require__.federation.instance``). ``init`` is a
port of webpack-bundler-runtime ``initContainerEntry``, and importing a shared
package from container code is a port of ``consumes.ts``.
"""

from __future__ import annotations

import importlib
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from threading import Lock
from types import ModuleType
from typing import Any

from .._locations import resolve_entry
from ..config import installed_version, semver_from_pep440
from ..runtime.core import ModuleFederation
from ..runtime.errors import RUNTIME_004, RUNTIME_012, coded_error
from ..runtime.global_state import ScopedEntry, federation_lock, get_global_host_plugins, set_global_federation_instance
from ..runtime.hooks import call_sync, plugin_name
from ..runtime.module import create_remote_entry_init_options, get_remote_info
from ..runtime.remote import match_remote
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
    ShareArgs,
    ShareOverride,
    ShareScope,
    ShareScopeMap,
    SharedGetter,
    UserOptions,
)
from .manifest import Manifest, ManifestShared, initialize_container_options
from .artifacts import ArtifactCache, FetchPolicy
from .scope import ContainerScope, is_initializing
from .source import ArchivedSources, LazyArchivedSources, load_sources

MANIFEST_PLUGIN_NAME = "python-manifest-loader"


def _manifest_plugins(plugins: list[Any] | None = None) -> list[Any]:
    """Add the built-in loader only when neither local nor global policy supplies one."""
    configured = list(plugins or [])
    if not any(
        plugin_name(plugin) == MANIFEST_PLUGIN_NAME
        for plugin in [*configured, *get_global_host_plugins()]
    ):
        configured.insert(0, manifest_plugin())
    return configured


def _share_scope_bindings(
    manifest: Manifest,
    host_keys: str | list[str] | None,
    providers: Iterable[ManifestShared],
) -> tuple[list[str], list[str], dict[str, str | None]]:
    own = manifest.share_scope
    if isinstance(own, list):
        keys = own
        bindings = {key: key if host_keys else None for key in keys}
    else:
        keys = [own or DEFAULT_SCOPE]
        bindings = {key: key for key in host_keys} if isinstance(host_keys, list) else {keys[0]: None}

    additional: list[str] = []
    if host_keys is not None:
        declared = dict.fromkeys(key for share in providers for key in array_options(share.share_scope))
        for key in declared:
            if key in keys or (isinstance(host_keys, list) and key not in host_keys):
                continue
            if not isinstance(host_keys, list) or isinstance(own, list):
                bindings[key] = key
            additional.append(key)
    return keys, additional, bindings


def _bound_scopes(
    bindings: dict[str, str | None],
    share_scope: ShareScope,
    host_map: ShareScopeMap,
) -> tuple[tuple[str, ShareScope], ...]:
    with federation_lock:
        return tuple((key, share_scope if source is None else host_map.setdefault(source, {})) for key, source in bindings.items())


def _provided_versions(manifest: Manifest) -> list[tuple[ManifestShared, str]]:
    provided = []
    for share in manifest.shared:
        if share.import_ == "installed":
            version = installed_version(share.name, share.distribution)
        elif share.import_ == "bundled":
            version = semver_from_pep440(share.version)
        else:
            continue
        if version is not None:
            provided.append((share, version))
    return provided


class Container:
    def __init__(
        self,
        manifest: Manifest,
        source: ArchivedSources | LazyArchivedSources,
        location: str,
        *,
        _provided: list[tuple[ManifestShared, str]] | None = None,
        _loader: ManifestLoader | None = None,
    ) -> None:
        self.manifest = manifest
        self.name = manifest.name
        self.source = source
        self._consumes = {s.name: s for s in manifest.shared}
        self._consumed: dict[str, ModuleType] = {}
        self._init_tokens: dict[str, InitToken] = {}
        self._providers: dict[str, SharedGetter] = {}
        provided: dict[str, ShareArgs] = {}
        versions = _provided if _provided is not None else _provided_versions(manifest)
        for share, version in versions:
            getter = self._provider(share)
            self._providers[share.name] = getter
            provided[share.name] = ShareArgs(
                version=version, get=getter, share_config=share.share_config(), scope=share.share_scope
            )
        options = UserOptions(
            name=manifest.name,
            id=f"{manifest.name}@{manifest.version}",
            version=manifest.version,
            remotes=[
                Remote(name=r.name, alias=r.alias, entry=resolve_entry(location, r.entry), share_scope=r.share_scope)
                for r in manifest.remotes
            ],
            shared=provided,
            share_strategy=manifest.share_strategy,  # type: ignore[arg-type]
            plugins=_manifest_plugins([_loader] if _loader is not None else None),
        )
        # Register the selected loader before global plugins can claim its
        # name. Shipped runtime plugins still need the scope created below.
        self.instance = ModuleFederation(UserOptions(name=options.name, id=options.id, plugins=options.plugins))
        self.scope = ContainerScope(
            manifest.name,
            manifest.modules,
            source.read,
            self.instance,
            self._consumes,
            self._consume,
            resources=source,
        )
        initialize_container_options(self, options)
        set_global_federation_instance(self.instance)

    @property
    def exposes(self) -> list[str]:
        return list(self.manifest.exposes)

    def _provider(self, share: ManifestShared) -> SharedGetter:
        name = share.name
        if share.import_ == "installed":
            return lambda: (lambda: importlib.import_module(name))
        return lambda: (lambda: self.scope.require(name))

    def init(
        self,
        share_scope: ShareScope,
        init_scope: InitScope | None = None,
        remote_entry_init_options: RemoteEntryInitOptions | None = None,
    ) -> None:
        instance = self.instance
        instance.init_options(UserOptions(name=instance.options.name, remotes=[]))
        host_keys = remote_entry_init_options.share_scope_keys if remote_entry_init_options else None
        host_map = remote_entry_init_options.share_scope_map if remote_entry_init_options else None

        if host_map is None:
            host_map = {}
            host_keys = None
        providers = (self._consumes[name] for name in self._providers)
        keys, additional, bindings = _share_scope_bindings(self.manifest, host_keys, providers)
        for key, scope in _bound_scopes(bindings, share_scope, host_map):
            instance.init_share_scope_map(key, scope, host_map)

        init_scope = init_scope if init_scope is not None else []
        for key in [*keys, *additional]:
            # __webpack_require__.I: its own init token guards against init cycles
            token = self._init_tokens.setdefault(key, InitToken(from_=instance.name))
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
        share = self._consumes[pkg_name]
        getter = self._providers.get(pkg_name)
        config = share.share_config()
        if getter is None:
            config.setdefault("required_version", False)
        custom: ShareOverride = {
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
            factory = call_sync(getter, f"Shared fallback {pkg_name!r} getter")
        module = call_sync(factory, f"Shared provider {pkg_name!r} factory")
        # A module that is still executing is not cached, so the next thread reaches it through
        # the import system and waits for it there.
        if is_initializing(module):
            return module
        return self._consumed.setdefault(pkg_name, module)

    def dispose(self) -> None:
        self.scope.dispose()


def load_container(
    location: str,
    origin: ModuleFederation,
    remote_info: RemoteInfo | None = None,
    resource_context: dict[str, Any] | None = None,
) -> Container:
    """Load a verified manifest and archive from a URL or path."""
    manifest, source = load_sources(location, origin, remote_info, resource_context)
    return Container(manifest, source, location)


class ManifestLoader(dict[str, Any]):
    """A manifest plugin with an explicit transport and verified-byte cache.

    Defaults preserve eager loading. ``lazy_archives`` registers descriptors
    before acquiring code. ``prefetch`` acquires verified bytes concurrently
    without initializing containers or changing share-selection order.
    """

    def __init__(
        self,
        *,
        lazy_archives: bool = False,
        artifact_cache: ArtifactCache | None = None,
        timeout: float = 10.0,
        max_parallel_fetches: int = 4,
    ) -> None:
        if not isinstance(lazy_archives, bool):
            raise TypeError("lazy_archives must be a boolean")
        if artifact_cache is not None and not isinstance(artifact_cache, ArtifactCache):
            raise TypeError("artifact_cache must be an ArtifactCache")
        self.lazy_archives = lazy_archives
        self.policy = FetchPolicy(timeout, max_parallel_fetches, artifact_cache)
        self._prefetch_lock = Lock()
        super().__init__(name=MANIFEST_PLUGIN_NAME, before_register_remote=self._before_register_remote, load_entry=self._load_entry)

    @staticmethod
    def _before_register_remote(args: dict[str, Any]) -> None:
        remote: Remote = args["remote"]
        if not remote.type:
            remote.type = "manifest"

    def _load_entry(self, args: dict[str, Any]) -> ScopedEntry | None:
        info: RemoteInfo = args["remote_info"]
        if info.type != "manifest" or not isinstance(info.entry, str):
            return None
        location = info.entry
        manifest, source = load_sources(
            location, args["origin"], info, args.get("resource_context"),
            policy=self.policy, lazy=self.lazy_archives,
        )
        provided = _provided_versions(manifest)
        shares = {share.name: share for share in manifest.shared}
        providers = [shares[name] for name in dict.fromkeys(share.name for share, _ in provided)]

        def scopes(host_map: ShareScopeMap, info: RemoteInfo) -> tuple[tuple[str, ShareScope], ...]:
            if not (manifest.shared or manifest.remotes or manifest.runtime_plugins):
                return ()
            options, share_scope, _ = create_remote_entry_init_options(info, host_map)
            _, _, bindings = _share_scope_bindings(manifest, options.share_scope_keys, providers)
            return _bound_scopes(bindings, share_scope, host_map)

        return ScopedEntry(lambda: Container(manifest, source, location, _provided=provided, _loader=self), scopes)

    def prefetch(self, host: ModuleFederation, names: Iterable[str] | None = None) -> dict[str, str]:
        """Cache selected artifacts without running remote code or registering shares.

        Returns the release IDs observed while fetching. Manifests are read
        again by normal loading, so prefetch is not a release promotion. It
        enables a default 64 MiB byte cache when none was supplied explicitly.
        A failure is raised after all submitted acquisitions have completed.
        """
        requested = list(names) if names is not None else None
        with federation_lock:
            selected = list(host.options.remotes) if requested is None else [match_remote(host.options.remotes, name) for name in requested]
            infos = [get_remote_info(remote) if remote is not None else None for remote in selected]
        unique: dict[str, RemoteInfo] = {}
        for index, info in enumerate(infos):
            if info is None:
                assert requested is not None
                coded_error(RUNTIME_004, {"hostName": host.name, "requestId": requested[index]})
            if info.type not in (None, "manifest") or not isinstance(info.entry, str):
                raise ValueError(f"Artifact prefetch requires a manifest remote: {info.name!r}")
            unique.setdefault(info.name, info)
        with self._prefetch_lock:
            if self.policy.cache is None:
                self.policy.cache = ArtifactCache()

        def acquire(info: RemoteInfo) -> tuple[str, str]:
            manifest, source = load_sources(
                info.entry, host, info,
                {"initiator": "prefetch", "id": info.name, "resource_type": "remote_entry"},
                policy=self.policy,
            )
            source.archive.close()
            return info.name, manifest.release_id

        if not unique:
            return {}
        with ThreadPoolExecutor(max_workers=min(len(unique), self.policy.max_parallel), thread_name_prefix="federation-prefetch") as pool:
            futures = [pool.submit(copy_context().run, acquire, info) for info in unique.values()]
            return dict(future.result() for future in futures)


def manifest_plugin(
    *,
    lazy_archives: bool = False,
    artifact_cache: ArtifactCache | None = None,
    timeout: float = 10.0,
    max_parallel_fetches: int = 4,
) -> ManifestLoader:
    """Load Python manifests; opt into lazy archives, caching, or fetch bounds."""

    return ManifestLoader(
        lazy_archives=lazy_archives, artifact_cache=artifact_cache,
        timeout=timeout, max_parallel_fetches=max_parallel_fetches,
    )

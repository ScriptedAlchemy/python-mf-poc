"""Port of runtime-core src/global.ts: the process-wide ``__FEDERATION__`` object."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from weakref import WeakSet

from .errors import warn
from .types import Loading, RemoteEntryExports, RemoteInfo, ShareScope, ShareScopeMap

if TYPE_CHECKING:
    from .core import ModuleFederation

# Guards the federation's bookkeeping: share scopes, options, module caches, the
# entry cache and the scope registry. Lock order: a thread holding it never does
# I/O, never imports, never waits for a Loading and never calls a hook, getter,
# factory or container. Re-entrant so one bookkeeping step can call another.
federation_lock = threading.RLock()


@dataclass
class Federation:
    global_plugins: list[Any] = field(default_factory=list)
    instances: list[ModuleFederation] = field(default_factory=list)
    live_instances: WeakSet[ModuleFederation] = field(default_factory=WeakSet)
    share: dict[str, ShareScopeMap] = field(default_factory=dict)

    def clear(self) -> None:
        self.global_plugins.clear()
        self.instances.clear()
        self.live_instances.clear()
        self.share.clear()


FEDERATION = Federation()


class ScopedEntry:
    """Verified container code with one runtime instance per share-scope binding."""

    def __init__(
        self,
        create: Callable[[], RemoteEntryExports],
        scopes: Callable[[ShareScopeMap, RemoteInfo], tuple[tuple[str, ShareScope], ...]],
    ) -> None:
        self._create = create
        self._scopes = scopes
        # Keep the scopes alive for as long as their identities are keys.
        self._entries: dict[tuple[tuple[str, int], ...], tuple[tuple[tuple[str, ShareScope], ...], Loading]] = {}

    def get(self, origin: ModuleFederation, remote_info: RemoteInfo) -> RemoteEntryExports:
        scopes = self._scopes(origin.share_scope_map, remote_info)
        key = tuple((name, id(scope)) for name, scope in scopes)
        with federation_lock:
            binding = self._entries.get(key)
            if binding is None:
                binding = self._entries[key] = (scopes, Loading(self._create))
        try:
            return binding[1].result()
        except BaseException:
            with federation_lock:
                if binding[1].settled and self._entries.get(key) is binding:
                    del self._entries[key]
            raise

    def forget(self, entry: RemoteEntryExports) -> None:
        """Drop a disposed binding while the caller holds the federation lock."""
        for key, (_, loading) in list(self._entries.items()):
            if loading.fulfilled_value is entry:
                del self._entries[key]


# Retry addresses stay tied to the acquisition that reached them, even before it settles.
class EntryLoading(Loading):
    __slots__ = ("key", "fallbacks")

    def __init__(self, key: str, load: Callable[[], Any]) -> None:
        super().__init__(load)
        self.key = key
        self.fallbacks: dict[str, Loading] = {}


# One source or raw entry load per (remote name, entry), shared by every instance.
GLOBAL_LOADING: dict[str, Loading] = {}


def forget_entry_loading(key: str, loading: Loading) -> None:
    """Remove the exact acquisition and any retry addresses it joined under the lock."""
    if GLOBAL_LOADING.get(key) is loading:
        del GLOBAL_LOADING[key]
    if isinstance(loading, EntryLoading):
        for address, fallback in loading.fallbacks.items():
            if GLOBAL_LOADING.get(address) is fallback:
                del GLOBAL_LOADING[address]


def reset_federation_global_info() -> None:
    with federation_lock:
        FEDERATION.clear()
        GLOBAL_LOADING.clear()


def set_global_federation_instance(instance: ModuleFederation) -> None:
    FEDERATION.instances.append(instance)


def register_global_plugins(plugins: list[Any]) -> None:
    from .hooks import plugin_name

    for plugin in plugins:
        if any(plugin_name(p) == plugin_name(plugin) for p in FEDERATION.global_plugins):
            warn(f"The plugin {plugin_name(plugin)} has been registered.")
        else:
            FEDERATION.global_plugins.append(plugin)


def get_global_host_plugins() -> list[Any]:
    return FEDERATION.global_plugins

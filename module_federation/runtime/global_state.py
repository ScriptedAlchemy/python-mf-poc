"""Port of runtime-core src/global.ts: the process-wide ``__FEDERATION__`` object."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from weakref import WeakSet

from .errors import warn
from .types import Loading, ShareScopeMap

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

# __GLOBAL_LOADING_REMOTE_ENTRY__: one entry load per (remote name, entry), shared by every instance.
GLOBAL_LOADING: dict[str, Loading] = {}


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

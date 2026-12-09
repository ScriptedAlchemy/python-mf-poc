"""Port of runtime-core src/utils/plugin.ts."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from .errors import assert_
from .global_state import get_global_host_plugins
from .hooks import plugin_member, plugin_name
from .types import js_falsy

if TYPE_CHECKING:
    from .core import ModuleFederation


def _plugins_to_register(plugins: list[Any] | None) -> list[Any]:
    by_name: dict[str, Any] = {}
    for plugin in [*(plugins or []), *get_global_host_plugins()]:
        if js_falsy(plugin):
            continue
        assert_(plugin_name(plugin), "A name must be provided by the plugin.")
        by_name.setdefault(plugin_name(plugin), plugin)
    return list(by_name.values())


def _instance_plugin(plugin: Any, instance_hooks: Any) -> Any:
    if instance_hooks is None:
        return plugin
    if isinstance(instance_hooks, Mapping):
        hooks = dict(instance_hooks)
    else:
        hooks = {k: getattr(instance_hooks, k) for k in dir(instance_hooks) if not k.startswith("_")}
    hooks["name"] = plugin_name(plugin)
    hooks["version"] = plugin_member(plugin, "version")
    return hooks


def register_plugins(plugins: list[Any] | None, instance: ModuleFederation) -> list[Any]:
    registered = {plugin_name(p): p for p in instance.options.plugins if p}
    hook_systems = [
        instance.hooks,
        instance.remote_handler.hooks,
        instance.shared_handler.hooks,
        instance.loader_hook,
    ]
    for plugin in _plugins_to_register(plugins):
        name = plugin_name(plugin)
        registered[name] = plugin
        if name in instance.hooks.registered_plugins:
            continue
        apply = plugin_member(plugin, "apply")
        instance_plugin = _instance_plugin(plugin, apply(instance) if apply else None)
        for system in hook_systems:
            system.apply_plugin(instance_plugin)
    return list(registered.values())

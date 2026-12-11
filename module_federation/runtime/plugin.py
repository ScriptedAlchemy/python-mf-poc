"""Port of runtime-core src/utils/plugin.ts."""

from __future__ import annotations

from collections.abc import Mapping
from difflib import get_close_matches
from inspect import getattr_static, signature
from typing import TYPE_CHECKING, Any, Literal

from . import payloads
from .errors import assert_, warn
from .global_state import get_global_host_plugins
from .hooks import call_sync, plugin_member, plugin_name, require_sync_callback
from .types import Factory, RemoteEntryExports, js_falsy

if TYPE_CHECKING:
    from .core import ModuleFederation


class FederationRuntimePlugin:
    """Override the lifecycle hooks your plugin uses."""

    name: str
    version: str | None = None

    def apply(self, instance: ModuleFederation) -> FederationRuntimePlugin | Mapping[str, Any] | None:
        return None

    def before_init(self, args: payloads.BeforeInitPayload) -> payloads.BeforeInitPayload | None:
        return None

    def init(self, args: payloads.InitPayload) -> None:
        return None

    def before_init_container(self, args: payloads.BeforeInitContainerPayload) -> payloads.BeforeInitContainerPayload | None:
        return None

    def init_container(self, args: payloads.InitContainerPayload) -> payloads.InitContainerPayload | None:
        return None

    def fetch(self, args: payloads.FetchPayload) -> str | bytes | Literal[False] | None:
        return None

    def resolve_import(self, args: payloads.ResolveImportPayload) -> payloads.ResolveImportPayload | None:
        return None

    def load_entry_error(self, args: payloads.LoadEntryErrorPayload) -> RemoteEntryExports | None:
        return None

    def after_load_entry(self, args: payloads.AfterLoadEntryPayload) -> None:
        return None

    def before_init_remote(self, args: payloads.BeforeInitRemotePayload) -> None:
        return None

    def after_init_remote(self, args: payloads.AfterInitRemotePayload) -> None:
        return None

    def before_get_expose(self, args: payloads.BeforeGetExposePayload) -> None:
        return None

    def after_get_expose(self, args: payloads.AfterGetExposePayload) -> None:
        return None

    def before_execute_factory(self, args: payloads.BeforeExecuteFactoryPayload) -> None:
        return None

    def after_execute_factory(self, args: payloads.AfterExecuteFactoryPayload) -> None:
        return None

    def get_module_factory(self, args: payloads.GetModuleFactoryPayload) -> Factory | None:
        return None

    def before_register_remote(self, args: payloads.BeforeRegisterRemotePayload) -> payloads.BeforeRegisterRemotePayload | None:
        return None

    def register_remote(self, args: payloads.RegisterRemotePayload) -> payloads.RegisterRemotePayload | None:
        return None

    def before_request(self, args: payloads.BeforeRequestPayload) -> payloads.BeforeRequestPayload | None:
        return None

    def after_match_remote(self, args: payloads.AfterMatchRemotePayload) -> None:
        return None

    def after_resolve(self, args: payloads.AfterResolvePayload) -> payloads.AfterResolvePayload | None:
        return None

    def on_load(self, args: payloads.OnLoadPayload) -> Factory | None:
        return None

    def error_load_remote(self, args: payloads.ErrorLoadRemotePayload) -> Any:
        return None

    def after_load_remote(self, args: payloads.AfterLoadRemotePayload) -> None:
        return None

    def before_preload_remote(self, args: payloads.BeforePreloadRemotePayload) -> None:
        return None

    def after_preload_remote(self, args: payloads.AfterPreloadRemotePayload) -> None:
        return None

    def load_entry(self, args: payloads.LoadEntryPayload) -> RemoteEntryExports | None:
        return None

    def before_register_share(self, args: payloads.BeforeRegisterSharePayload) -> payloads.BeforeRegisterSharePayload | None:
        return None

    def after_register_share(self, args: payloads.AfterRegisterSharePayload) -> None:
        return None

    def before_load_share(self, args: payloads.BeforeLoadSharePayload) -> payloads.BeforeLoadSharePayload | None:
        return None

    def load_share(self, args: payloads.LoadSharePayload) -> None:
        return None

    def after_load_share(self, args: payloads.AfterLoadSharePayload) -> None:
        return None

    def error_load_share(self, args: payloads.ErrorLoadSharePayload) -> None:
        return None

    def resolve_share(self, args: payloads.ResolveSharePayload) -> payloads.ResolveSharePayload | None:
        return None

    def init_container_share_scope_map(self, args: payloads.InitContainerShareScopeMapPayload) -> payloads.InitContainerShareScopeMapPayload | None:
        return None


def instantiate_plugin(target: Any, options: dict[str, Any] | None = None) -> Any:
    if not isinstance(target, type) and plugin_name(target):
        if options is not None:
            raise TypeError("plugin options require a factory")
        return target
    if not callable(target):
        raise TypeError("expected a named plugin or a plugin factory")
    params = signature(target)
    args: tuple[Any, ...] = (options,) if options is not None else ()
    try:
        params.bind(*args)
    except TypeError:
        if options is not None:
            raise TypeError("plugin factory must accept the options as one argument") from None
        args = ({},)
        try:
            params.bind(*args)
        except TypeError:
            raise TypeError("plugin factory must accept zero or one argument") from None
    plugin = call_sync(target, "Plugin factory", *args)
    if not plugin_name(plugin):
        raise TypeError("plugin factory must return a named plugin")
    return plugin


def _plugins_to_register(plugins: list[Any] | None) -> list[Any]:
    by_name: dict[str, Any] = {}
    for plugin in [*(plugins or []), *get_global_host_plugins()]:
        if js_falsy(plugin):
            continue
        assert_(plugin_name(plugin), "A name must be provided by the plugin.")
        by_name.setdefault(plugin_name(plugin), plugin)
    return list(by_name.values())


def _warn_unknown_members(plugin: Any, name: str, hook_names: set[str]) -> None:
    known = hook_names | {"apply", "name", "version"}
    for key in plugin if isinstance(plugin, Mapping) else dir(plugin):
        if not isinstance(key, str) or key.startswith("_") or key in known:
            continue
        if not isinstance(plugin, Mapping) and isinstance(getattr_static(plugin, key, None), property):
            continue
        if callable(plugin_member(plugin, key)):
            closest = get_close_matches(key, sorted(hook_names), n=1, cutoff=0)[0]
            warn(f"Plugin {name!r} has unknown hook {key!r}. Did you mean {closest!r}?")


def _instance_plugin(plugin: Any, instance_hooks: Any, hook_names: set[str]) -> dict[str, Any]:
    source = plugin if instance_hooks is None else instance_hooks
    hooks = {"name": plugin_name(plugin), "version": plugin_member(plugin, "version")}
    for key in hook_names:
        handler = plugin_member(source, key)
        if isinstance(source, FederationRuntimePlugin) and getattr(handler, "__func__", None) is getattr(FederationRuntimePlugin, key):
            continue
        if callable(handler):
            require_sync_callback(handler, f"Plugin {hooks['name']!r} hook {key!r}")
            hooks[key] = handler
    return hooks


def register_plugins(plugins: list[Any] | None, instance: ModuleFederation) -> list[Any]:
    registered = {plugin_name(p): p for p in instance.options.plugins if p}
    hook_systems = [
        instance.hooks,
        instance.remote_handler.hooks,
        instance.shared_handler.hooks,
        instance.loader_hook,
    ]
    hook_names = {key for system in hook_systems for key in system.lifecycle_keys}
    for plugin in _plugins_to_register(plugins):
        name = plugin_name(plugin)
        registered[name] = plugin
        if name in instance.hooks.registered_plugins:
            continue
        apply = plugin_member(plugin, "apply")
        _warn_unknown_members(plugin, name, hook_names)
        instance_hooks = call_sync(apply, f"Plugin {name!r} apply", instance) if callable(apply) else None
        if instance_hooks is not None and instance_hooks is not plugin:
            _warn_unknown_members(instance_hooks, name, hook_names)
        instance_plugin = _instance_plugin(plugin, instance_hooks, hook_names)
        for system in hook_systems:
            system.apply_plugin(instance_plugin)
    return list(registered.values())

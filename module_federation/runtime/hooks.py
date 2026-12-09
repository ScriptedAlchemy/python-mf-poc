"""Port of runtime-core src/utils/hooks.

The core is synchronous, so JS ``AsyncWaterfallHook`` is ``SyncWaterfallHook``
(their observable rules are identical) and JS ``AsyncHook`` is ``SeriesHook``:
synchronous, but it keeps AsyncHook's two rules that SyncHook lacks. A listener
returning ``False`` aborts the series, and returning the sole argument
unchanged counts as "no result".
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from inspect import signature
from types import SimpleNamespace
from typing import Any

from .errors import assert_, error, warn


class SyncHook:
    def __init__(self, type_: str = "") -> None:
        self.type = type_
        self.listeners: dict[Callable[..., Any], None] = {}

    def on(self, fn: Callable[..., Any]) -> None:
        if callable(fn):
            self.listeners[fn] = None

    def once(self, fn: Callable[..., Any]) -> None:
        def wrapper(*args: Any) -> Any:
            self.remove(wrapper)
            return fn(*args)

        self.on(wrapper)

    def emit(self, *data: Any) -> Any:
        result = None
        for fn in list(self.listeners):
            next_result = fn(*data)
            if next_result is not None:
                result = next_result
        return result

    def remove(self, fn: Callable[..., Any]) -> None:
        self.listeners.pop(fn, None)

    def remove_all(self) -> None:
        self.listeners.clear()


class SeriesHook(SyncHook):
    def _invoke(self, listener: Callable[..., Any], data: tuple[Any, ...]) -> Any:
        return listener(*data)

    def emit(self, *data: Any) -> Any:
        prev: Any = None
        for fn in list(self.listeners):
            if prev is False:
                return False
            result = self._invoke(fn, data)
            if result is None or (len(data) == 1 and result is data[0]):
                continue
            prev = result
        return prev


class FetchHook(SeriesHook):
    def _invoke(self, listener: Callable[..., Any], data: tuple[Any, ...]) -> Any:
        if len(data) != 4:
            return listener(*data)
        try:
            parameters = signature(listener)
        except (TypeError, ValueError):
            return listener(*data)
        for positional in (data, data[:3]):
            try:
                parameters.bind(*positional)
            except TypeError:
                continue
            return listener(*positional)
        url, init, remote_info, resource_context = data
        return listener({"url": url, "init": init, "remote_info": remote_info, "resource_context": resource_context})


def check_return_data(original: Any, returned: Any) -> bool:
    if not isinstance(returned, Mapping):
        return False
    if original is not returned:
        return all(key in returned for key in original)
    return True


class SyncWaterfallHook(SyncHook):
    def __init__(self, type_: str) -> None:
        super().__init__(type_)
        self.onerror: Callable[[Any], Any] = error

    def emit(self, data: dict[str, Any]) -> dict[str, Any]:  # type: ignore[override]
        if not isinstance(data, Mapping):
            error(f'The data for the "{self.type}" hook should be an object.')
        for fn in list(self.listeners):
            try:
                temp = fn(data)
                if temp is None:
                    continue
                if check_return_data(data, temp):
                    data = temp
                else:
                    self.onerror(f'A plugin returned an unacceptable value for the "{self.type}" type.')
                    break
            except Exception as exc:  # noqa: BLE001 - the JS hook warns, then reports through onerror
                warn(exc)
                self.onerror(exc)
        return data


class ResolveImportHook(SyncWaterfallHook):
    def __init__(self) -> None:
        super().__init__("resolve_import")
        self._on_change: Callable[[bool], None] | None = None

    def bind(self, on_change: Callable[[bool], None]) -> None:
        self._on_change = on_change
        on_change(bool(self.listeners))

    def on(self, fn: Callable[..., Any]) -> None:
        super().on(fn)
        if self._on_change is not None:
            self._on_change(bool(self.listeners))

    def remove(self, fn: Callable[..., Any]) -> None:
        super().remove(fn)
        if self._on_change is not None:
            self._on_change(bool(self.listeners))

    def remove_all(self) -> None:
        super().remove_all()
        if self._on_change is not None:
            self._on_change(False)


def plugin_member(plugin: Any, key: str) -> Any:
    if isinstance(plugin, Mapping):
        return plugin.get(key)
    return getattr(plugin, key, None)


def plugin_name(plugin: Any) -> Any:
    return plugin_member(plugin, "name")


class PluginSystem:
    def __init__(self, lifecycle: dict[str, SyncHook]) -> None:
        self.lifecycle = SimpleNamespace(**lifecycle)
        self.lifecycle_keys = list(lifecycle)
        self.registered_plugins: dict[str, Any] = {}

    def apply_plugin(self, plugin: Any) -> None:
        assert_(plugin is not None, "Plugin configuration is invalid.")
        name = plugin_name(plugin)
        assert_(name, "A name must be provided by the plugin.")
        if name not in self.registered_plugins:
            self.registered_plugins[name] = plugin
            for key in self.lifecycle_keys:
                handler = plugin_member(plugin, key)
                if callable(handler):
                    getattr(self.lifecycle, key).on(handler)

    def remove_plugin(self, name: str) -> None:
        assert_(name, "A name is required.")
        plugin = self.registered_plugins.get(name)
        assert_(plugin, f'The plugin "{name}" is not registered.')
        for key in self.lifecycle_keys:
            handler = plugin_member(plugin, key)
            if callable(handler):
                getattr(self.lifecycle, key).remove(handler)
        del self.registered_plugins[name]

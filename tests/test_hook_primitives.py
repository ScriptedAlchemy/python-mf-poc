"""The hook classes from runtime-core __tests__/hooks.spec.ts (JS AsyncHook is SeriesHook here)."""

import pytest

from module_federation.runtime.hooks import PluginSystem, SeriesHook, SyncHook, SyncWaterfallHook


def test_sync_hooks_preserve_previous_returned_value_when_later_listeners_return_nothing():
    hook = SyncHook("sync-noop")
    calls = []
    hook.on(lambda value: calls.append(f"first:{value}") or "first-result")
    hook.on(lambda value: calls.append(f"second:{value}") and None)
    assert hook.emit("payload") == "first-result"
    assert calls == ["first:payload", "second:payload"]


def test_sync_hooks_use_the_latest_explicit_returned_value():
    hook = SyncHook("sync-override")
    hook.on(lambda _: "first-result")
    hook.on(lambda _: "second-result")
    assert hook.emit("payload") == "second-result"


def test_series_hooks_preserve_previous_returned_value_when_later_listeners_return_nothing():
    hook = SeriesHook("async-noop")
    calls = []
    hook.on(lambda value: calls.append(f"first:{value}") or "first-result")
    hook.on(lambda value: calls.append(f"second:{value}") and None)
    assert hook.emit("payload") == "first-result"
    assert calls == ["first:payload", "second:payload"]


def test_series_hooks_use_the_latest_explicit_returned_value():
    hook = SeriesHook("async-override")
    hook.on(lambda _: "first-result")
    hook.on(lambda _: "second-result")
    assert hook.emit("payload") == "second-result"


def test_series_hooks_treat_returning_the_original_payload_as_no_explicit_result():
    hook = SeriesHook("async-passthrough")
    payload = {"id": "remote/Button"}
    wrapped = {"id": "remote/Button", "wrapped": True}
    hook.on(lambda _: wrapped)
    hook.on(lambda args: args)
    assert hook.emit(payload) is wrapped


def test_series_hooks_still_abort_when_a_listener_returns_false():
    hook = SeriesHook("async-abort")
    calls = []
    hook.on(lambda _: calls.append("first") or "first-result")
    hook.on(lambda _: calls.append("second") or False)
    hook.on(lambda _: calls.append("third") or "third-result")
    assert hook.emit("payload") is False
    assert calls == ["first", "second"]


def test_waterfall_hooks_keep_the_current_payload_when_observers_return_nothing():
    hook = SyncWaterfallHook("sync-waterfall-noop")
    hook.on(lambda args: {**args, "changed": True})
    hook.on(lambda _: None)
    assert hook.emit({"id": "remote/Button"}) == {"id": "remote/Button", "changed": True}


def test_waterfall_hook_rejects_a_payload_missing_keys():
    hook = SyncWaterfallHook("strict")
    hook.on(lambda _: {"other": 1})
    with pytest.raises(Exception, match='unacceptable value for the "strict" type'):
        hook.emit({"id": "x"})


def test_plugin_system_applies_and_removes_named_handlers():
    hook = SyncHook()
    system = PluginSystem({"init": hook})
    calls = []

    class Plugin:
        name = "p"

        def init(self, value):
            calls.append(value)

    system.apply_plugin(Plugin())
    system.apply_plugin(Plugin())
    hook.emit(1)
    system.remove_plugin("p")
    hook.emit(2)
    assert calls == [1]

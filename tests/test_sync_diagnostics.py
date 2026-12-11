import asyncio
import inspect

import pytest

from module_federation import ModuleFederation, Remote, ShareArgs
from module_federation.runtime.hooks import SeriesHook, SyncHook, SyncWaterfallHook, SynchronousCallbackError
from support import StaticContainer
from support import spawn


async def asynchronous(*args):
    return args


@pytest.mark.parametrize("hook", [SyncHook("event"), SeriesHook("event"), SyncWaterfallHook("event")])
def test_async_hooks_are_rejected_at_registration(hook):
    with pytest.raises(SynchronousCallbackError, match="must be synchronous"):
        hook.on(asynchronous)
    assert not hook.listeners


@pytest.mark.parametrize("hook", [SyncHook("event"), SeriesHook("event"), SyncWaterfallHook("event")])
def test_sync_hooks_cannot_return_an_unawaited_coroutine(hook):
    returned = []

    def callback(args):
        coroutine = asynchronous(args)
        returned.append(coroutine)
        return coroutine

    hook.on(callback)
    with pytest.raises(Exception, match="returned an awaitable"):
        hook.emit({"value": 1})
    assert inspect.getcoroutinestate(returned[0]) == inspect.CORO_CLOSED


def test_invalid_plugin_does_not_partially_register_into_an_instance():
    host = ModuleFederation({"name": "host"})
    calls = []
    with pytest.raises(SynchronousCallbackError, match="before_request"):
        host.register_plugins([{"name": "bad", "init": lambda args: calls.append(1), "before_request": asynchronous}])
    host.init_options({"name": "host"})
    assert calls == []
    assert "bad" not in host.hooks.registered_plugins


def test_async_shared_getter_has_a_targeted_error():
    host = ModuleFederation({"name": "host", "shared": {"lib": ShareArgs(version="1.0.0", get=asynchronous)}})
    with pytest.raises(SynchronousCallbackError, match="Shared provider 'lib' getter"):
        host.load_share("lib")


def test_preexisting_shared_lib_cannot_be_an_async_factory():
    host = ModuleFederation({"name": "host", "shared": {"lib": ShareArgs(version="1.0.0", lib=asynchronous)}})
    with pytest.raises(SynchronousCallbackError, match="Shared provider 'lib' factory"):
        host.load_share("lib")


def test_async_container_get_does_not_escape_as_a_factory():
    entry = StaticContainer({})
    entry.get = asynchronous
    host = ModuleFederation({"name": "host", "remotes": [Remote("remote", entry, type="module")]})
    with pytest.raises(SynchronousCallbackError, match="Remote 'remote' get"):
        host.load_remote("remote/widget", load_factory=False)


def test_async_functions_remain_valid_exports():
    host = ModuleFederation({"name": "host", "remotes": [Remote("remote", StaticContainer({"./widget": lambda: asynchronous}), type="module")]})
    exported = host.load_remote("remote/widget")
    assert asyncio.run(exported(7)) == (7,)


def test_prepended_guard_runs_before_a_series_listener_that_aborts():
    hook = SeriesHook("before_get_expose")
    calls = []
    hook.on(lambda args: calls.append("abort") or False)
    hook.on(lambda args: calls.append("skipped"))
    hook.on(lambda args: calls.append("guard"), prepend=True)
    assert hook.emit({}) is False
    assert calls == ["guard", "abort"]


def test_dispatch_snapshot_does_not_hold_a_listener_lock_during_callbacks():
    hook = SyncHook("event")
    calls = []

    def first(args):
        spawn(lambda: hook.on(lambda args: calls.append("later"))).result(5)
        calls.append("first")

    hook.on(first)
    hook.emit({})
    assert calls == ["first"]
    hook.remove(first)
    hook.emit({})
    assert calls == ["first", "later"]

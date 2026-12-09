"""Port of runtime-core __tests__/load-remote-diagnostics.spec.ts (manifest-snapshot hooks are not ported)."""

import pytest

from module_federation import FederationError, ModuleFederation, Remote
from module_federation.runtime.global_state import federation_lock
from support import StaticContainer

MAIN = StaticContainer({"./say": lambda: (lambda: "hello world"), "./shared-button": lambda: object()})


def recorder(events):
    def record(kind, **keys):
        def handler(args):
            events.append({"type": kind, **{k: args.get(v) for k, v in keys.items()}})

        return handler

    return {
        "name": "load-remote-diagnostics-test-plugin",
        "after_match_remote": record("afterMatchRemote", id="id", expose="expose", remote="remote_info", error="error"),
        "before_init_remote": record("beforeInitRemote", id="id", remote="remote_info"),
        "after_init_remote": record("afterInitRemote", id="id", remote="remote_info", error="error", cached="cached"),
        "before_get_expose": record("beforeGetExpose", id="id", expose="expose", remote="module_info"),
        "after_get_expose": record("afterGetExpose", id="id", expose="expose", remote="module_info", error="error"),
        "before_execute_factory": record("beforeExecuteFactory", id="id", expose="expose", remote="module_info"),
        "after_execute_factory": record("afterExecuteFactory", id="id", expose="expose", remote="module_info", error="error"),
        "after_load_remote": record("afterLoadRemote", id="id", expose="expose", remote="remote", error="error"),
    }


def host(events, entries=None):
    return ModuleFederation(
        {
            "name": "load-remote-diagnostics-host",
            "remotes": [Remote(name="@demo/main", entry=MAIN, type="module")],
            "plugins": [recorder(events), {"name": "resource", "after_load_entry": lambda args: (entries if entries is not None else []).append(args)}],
        }
    )


def test_a_successful_load_emits_each_phase_in_order():
    events, entries = [], []
    say = host(events, entries).load_remote("@demo/main/say")
    assert say() == "hello world"
    assert [e["type"] for e in events] == [
        "afterMatchRemote",
        "beforeInitRemote",
        "afterInitRemote",
        "beforeGetExpose",
        "afterGetExpose",
        "beforeExecuteFactory",
        "afterExecuteFactory",
        "afterLoadRemote",
    ]
    assert events[0]["id"] == "@demo/main/say" and events[0]["expose"] == "./say"
    assert all(e.get("error") is None for e in events)
    assert events[-1]["id"] == "@demo/main/say" and events[-1]["expose"] == "./say"
    assert entries and entries[0]["resource_context"]["resource_type"] == "remote_entry"


def test_a_missing_expose_reports_available_exposes_and_reaches_after_load_remote():
    events = []
    with pytest.raises(FederationError) as info:
        host(events).load_remote("@demo/main/__missing__")
    assert info.value.code == "RUNTIME-014"
    after_get = next(e for e in events if e["type"] == "afterGetExpose")
    assert after_get["id"] == "@demo/main/__missing__" and after_get["expose"] == "./__missing__"
    assert "availableExposes" in str(after_get["error"])
    assert "./shared-button" in str(after_get["error"])
    after_load = events[-1]
    assert after_load["type"] == "afterLoadRemote" and after_load["error"] is after_get["error"]


def test_an_unknown_remote_is_runtime_004():
    events = []
    with pytest.raises(FederationError) as info:
        host(events).load_remote("nope/x")
    assert info.value.code == "RUNTIME-004"
    assert str(info.value).splitlines()[0] == "[ Federation Runtime ]: Failed to locate remote. #RUNTIME-004"
    assert events[0]["type"] == "afterMatchRemote" and events[0]["error"] is info.value


def test_container_init_failure_is_runtime_015_with_the_original_error():
    class Broken(StaticContainer):
        def init(self, *args):
            raise ValueError("init exploded")

    gm = ModuleFederation({"name": "h", "remotes": [Remote(name="broken", entry=Broken({}), type="module")]})
    with pytest.raises(FederationError) as info:
        gm.load_remote("broken/x")
    assert info.value.code == "RUNTIME-015"
    assert "Original Error Message:\n ValueError: init exploded" in str(info.value)


def test_an_entry_without_init_is_runtime_002():
    gm = ModuleFederation({"name": "h", "remotes": [Remote(name="bare", entry=object(), type="module")]})
    with pytest.raises(FederationError) as info:
        gm.load_remote("bare/x")
    assert info.value.code == "RUNTIME-002"


def test_a_module_entry_reference_that_does_not_import_is_runtime_001():
    gm = ModuleFederation({"name": "h", "remotes": [Remote(name="ref", entry="no_such_pkg.entry:container", type="module")]})
    with pytest.raises(FederationError) as info:
        gm.load_remote("ref/x")
    assert info.value.code == "RUNTIME-001"


def test_a_module_entry_reference_is_imported():
    gm = ModuleFederation({"name": "h", "remotes": [Remote(name="ref", entry="test_load_remote_diagnostics:MAIN", type="module")]})
    assert gm.load_remote("ref/say")() == "hello world"


def test_the_name_option_cannot_change():
    gm = ModuleFederation({"name": "h"})
    with pytest.raises(FederationError) as info:
        gm.init_options({"name": "other"})
    assert info.value.code == "RUNTIME-010"


def test_immediate_and_deferred_factories_run_outside_the_federation_lock():
    entry = StaticContainer({"./value": federation_lock._is_owned})
    instance = ModuleFederation({"name": "host", "remotes": [Remote("remote", entry, type="module")]})
    assert instance.load_remote("remote/value") is False
    factory = instance.load_remote("remote/value", load_factory=False)
    assert factory() is False


def test_after_execute_factory_observer_receives_its_own_error():
    failure = ValueError("observer failed")
    observed = []

    def observe(event):
        observed.append(event)
        if event["error"] is None:
            raise failure

    instance = ModuleFederation({
        "name": "host",
        "remotes": [Remote("remote", MAIN, type="module")],
        "plugins": [{"name": "observer", "after_execute_factory": observe}],
    })
    with pytest.raises(ValueError) as error:
        instance.load_remote("remote/say")
    assert error.value is failure
    succeeded, failed = observed
    assert succeeded["expose_module"]() == "hello world"
    assert failed["error"] is failure
    assert failed["id"] == succeeded["id"] == "remote/say"

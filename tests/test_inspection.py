import json

from module_federation import ModuleFederation, Remote, ShareArgs, ShareConfig, create_instance
from module_federation.inspection import RuntimeTrace, explain_share, snapshot
from support import StaticContainer, write_import_fixture


def test_snapshot_does_not_fetch_or_initialize_registered_remotes():
    calls = []
    host = create_instance({"name": "host", "remotes": [Remote("remote", "https://example.invalid/mf-manifest.json")],
                            "plugins": [{"name": "observe", "fetch": lambda *args: calls.append(args)}]})
    state = snapshot(host)
    assert state["remotes"][0]["status"] == "registered"
    assert state["scopes"] == {}
    assert not calls
    assert json.loads(json.dumps(state)) == state


def test_explanation_uses_requested_scope_and_keeps_provider_factories_unexecuted():
    calls = []
    host = ModuleFederation({"name": "host", "shared": {
        "lib": [ShareArgs(version="1.0.0", scope="blue", get=lambda: calls.append("one"), share_config=ShareConfig(required_version="^1")),
                ShareArgs(version="2.0.0", scope="green", get=lambda: calls.append("two"))],
        "other": ShareArgs(version="3.0.0", scope="blue", get=lambda: calls.append("other")),
    }})
    host.initialize_sharing("blue")
    host.initialize_sharing("green")
    result = explain_share(host, "lib", scope="blue", required_version="^1")
    assert result["selected"]["version"] == "1.0.0"
    assert result["scope"] == "blue"
    assert result["status"] == "selected"
    assert explain_share(host, "lib", scope="green", required_version="^1")["status"] == "unsatisfied"
    assert not calls


def test_loaded_singleton_explanation_and_actual_trace_agree():
    host = ModuleFederation({"name": "host", "shared": {
        "lib": ShareArgs(version="1.0.0", get=lambda: lambda: "one", share_config=ShareConfig(singleton=True)),
    }})
    with RuntimeTrace(host, capacity=2) as trace:
        assert host.load_share("lib")() == "one"
        host.register_shared({"lib": ShareArgs(version="2.0.0", get=lambda: lambda: "two", share_config=ShareConfig(singleton=True))})
        assert host.load_share("lib")() == "one"
        result = explain_share(host, "lib", required_version="^1", singleton=True)
        assert result["selected"]["version"] == "1.0.0"
        assert "already loaded singleton" in result["reason"]
        events = trace.events()
        assert len(events) == 2
        assert all(event["selected"]["version"] == "1.0.0" for event in events)
        assert events[0]["scopes"] == ["default"]
    host.load_share("lib")
    assert len(trace.events()) == 2


def test_custom_resolver_is_observed_but_never_run_by_explanation():
    calls = []

    def resolve(args):
        calls.append(args["pkg_name"])
        versions = args["share_scope_map"][args["scope"]][args["pkg_name"]]
        return {**args, "resolver": lambda: versions["1.0.0"]}

    host = ModuleFederation({"name": "host", "plugins": [{"name": "override", "resolve_share": resolve}],
                            "shared": {"lib": [ShareArgs(version=v, get=lambda v=v: lambda: v) for v in ("1.0.0", "2.0.0")]}})
    host.initialize_sharing()
    preview = explain_share(host, "lib", required_version=False)
    assert preview["selected"]["version"] == "2.0.0"
    assert preview["plugin_override_possible"]
    assert calls == []
    with RuntimeTrace(host) as trace:
        assert host.load_share("lib")() == "1.0.0"
    assert trace.events()[0]["selected"]["version"] == "1.0.0"
    assert calls == ["lib"]


def test_snapshot_reports_the_loaded_release_identity(tmp_path):
    path = write_import_fixture(tmp_path, {"widget.py": "VALUE = 7\n"}, {"./widget": "widget"}, name="remote")
    host = create_instance({"name": "host", "remotes": [Remote("remote", str(path))]})
    host.load_remote("remote/widget")
    state = snapshot(host)
    entry = host.module_cache["remote"].remote_entry_exports
    assert state["remotes"][0]["release_id"] == entry.manifest.release_id
    assert state["remotes"][0]["status"] == "initialized"


def test_trace_records_remote_failure_and_is_bounded():
    host = ModuleFederation({"name": "host", "remotes": [Remote("remote", StaticContainer({"./good": lambda: 7}), type="module")]})
    with RuntimeTrace(host, capacity=1) as trace:
        host.load_remote("remote/good")
        try:
            host.load_remote("remote/missing")
        except Exception:
            pass
    assert len(trace.events()) == 1
    assert trace.events()[0]["id"] == "remote/missing"
    assert "RUNTIME-014" in trace.events()[0]["error"]


def test_trace_does_not_attribute_an_old_completion_to_a_replacement(tmp_path):
    first = write_import_fixture(tmp_path / "first", {"widget.py": "VALUE = 1\n"}, {"./widget": "widget"}, name="remote")
    second = write_import_fixture(tmp_path / "second", {"widget.py": "VALUE = 2\n"}, {"./widget": "widget"}, name="remote")
    replaced = False

    def replace_during_on_load(args):
        nonlocal replaced
        if not replaced:
            replaced = True
            host.register_remotes([Remote("remote", str(second))], force=True)
            assert host.load_remote("remote/widget").VALUE == 2

    host = create_instance({"name": "host", "remotes": [Remote("remote", str(first))],
                            "plugins": [{"name": "replacement", "on_load": replace_during_on_load}]})
    with RuntimeTrace(host) as trace:
        assert host.load_remote("remote/widget").VALUE == 1
    exposes = [event for event in trace.events() if event["kind"] == "expose"]
    completions = [event for event in trace.events() if event["kind"] == "remote"]
    assert len(exposes) == len(completions) == 2
    assert exposes[0]["release_id"] != exposes[1]["release_id"]
    assert exposes[1]["release_id"] == snapshot(host)["remotes"][0]["release_id"]
    assert all(event["release_id"] is None and event["provenance"] == "unavailable" for event in completions)

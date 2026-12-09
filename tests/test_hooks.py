"""Port of runtime-core __tests__/hooks.spec.ts (browser script/link/preload-asset cases skipped)."""

from dataclasses import replace

from module_federation import ModuleFederation, Remote
from support import StaticContainer


def add(*numbers):
    return sum(numbers)


MAIN = StaticContainer({"./add": lambda: add, "./sub": lambda: (lambda *n: n[0] - sum(n[1:]))})


def test_core_hooks_args():
    seen = {}

    class TestPlugin:
        name = "testPlugin"

        def before_init(self, args):
            seen["before_init"] = args
            return args

        def init(self, args):
            seen["init"] = args

        def before_request(self, args):
            seen["before_request"] = dict(args)
            return {**args, "id": "@demo/main/add"}

        def on_load(self, args):
            seen["on_load"] = args

    plugin = TestPlugin()
    remotes = [Remote(name="@demo/main", alias="main", entry=MAIN, type="module")]
    gm = ModuleFederation({"name": "@federation/hooks", "remotes": remotes, "plugins": [plugin]})

    assert seen["before_init"]["origin"] is gm
    assert seen["before_init"]["user_options"].name == "@federation/hooks"
    assert seen["before_init"]["user_options"].remotes == remotes
    assert plugin in seen["before_init"]["user_options"].plugins
    assert seen["init"]["options"] is gm.options
    assert seen["init"]["origin"] is gm
    assert plugin in seen["init"]["options"].plugins

    module = gm.load_remote("@demo/main/sub")
    assert seen["before_request"]["id"] == "@demo/main/sub"
    assert seen["before_request"]["options"] is gm.options
    assert seen["on_load"]["id"] == "@demo/main/add"
    assert seen["on_load"]["pkg_name_or_alias"] == "@demo/main"
    assert seen["on_load"]["expose"] == "./add"
    assert seen["on_load"]["origin"] is gm
    assert module(1, 2, 3, 4, 5) == 15


def test_before_register_remote_uses_the_replacement_for_registration_and_force():
    registered = []

    def before_register_remote(args):
        return {**args, "remote": replace(args["remote"], name="app", alias="published")}

    host = ModuleFederation({
        "name": "host", "remotes": [Remote("configured", MAIN, type="module")],
        "plugins": [{
            "name": "rewrite-registration", "before_register_remote": before_register_remote,
            "register_remote": lambda args: registered.append(args["remote"]),
        }],
    })
    assert host.load_remote("published/add")(1, 2) == 3

    replacement = StaticContainer({"./add": lambda: lambda *args: 10})
    host.register_remotes([Remote("configured", replacement, type="module")], force=True)
    assert host.load_remote("app/add")(1, 2) == 10
    assert [remote.entry for remote in registered] == [MAIN, replacement]
    assert host.options.remotes == [registered[-1]]


def test_after_resolve_uses_returned_remote_info_for_loading_and_events():
    entry = StaticContainer({"./add": lambda: lambda *args: 42})
    seen = {}

    def after_resolve(args):
        info = seen["resolved"] = replace(args["remote_info"], entry=entry, type="module")
        return {**args, "remote_info": info}

    host = ModuleFederation({
        "name": "host", "remotes": [Remote("app", MAIN, type="module")],
        "plugins": [{
            "name": "rewrite-entry", "after_resolve": after_resolve,
            "on_load": lambda args: seen.update(options=args["options"]),
            "after_load_remote": lambda args: seen.update(diagnostics=args["remote"]),
        }],
    })
    host.preload_remote(["app"])
    assert host.load_remote("app/add")(1, 2) == 42
    assert seen["options"]["remote_info"] is seen["resolved"]
    assert seen["diagnostics"] is seen["resolved"]


def test_after_resolve_override_only_applies_to_the_matching_request():
    replacement = StaticContainer({"./add": lambda: lambda *args: 42})

    def after_resolve(args):
        if args["expose"] == "./add":
            return {**args, "remote_info": replace(args["remote_info"], entry=replacement)}

    host = ModuleFederation({
        "name": "host", "remotes": [Remote("app", MAIN, type="module")],
        "plugins": [{"name": "route-add", "after_resolve": after_resolve}],
    })
    assert host.load_remote("app/add")(3, 2) == 42
    assert host.load_remote("app/sub")(3, 2) == 1


def test_after_resolve_can_replace_the_remote_without_rebuilding_its_info():
    entry = StaticContainer({"./add": lambda: lambda *args: 42})
    resolved = Remote("replacement", entry, type="module")

    def after_resolve(args):
        return {**args, "remote": resolved}

    host = ModuleFederation({
        "name": "host", "remotes": [Remote("app", MAIN, type="module")],
        "plugins": [{"name": "rewrite-remote", "after_resolve": after_resolve}],
    })
    assert host.load_remote("app/add")(1, 2) == 42


def test_load_entry_hook_supplies_the_entry():
    class LoadEntry:
        name = "load-entry-plugin"

        def load_entry(self, args):
            if args["remote_info"].name == "@loader-hooks/app3":
                return StaticContainer({"./testtest": lambda: "./testtest"})
            return None

    gm = ModuleFederation(
        {
            "name": "@loader-hooks/fetch",
            "remotes": [
                Remote(name="@loader-hooks/app2", entry=StaticContainer({"./say": lambda: (lambda: "hello app2")}), type="module"),
                Remote(name="@loader-hooks/app3", entry="http://mockxxx.com/loader-fetch-hooks-mf-manifest.json"),
            ],
            "plugins": [LoadEntry()],
        }
    )
    assert gm.load_remote("@loader-hooks/app2/say")() == "hello app2"
    assert gm.load_remote("@loader-hooks/app3/testtest") == "./testtest"


def test_observer_plugins_do_not_clear_error_load_remote_fallback_results():
    observed = {}
    fallback = {"name": "fallback-plugin", "error_load_remote": lambda args: {"default": lambda: "fallback component"}}
    observer = {"name": "observer-plugin", "error_load_remote": lambda args: observed.update(lifecycle=args["lifecycle"])}
    gm = ModuleFederation({"name": "@hooks/error-load-remote-fallback", "remotes": [], "plugins": [fallback, observer]})
    result = gm.remote_handler.hooks.lifecycle.error_load_remote.emit(
        {"id": "@demo/fallback/component", "error": RuntimeError("load failed"), "from_": "runtime", "lifecycle": "on_load", "origin": gm}
    )
    assert result["default"]() == "fallback component"
    assert observed["lifecycle"] == "on_load"


def test_error_load_remote_recovers_load_remote_and_after_load_remote_still_fires():
    events = []

    class Recover:
        name = "recover"

        def error_load_remote(self, args):
            return "fallback-module" if args["lifecycle"] == "on_load" else None

        def after_load_remote(self, args):
            events.append(args)

    broken = StaticContainer({})
    gm = ModuleFederation({"name": "host", "remotes": [Remote(name="down", entry=broken, type="module")], "plugins": [Recover()]})
    assert gm.load_remote("down/thing") == "fallback-module"
    assert events[-1]["recovered"] is True
    assert events[-1]["id"] == "down/thing"
    assert events[-1]["error"].code == "RUNTIME-014"


def test_every_hook_payload_matches_the_typed_contract(tmp_path):
    from typing import get_type_hints, is_typeddict

    import pytest

    from module_federation import FederationError, FederationRuntimePlugin, ShareArgs, create_instance
    from module_federation.build import build_project
    from module_federation.server import serve_in_thread

    (tmp_path / "pyproject.toml").write_text(
        '[tool.federation]\nname = "remote"\n[tool.federation.exposes]\n"./value" = "value"\n'
    )
    (tmp_path / "value.py").write_text("import iniconfig\nvalue = iniconfig.__name__\n")
    dist = build_project(tmp_path)

    payload_types = {
        name: get_type_hints(fn)["args"]
        for name, fn in vars(FederationRuntimePlugin).items()
        if callable(fn) and name != "apply" and not name.startswith("_")
    }
    observed = set()
    failures = set()

    def record(hook, schema):
        assert is_typeddict(schema)

        def listener(args):
            assert args.keys() == schema.__annotations__.keys(), hook
            observed.add(hook)
            if args.get("error") is not None:
                failures.add(hook)

        return listener

    plugin = {"name": "payload-recorder", **{name: record(name, schema) for name, schema in payload_types.items()}}
    from module_federation import register_global_plugins

    register_global_plugins([plugin])
    server, base = serve_in_thread(dist)
    try:
        host = create_instance({
            "name": "host",
            "share_strategy": "loaded-first",
            "remotes": [Remote("remote", f"{base}mf-manifest.json"), Remote("broken", f"{base}bad.json")],
            "shared": {"sample": ShareArgs(version="1.0.0", get=lambda: lambda: "shared")},
        })
        host.preload_remote(["remote"])
        assert host.load_remote("remote/value").value == "iniconfig"
        assert host.load_share("sample")() == "shared"
        assert host.load_share("missing") is False
        for request in ["remote/missing", "broken/value", "unknown/value"]:
            with pytest.raises(FederationError):
                host.load_remote(request)
        runtime_hooks = set().union(*[
            system.lifecycle_keys
            for system in (host.hooks, host.loader_hook, host.remote_handler.hooks, host.shared_handler.hooks)
        ])

    finally:
        server.shutdown()
        server.server_close()

    assert observed == runtime_hooks == payload_types.keys()
    assert {"after_get_expose", "after_load_entry", "after_load_remote", "after_match_remote", "error_load_remote"} <= failures

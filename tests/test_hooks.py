"""Port of runtime-core __tests__/hooks.spec.ts (browser script/link/preload-asset cases skipped)."""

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
        {"id": "@demo/fallback/component", "error": RuntimeError("load failed"), "from_": "runtime", "lifecycle": "onLoad", "origin": gm}
    )
    assert result["default"]() == "fallback component"
    assert observed["lifecycle"] == "onLoad"


def test_error_load_remote_recovers_load_remote_and_after_load_remote_still_fires():
    events = []

    class Recover:
        name = "recover"

        def error_load_remote(self, args):
            return "fallback-module" if args["lifecycle"] == "onLoad" else None

        def after_load_remote(self, args):
            events.append(args)

    broken = StaticContainer({})
    gm = ModuleFederation({"name": "host", "remotes": [Remote(name="down", entry=broken, type="module")], "plugins": [Recover()]})
    assert gm.load_remote("down/thing") == "fallback-module"
    assert events[-1]["recovered"] is True
    assert events[-1]["id"] == "down/thing"
    assert events[-1]["error"].code == "RUNTIME-014"

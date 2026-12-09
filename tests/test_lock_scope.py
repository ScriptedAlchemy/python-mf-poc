"""The federation lock guards bookkeeping only.

No plugin hook, shared getter, factory, container ``init`` or ``get``, entry
load or ``dispose`` runs while the calling thread holds it, and a thread that
waits for another thread's load waits on that load, not on the lock.
"""

import importlib
import sys
import threading
import types

from module_federation import LoadShareExtraOptions, ModuleFederation, Remote, ShareArgs, create_instance
from module_federation.container import ManifestShared
from module_federation.runtime.global_state import federation_lock
from module_federation.server import serve_in_thread
from support import InstanceContainer, StaticContainer, in_threads, write_distribution, write_import_fixture

HOOKS = [
    "before_init", "init", "before_init_container", "init_container",
    "before_register_remote", "register_remote", "before_request", "after_match_remote", "on_load",
    "after_load_remote", "error_load_remote", "before_preload_remote", "after_preload_remote", "load_entry",
    "before_register_share", "after_register_share", "after_resolve", "before_load_share", "after_load_share",
    "error_load_share", "resolve_share", "init_container_share_scope_map",
    "after_load_entry", "before_init_remote", "after_init_remote", "before_get_expose", "after_get_expose",
    "before_execute_factory", "after_execute_factory", "get_module_factory",
]  # fmt: skip

ANY_VERSION = LoadShareExtraOptions(custom_share_info={"scope": ["default"], "share_config": {"required_version": False}})


class Held:
    """Records, for every callout, whether the calling thread held the federation lock."""

    def __init__(self):
        self.seen = {}

    def note(self, label, value=None):
        self.seen[label] = self.seen.get(label, False) or federation_lock._is_owned()
        return value

    def plugin(self, name):
        return {"name": name, **{hook: (lambda *args, hook=hook: self.note(hook)) for hook in HOOKS}}


def test_no_callout_runs_while_the_federation_lock_is_held():
    held = Held()
    remote = ModuleFederation(
        {
            "name": "remote",
            "plugins": [held.plugin("remote-recorder")],
            "shared": {"lib": ShareArgs(version="2.0.0", get=lambda: held.note("getter", lambda: held.note("factory", 7)))},
        }
    )

    class Entry(InstanceContainer):
        def init(self, *args):
            held.note("container init")
            super().init(*args)

        def get(self, expose):
            held.note("container get")
            return super().get(expose)

        def dispose(self):
            held.note("dispose")

    entry = Entry(remote, {"./thing": lambda: held.note("expose factory", "thing")})

    def load_entry(args):
        held.note("load_entry")
        return entry if args["remote_info"].name == "remote" else None

    host = ModuleFederation(
        {
            "name": "host",
            "share_strategy": "version-first",
            "remotes": [Remote("remote", "plugin://remote"), Remote("missing", "plugin://missing")],
            "plugins": [{**held.plugin("recorder"), "load_entry": load_entry, "error_load_remote": lambda args: held.note("error_load_remote", "fallback")}],
        }
    )
    host.preload_remote(["remote"])
    assert host.load_remote("remote/thing") == "thing"
    assert host.load_remote("remote/thing", load_factory=False)() == "thing"
    assert host.load_remote("missing/thing") == "fallback"
    assert host.load_share("lib", ANY_VERSION)() == 7
    assert host.load_share("absent", ANY_VERSION) is False
    host.register_shared({"late": ShareArgs(version="1.0.0", lib=lambda: 1)})
    remote.remote_handler.remove_remote(Remote("nothing"))
    host.register_remotes([Remote("remote", StaticContainer({}), type="module")], force=True)

    expected = {*HOOKS, "getter", "factory", "container init", "container get", "expose factory", "load_entry"}
    assert expected - {"get_module_factory"} <= set(held.seen)
    assert [label for label, was_held in held.seen.items() if was_held] == []


def test_fetches_and_container_modules_and_shared_packages_run_outside_the_federation_lock(tmp_path, monkeypatch):
    held = Held()
    probe = types.ModuleType("mf_lock_probe")
    probe.note = held.note
    monkeypatch.setitem(sys.modules, probe.__name__, probe)
    note = "import mf_lock_probe\nmf_lock_probe.note({!r})\n"
    write_distribution(tmp_path / "site", "mf_lock_installed", "1.0.0", note.format("installed package"))
    monkeypatch.syspath_prepend(str(tmp_path / "site"))
    importlib.invalidate_caches()
    write_import_fixture(
        tmp_path / "locked",
        {
            "widget.py": note.format("module") + "import bundledlib\nimport mf_lock_installed\ndef later():\n    import lazy\n",
            "lazy.py": note.format("lazy module"),
            "bundledlib.py": note.format("bundled package"),
        },
        {"./widget": "widget"},
        name="locked",
        shared=[ManifestShared("bundledlib", "1.0.0", "bundled"), ManifestShared("mf_lock_installed", "1.0.0", "installed")],
    )

    def fetch(url, init, remote_info, context):
        held.note(f"fetch {context['resource_type']}")

    server, base = serve_in_thread(tmp_path)
    try:
        host = create_instance(
            {
                "name": "host",
                "remotes": [Remote("locked", base + "locked/mf-manifest.json")],
                "plugins": [{"name": "fetch-recorder", "fetch": fetch}],
            }
        )
        host.load_remote("locked/widget").later()
    finally:
        server.shutdown()
        server.server_close()
        sys.modules.pop("mf_lock_installed", None)

    assert held.seen == dict.fromkeys(
        ["fetch manifest", "fetch archive", "module", "bundled package", "installed package", "lazy module"], False
    )


def test_a_slow_getter_does_not_block_an_unrelated_share():
    started, release = threading.Event(), threading.Event()

    def slow():
        started.set()
        assert release.wait(10)
        return lambda: "slow"

    one = ModuleFederation({"name": "one", "shared": {"slow": ShareArgs(version="1.0.0", get=slow)}})
    two = ModuleFederation({"name": "two", "shared": {"quick": ShareArgs(version="1.0.0", get=lambda: lambda: "quick")}})

    def unrelated():
        assert started.wait(5)
        try:
            return two.load_share("quick")()
        finally:
            release.set()

    outcomes = in_threads(lambda: one.load_share("slow")(), unrelated, timeout=5)
    assert outcomes == [("ok", "slow"), ("ok", "quick")]


def test_a_slow_entry_load_does_not_block_another_remote_and_runs_once():
    started, release = threading.Event(), threading.Event()
    loads = []

    def load_entry(args):
        name = args["remote_info"].name
        loads.append(name)
        if name == "slow":
            started.set()
            assert release.wait(10)
        return StaticContainer({"./value": lambda: name})

    def host(name):
        return ModuleFederation(
            {
                "name": name,
                "remotes": [Remote("slow", "plugin://slow"), Remote("quick", "plugin://quick")],
                "plugins": [{"name": "loader", "load_entry": load_entry}],
            }
        )

    first, second = host("first"), host("second")

    def quick_then_join():
        assert started.wait(5)
        quick = second.load_remote("quick/value")
        threading.Timer(0.05, release.set).start()
        return quick, second.load_remote("slow/value")

    outcomes = in_threads(lambda: first.load_remote("slow/value"), quick_then_join, timeout=5)
    assert outcomes == [("ok", "slow"), ("ok", ("quick", "slow"))]
    assert sorted(loads) == ["quick", "slow"]


def test_a_singleton_another_thread_is_acquiring_wins_over_a_higher_version_registered_meanwhile():
    started, release = threading.Event(), threading.Event()
    low, high = (lambda: "1.0.0"), (lambda: "2.0.0")

    def slow():
        started.set()
        assert release.wait(10)
        return low

    host = ModuleFederation(
        {"name": "host", "shared": {"lib": ShareArgs(version="1.0.0", get=slow, share_config={"singleton": True})}}
    )
    late = ModuleFederation(
        {"name": "late", "shared": {"lib": ShareArgs(version="2.0.0", get=lambda: high, share_config={"singleton": True})}}
    )

    def second_consumer():
        assert started.wait(5)
        late.init_share_scope_map("default", host.share_scope_map["default"])
        late.initialize_sharing("default")
        assert set(host.share_scope_map["default"]["lib"]) == {"1.0.0", "2.0.0"}
        threading.Timer(0.05, release.set).start()
        return late.load_share("lib")

    outcomes = in_threads(lambda: host.load_share("lib"), second_consumer, timeout=5)
    assert outcomes == [("ok", low), ("ok", low)]


def test_a_version_another_thread_is_acquiring_is_not_replaced_by_a_later_registration():
    started, release = threading.Event(), threading.Event()
    first_factory = lambda: "from a"  # noqa: E731

    def slow():
        started.set()
        assert release.wait(10)
        return first_factory

    a = ModuleFederation({"name": "a", "shared": {"lib": ShareArgs(version="1.0.0", get=slow)}})
    z = ModuleFederation({"name": "z", "shared": {"lib": ShareArgs(version="1.0.0", get=lambda: lambda: "from z")}})

    def same_version_from_a_later_name():
        assert started.wait(5)
        record = a.share_scope_map["default"]["lib"]["1.0.0"]
        z.init_share_scope_map("default", a.share_scope_map["default"])
        z.initialize_sharing("default")
        try:
            return a.share_scope_map["default"]["lib"]["1.0.0"] is record
        finally:
            release.set()

    outcomes = in_threads(lambda: a.load_share("lib"), same_version_from_a_later_name, timeout=5)
    assert outcomes == [("ok", first_factory), ("ok", True)]


def test_a_record_replaced_between_its_selection_and_its_claim_is_not_acquired_too():
    selected, replaced = threading.Event(), threading.Event()
    acquired = []

    def getter(name):
        def get():
            acquired.append(name)
            return lambda: name

        return get

    def pause_after_selecting(args):
        def resolver():
            record = args["resolver"]()
            selected.set()
            assert replaced.wait(5)
            return record

        return {**args, "resolver": resolver}

    def host(name, plugins=()):
        return ModuleFederation(
            {"name": name, "plugins": list(plugins), "shared": {"lib": ShareArgs(version="1.0.0", get=getter(name))}}
        )

    a = host("a", [{"name": "pause", "resolve_share": pause_after_selecting}])
    z = host("z")
    z.init_share_scope_map("default", a.share_scope_map["default"])

    def later_name_takes_the_slot_and_loads():
        assert selected.wait(5)
        try:
            return z.load_share("lib")()
        finally:
            replaced.set()

    outcomes = in_threads(lambda: a.load_share("lib")(), later_name_takes_the_slot_and_loads, timeout=5)
    assert outcomes == [("ok", "z"), ("ok", "z")]
    assert acquired == ["z"]

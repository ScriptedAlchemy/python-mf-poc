"""The module-isolation matrix from the design bakeoff, as tests.

Three containers A, B, C are written to disk as built containers with clashing
private modules (theme, helpers, pkg, ...) and a shared ``mathutil``. A and B
bundle mathutil 1.0.0 as a singleton; C bundles 2.0.0 and is not a singleton.
The host provides its own mathutil 1.1.0 and has its own modules with the same
names as the containers' private ones.
"""

import asyncio
import importlib
import json
import linecache
import pickle
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from module_federation import LoadShareExtraOptions, ModuleFederation, Remote, Shared, create_instance
from module_federation.container import ContainerScope, Manifest, ManifestRemote, ManifestShared, OwnedModule
from module_federation.server import serve_in_thread
from support import StaticContainer, spawn

try:
    compile("lazy import json", "<probe>", "exec")
    HAS_LAZY = True
except SyntaxError:
    HAS_LAZY = False


def container_files(x: str, math_version: str) -> dict[str, str]:
    widget = [
        "import importlib, threading, json",
        "import theme",
        "import mathutil",
        "from helpers import fmt",
        "import pkg",
        "from pkg import sub as sub2",
        *(["lazy import lazy810"] if HAS_LAZY else []),
        "def lazy810_name():",
        "    return lazy810.NAME",
        "def dyn_bare():",
        "    return importlib.import_module('dyntheme').NAME",
        "def dyn_rel():",
        "    return importlib.import_module('.dyntheme2', __package__).NAME",
        "class Thing:",
        "    def __init__(self):",
        "        self.v = 1",
        "def top():",
        "    return theme.NAME",
        "def lazy():",
        "    import lazytheme",
        "    return lazytheme.NAME",
        "def in_thread():",
        "    out = []",
        "    def run():",
        "        import threadtheme",
        "        out.append(threadtheme.NAME)",
        "    t = threading.Thread(target=run)",
        "    t.start(); t.join()",
        "    return out[0]",
        "async def in_coro():",
        "    import corotheme",
        "    return corotheme.NAME",
        "def boom():",
        "    raise RuntimeError('boom')",
        "",
    ]
    return {
        "theme.py": f"NAME = '{x}-theme'\n",
        "lazytheme.py": f"NAME = '{x}-lazy'\n",
        "dyntheme.py": f"NAME = '{x}-dyn'\n",
        "dyntheme2.py": f"NAME = '{x}-dyn2'\n",
        "lazy810.py": f"NAME = '{x}-lazy810'\n",
        "threadtheme.py": f"NAME = '{x}-thread'\n",
        "corotheme.py": f"NAME = '{x}-coro'\n",
        "helpers.py": f"def fmt(s):\n    return '{x}:' + s\n",
        "pkg/__init__.py": "from . import sub\nfrom .sub import VALUE\n",
        "pkg/sub.py": f"import theme\nVALUE = '{x}-sub:' + theme.NAME\n",
        "slow.py": "import time\ntime.sleep(0.05)\nimport theme\ntime.sleep(0.05)\nNAME = theme.NAME\n",
        "mathutil.py": f"VERSION = '{math_version}'\nPROVIDER = '{x}'\n",
        "widget.py": "\n".join(widget),
    }


HOST_MODULES = {
    "theme": "NAME = 'HOST-theme'\n",
    "lazytheme": "NAME = 'HOST-lazy'\n",
    "dyntheme": "NAME = 'HOST-dyn'\n",
    "dyntheme2": "NAME = 'HOST-dyn2'\n",
    "threadtheme": "NAME = 'HOST-thread'\n",
    "corotheme": "NAME = 'HOST-coro'\n",
    "helpers": "def fmt(s):\n    return 'HOST:' + s\n",
    "mathutil": "VERSION = '1.1.0'\nPROVIDER = 'HOST'\n",
}

# container -> (bundled mathutil version, requiredVersion, singleton)
REMOTES = {"A": ("1.0.0", "^1.0.0", True), "B": ("1.0.0", "^1.0.0", True), "C": ("2.0.0", "^2.0.0", False)}


def write_container(root, name, version, required, singleton):
    files = container_files(name, version)
    for rel, src in files.items():
        path = root / name / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(src)
    modules = {}
    for rel in files:
        dotted = rel.removesuffix(".py").replace("/", ".")
        is_pkg = dotted.endswith(".__init__")
        dotted = dotted.removesuffix(".__init__")
        modules[dotted] = OwnedModule(dotted, rel, is_pkg)
    manifest = Manifest(
        id=name,
        name=name,
        version="1.0.0",
        share_strategy="version-first",
        share_scope="default",
        exposes={"./widget": "widget", "./slow": "slow"},
        shared=[ManifestShared("mathutil", version, "bundled", singleton=singleton, required_version=required)],
        remotes=[],
        modules=modules,
    )
    path = root / name / "mf-manifest.json"
    path.write_text(json.dumps(manifest.to_json()))
    return str(path)


@pytest.fixture
def world(tmp_path):
    for name, src in HOST_MODULES.items():
        mod = types.ModuleType(name)
        mod.__file__ = f"<host>/{name}.py"
        exec(compile(src, mod.__file__, "exec"), mod.__dict__)
        sys.modules[name] = mod
    host_math = sys.modules["mathutil"]
    host = create_instance(
        {
            "name": "host",
            "remotes": [Remote(name=n, entry=write_container(tmp_path, n, *spec)) for n, spec in REMOTES.items()],
            "shared": {"mathutil": Shared(version="1.1.0", lib=lambda: host_math)},
        }
    )
    widgets = {n: host.load_remote(f"{n}/widget") for n in "AB"}
    yield host, widgets, host_math
    for name in HOST_MODULES:
        sys.modules.pop(name, None)
    for module in list(host.module_cache.values()):
        if module.remote_entry_exports is not None:
            module.remote_entry_exports.dispose()


def both(widgets, fn, want):
    return [fn(widgets[n]) for n in "AB"] == [want.format(x=n) for n in "AB"]


def test_load_widget_in_a_and_b(world):
    _, widgets, _ = world
    assert widgets["A"] is not widgets["B"]
    assert widgets["A"].__name__.startswith("__mf__.A")
    assert widgets["A"].__name__.endswith(".widget")
    assert sys.modules[widgets["A"].__name__] is widgets["A"]


def test_private_module_at_import_time(world):
    assert both(world[1], lambda m: m.top(), "{x}-theme")


def test_from_import_of_private_module(world):
    assert both(world[1], lambda m: m.fmt("x"), "{x}:x")


def test_private_package_and_relative_import(world):
    assert both(world[1], lambda m: m.pkg.sub.VALUE, "{x}-sub:{x}-theme")
    assert both(world[1], lambda m: m.sub2.VALUE, "{x}-sub:{x}-theme")


def test_lazy_import_in_function_called_later(world):
    assert both(world[1], lambda m: m.lazy(), "{x}-lazy")


def test_import_in_thread_started_by_remote(world):
    assert both(world[1], lambda m: m.in_thread(), "{x}-thread")


def test_import_inside_coroutine(world):
    assert both(world[1], lambda m: asyncio.run(m.in_coro()), "{x}-coro")


def test_import_module_relative_to_package(world):
    assert both(world[1], lambda m: m.dyn_rel(), "{x}-dyn2")


@pytest.mark.skipif(not HAS_LAZY, reason="PEP 810 lazy import needs Python 3.15+")
def test_pep_810_lazy_import(world):
    assert both(world[1], lambda m: m.lazy810_name(), "{x}-lazy810")


def test_shared_singleton_is_one_object(world):
    _, widgets, host_math = world
    assert widgets["A"].mathutil is widgets["B"].mathutil is host_math


def test_two_versions_side_by_side_non_singleton(world):
    host, widgets, _ = world
    c = host.load_remote("C/widget")
    assert c.mathutil.VERSION == "2.0.0" and c.mathutil.PROVIDER == "C"
    assert widgets["A"].mathutil.VERSION == "1.1.0"


def test_two_containers_loading_concurrently(world):
    host = world[0]
    results = {}
    threads = [threading.Thread(target=lambda n=n: results.__setitem__(n, host.load_remote(f"{n}/slow").NAME)) for n in "AB"]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert results == {"A": "A-theme", "B": "B-theme"}


def test_pickle_a_class_defined_in_a_remote(world):
    widget = world[1]["A"]
    thing = pickle.loads(pickle.dumps(widget.Thing()))
    assert type(thing) is widget.Thing


def test_host_modules_are_untouched(world):
    import theme

    assert theme.NAME == "HOST-theme"
    assert sys.modules["helpers"].fmt("x") == "HOST:x"
    leaked = [n for n in ("widget", "pkg", "slow") if n in sys.modules]
    assert leaked == []
    assert not any(getattr(sys.modules.get(n), "__file__", "<host>").find("/A/") >= 0 for n in HOST_MODULES)


def test_traceback_names_the_remote_file(world):
    with pytest.raises(RuntimeError) as info:
        world[1]["A"].boom()
    filename = info.value.__traceback__.tb_next.tb_frame.f_code.co_filename
    assert filename.endswith("/A/widget.py")
    assert "raise RuntimeError('boom')" in "".join(info.traceback[-1].statement.lines)


def test_removing_a_remote_purges_its_modules(world):
    host, widgets, _ = world
    prefix = widgets["A"].__name__.rpartition(".")[0]
    assert widgets["A"].__name__ in sys.modules
    host.register_remotes([Remote(name="A", entry="unused")], force=True)
    assert not any(n == prefix or n.startswith(prefix + ".") for n in sys.modules)
    assert widgets["B"].__name__ in sys.modules


def test_bare_import_module_resolves_inside_the_container(world):
    assert both(world[1], lambda m: m.dyn_bare(), "{x}-dyn")


@pytest.mark.parametrize(
    "container_scope,host_scope,provider_scope,published",
    [
        ("default", "default", "extra", True),
        ("default", ["default", "extra"], "extra", True),
        ("default", ["default", "unrelated"], "extra", False),
        (["default", "local"], "default", "local", True),
        (["default", "local"], ["default", "other"], "local", True),
        (["default", "local"], ["default", "extra"], ["local", "extra"], True),
    ],
)
def test_manifest_provider_scopes_join_the_host(tmp_path, container_scope, host_scope, provider_scope, published):
    manifest_path = write_container(tmp_path, "remote", "1.0.0", False, False)
    path = Path(manifest_path)
    manifest = json.loads(path.read_text())
    manifest["metaData"]["shareScope"] = container_scope
    manifest["shared"][0]["shareScope"] = provider_scope
    path.write_text(json.dumps(manifest))
    host = create_instance({
        "name": "host",
        "remotes": [Remote("remote", manifest_path, share_scope=host_scope)],
    })

    assert host.load_remote("remote/slow").NAME == "remote-theme"
    for scope in provider_scope if isinstance(provider_scope, list) else [provider_scope]:
        factory = host.load_share("mathutil", LoadShareExtraOptions(custom_share_info={
            "scope": [scope], "share_config": {"required_version": False},
        }))
        if published:
            assert factory().PROVIDER == "remote"
        else:
            assert factory is False
    assert host.load_remote("remote/widget").mathutil.PROVIDER == "remote"


def test_additional_scope_initialization_dispatches_to_a_remote_with_an_array_scope(tmp_path):
    dependency = write_container(tmp_path, "dependency", "2.0.0", False, False)
    dep_path = tmp_path / "dependency" / "mf-manifest.json"
    manifest = json.loads(dep_path.read_text())
    manifest["shared"][0]["shareScope"] = "extra"
    dep_path.write_text(json.dumps(manifest))

    parent = write_container(tmp_path, "parent", "1.0.0", False, False)
    parent_path = tmp_path / "parent" / "mf-manifest.json"
    manifest = json.loads(parent_path.read_text())
    manifest["shared"][0]["shareScope"] = "extra"
    manifest["remotes"] = [{
        "federationContainerName": "dependency", "entry": dependency, "shareScope": ["extra", "other"],
    }]
    parent_path.write_text(json.dumps(manifest))
    host = create_instance({"name": "host", "remotes": [Remote("parent", parent)]})

    host.load_remote("parent/slow")
    assert set(host.share_scope_map["extra"]["mathutil"]) == {"1.0.0", "2.0.0"}


def write_import_fixture(root, files, exposes, *, name, remotes=(), shared=()):
    modules = {}
    root.mkdir()
    for file, source in files.items():
        path = root / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
        module = file.removesuffix(".py").replace("/", ".")
        package = module.endswith(".__init__")
        module = module.removesuffix(".__init__")
        modules[module] = OwnedModule(module, file, package)
    manifest = Manifest(name, name, "1.0.0", "version-first", "default", exposes, list(shared), list(remotes), modules)
    path = root / "mf-manifest.json"
    path.write_text(json.dumps(manifest.to_json()))
    return path


def test_dotted_remote_import_walks_unexposed_parents(tmp_path):
    entry = write_import_fixture(tmp_path / "leaf", {"leaf.py": "VALUE = 7"}, {"./one/two": "leaf"}, name="leaf")
    client = write_import_fixture(
        tmp_path / "client",
        {"widget.py": "import json.one.two\nimport json.one.two as leaf\nVALUE = json.one.two.VALUE\nSAME = leaf is json.one.two"},
        {"./widget": "widget"},
        name="client",
        remotes=[ManifestRemote("leaf", str(entry), alias="json")],
    )
    host = create_instance({"name": "host", "remotes": [Remote("client", str(client))]})
    widget = host.load_remote("client/widget")
    assert widget.VALUE == 7 and widget.SAME


@pytest.mark.parametrize("over_http", [False, True])
def test_remote_entry_is_resolved_relative_to_its_manifest(tmp_path, over_http):
    write_import_fixture(tmp_path / "dependency", {"leaf.py": "VALUE = 7"}, {"./leaf": "leaf"}, name="dependency")
    entry = write_import_fixture(
        tmp_path / "client",
        {"widget.py": "from dependency.leaf import VALUE"},
        {"./widget": "widget"},
        name="client",
        remotes=[ManifestRemote("dependency", "../dependency/mf-manifest.json")],
    )
    server = None
    try:
        if over_http:
            server, base = serve_in_thread(tmp_path)
            location = base + entry.relative_to(tmp_path).as_posix()
        else:
            location = str(entry)
        host = create_instance({"name": "host", "remotes": [Remote("client", location)]})
        assert host.load_remote("client/widget").VALUE == 7
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()


def test_qualified_dotted_import_traverses_the_root_package(world):
    _, widgets, _ = world
    widget = widgets["A"]
    namespace = {}
    exec(f"import {widget.__name__}\nresult = {widget.__name__}", namespace)
    assert namespace["result"] is widget


def test_local_star_import_loads_a_submodule_listed_in_all(tmp_path):
    entry = write_import_fixture(
        tmp_path / "stars",
        {
            "widget.py": "from pkg import *\nVALUE = leaf.VALUE",
            "pkg/__init__.py": "__all__ = ['leaf']",
            "pkg/leaf.py": "VALUE = 7",
        },
        {"./widget": "widget"},
        name="stars",
    )
    host = create_instance({"name": "host", "remotes": [Remote("stars", str(entry))]})
    assert host.load_remote("stars/widget").VALUE == 7


@pytest.fixture
def import_events(monkeypatch):
    sync = types.ModuleType("mf_test_import_events")
    sync.started = threading.Event()
    sync.finish = threading.Event()
    monkeypatch.setitem(sys.modules, sync.__name__, sync)
    yield sync
    sync.finish.set()


def test_a_second_thread_waits_for_a_module_still_executing(tmp_path, import_events):
    entry = write_import_fixture(
        tmp_path / "atomic",
        {
            "widget.py": (
                "from dataclasses import dataclass\n"
                "from mf_test_import_events import started, finish\n"
                "started.set()\n"
                "assert finish.wait(10)\n"
                "@dataclass\n"
                "class Result:\n"
                "    value: 'int' = 7\n"
            ),
            "peer.py": "def through_the_container():\n    import widget\n    return widget\n",
        },
        {"./widget": "widget", "./peer": "peer"},
        name="atomic",
    )
    host = create_instance({"name": "host", "remotes": [Remote("atomic", str(entry))]})
    peer = host.load_remote("atomic/peer")
    name = peer.__name__.rpartition(".")[0] + ".widget"

    running = spawn(lambda: host.load_remote("atomic/widget"))
    assert import_events.started.wait(5)
    waiters = [
        spawn(lambda: importlib.import_module(name)),
        spawn(peer.through_the_container),
        spawn(lambda: host.load_remote("atomic/widget")),
    ]
    time.sleep(0.2)
    assert not any(waiter.done() for waiter in waiters)

    import_events.finish.set()
    widget = running.result(timeout=5)
    assert widget.Result().value == 7
    assert [waiter.result(timeout=5) for waiter in waiters] == [widget] * 3


def test_a_module_body_can_wait_for_a_thread_that_imports_federated_code(tmp_path):
    entry = write_import_fixture(
        tmp_path / "threaded",
        {
            "widget.py": (
                "import threading\n"
                "seen = []\n"
                "def work():\n"
                "    import leaf\n"
                "    seen.append(leaf.VALUE)\n"
                "worker = threading.Thread(target=work, daemon=True)\n"
                "worker.start()\n"
                "worker.join(5)\n"
                "FINISHED = not worker.is_alive()\n"
            ),
            "leaf.py": "VALUE = 7\n",
        },
        {"./widget": "widget"},
        name="threaded",
    )
    host = create_instance({"name": "host", "remotes": [Remote("threaded", str(entry))]})
    widget = spawn(lambda: host.load_remote("threaded/widget")).result(timeout=10)
    assert widget.FINISHED and widget.seen == [7]


def test_circular_imports_inside_a_container(tmp_path):
    entry = write_import_fixture(
        tmp_path / "cycle",
        {"one.py": "A = 1\nimport two\nTOTAL = A + two.B\n", "two.py": "from one import A\nB = A + 1\n"},
        {"./one": "one"},
        name="cycle",
    )
    host = create_instance({"name": "host", "remotes": [Remote("cycle", str(entry))]})
    assert host.load_remote("cycle/one").TOTAL == 3


def test_a_failed_module_leaves_no_trace_and_can_be_retried(tmp_path):
    root = tmp_path / "flaky"
    entry = write_import_fixture(
        root,
        {
            "widget.py": "def load():\n    import pkg.broken\n    return pkg.broken.VALUE\n",
            "pkg/__init__.py": "",
            "pkg/broken.py": "PARTIAL = True\nraise RuntimeError('first attempt')\n",
        },
        {"./widget": "widget"},
        name="flaky",
    )
    host = create_instance({"name": "host", "remotes": [Remote("flaky", str(entry))]})
    widget = host.load_remote("flaky/widget")
    prefix = widget.__name__.rpartition(".")[0]

    with pytest.raises(RuntimeError, match="first attempt"):
        widget.load()
    assert f"{prefix}.pkg.broken" not in sys.modules
    assert not hasattr(sys.modules[f"{prefix}.pkg"], "broken")

    (root / "pkg" / "broken.py").write_text("VALUE = 'recovered'\n")
    assert widget.load() == "recovered"


def test_a_scope_released_while_a_module_executes_fails_that_import(tmp_path, import_events):
    entry = write_import_fixture(
        tmp_path / "swapped",
        {"widget.py": "from mf_test_import_events import started, finish\nstarted.set()\nassert finish.wait(10)\n"},
        {"./widget": "widget"},
        name="swapped",
    )
    host = create_instance({"name": "host", "remotes": [Remote("swapped", str(entry))]})
    factory = host.load_remote("swapped/widget", load_factory=False)
    prefix = host.module_cache["swapped"].remote_entry_exports.scope.prefix

    running = spawn(factory)
    assert import_events.started.wait(5)
    host.register_remotes([Remote("swapped", StaticContainer({}), type="module")], force=True)
    import_events.finish.set()
    with pytest.raises(ImportError, match="released"):
        running.result(timeout=5)
    assert not any(name == prefix or name.startswith(prefix + ".") for name in sys.modules)


IMPORTLIB_USER = """
import importlib
import importlib.util
import importlib.metadata as metadata
from importlib import import_module, machinery

def owned():
    return importlib.import_module('leaf').VALUE, import_module('pkg.deep').VALUE

def relative():
    return import_module('.leaf', __package__).VALUE, import_module('..leaf', __package__ + '.pkg').VALUE

def relative_without_a_package():
    return import_module('.leaf')

def remote():
    return import_module('dep.leaf').VALUE, importlib.import_module('dep').leaf.VALUE

def shared():
    import mathutil
    return import_module('mathutil') is mathutil, mathutil.PROVIDER

def real():
    import json
    return import_module('json') is json, import_module('json.decoder') is json.decoder

def same_module_as_the_import_statement():
    import leaf, pkg.deep
    return import_module('leaf') is leaf and import_module('pkg.deep') is pkg.deep

def rest_of_importlib():
    spec = importlib.util.find_spec('json')
    importlib.invalidate_caches()
    return (
        isinstance(spec, machinery.ModuleSpec),
        callable(metadata.version),
        importlib.import_module('importlib') is importlib,
        importlib.__name__,
        importlib.__import__('leaf').VALUE,
    )
"""


@pytest.fixture
def importlib_user(tmp_path):
    dep = write_import_fixture(tmp_path / "dep", {"leaf.py": "VALUE = 'dep-leaf'"}, {"./leaf": "leaf"}, name="dep")
    entry = write_import_fixture(
        tmp_path / "user",
        {
            "widget.py": IMPORTLIB_USER,
            "leaf.py": "VALUE = 'own-leaf'",
            "pkg/__init__.py": "",
            "pkg/deep.py": "VALUE = 'own-deep'",
            "mathutil.py": "PROVIDER = 'user'",
        },
        {"./widget": "widget"},
        name="user",
        remotes=[ManifestRemote("dep", str(dep))],
        shared=[ManifestShared("mathutil", "1.0.0", "bundled", singleton=True, required_version="^1.0.0")],
    )
    leaf = types.ModuleType("leaf")
    leaf.VALUE = "HOST-leaf"
    sys.modules["leaf"] = leaf
    host_math = types.ModuleType("mathutil")
    host_math.PROVIDER = "HOST"
    host = create_instance(
        {
            "name": "host",
            "remotes": [Remote("user", str(entry))],
            "shared": {"mathutil": Shared(version="1.1.0", lib=lambda: host_math)},
        }
    )
    yield host.load_remote("user/widget")
    del sys.modules["leaf"]


def test_import_module_resolves_owned_modules(importlib_user):
    assert importlib_user.owned() == ("own-leaf", "own-deep")
    assert importlib_user.same_module_as_the_import_statement()


def test_import_module_resolves_relative_names_against_the_package(importlib_user):
    assert importlib_user.relative() == ("own-leaf", "own-leaf")
    with pytest.raises(TypeError):
        importlib_user.relative_without_a_package()


def test_import_module_resolves_remote_names(importlib_user):
    assert importlib_user.remote() == ("dep-leaf", "dep-leaf")


def test_import_module_resolves_shared_packages(importlib_user):
    assert importlib_user.shared() == (True, "HOST")


def test_import_module_falls_back_to_the_real_import_system(importlib_user):
    assert importlib_user.real() == (True, True)


def test_the_rest_of_importlib_keeps_working_in_a_container(importlib_user):
    assert importlib_user.rest_of_importlib() == (True, True, True, "importlib", "own-leaf")
    assert sys.modules["importlib"] is importlib


def test_a_scope_imports_owned_modules_before_its_instance_has_any_options(tmp_path):
    (tmp_path / "plugin.py").write_text("import helper\nVALUE = helper.VALUE + 1\n")
    (tmp_path / "helper.py").write_text("VALUE = 6\n")
    owned = {name: OwnedModule(name, f"{name}.py", False) for name in ("plugin", "helper")}
    bare = ModuleFederation({"name": "bare"})
    scope = ContainerScope(
        "bare", owned, lambda file: ((tmp_path / file).read_text(), str(tmp_path / file)), bare, set(), lambda name: None
    )
    try:
        assert scope.require("plugin").VALUE == 7
        bare.init_options({"name": "bare", "remotes": [Remote("late", StaticContainer({"./value": lambda: 9}), type="module")]})
        namespace = {"__builtins__": scope.builtins}
        exec("from late import value", namespace)
        assert namespace["value"] == 9
    finally:
        scope.dispose()


def test_release_drops_source_lines_only_after_the_last_scope_using_that_origin(tmp_path):
    entry = write_import_fixture(
        tmp_path / "source",
        {"widget.py": "VALUE = 7\n"},
        {"./widget": "widget"},
        name="source",
    )
    first, second = (
        create_instance({"name": alias, "remotes": [Remote(alias, str(entry))]})
        for alias in ("first", "second")
    )
    one = first.load_remote("first/widget")
    two = second.load_remote("second/widget")
    assert one is not two and one.__file__ == two.__file__
    assert linecache.getline(one.__file__, 1) == "VALUE = 7\n"

    first.register_remotes([Remote("first", str(entry))], force=True)
    assert linecache.getline(two.__file__, 1) == "VALUE = 7\n"
    second.register_remotes([Remote("second", str(entry))], force=True)
    assert two.__file__ not in linecache.cache


def test_released_qualified_names_are_never_reassigned(tmp_path):
    entry = write_import_fixture(tmp_path / "source", {"widget.py": "class Model: pass"}, {"./widget": "widget"}, name="class")
    host = create_instance({"name": "host", "remotes": [Remote("remote", str(entry))]})
    old = host.load_remote("remote/widget")
    old_value = pickle.dumps(old.Model())
    namespace = {}
    exec(f"import {old.__name__}\nresult = {old.__name__}", namespace)
    assert namespace["result"] is old

    host.register_remotes([Remote("remote", str(entry))], force=True)
    new = host.load_remote("remote/widget")
    assert new.__name__ != old.__name__
    with pytest.raises(ImportError):
        pickle.loads(old_value)

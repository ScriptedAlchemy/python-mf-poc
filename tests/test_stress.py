"""Threads load overlapping remotes, shared packages and qualified names in different orders.

Three containers on disk form a ring: ``alpha`` imports ``beta`` and ``beta``
imports ``gamma`` while their modules execute, and ``gamma`` imports ``alpha``
from a function called later. ``alpha`` and ``beta`` both bundle the singleton
``stresslib``. All three share the installed package ``mf_stress_installed``.
Every module body sleeps, so loads overlap.

Each round starts cold and releases its threads together. A thread that is
still blocked at the timeout fails the test. Every module a thread receives
must be complete, each module body must have run once, and each singleton must
be one object.
"""

import importlib
import json
import random
import shutil
import sys
import threading
import types
from collections import Counter

import pytest

from module_federation import LoadShareExtraOptions, Remote, create_instance
from module_federation.container import Manifest, ManifestRemote, ManifestShared, OwnedModule
from support import in_threads

ROUNDS = 8
THREADS = 8
TIMEOUT = 60
RING = {"alpha": "beta", "beta": "gamma", "gamma": "alpha"}
INSTALLED = "mf_stress_installed"
ANY_VERSION = LoadShareExtraOptions(custom_share_info={"scope": ["default"], "share_config": {"required_version": False}})

RECORD = "import time\nimport mf_stress_events\nmf_stress_events.executed.append(__name__)\ntime.sleep({pause})\n"


def container_files(name):
    downstream = RING[name]
    entry = [
        "import theme",
        "import pkg.sub",
        "import stresslib",
        f"import {INSTALLED} as installed",
        *([f"from {downstream} import entry as downstream"] if name != "gamma" else []),
        "def later():",
        "    import lazy",
        *([f"    from {downstream} import entry as upstream", "    assert upstream.DONE"] if name == "gamma" else []),
        "    return lazy",
        "DONE = True",
        "",
    ]
    files = {
        "theme.py": f"NAME = '{name}-theme'\nDONE = True\n",
        "lazy.py": f"NAME = '{name}-lazy'\nDONE = True\n",
        "pkg/__init__.py": "from . import sub\nDONE = True\n",
        "pkg/sub.py": "import theme\nVALUE = theme.NAME\nDONE = True\n",
        "entry.py": "\n".join(entry),
    }
    if name != "gamma":
        files["stresslib.py"] = "TOKEN = object()\nDONE = True\n"
    return {file: RECORD.format(pause=0.003) + source for file, source in files.items()}


def write_container(root, name):
    files = container_files(name)
    modules = {}
    for file, source in files.items():
        path = root / name / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
        dotted = file.removesuffix(".py").replace("/", ".")
        package = dotted.endswith(".__init__")
        dotted = dotted.removesuffix(".__init__")
        modules[dotted] = OwnedModule(dotted, file, package)
    manifest = Manifest(
        id=name,
        name=name,
        version="1.0.0",
        share_strategy="version-first",
        share_scope="default",
        exposes={"./entry": "entry", "./theme": "theme"},
        shared=[
            ManifestShared("stresslib", "1.0.0", "bundled" if name != "gamma" else False, singleton=True, required_version="^1.0.0"),
            ManifestShared(INSTALLED, "1.2.3", "installed", singleton=True),
        ],
        remotes=[ManifestRemote(RING[name], f"../{RING[name]}/mf-manifest.json")],
        modules=modules,
    )
    (root / name / "mf-manifest.json").write_text(json.dumps(manifest.to_json()))


@pytest.fixture
def stress_world(tmp_path, monkeypatch):
    events = types.ModuleType("mf_stress_events")
    events.executed = []
    monkeypatch.setitem(sys.modules, events.__name__, events)

    site = tmp_path / "site"
    (site / f"{INSTALLED}-1.2.3.dist-info").mkdir(parents=True)
    (site / f"{INSTALLED}-1.2.3.dist-info" / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {INSTALLED}\nVersion: 1.2.3\n")
    (site / f"{INSTALLED}-1.2.3.dist-info" / "top_level.txt").write_text(f"{INSTALLED}\n")
    (site / f"{INSTALLED}.py").write_text(RECORD.format(pause=0.01) + "TOKEN = object()\nDONE = True\n")
    monkeypatch.syspath_prepend(str(site))
    importlib.invalidate_caches()

    template = tmp_path / "template"
    for name in RING:
        write_container(template, name)
    yield events, template
    sys.modules.pop(INSTALLED, None)


def operations(host, rng):
    def remote(name):
        entry = host.load_remote(f"{name}/entry")
        return [entry, entry.theme, entry.pkg, entry.pkg.sub, entry.stresslib, entry.installed]

    def qualified(name):
        prefix = host.load_remote(f"{name}/theme").__name__.rpartition(".")[0]
        return [importlib.import_module(f"{prefix}.{local}") for local in ("pkg.sub", "entry", "pkg")]

    def later(name):
        return [host.load_remote(f"{name}/entry").later()]

    def share(package):
        factory = host.load_share(package, ANY_VERSION)
        return [factory()] if factory is not False else []

    ops = [(kind, name) for kind in (remote, qualified, later) for name in RING]
    ops += [(share, "stresslib"), (share, INSTALLED)]
    rng.shuffle(ops)
    return ops


def test_threads_loading_overlapping_remotes_shares_and_qualified_names(stress_world, tmp_path):
    events, template = stress_world
    for round_number in range(ROUNDS):
        events.executed.clear()
        sys.modules.pop(INSTALLED, None)
        root = tmp_path / f"round-{round_number}"
        shutil.copytree(template, root)
        orders = [list(RING), list(reversed(RING))]
        hosts = [
            create_instance(
                {
                    "name": f"host-{round_number}-{index}",
                    "remotes": [Remote(name, str(root / name / "mf-manifest.json")) for name in order],
                }
            )
            for index, order in enumerate(orders)
        ]
        start = threading.Barrier(THREADS)

        def worker(index):
            ops = operations(hosts[index % len(hosts)], random.Random(round_number * 100 + index))
            start.wait(TIMEOUT)
            seen = []
            for op, argument in ops:
                modules = op(argument)
                incomplete = [module.__name__ for module in modules if not getattr(module, "DONE", False)]
                assert incomplete == [], f"{op.__name__}({argument}) returned modules still executing"
                seen += modules
            return seen

        outcomes = in_threads(*(lambda index=index: worker(index) for index in range(THREADS)), timeout=TIMEOUT)
        failures = [value for kind, value in outcomes if kind == "error"]
        assert failures == [], f"round {round_number}"

        seen = [module for _, modules in outcomes for module in modules]
        for singleton in ("stresslib", INSTALLED):
            copies = {id(module): module.__name__ for module in seen if module.__name__.rpartition(".")[2] == singleton}
            assert len(copies) == 1, f"round {round_number}: {singleton} exists as {sorted(copies.values())}"
        runs = Counter(events.executed)
        assert [name for name, count in runs.items() if count != 1] == [], f"round {round_number}"
        assert sum(name.endswith(".entry") for name in runs) == len(RING)
        assert sum(name.rpartition(".")[2] == "stresslib" for name in runs) == 1

        for host in hosts:
            for name in RING:
                host.remote_handler.remove_remote(Remote(name))
        assert not any(name.startswith("__mf__.") and name.count(".") > 1 for name in sys.modules), f"round {round_number}"

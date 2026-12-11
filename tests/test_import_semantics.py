"""Ordinary Python import behavior through shared and remote namespaces."""

import sys
from threading import Event
from types import ModuleType

import pytest

from module_federation import Remote, create_instance
from module_federation.container import ManifestRemote, ManifestShared
from support import StaticContainer, spawn, write_import_fixture


def shared_consumer(tmp_path, source, *, broken=False):
    provider = write_import_fixture(
        tmp_path / "provider",
        {
            "dependency/__init__.py": "__all__ = ['child']\n",
            "dependency/child.py": "import mf_missing_nested_dependency\n" if broken else "VALUE = 7\n",
        },
        {"./package": "dependency"},
        name="provider",
        shared=[ManifestShared("dependency", "1.0.0", "bundled")],
    )
    consumer = write_import_fixture(
        tmp_path / "consumer",
        {"widget.py": source},
        {"./widget": "widget"},
        name="consumer",
        remotes=[ManifestRemote("provider", str(provider))],
        shared=[ManifestShared("dependency", "1.0.0", False)],
    )
    return create_instance({"name": "host", "remotes": [Remote("consumer", str(consumer))]})


def test_shared_star_import_loads_submodules_named_in_all(tmp_path):
    host = shared_consumer(tmp_path, "from dependency import *\nVALUE = child.VALUE\n")
    assert host.load_remote("consumer/widget").VALUE == 7
    assert "dependency" not in sys.modules


@pytest.mark.parametrize("statement", ["from dependency import child", "from dependency import *"])
def test_shared_from_import_preserves_missing_transitive_dependency(tmp_path, statement):
    host = shared_consumer(tmp_path, statement + "\n", broken=True)
    with pytest.raises(ModuleNotFoundError) as error:
        host.load_remote("consumer/widget")
    assert error.value.name == "mf_missing_nested_dependency"


def test_shared_from_import_still_reports_a_missing_attribute(tmp_path):
    host = shared_consumer(tmp_path, "from dependency import missing_attribute\n")
    with pytest.raises(ImportError, match="cannot import name 'missing_attribute'"):
        host.load_remote("consumer/widget")


def test_shared_from_import_preserves_an_explicitly_blocked_module(tmp_path, monkeypatch):
    host = shared_consumer(tmp_path, "import dependency\ndef load():\n    from dependency import child\n    return child\n")
    widget = host.load_remote("consumer/widget")
    name = f"{widget.dependency.__name__}.child"
    monkeypatch.setitem(sys.modules, name, None)
    with pytest.raises(ModuleNotFoundError) as error:
        widget.load()
    assert error.value.name == name


@pytest.mark.parametrize("alias", [None, "catalog"])
@pytest.mark.parametrize("replacement", ["force", "raw"])
def test_new_remote_imports_follow_replacement(tmp_path, alias, replacement):
    request = alias or "dep"
    def build(value):
        return str(write_import_fixture(
            tmp_path / "dep",
            {"widget.py": f"VALUE = {value!r}\n"},
            {"./widget": "widget"},
            name="dep",
        ))

    entry = build("old")
    client = write_import_fixture(
        tmp_path / "client",
        {"client.py": (
            f"import {request}.widget\n"
            "def load():\n"
            f"    from {request} import widget\n"
            "    return widget\n"
            "def namespace():\n"
            f"    import {request}\n"
            f"    return {request}\n"
        )},
        {"./client": "client"},
        name="client",
        remotes=[ManifestRemote("dep", entry, alias=alias)],
    )
    host = create_instance({"name": "host", "remotes": [Remote("client", str(client))]})
    module = host.load_remote("client/client")
    old = module.load()
    assert old.VALUE == "old"
    namespace = module.namespace()
    assert module.namespace() is namespace
    container = host.module_cache["client"].remote_entry_exports
    registration = container.instance.options.remotes[0]
    if replacement == "force":
        build("new")
        container.instance.register_remotes([registration], force=True)
    else:
        new = ModuleType("replacement_widget")
        new.VALUE = "new"
        container.instance.init_raw_container("dep", entry, StaticContainer({"./widget": lambda: new}))
    assert module.load().VALUE == "new"
    assert old.VALUE == "old"
    assert module.namespace() is not namespace
    assert module.namespace() is module.namespace()


def test_import_finishing_after_replacement_cannot_cache_an_old_expose(tmp_path):
    entry = write_import_fixture(tmp_path / "dep", {"widget.py": "VALUE = 'old'\n"}, {"./widget": "widget"}, name="dep")
    client = write_import_fixture(
        tmp_path / "client",
        {"client.py": "def load():\n    import dep.widget\n    return dep.widget\n"},
        {"./client": "client"},
        name="client",
        remotes=[ManifestRemote("dep", str(entry))],
    )
    host = create_instance({"name": "host", "remotes": [Remote("client", str(client))]})
    module = host.load_remote("client/client")
    container = host.module_cache["client"].remote_entry_exports
    loaded, resume = Event(), Event()

    def pause_old_load(args):
        if args["expose_module"].VALUE == "old":
            loaded.set()
            assert resume.wait(5)

    container.instance.register_plugins([{"name": "pause-old-import", "on_load": pause_old_load}])
    running = spawn(module.load)
    try:
        assert loaded.wait(5)
        new = ModuleType("replacement_widget")
        new.VALUE = "new"
        container.instance.register_remotes([Remote("dep", StaticContainer({"./widget": lambda: new}), type="module")], force=True)
    finally:
        resume.set()
    assert running.result(5) is new
    assert module.load() is new

import sys
from threading import Event
from types import ModuleType

from module_federation import Remote, ShareArgs, create_instance
from module_federation.container import ManifestRemote, ManifestShared
from module_federation.plugins import retry
from support import StaticContainer, spawn, write_import_fixture


def test_manifest_singletons_follow_shared_scope_through_nested_remotes(tmp_path):
    child = str(write_import_fixture(
        tmp_path / "child",
        {"widget.py": "import dependency\n"},
        {"./widget": "widget"},
        name="child",
        shared=[ManifestShared("dependency", "1.0.0", False, singleton=True)],
    ))
    parent = str(write_import_fixture(
        tmp_path / "parent",
        {"widget.py": "from child import widget\n"},
        {"./widget": "widget"},
        name="parent",
        remotes=[ManifestRemote("child", child)],
    ))

    def host(name):
        provider = ModuleType(f"{name}_dependency")
        federation = create_instance({
            "name": name,
            "remotes": [Remote("child", child), Remote("parent", parent)],
            "shared": {"dependency": ShareArgs(version="1.0.0", lib=lambda: provider)},
        })
        assert federation.load_share("dependency")() is provider
        return federation, provider

    first, left = host("first")
    second, right = host("second")
    left_widget = first.load_remote("parent/widget").widget
    right_widget = second.load_remote("parent/widget").widget
    assert first.load_remote("child/widget") is left_widget
    assert second.load_remote("child/widget") is right_widget
    assert left_widget.dependency is left
    assert right_widget.dependency is right
    assert left_widget is not right_widget

    first.register_remotes([Remote("child", StaticContainer({}), type="module")], force=True)
    assert first.load_remote("parent/widget").widget is left_widget
    assert left_widget.__name__ in sys.modules
    first.register_remotes([Remote("parent", StaticContainer({}), type="module")], force=True)
    assert left_widget.__name__ not in sys.modules
    assert sys.modules[right_widget.__name__] is second.load_remote("child/widget")
    second.register_remotes([Remote("child", StaticContainer({}), type="module")], force=True)
    second.register_remotes([Remote("parent", StaticContainer({}), type="module")], force=True)
    assert right_widget.__name__ not in sys.modules


def test_force_reloads_a_fallback_entry_shared_by_multiple_addresses(tmp_path):
    primary = str(tmp_path / "missing.json")

    def build(marker):
        return str(write_import_fixture(
            tmp_path / "fallback", {"widget.py": f"value = {marker!r}\n"}, {"./widget": "widget"}, name="app",
        ))

    fallback = build("old")
    host = create_instance({
        "name": "through-retry",
        "remotes": [Remote("app", primary)],
        "plugins": [retry({"fallback_entry": fallback, "retry_delay": 0})],
    })
    peer = create_instance({"name": "direct", "remotes": [Remote("app", fallback)]})
    old = host.load_remote("app/widget")
    assert old.value == "old"
    assert peer.load_remote("app/widget") is old

    build("new")
    host.register_remotes([Remote("app", primary)], force=True)
    current = host.load_remote("app/widget")
    assert current.value == "new"
    assert peer.load_remote("app/widget") is old

    peer.register_remotes([Remote("app", StaticContainer({}), type="module")], force=True)
    assert old.__name__ not in sys.modules
    fresh = create_instance({"name": "fresh", "remotes": [Remote("app", fallback)]})
    assert fresh.load_remote("app/widget") is current

    host.register_remotes([Remote("app", StaticContainer({}), type="module")], force=True)
    fresh.register_remotes([Remote("app", StaticContainer({}), type="module")], force=True)
    assert current.__name__ not in sys.modules


def test_force_does_not_join_an_in_flight_fallback_for_the_previous_registration(tmp_path, monkeypatch):
    from module_federation.container import container as loader

    primary = str(tmp_path / "missing.json")

    def build(value):
        return str(write_import_fixture(
            tmp_path / "fallback", {"widget.py": f"value = {value!r}\n"}, {"./widget": "widget"}, name="app",
        ))

    fallback = build("old")
    read, release = Event(), Event()
    load_sources = loader.load_sources

    def pause_after_read(location, *args, **kwargs):
        result = load_sources(location, *args, **kwargs)
        if location == fallback and not read.is_set():
            read.set()
            assert release.wait(10)
        return result

    monkeypatch.setattr(loader, "load_sources", pause_after_read)
    host = create_instance({
        "name": "host",
        "remotes": [Remote("app", primary)],
        "plugins": [retry({"fallback_entry": fallback, "retry_delay": 0})],
    })
    old = spawn(lambda: host.load_remote("app/widget"))
    try:
        assert read.wait(5)
        build("new")
        host.register_remotes([Remote("app", primary)], force=True)
        current = spawn(lambda: host.load_remote("app/widget"))
        assert current.result(5).value == "new"
    finally:
        release.set()
    assert old.result(5).value == "old"
    assert host.load_remote("app/widget") is current.result(5)

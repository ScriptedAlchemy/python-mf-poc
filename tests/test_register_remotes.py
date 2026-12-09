"""Port of runtime-core __tests__/register-remotes.spec.ts, plus removeRemote's share-scope cleanup."""

import importlib
import pickle
import sys
from threading import Event

import pytest

from module_federation import FederationError, LoadShareExtraOptions, ModuleFederation, Remote, ShareArgs, create_instance
from module_federation.container.manifest import ManifestRemote, ManifestShared
from support import InstanceContainer, StaticContainer, spawn, write_import_fixture

ENTRY1 = StaticContainer({"./say": lambda: (lambda: "hello app1 entry1")})
ENTRY2 = StaticContainer({"./say": lambda: (lambda: "hello app1 entry2")})
APP2 = StaticContainer({"./say": lambda: (lambda: "hello app2")})


def instance(*remotes):
    return ModuleFederation({"name": "@federation/instance", "version": "1.0.1", "remotes": list(remotes)})


def test_registers_new_remotes_and_loads_them():
    fm = instance(Remote(name="@register-remotes/app1", entry=ENTRY1, type="module"))
    assert fm.load_remote("@register-remotes/app1/say")() == "hello app1 entry1"
    fm.register_remotes([Remote(name="@register-remotes/app2", entry=APP2, type="module")])
    assert fm.load_remote("@register-remotes/app2/say")() == "hello app2"


def test_does_not_replace_a_registered_remote_by_default():
    fm = instance(Remote(name="@register-remotes/app1", entry=ENTRY1, type="module"))
    fm.register_remotes([Remote(name="@register-remotes/app1", entry=ENTRY2, type="module")])
    assert fm.load_remote("@register-remotes/app1/say")() == "hello app1 entry1"


def test_force_replaces_a_loaded_remote():
    fm = instance(Remote(name="@register-remotes/app1", entry=ENTRY1, type="module"))
    assert fm.load_remote("@register-remotes/app1/say")() == "hello app1 entry1"
    fm.register_remotes([Remote(name="@register-remotes/app1", entry=ENTRY2, type="module")], force=True)
    assert fm.load_remote("@register-remotes/app1/say")() == "hello app1 entry2"


def test_load_paused_after_matching_cannot_cache_a_replaced_remote():
    matched, resume = Event(), Event()
    original = Remote("app", ENTRY1, type="module")

    def after_resolve(args):
        if args["remote"] is original:
            matched.set()
            assert resume.wait(5)

    host = ModuleFederation({
        "name": "host", "remotes": [original],
        "plugins": [{"name": "pause-old-match", "after_resolve": after_resolve}],
    })
    old_load = spawn(lambda: host.load_remote("app/say")())
    try:
        assert matched.wait(5)
        host.register_remotes([Remote("app", ENTRY2, type="module")], force=True)
    finally:
        resume.set()
    assert old_load.result(timeout=5) == "hello app1 entry2"
    assert host.load_remote("app/say")() == "hello app1 entry2"


def test_old_load_finishing_after_force_does_not_restore_the_old_alias():
    loaded, resume = Event(), Event()

    def on_load(args):
        if args["remote"].alias == "previous":
            loaded.set()
            assert resume.wait(5)

    host = ModuleFederation({
        "name": "host", "remotes": [Remote("app", ENTRY1, alias="previous", type="module")],
        "plugins": [{"name": "pause-old-load", "on_load": on_load}],
    })
    old_load = spawn(lambda: host.load_remote("previous/say")())
    try:
        assert loaded.wait(5)
        host.register_remotes([Remote("app", ENTRY2, alias="current", type="module")], force=True)
        assert host.load_remote("current/say")() == "hello app1 entry2"
    finally:
        resume.set()

    assert old_load.result(timeout=5) == "hello app1 entry1"
    assert "previous/say" not in host.remote_handler.id_to_remote_map
    with pytest.raises(FederationError, match="RUNTIME-004"):
        host.load_remote("previous/say")


def test_force_rejects_a_conflicting_alias_without_removing_the_loaded_remote():
    original = Remote("app", ENTRY1, alias="previous", type="module")
    host = instance(original, Remote("other/app", APP2, type="module"))
    assert host.load_remote("previous/say")() == "hello app1 entry1"
    loaded = host.module_cache["app"]

    with pytest.raises(FederationError, match="alias other of remote app"):
        host.register_remotes([Remote("app", ENTRY2, alias="other", type="module")], force=True)

    assert host.options.remotes[0] is original
    assert host.module_cache["app"] is loaded
    assert host.load_remote("previous/say")() == "hello app1 entry1"
    host.register_remotes([Remote("app", ENTRY2, alias="previous", type="module")], force=True)
    assert host.load_remote("previous/say")() == "hello app1 entry2"


def test_force_with_the_same_entry_loads_the_entry_again():
    loads = []

    class Loader:
        name = "count-entry-loads"

        def load_entry(self, args):
            loads.append(args["remote_info"].entry)
            return [ENTRY1, ENTRY2][len(loads) - 1]

    url = "http://localhost:1111/register-remotes/manifest/mf-manifest.json"
    fm = ModuleFederation({"name": "@federation/instance", "remotes": [Remote(name="@register-remotes/manifest", entry=url)], "plugins": [Loader()]})
    assert fm.load_remote("@register-remotes/manifest/say")() == "hello app1 entry1"
    fm.register_remotes([Remote(name="@register-remotes/manifest", entry=url)], force=True)
    assert fm.load_remote("@register-remotes/manifest/say")() == "hello app1 entry2"
    assert loads == [url, url]


def test_force_removes_the_old_remotes_unused_shares_and_keeps_used_ones():
    host = create_instance({"name": "host", "share_strategy": "version-first"})
    remote = create_instance(
        {
            "name": "app1",
            "shared": {
                "used": ShareArgs(version="9.0.0", get=lambda: lambda: "used@9"),
                "unused": ShareArgs(version="9.0.0", get=lambda: lambda: "unused@9"),
            },
        }
    )
    container = InstanceContainer(remote, {"./say": lambda: (lambda: "hi")})
    host.register_remotes([Remote(name="app1", entry=container, type="module")])
    host.load_remote("app1/say")
    scope = host.share_scope_map["default"]
    assert set(scope) == {"used", "unused"}
    host.load_share("used", LoadShareExtraOptions(custom_share_info={"scope": ["default"], "share_config": {"required_version": False}}))
    assert scope["used"]["9.0.0"].loaded

    disposed = []
    container.dispose = lambda: disposed.append(True)
    host.register_remotes([Remote(name="app1", entry=StaticContainer({}), type="module")], force=True)
    assert "unused" not in scope
    assert "used" in scope
    assert "app1" not in host.module_cache
    assert disposed == []


def _raw_container(remote, name):
    class Container:
        def init(self, share_scope, init_scope=None, opts=None):
            remote.init_options({"name": remote.options.name, "remotes": []})
            remote.init_share_scope_map("default", share_scope, getattr(opts, "share_scope_map", None) or {})
            remote.initialize_sharing("default", init_scope=init_scope, strategy=remote.options.share_strategy)

        def get(self, expose):
            return lambda: {"marker": f"{name}:{expose}"}

    return Container()


@pytest.mark.parametrize("strategy", ["version-first", "loaded-first"])
def test_an_empty_host_scope_is_shared_by_reference_not_replaced(strategy):
    # Held-out oracle s265: an existing but empty host scope must not be swapped for a new dict.
    zhost = ModuleFederation({"name": "zhost", "share_strategy": strategy})
    r1 = ModuleFederation({"name": "r1", "shared": {"lib": ShareArgs(version="2.0.0", get=lambda: lambda: "r1/lib@2.0.0")}})
    r2 = ModuleFederation({"name": "r2"})
    for name, inst in (("r1", r1), ("r2", r2)):
        url = f"http://oracle/{name}/remoteEntry.js"
        zhost.register_remotes([Remote(name=name, entry=url)])
        zhost.init_raw_container(name, url, _raw_container(inst, name))

    assert zhost.load_remote("r2/thing") == {"marker": "r2:./thing"}
    assert r1.load_share("lib")() == "r1/lib@2.0.0"
    assert zhost.load_remote("r1/thing") == {"marker": "r1:./thing"}

    scope = zhost.share_scope_map["default"]
    assert r1.share_scope_map["default"] is scope
    assert r2.share_scope_map["default"] is scope
    assert "2.0.0" in scope["lib"]


def manifest_remote(root, marker, *, shared=False, remotes=(), name="app", widget=None):
    default = "class Model: pass\ndef later():\n    import private_dependency\n    return private_dependency.VALUE\n"
    entry = write_import_fixture(
        root,
        {"widget.py": widget or default, "private_dependency.py": f"VALUE = {marker!r}\n", "bundle.py": default},
        {"./widget": "widget"},
        name=name,
        remotes=remotes,
        shared=[ManifestShared("bundle", "1.0.0", "bundled")] if shared else [],
    )
    return Remote(name, str(entry))


def replace(host, entry, name="app"):
    host.register_remotes([Remote(name, entry, type="module")], force=True)


def scoped_names(module):
    return {name for name in sys.modules if name == module.__package__ or name.startswith(module.__package__ + ".")}


def bundled(host):
    return host.load_share("bundle", LoadShareExtraOptions(custom_share_info={
        "scope": ["default"], "share_config": {"required_version": False},
    }))()


def test_remote_peer_keeps_the_same_entry_until_last_removal(tmp_path):
    remote = manifest_remote(tmp_path / "first", "old")
    first, peer = (create_instance({"name": name, "remotes": [remote]}) for name in ("first", "peer"))
    widget = first.load_remote("app/widget")
    assert peer.load_remote("app/widget") is widget

    replace(first, ENTRY2)
    assert first.load_remote("app/say")() == "hello app1 entry2"
    assert peer.load_remote("app/widget") is widget
    assert widget.later() == "old"
    assert pickle.loads(pickle.dumps(widget.Model())).__class__ is widget.Model
    assert importlib.import_module(widget.__name__) is widget

    replace(peer, ENTRY2)
    assert not scoped_names(widget)


def test_force_with_the_same_entry_reloads_while_a_peer_holds_the_old_build(tmp_path):
    remote = manifest_remote(tmp_path / "app", "old")
    first, peer = (create_instance({"name": name, "remotes": [remote]}) for name in ("first", "peer"))
    widget = first.load_remote("app/widget")
    assert peer.load_remote("app/widget") is widget

    manifest_remote(tmp_path / "app", "new")
    first.register_remotes([Remote("app", remote.entry)], force=True)

    rebuilt = first.load_remote("app/widget")
    assert rebuilt is not widget
    assert rebuilt.later() == "new"
    assert peer.load_remote("app/widget") is widget
    assert widget.later() == "old"
    late = create_instance({"name": "late", "remotes": [remote]})
    assert late.load_remote("app/widget") is rebuilt


def test_nested_remote_cache_releases_its_dependencies(tmp_path):
    catalog = manifest_remote(tmp_path / "catalog", "catalog")
    checkout_root = tmp_path / "checkout"
    checkout = manifest_remote(
        checkout_root, "checkout", remotes=[ManifestRemote("app", catalog.entry)], name="checkout", widget="from app import widget\n"
    )

    shell = create_instance({"name": "shell", "remotes": [catalog, checkout]})
    pricing = shell.load_remote("app/widget")
    cart = shell.load_remote("checkout/widget")
    assert cart.widget is pricing
    replace(shell, ENTRY2)
    assert cart.widget.later() == "catalog"
    assert pickle.loads(pickle.dumps(cart.widget.Model())).__class__ is pricing.Model
    replace(shell, ENTRY2, name="checkout")
    assert not scoped_names(pricing)


def test_consumed_bundled_provider_outlives_its_last_remote_registration(tmp_path):
    remote = manifest_remote(tmp_path / "shared", "durable", shared=True)
    host = create_instance({"name": "app", "remotes": [remote]})
    host.load_remote("app/widget")
    provider = bundled(host)
    replace(host, ENTRY2)
    assert "app" not in host.module_cache
    assert bundled(host) is provider
    assert pickle.loads(pickle.dumps(provider.Model())).__class__ is provider.Model
    assert provider.later() == "durable"


def test_released_scope_cannot_resurrect_through_old_code(tmp_path):
    remote = manifest_remote(tmp_path / "unused", "released", shared=True)
    host = create_instance({"name": "host", "remotes": [remote]})
    widget = host.load_remote("app/widget")
    replace(host, ENTRY2)
    assert "bundle" not in host.share_scope_map["default"]
    assert not scoped_names(widget)
    with pytest.raises(ImportError, match="released"):
        widget.later()
    assert not scoped_names(widget)


def test_same_name_distinct_entries_keep_their_own_providers(tmp_path):
    remotes = [manifest_remote(tmp_path / label, label, shared=True) for label in ("first", "second")]
    first, second = (
        create_instance({"name": name, "remotes": [remote]})
        for name, remote in zip(("first-host", "second-host"), remotes)
    )
    first.load_remote("app/widget")
    second.load_remote("app/widget")
    replace(first, ENTRY2)
    assert "bundle" not in first.share_scope_map["default"]
    assert bundled(second).later() == "second"

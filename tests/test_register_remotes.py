"""Port of runtime-core __tests__/register-remotes.spec.ts, plus removeRemote's share-scope cleanup."""

import importlib
import json
import pickle
import sys

import pytest

from module_federation import LoadShareExtraOptions, ModuleFederation, Remote, Shared, create_instance
from module_federation.container.manifest import Manifest, ManifestRemote, ManifestShared, OwnedModule
from support import InstanceContainer, StaticContainer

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
                "used": Shared(version="9.0.0", get=lambda: lambda: "used@9"),
                "unused": Shared(version="9.0.0", get=lambda: lambda: "unused@9"),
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
    r1 = ModuleFederation({"name": "r1", "shared": {"lib": Shared(version="2.0.0", get=lambda: lambda: "r1/lib@2.0.0")}})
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


def manifest_remote(root, marker, *, shared=False, remotes=(), name="app"):
    root.mkdir()
    (root / "widget.py").write_text(
        "class Model: pass\n"
        "def later():\n"
        "    import private_dependency\n"
        "    return private_dependency.VALUE\n"
    )
    (root / "private_dependency.py").write_text(f"VALUE = {marker!r}\n")
    (root / "bundle.py").write_text((root / "widget.py").read_text())
    manifest = Manifest(
        id=f"{name}@1.0.0",
        name=name,
        version="1.0.0",
        share_strategy="version-first",
        share_scope="default",
        exposes={"./widget": "widget"},
        shared=[ManifestShared("bundle", "1.0.0", "bundled")] if shared else [],
        remotes=list(remotes),
        modules={name: OwnedModule(name, f"{name}.py", False) for name in ("widget", "private_dependency", "bundle")},
    )
    path = root / "mf-manifest.json"
    path.write_text(json.dumps(manifest.to_json()))
    return Remote(name, str(path))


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
    assert widget.later() == "old"

    (tmp_path / "app" / "private_dependency.py").write_text("VALUE = 'new'\n")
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
    checkout = manifest_remote(checkout_root, "checkout", remotes=[ManifestRemote("app", catalog.entry)], name="checkout")
    (checkout_root / "widget.py").write_text("from app import widget\n")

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

"""Port of runtime-core __tests__/register-remotes.spec.ts, plus removeRemote's share-scope cleanup."""

import pytest

from module_federation import LoadShareExtraOptions, ModuleFederation, Remote, Shared, create_instance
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
    assert disposed == [True]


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

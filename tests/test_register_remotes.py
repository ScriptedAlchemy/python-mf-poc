"""Port of runtime-core __tests__/register-remotes.spec.ts, plus removeRemote's share-scope cleanup."""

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

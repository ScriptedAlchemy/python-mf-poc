"""Port of runtime-core __tests__/plugin.spec.ts (snapshot, script and bridge hook groups are not ported)."""

from module_federation import ModuleFederation, register_global_plugins
from support import Calls


def test_apply_runs_once_when_a_plugin_has_handlers_in_several_hook_groups():
    apply = Calls()
    plugin = {
        "name": "multiple-hook-groups",
        "apply": apply,
        "before_init": lambda args: args,
        "before_request": lambda args: args,
        "before_load_share": lambda args: args,
        "fetch": lambda *args: None,
    }
    ModuleFederation({"name": "multiple-hook-groups-host", "plugins": [plugin]})
    assert apply.count == 1


def test_apply_creates_isolated_handlers_for_each_instance():
    applied, before_init, remote, shared = [], [], [], []

    def apply(instance):
        applied.append(instance)
        return {
            "before_init": lambda args: before_init.append(instance) or args,
            "before_request": lambda args: remote.append(instance) or args,
            "before_load_share": lambda args: shared.append(instance) or args,
        }

    plugin = {"name": "instance-handlers", "apply": apply}
    first = ModuleFederation({"name": "instance-handlers-first", "plugins": [plugin]})
    second = ModuleFederation({"name": "instance-handlers-second", "plugins": [plugin]})
    for inst in (first, second):
        inst.remote_handler.hooks.lifecycle.before_request.emit({"id": "x/remote", "options": inst.options, "origin": inst})
    for inst in (first, second):
        inst.shared_handler.hooks.lifecycle.before_load_share.emit(
            {"pkg_name": "x-shared", "shared": inst.options.shared, "origin": inst}
        )
    assert applied == [first, second]
    assert before_init == [first, second]
    assert remote == [first, second]
    assert shared == [first, second]


def test_instance_handlers_are_bound_before_the_first_before_init_event():
    events = []

    def apply(instance):
        events.append("apply")
        return {"before_init": lambda args: events.append("beforeInit") or args}

    ModuleFederation({"name": "binding-host", "plugins": [{"name": "binding", "apply": apply}]})
    assert events == ["apply", "beforeInit"]


def test_repeated_initialization_does_not_reapply_or_register_handlers_again():
    before_init = Calls(lambda args: args)
    apply = Calls(lambda instance: {"before_init": before_init})
    plugin = {"name": "repeated-init", "apply": apply}
    duplicate_apply = Calls(lambda instance: {"before_init": lambda args: args})
    duplicate = {"name": "repeated-init", "apply": duplicate_apply}

    instance = ModuleFederation({"name": "repeated-init-host", "plugins": [plugin]})
    instance.init_options({"name": "repeated-init-host", "plugins": [plugin, duplicate]})
    instance.init_options({"name": "repeated-init-host", "plugins": [duplicate]})

    assert apply.count == 1
    assert duplicate_apply.count == 0
    assert before_init.count == 3


def test_legacy_handlers_stay_when_apply_returns_none():
    before_init = Calls(lambda args: args)
    apply = Calls()
    ModuleFederation({"name": "legacy-host", "plugins": [{"name": "legacy", "apply": apply, "before_init": before_init}]})
    assert apply.count == 1
    assert before_init.count == 1


def test_returned_handlers_replace_handlers_on_the_plugin_definition():
    shared_before_init = Calls(lambda args: args)
    instance_before_init = Calls(lambda args: args)
    plugin = {
        "name": "complete-instance-handlers",
        "before_init": shared_before_init,
        "apply": lambda instance: {"before_init": instance_before_init},
    }
    ModuleFederation({"name": "complete-host", "plugins": [plugin]})
    assert instance_before_init.count == 1
    assert shared_before_init.count == 0


def test_a_plugin_object_with_methods_named_after_hooks():
    seen = []

    class Plugin:
        name = "methods"

        def init(self, args):
            seen.append(args["origin"].name)

    ModuleFederation({"name": "method-host", "plugins": [Plugin()]})
    assert seen == ["method-host"]


def test_a_global_plugin_applies_to_future_instances():
    before_init = Calls(lambda args: args)
    apply = Calls(lambda instance: {"before_init": before_init})
    register_global_plugins([{"name": "future-global-plugin", "apply": apply}])
    instance = ModuleFederation({"name": "future-global-plugin-host", "plugins": []})
    assert apply.calls == [(instance,)]
    assert before_init.count == 1


def test_an_explicit_plugin_wins_over_a_global_plugin_with_the_same_name():
    global_apply, explicit_apply = Calls(), Calls()
    register_global_plugins([{"name": "same-name-plugin", "apply": global_apply}])
    ModuleFederation({"name": "same-name-host", "plugins": [{"name": "same-name-plugin", "apply": explicit_apply}]})
    assert explicit_apply.count == 1
    assert global_apply.count == 0


def test_misspelled_hooks_warn_without_rejecting_the_plugin(caplog):
    class Plugin:
        name = "diagnostics"

        def error_load_remotes(self, args):
            raise AssertionError("a misspelled hook must not be called")

        def _helper(self):
            pass

    ModuleFederation({
        "name": "host",
        "plugins": [Plugin(), {"name": "apply-typo", "apply": lambda _: {"before_requst": lambda args: args}}],
    })
    assert "diagnostics" in caplog.text
    assert "'error_load_remotes'" in caplog.text
    assert "'error_load_remote'" in caplog.text
    assert "apply-typo" in caplog.text
    assert "'before_requst'" in caplog.text
    assert "'before_request'" in caplog.text
    assert "_helper" not in caplog.text


def test_discovery_loads_only_the_plugin_entry_point_group(monkeypatch):
    from importlib import metadata

    import module_federation as mf

    plugin = {"name": "installed"}
    calls = []

    class EntryPoint:
        def load(self):
            calls.append("load")
            return plugin

    def entry_points(*, group):
        assert group == "module_federation.plugins"
        return [EntryPoint()]

    monkeypatch.setattr(metadata, "entry_points", entry_points)
    mf.create_instance({"name": "host"})
    assert calls == []
    assert mf.discover_plugins() == [plugin]
    assert calls == ["load"]


def test_configured_plugin_runs_on_its_host(tmp_path, monkeypatch):
    from module_federation import create_instance
    from module_federation.build import build_project
    from module_federation.config import load_config
    from module_federation.server import serve_in_thread

    (tmp_path / "pyproject.toml").write_text(
        '[tool.federation]\nname = "host"\n'
        'runtimePlugins = [["host_plugin:make", {tag = "from-config"}], "host_plugin:plugin"]\n'
        '[tool.federation.remotes]\nchild = {entry = "original", alias = "alias", shareScope = "isolated"}\n'
    )
    (tmp_path / "host_plugin.py").write_text(
        'from module_federation import FederationRuntimePlugin\n'
        'events = []\n'
        'class Plugin(FederationRuntimePlugin):\n'
        '    name = "configured-host"\n'
        '    def before_request(self, args):\n'
        '        events.append((self.tag, args["origin"].name, args["id"]))\n'
        'def make(options):\n'
        '    p = Plugin()\n'
        '    p.tag = options["tag"]\n'
        '    return p\n'
        'plugin = {"name": "plugin-object", "init": lambda args: events.append(args["origin"].name)}\n'
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    import host_plugin

    remote = tmp_path / "remote"
    remote.mkdir()
    (remote / "pyproject.toml").write_text(
        '[tool.federation]\nname = "child"\n[tool.federation.exposes]\n"./value" = "value"\n'
    )
    (remote / "value.py").write_text("value = 3\n")
    server, base = serve_in_thread(build_project(remote))
    try:
        entry = f"{base}mf-manifest.json"
        opts = load_config(tmp_path).user_options(remotes={"child": entry})
        assert opts.remotes[0].entry == entry
        assert opts.remotes[0].alias == "alias"
        assert opts.remotes[0].share_scope == "isolated"
        host = create_instance(opts)
        assert host.load_remote("alias/value").value == 3
        assert host_plugin.events == ["host", ("from-config", "host", "alias/value")]
    finally:
        server.shutdown()
        server.server_close()


def test_shipped_plugin_runs_only_on_its_container(tmp_path, monkeypatch):
    from module_federation import Remote, create_instance
    from module_federation.build import build_project
    from module_federation.server import serve_in_thread

    remote = tmp_path / "shipped"
    remote.mkdir()
    (remote / "pyproject.toml").write_text(
        '[tool.federation]\nname = "shipped"\nruntimePlugins = ["remote_plugin:create"]\n'
        '[tool.federation.exposes]\n"./value" = "value"\n'
        '[tool.federation.remotes]\nnested = "before-rewrite"\n'
    )
    nested = tmp_path / "dependency"
    nested.mkdir()
    (nested / "pyproject.toml").write_text('[tool.federation]\nname = "nested"\n[tool.federation.exposes]\n"./dep" = "dep"\n')
    (nested / "dep.py").write_text("answer = 42\n")
    dependency_entry = str(build_project(nested) / "mf-manifest.json")
    (remote / "remote_plugin.py").write_text(
        'events = []\n'
        'def rewrite(args):\n'
        '    events.append((args["origin"].name, args["remote"].name))\n'
        f'    args["remote"].entry = {dependency_entry!r}\n'
        'def create():\n'
        '    return {"name": "remote-only", "before_register_remote": rewrite}\n'
    )
    (remote / "value.py").write_text('from remote_plugin import events\nfrom nested.dep import answer\n')
    (tmp_path / "remote_plugin.py").write_text('raise AssertionError("host module imported")\n')
    monkeypatch.syspath_prepend(str(tmp_path))
    server, base = serve_in_thread(build_project(remote))
    try:
        host = create_instance({"name": "host", "remotes": [Remote("shipped", f"{base}mf-manifest.json")]})
        result = host.load_remote("shipped/value")
        assert result.events == [("shipped", "nested")]
        assert result.answer == 42
        assert "remote-only" not in {plugin.get("name") for plugin in host.options.plugins}
    finally:
        server.shutdown()
        server.server_close()



def test_shipped_plugins_keep_a_same_name_global_handler_already_bound(tmp_path):
    from module_federation import Remote, create_instance
    from module_federation.build import build_project

    (tmp_path / "pyproject.toml").write_text(
        '[tool.federation]\nname = "remote"\nruntimePlugins = ["plug:plugin"]\n'
        '[tool.federation.exposes]\n"./value" = "value"\n'
    )
    (tmp_path / "plug.py").write_text(
        'def fail(args):\n'
        '    raise AssertionError("replaced existing handler")\n'
        'plugin = {"name": "same-name", "init": fail}\n'
    )
    (tmp_path / "value.py").write_text("value = 42\n")
    origins = []
    register_global_plugins([{"name": "same-name", "init": lambda args: origins.append(args["origin"].name)}])
    entry = build_project(tmp_path) / "mf-manifest.json"
    host = create_instance({"name": "host", "remotes": [Remote("remote", str(entry))]})
    assert host.load_remote("remote/value").value == 42
    assert "host" in origins and "remote" in origins

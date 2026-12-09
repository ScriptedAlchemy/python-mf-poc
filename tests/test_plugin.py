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

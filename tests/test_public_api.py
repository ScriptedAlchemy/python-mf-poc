"""Public initialization helpers keep caller-owned options reusable."""

import pytest

import module_federation as federation
from module_federation import FederationError, ModuleFederation, Remote, ShareArgs, UserOptions


def test_reusing_options_does_not_reuse_a_generated_instance_id(monkeypatch):
    times = iter((1.0, 2.0))
    monkeypatch.setattr(federation.time, "time", lambda: next(times))
    plugin = {"name": "application"}
    plugins = [plugin]
    options = UserOptions(name="host", plugins=plugins)

    first = federation.create_instance(options)
    second = federation.create_instance(options)

    assert first is not second
    assert first.options.id == "host@1000"
    assert second.options.id == "host@2000"
    assert options.id is None
    assert options.plugins is plugins and plugins == [plugin]
    for instance in (first, second):
        assert len(instance.options.plugins) == 2
        assert instance.options.plugins[-1] is plugin


def test_init_does_not_leave_its_default_id_in_reused_options(monkeypatch):
    options = UserOptions(name="host")
    default = federation.init(options)
    assert federation.init(options) is default
    assert federation.get_instance() is default

    monkeypatch.setattr(federation.time, "time", lambda: 3.0)
    independent = federation.create_instance(options)
    assert independent is not default
    assert independent.options.id == "host@3000"
    assert options.id is None and options.plugins is None
    assert federation.get_instance() is default


@pytest.mark.parametrize("initialize", [ModuleFederation, federation.create_instance, federation.init])
def test_normalization_keeps_caller_collections_and_provider_identity(initialize):
    remote = Remote("remote", "plugin://remote")
    remotes = [remote]
    factory = lambda: object()
    share = ShareArgs(version="1.0.0", lib=factory)
    shared = {"library": share}
    options = UserOptions(name="host", remotes=remotes, shared=shared)

    instance = initialize(options)

    assert options.remotes is remotes
    assert options.shared is shared and shared["library"] is share
    assert instance.options.remotes[0] is remote
    assert instance.load_share("library") is factory


def test_module_helpers_explain_how_to_select_the_default_instance():
    independent = federation.create_instance({"name": "host"})
    assert federation.get_instance() is None
    with pytest.raises(FederationError, match=r"init\(.*create_instance") as raised:
        federation.load_remote("remote/value")
    assert raised.value.code == "RUNTIME-009"
    assert federation.init({"name": "host"}) is independent
    assert federation.get_instance() is independent

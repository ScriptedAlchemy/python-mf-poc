"""Share-scope behavior: ports of instance.spec.ts, the share.ts fixtures,
shared-missing-getter.spec.ts and shared-fallback-ownership.spec.ts, plus the
version-strategy and resolver rules from utils/share.ts.

The async-interleaving cases (a getter still pending while another load runs)
have no synchronous counterpart; their settled outcomes are covered here.
"""

import logging

import pytest

from module_federation import FederationError, LoadShareExtraOptions, ModuleFederation, ShareArgs, ShareConfig, Shared
from module_federation.runtime.types import Loading
from support import Calls, WarningCount

STRATEGIES = ["version-first", "loaded-first"]


def provider(name, version, value=None):
    value = value if value is not None else f"{name}@{version}"
    return ShareArgs(version=version, get=lambda: (lambda: value))


def join(consumer, host):
    """What a container's init does: adopt the host's scope, then register."""
    consumer.init_share_scope_map("default", host.share_scope_map["default"])
    consumer.initialize_sharing("default")


@pytest.fixture
def warnings_seen():
    handler = WarningCount()
    logger = logging.getLogger("module_federation")
    logger.addHandler(handler)
    yield handler.messages
    logger.removeHandler(handler)


# instance.spec.ts


def test_caches_shared_factories_returned_by_synchronous_getters():
    factory = lambda: {"value": "shared"}  # noqa: E731
    get = Calls(lambda: factory)
    federation = ModuleFederation(
        {"name": "@federation/sync-shared-cache", "remotes": [], "shared": {"sync-shared": ShareArgs(version="1.0.0", get=get)}}
    )
    assert federation.load_share("sync-shared") is factory
    assert federation.load_share("sync-shared") is factory
    assert get.count == 1
    assert federation.share_scope_map["default"]["sync-shared"]["1.0.0"].lib is factory


# share.ts fixtures


def test_init_options_merges_new_packages_into_the_shared_options():
    react = ShareArgs(version="16.0.0", scope=["default"], share_config={"singleton": True, "required_version": "^16.0.0"}, get=lambda: lambda: "react")
    react_dom = ShareArgs(version="17.0.0", scope=["default", "sub2"], get=lambda: lambda: "react-dom")
    gm = ModuleFederation({"name": "@federation/merge-shared", "remotes": [], "shared": {"react": react}})
    gm.init_options({"name": "@federation/merge-shared", "remotes": [], "shared": {"react-dom": react_dom}})
    assert set(gm.options.shared) == {"react", "react-dom"}
    formatted = gm.options.shared["react-dom"][0]
    assert formatted.share_config.required_version == "^17.0.0"
    assert formatted.share_config.singleton is False
    assert formatted.scope == ["default", "sub2"]
    assert formatted.strategy == "version-first"
    assert gm.options.shared["react"][0].share_config.singleton is True


def test_array_shared_registers_both_versions_and_resolves_the_highest():
    gm = ModuleFederation(
        {
            "name": "@federation/array-shared",
            "remotes": [],
            "shared": {"react-dom": [provider("react-dom", "16.0.0"), provider("react-dom", "17.0.0")]},
        }
    )
    gm.initialize_sharing("default")
    assert set(gm.share_scope_map["default"]["react-dom"]) == {"16.0.0", "17.0.0"}
    assert gm.load_share("react-dom")() == "react-dom@17.0.0"


def test_config_without_get_or_lib_consumes_the_providers_copy():
    host = ModuleFederation({"name": "@federation/shared-config-provider", "shared": {"react-dom": provider("react-dom", "16.0.0")}})
    consumer = ModuleFederation(
        {
            "name": "@federation/shared-config-consumer",
            "shared": {"react-dom": ShareArgs(scope=["default"], share_config={"singleton": True, "required_version": "^16.0.0"})},
        }
    )
    host.initialize_sharing("default")
    join(consumer, host)
    assert consumer.load_share("react-dom")() == "react-dom@16.0.0"


def test_config_without_get_or_lib_alone_yields_the_erroring_placeholder():
    consumer = ModuleFederation({"name": "consumer", "shared": {"react-dom": ShareArgs(version="16.0.0")}})
    factory = consumer.load_share("react-dom")
    with pytest.raises(FederationError, match='neither "get" nor "lib" is provided'):
        factory()


# shared-missing-getter.spec.ts


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_a_selected_record_without_a_getter_is_a_miss_that_publishes_nothing(strategy):
    local_get = Calls(lambda: lambda: "local")
    error_load_share, after_load_share, selected = Calls(), Calls(), []

    def resolve_share(args):
        resolve = args["resolver"]

        def wrapped():
            result = resolve()
            if result is not None:
                selected.append(result)
            return result

        args["resolver"] = wrapped
        return args

    host = ModuleFederation(
        {
            "name": "missing-getter-host",
            "share_strategy": strategy,
            "shared": {"pkg": ShareArgs(version="1.0.0", get=local_get, share_config={"required_version": "^1.0.0", "singleton": False})},
            "plugins": [{"name": "observe", "error_load_share": error_load_share, "after_load_share": after_load_share, "resolve_share": resolve_share}],
        }
    )
    record = Shared(
        version="1.1.0", get=None, from_="provider-without-getter", scope=["default"],
        strategy="version-first", share_config=ShareConfig(required_version="^1.0.0")
    )
    host.share_scope_map["default"]["pkg"]["1.1.0"] = record
    context = {"module_id": "missing-getter-request"}

    for _ in range(4):
        assert host.load_share("pkg", LoadShareExtraOptions(context=context)) is False
    assert selected == [record] * 4
    assert local_get.count == 0
    assert not record.loaded and not record.lib and not record.loading
    assert after_load_share.count == 0
    assert error_load_share.count == 4
    last = error_load_share.calls[-1][0]
    assert last["lifecycle"] == "load_share" and last["pkg_name"] == "pkg" and last["recovered"] is True
    assert last["load_context"] == context

    factory = lambda: "available"  # noqa: E731
    record.get = Calls(lambda: factory)
    assert host.load_share("pkg") is factory
    assert record.get.count == 1
    assert record.lib is factory
    assert record.loaded is True


def test_an_undeclared_package_without_a_local_getter_is_not_registered():
    host = ModuleFederation({"name": "undeclared-share-host", "remotes": [], "shared": {}})
    for _ in range(4):
        assert host.load_share("missing") is False
    for scope in host.share_scope_map.values():
        assert "missing" not in scope


@pytest.mark.parametrize("state", ["factory", "pending"])
def test_an_existing_acquisition_is_used_even_when_its_getter_is_absent(state):
    factory = lambda: "existing"  # noqa: E731
    get = Calls(lambda: factory)
    host = ModuleFederation({"name": "existing-acquisition-host", "shared": {"pkg": ShareArgs(version="1.0.0", get=get)}})
    record = host.share_scope_map["default"]["pkg"]["1.0.0"]
    record.get = None
    if state == "factory":
        record.lib, record.loaded = factory, True
    else:
        record.loading = Loading.resolved(factory)
    assert host.load_share("pkg") is factory
    assert get.count == 0


def test_a_rejected_getter_acquisition_stays_cached_instead_of_retrying():
    failure = RuntimeError("getter failed")

    def fail():
        raise failure

    get = Calls(fail)
    host = ModuleFederation({"name": "rejected-getter-host", "shared": {"pkg": ShareArgs(version="1.0.0", get=get)}})
    with pytest.raises(RuntimeError) as first:
        host.load_share("pkg")
    assert first.value is failure
    record = host.share_scope_map["default"]["pkg"]["1.0.0"]
    loading = record.loading
    with pytest.raises(RuntimeError) as second:
        host.load_share("pkg")
    assert second.value is failure
    assert record.loading is loading
    assert get.count == 1
    assert not record.loaded and not record.lib


# shared-fallback-ownership.spec.ts


@pytest.mark.parametrize("strategy", STRATEGIES)
@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_a_loaded_compatible_provider_survives_the_local_fallback(strategy, outcome):
    failure = RuntimeError("local fallback failed")
    value_v1 = {"provider": "v1"}

    def get_fallback():
        if outcome == "failure":
            raise failure
        return lambda: value_v1

    get_fallback = Calls(get_fallback)
    host = ModuleFederation(
        {
            "name": "local-fallback-host",
            "share_strategy": strategy,
            "shared": {"pkg": ShareArgs(version="1.0.0", get=get_fallback, share_config={"singleton": False, "required_version": "^2.0.0"})},
        }
    )
    # Nothing registered satisfies ^2, so plain load_share acquires the local fallback.
    if outcome == "success":
        assert host.load_share("pkg")() is value_v1
    else:
        with pytest.raises(RuntimeError) as info:
            host.load_share("pkg")
        assert info.value is failure
    fallback_record = host.share_scope_map["default"]["pkg"]["1.0.0"]
    fallback_loading = fallback_record.loading

    value_v2 = {"provider": "v2"}
    get_peer = Calls(lambda: lambda: value_v2)
    peer = ModuleFederation(
        {
            "name": "compatible-peer",
            "share_strategy": strategy,
            "shared": {"pkg": ShareArgs(version="2.0.0", get=get_peer, share_config={"singleton": False, "required_version": "^2.0.0"})},
        }
    )
    join(peer, host)
    first_peer = peer.load_share("pkg")
    peer_record = peer.share_scope_map["default"]["pkg"]["2.0.0"]
    assert first_peer() is value_v2
    assert peer_record.from_ == peer.name
    assert peer.load_share("pkg") is first_peer
    assert peer_record.lib is first_peer and peer_record.loaded
    assert fallback_record.loading is fallback_loading
    assert get_fallback.count == 1
    assert get_peer.count == 1


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_the_published_fallback_serves_a_later_matching_consumer(strategy):
    value = {"provider": "local"}
    factory = lambda: value  # noqa: E731
    get = Calls(lambda: factory)
    host = ModuleFederation(
        {
            "name": "local-fallback-only",
            "share_strategy": strategy,
            "shared": {"pkg": ShareArgs(version="1.0.0", get=get, share_config={"singleton": False, "required_version": "^2.0.0"})},
        }
    )
    assert host.load_share("pkg") is factory
    matching = host.load_share(
        "pkg", LoadShareExtraOptions(custom_share_info={"share_config": {"singleton": False, "required_version": "^1.0.0"}})
    )
    assert matching is factory and matching() is value
    record = host.share_scope_map["default"]["pkg"]["1.0.0"]
    assert record.lib is factory and record.loaded is True
    assert get.count == 1


def _skip_first_resolution():
    state = {"first": True}

    def resolve_share(args):
        if state["first"]:
            state["first"] = False
            args["resolver"] = lambda: None
        return args

    return {"name": "force-first-local-fallback", "resolve_share": resolve_share}


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_a_completed_fallback_is_published_to_each_owning_scope(strategy):
    factory = lambda: {"provider": "local"}  # noqa: E731
    get = Calls(lambda: factory)
    host = ModuleFederation(
        {
            "name": "fallback-across-scopes",
            "share_strategy": strategy,
            "plugins": [_skip_first_resolution()],
            "shared": {"pkg": ShareArgs(version="1.0.0", get=get, scope=["default", "secondary"], share_config={"singleton": False, "required_version": "^1.0.0"})},
        }
    )
    assert host.load_share("pkg") is factory
    for scope in ["default", "secondary"]:
        record = host.share_scope_map[scope]["pkg"]["1.0.0"]
        assert record.lib is factory and record.loaded is True
        assert host.load_share("pkg", LoadShareExtraOptions(custom_share_info={"scope": [scope]})) is factory
    assert get.count == 1


def test_a_completed_fallback_is_available_to_the_next_load():
    factory = lambda: 42  # noqa: E731
    get = Calls(lambda: factory)
    host = ModuleFederation(
        {"name": "sync-after-local-fallback", "plugins": [_skip_first_resolution()], "shared": {"pkg": ShareArgs(version="1.0.0", get=get)}}
    )
    assert host.load_share("pkg") is factory
    assert host.load_share("pkg") is factory
    assert get.count == 1


# strategies and the default resolver (utils/share.ts)


def two_providers(strategy, consumer_config):
    host = ModuleFederation(
        {"name": "host", "share_strategy": strategy, "shared": {"lib": ShareArgs(version="1.0.0", get=lambda: lambda: "host@1.0.0", share_config=consumer_config)}}
    )
    remote = ModuleFederation(
        {"name": "remote", "share_strategy": strategy, "shared": {"lib": ShareArgs(version="2.0.0", get=lambda: lambda: "remote@2.0.0", share_config=consumer_config)}}
    )
    host.initialize_sharing("default")
    join(remote, host)
    return host, remote


def test_version_first_selects_the_highest_version():
    host, _ = two_providers("version-first", {"singleton": True, "required_version": False})
    assert host.load_share("lib")() == "remote@2.0.0"


def test_loaded_first_prefers_the_version_already_loaded():
    host, remote = two_providers("loaded-first", {"singleton": True, "required_version": False})
    host.share_scope_map["default"]["lib"]["1.0.0"].loaded = True
    assert remote.load_share("lib")() == "host@1.0.0"


def test_singleton_with_unsatisfied_required_version_warns_and_uses_the_singleton(warnings_seen):
    host, _ = two_providers("version-first", {"singleton": True, "required_version": "^1.0.0"})
    assert host.load_share("lib")() == "remote@2.0.0"
    assert warnings_seen == [
        "[ Federation Runtime ]: Version 2.0.0 from remote of shared singleton module lib does not "
        "satisfy the requirement of host which needs ^1.0.0)"
    ]


def test_strict_version_mismatch_raises_the_upstream_message():
    host, _ = two_providers("version-first", {"singleton": True, "required_version": "^1.0.0", "strict_version": True})
    with pytest.raises(FederationError) as info:
        host.load_share("lib")
    assert str(info.value) == (
        "[ Federation Runtime ]: Version 2.0.0 from remote of shared singleton module lib does not "
        "satisfy the requirement of host which needs ^1.0.0)"
    )


def test_non_singleton_falls_back_to_a_satisfying_version():
    host, _ = two_providers("version-first", {"singleton": False, "required_version": "^1.0.0"})
    assert host.load_share("lib")() == "host@1.0.0"


def test_default_version_zero_yields_to_any_real_version():
    host = ModuleFederation({"name": "host", "shared": {"lib": ShareArgs(get=lambda: lambda: "unversioned", share_config={"required_version": False})}})
    remote = ModuleFederation({"name": "remote", "shared": {"lib": ShareArgs(version="0.0.1", get=lambda: lambda: "real", share_config={"required_version": False})}})
    host.initialize_sharing("default")
    join(remote, host)
    assert set(host.share_scope_map["default"]["lib"]) == {"0", "0.0.1"}
    assert host.load_share("lib")() == "real"


def test_use_in_records_every_consumer():
    host, remote = two_providers("version-first", {"singleton": True, "required_version": False})
    host.load_share("lib")
    remote.load_share("lib")
    assert sorted(host.share_scope_map["default"]["lib"]["2.0.0"].use_in) == ["host", "remote"]


def test_share_args_format_complete_records_and_keep_missing_requests_partial():
    from module_federation.runtime.types import ShareRequest

    seen = []
    host = ModuleFederation({
        "name": "host",
        "shared": {"declared": ShareArgs(lib=lambda: 42)},
        "plugins": [{"name": "observe", "before_load_share": lambda args: seen.append(args["share_info"])}],
    })
    record = host.options.shared["declared"][0]
    assert isinstance(record, Shared)
    assert record.version == "0" and record.scope == ["default"] and record.strategy == "version-first"
    assert record.share_config.required_version == "^undefined"
    assert record.get()() == 42

    assert host.load_share("missing", LoadShareExtraOptions(custom_share_info={"scope": ["default"]})) is False
    request, = seen
    assert isinstance(request, ShareRequest)
    assert request.version is None and request.share_config is None
    assert "missing" not in host.share_scope_map["default"]

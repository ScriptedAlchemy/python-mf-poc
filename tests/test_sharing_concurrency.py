"""Port of runtime-core __tests__/sharing-concurrency.spec.ts with threads.

JS coalesces overlapping loads through one pending promise. Here the overlap is
two threads, and the federation lock makes the second wait for the first's
acquisition; the observable contract is the same: one getter call, one factory
(or one failure) for every caller, no automatic retry.
"""

import threading
import time
from dataclasses import replace

import pytest

from module_federation import LoadShareExtraOptions, ModuleFederation, ShareArgs
from module_federation.runtime.types import ShareConfig
from support import Calls, StaticContainer, in_threads

POLICIES = [(s, singleton) for s in ("version-first", "loaded-first") for singleton in (True, False)]


def host(strategy, singleton, get, name="sharing-concurrency-host"):
    return ModuleFederation(
        {
            "name": name,
            "share_strategy": strategy,
            "shared": {"pkg": ShareArgs(version="1.0.0", get=get, share_config={"singleton": singleton, "required_version": False})},
        }
    )


def gated_getter(outcome, factory, failure):
    started, release = threading.Event(), threading.Event()

    def get():
        started.set()
        release.wait(5)
        if outcome == "failure":
            raise failure
        return factory

    return Calls(get), started, release


def run_threads(*fns):
    results = [None] * len(fns)

    def runner(i, fn):
        try:
            results[i] = ("ok", fn())
        except BaseException as exc:  # noqa: BLE001
            results[i] = ("error", exc)

    threads = [threading.Thread(target=runner, args=(i, fn)) for i, fn in enumerate(fns)]
    return threads, results


@pytest.mark.parametrize(("strategy", "singleton"), POLICIES)
@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_two_joined_instances_share_one_acquisition(strategy, singleton, outcome):
    value = {"provider": "shared"}
    factory = lambda: value  # noqa: E731
    failure = RuntimeError("shared acquisition failed")
    get, started, release = gated_getter(outcome, factory, failure)
    provider_host = host(strategy, singleton, get)
    consumer = ModuleFederation({"name": "sharing-second-consumer", "share_strategy": strategy})
    consumer.init_share_scope_map("default", provider_host.share_scope_map["default"])
    custom = LoadShareExtraOptions(
        custom_share_info={"scope": ["default"], "strategy": strategy, "share_config": {"singleton": singleton, "required_version": False}}
    )
    threads, results = run_threads(lambda: provider_host.load_share("pkg"), lambda: consumer.load_share("pkg", custom))
    threads[0].start()
    assert started.wait(5)
    threads[1].start()
    time.sleep(0.05)
    record = provider_host.share_scope_map["default"]["pkg"]["1.0.0"]
    assert consumer.share_scope_map["default"]["pkg"]["1.0.0"] is record
    assert record.lib is None
    release.set()
    for t in threads:
        t.join(5)

    assert get.count == 1
    if outcome == "success":
        assert results == [("ok", factory), ("ok", factory)]
        assert record.lib is factory and record.loaded is True
        assert set(record.use_in) >= {provider_host.name, consumer.name}
    else:
        assert [r[0] for r in results] == ["error", "error"]
        assert results[0][1] is failure and results[1][1] is failure
        assert record.lib is None and not record.loaded


@pytest.mark.parametrize(("strategy", "singleton"), POLICIES)
def test_a_coalesced_failure_is_not_retried(strategy, singleton):
    failure = RuntimeError("provider acquisition failed")
    get, started, release = gated_getter("failure", None, failure)
    federation = host(strategy, singleton, get)
    threads, results = run_threads(lambda: federation.load_share("pkg"), lambda: federation.load_share("pkg"))
    threads[0].start()
    assert started.wait(5)
    threads[1].start()
    release.set()
    for t in threads:
        t.join(5)
    assert [r[1] for r in results] == [failure, failure]
    record = federation.share_scope_map["default"]["pkg"]["1.0.0"]
    loading = record.loading
    with pytest.raises(RuntimeError) as again:
        federation.load_share("pkg")
    assert again.value is failure
    assert get.count == 1
    assert record.loading is loading
    assert not record.loaded and record.lib is None


@pytest.mark.parametrize(("strategy", "singleton"), POLICIES)
def test_the_selected_v1_survives_another_host_consuming_v2(strategy, singleton):
    value_v1, value_v2 = {"provider": "v1"}, {"provider": "v2"}
    get_v1 = Calls(lambda: lambda: value_v1)
    get_v2 = Calls(lambda: lambda: value_v2)
    federation = host(strategy, singleton, get_v1)
    first = federation.load_share("pkg")
    peer = ModuleFederation(
        {"name": "sharing-concurrency-peer", "share_strategy": strategy, "shared": {"pkg": ShareArgs(version="2.0.0", get=get_v2, share_config={"required_version": False})}}
    )
    peer.init_share_scope_map("default", federation.share_scope_map["default"])
    peer.initialize_sharing("default")
    other = peer.load_share("pkg", LoadShareExtraOptions(custom_share_info={"share_config": {"singleton": False, "required_version": "^2.0.0"}}))
    assert other() is value_v2
    assert first() is value_v1
    assert federation.share_scope_map["default"]["pkg"]["1.0.0"].lib is first
    assert federation.share_scope_map["default"]["pkg"]["2.0.0"].lib is other
    assert get_v1.count == 1 and get_v2.count == 1


@pytest.mark.parametrize(("strategy", "singleton"), POLICIES)
def test_an_acquired_factory_stays_after_its_execution_throws(strategy, singleton):
    failure = RuntimeError("consumer factory execution failed")

    def explode():
        raise failure

    factory_v1 = Calls(explode)
    get_v1 = Calls(lambda: factory_v1)
    federation = host(strategy, singleton, get_v1)
    acquired = federation.load_share("pkg")
    record = federation.share_scope_map["default"]["pkg"]["1.0.0"]
    assert acquired is factory_v1 and factory_v1.count == 0
    assert record.loaded is True and record.lib is factory_v1
    with pytest.raises(RuntimeError):
        acquired()
    assert federation.load_share("pkg") is acquired
    assert federation.name in record.use_in
    assert get_v1.count == 1 and factory_v1.count == 1


def test_concurrent_module_init_runs_container_init_once():
    counts = {"before": 0, "after": 0}

    class Counter:
        name = "init-counter"

        def before_init_container(self, args):
            counts["before"] += 1
            return args

        def init_container(self, args):
            counts["after"] += 1
            return args

    gm = ModuleFederation({"name": "@federation/instance", "version": "1.0.1", "plugins": [Counter()]})
    container = StaticContainer({})
    slow_init = container.init

    def init(*args):
        time.sleep(0.05)
        slow_init(*args)

    container.init = init
    module = gm.init_raw_container("@test/remote", "http://localhost:1111/remote-entry", container)
    threads, results = run_threads(lambda: module.init("first"), lambda: module.init("second"))
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert [r[0] for r in results] == ["ok", "ok"]
    assert len(container.init_calls) == 1
    assert counts == {"before": 1, "after": 1}
    assert module.inited is True and module.initing is False


def test_share_config_dataclass_is_accepted():
    federation = ModuleFederation({"name": "h", "shared": {"pkg": ShareArgs(version="1.0.0", get=lambda: lambda: 1, share_config=ShareConfig(singleton=True))}})
    assert federation.options.shared["pkg"][0].share_config.required_version == "^1.0.0"


@pytest.mark.parametrize(("left", "right"), [
    ("init_options", "init_options"),
    ("init_options", "register_shared"),
    ("register_shared", "register_shared"),
])
@pytest.mark.parametrize("replace_options", [False, True])
def test_overlapping_option_updates_keep_both_shared_packages(left, right, replace_options):
    from module_federation.runtime.global_state import federation_lock

    overlap = threading.Barrier(2)

    def after_register_share(args):
        assert not federation_lock._is_owned()
        overlap.wait(5)

    def before_init(args):
        if replace_options:
            return {**args, "options": replace(args["options"], shared=dict(args["options"].shared))}
        return None

    instance = ModuleFederation({
        "name": "host",
        "plugins": [{"name": "overlap", "before_init": before_init, "after_register_share": after_register_share}],
    })

    def update(method, package):
        shared = {package: ShareArgs(version="1.0.0", lib=lambda: package)}
        if method == "init_options":
            instance.init_options({"name": "host", "shared": shared})
        else:
            instance.register_shared(shared)

    assert in_threads(lambda: update(left, "alpha"), lambda: update(right, "beta")) == [("ok", None), ("ok", None)]
    assert set(instance.options.shared) == {"alpha", "beta"}
    assert set(instance.share_scope_map["default"]) == {"alpha", "beta"}

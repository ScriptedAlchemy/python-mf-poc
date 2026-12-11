import asyncio
import gc
import sys
import weakref
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from module_federation import Remote, create_instance
from module_federation.operations import ReleaseCleanupError, ReleaseManager, ReleaseValidationError
from support import StaticContainer, spawn, write_import_fixture


def remote(tmp_path, version):
    manifest = write_import_fixture(
        tmp_path / str(version),
        {"widget.py": "def later():\n    import private\n    return private.VERSION\n",
         "private.py": f"VERSION = {version}\n"},
        {"./widget": "widget"}, name="catalog",
    )
    return Remote("catalog", str(manifest))


def test_promotion_keeps_old_imports_alive_until_the_last_lease(tmp_path):
    host = create_instance({"name": "host"})
    manager = ReleaseManager(host)
    cleaned = []
    first = manager.prepare(remote(tmp_path, 1), exposes=["widget"], cleanup=lambda release: cleaned.append(release.exports["widget"].later()))
    manager.promote(first)
    with manager.lease("catalog") as old:
        second = manager.prepare(remote(tmp_path, 2), exposes=["widget"])
        assert manager.active("catalog") is first
        assert manager.promote(second) is first
        assert first.status == "retiring"
        assert old.exports["widget"].later() == 1
        with manager.lease("catalog") as current:
            assert current is second
            assert current.exports["widget"].later() == 2
        assert first.exports["widget"].__name__ in sys.modules
    first.wait_retired(timeout=1)
    assert cleaned == [1]
    assert first.exports["widget"].__name__ not in sys.modules
    with pytest.raises(ImportError, match="released"):
        first.exports["widget"].later()
    manager.close(wait=True)
    manager.close(wait=True)
    assert not host.options.remotes


def test_failed_validation_preserves_active_and_cleans_the_candidate(tmp_path):
    manager = ReleaseManager(create_instance({"name": "host"}))
    first = manager.prepare(remote(tmp_path, 1), exposes=["widget"])
    manager.promote(first)
    cleaned = []
    with pytest.raises(ReleaseValidationError):
        manager.prepare(remote(tmp_path, 2), exposes=["widget"], validate=lambda release: False,
                        cleanup=lambda release: cleaned.append(release.exports["widget"].later()))
    assert cleaned == [2]
    assert manager.active("catalog") is first
    assert [item.name for item in manager.host.options.remotes] == [first.registration]
    manager.close()


@pytest.mark.parametrize("other_thread", [False, True])
def test_retirement_during_validation_is_honored_after_the_validator_returns(tmp_path, other_thread):
    manager = ReleaseManager(create_instance({"name": "host"}))
    active = manager.prepare(remote(tmp_path, 1), exposes=["widget"])
    manager.promote(active)
    candidates, cleaned = [], []

    def validate(release):
        candidates.append(release)
        if other_thread:
            spawn(lambda: manager.retire(release)).result(5)
        else:
            manager.retire(release)
        assert release.status == "retiring"
        assert release.exports["widget"].later() == 2
        assert cleaned == []

    with pytest.raises(RuntimeError, match="retired while the candidate was preparing"):
        manager.prepare(remote(tmp_path, 2), exposes=["widget"], validate=validate,
                        cleanup=lambda release: cleaned.append(release.exports["widget"].later()))
    assert manager.active("catalog") is active
    assert [item.name for item in manager.host.options.remotes] == [active.registration]
    assert candidates[0].status == "retired"
    manager.retire(candidates[0])
    assert cleaned == [2]
    manager.close(wait=True)


def test_a_missing_expose_does_not_leave_a_preparation_registered():
    manager = ReleaseManager(create_instance({"name": "host"}))
    with pytest.raises(Exception, match="RUNTIME-014"):
        manager.prepare(Remote("catalog", StaticContainer({}), type="module"), exposes=["missing"])
    assert manager.host.options.remotes == []
    manager.close(wait=True)


def test_overlapping_promotions_do_not_hold_the_manager_lock_during_cleanup():
    manager = ReleaseManager(create_instance({"name": "host"}))
    started, finish = Event(), Event()
    calls = []

    def cleanup(release):
        calls.append(release.registration)
        started.set()
        assert finish.wait(5)

    def prepare(value, cleanup=None):
        return manager.prepare(Remote("catalog", StaticContainer({".": lambda: value}), type="module"), cleanup=cleanup)

    first, second, third = prepare(1, cleanup), prepare(2), prepare(3)
    manager.promote(first)
    promotion = spawn(lambda: manager.promote(second))
    assert started.wait(5)
    assert spawn(lambda: manager.promote(third)).result(5) is second
    assert manager.active("catalog") is third
    finish.set()
    promotion.result(5)
    assert first.status == second.status == "retired"
    manager.retire(first)
    assert calls == [first.registration]
    manager.close(wait=True)


def test_close_waits_for_validation_before_disposing_its_imports(tmp_path):
    manager = ReleaseManager(create_instance({"name": "host"}))
    started, finish = Event(), Event()
    cleaned = []

    def validate(release):
        started.set()
        assert finish.wait(5)
        assert release.exports["widget"].later() == 1

    preparing = spawn(lambda: manager.prepare(remote(tmp_path, 1), exposes=["widget"], validate=validate,
                                             cleanup=lambda release: cleaned.append(release.registration)))
    assert started.wait(5)
    manager.close()
    assert manager.host.options.remotes
    finish.set()
    with pytest.raises(RuntimeError, match="closed while"):
        preparing.result(5)
    manager.close(wait=True)
    assert len(cleaned) == 1
    assert not manager.host.options.remotes


def test_cleanup_failure_is_recorded_without_masking_leased_work():
    manager = ReleaseManager(create_instance({"name": "host"}))
    calls = []

    def cleanup(release):
        calls.append(release.registration)
        raise ValueError("cleanup failed")

    release = manager.prepare(Remote("catalog", StaticContainer({".": lambda: 1}), type="module"), cleanup=cleanup)
    manager.promote(release)
    with pytest.raises(LookupError, match="work failed"):
        with manager.lease("catalog"):
            manager.retire(release)
            raise LookupError("work failed")
    assert release.status == "retired"
    assert not manager.host.options.remotes
    with pytest.raises(ReleaseCleanupError, match="cleanup failed"):
        release.wait_retired(1)
    for _ in range(2):
        with pytest.raises(ExceptionGroup, match="Release cleanup"):
            manager.close(wait=True)
    assert len(calls) == 1


def test_close_timeout_and_repeated_retirement_preserve_live_leases():
    manager = ReleaseManager(create_instance({"name": "host"}))
    release = manager.prepare(Remote("catalog", StaticContainer({".": lambda: 1}), type="module"))
    manager.promote(release)
    with manager.lease("catalog"):
        with pytest.raises(TimeoutError):
            manager.close(wait=True, timeout=0)
        manager.retire(release)
        assert release.status == "retiring"
    manager.close(wait=True, timeout=1)


def test_async_cancellation_retires_the_unclaimed_candidate():
    async def scenario():
        manager = ReleaseManager(create_instance({"name": "host"}))
        started, finish = Event(), Event()
        cleaned = []

        def validate(release):
            started.set()
            assert finish.wait(5)

        task = asyncio.create_task(manager.aprepare(
            Remote("catalog", StaticContainer({".": lambda: 1}), type="module"),
            validate=validate, cleanup=lambda release: cleaned.append(release.registration),
        ))
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(cleaned) == 1
        assert not manager.host.options.remotes
        await manager.aclose(wait=True)

    asyncio.run(scenario())


def test_async_lease_pins_a_retiring_release():
    async def scenario():
        async with ReleaseManager(create_instance({"name": "host"})) as manager:
            first = await manager.aprepare(Remote("catalog", StaticContainer({".": lambda: 1}), type="module"))
            await manager.apromote(first)
            async with manager.alease("catalog") as leased:
                await manager.aretire(first)
                assert leased.exports["."] == 1
                assert first.status == "retiring"
            await first.await_retired(1)
            assert first.status == "retired"

    asyncio.run(scenario())


def test_retired_release_exports_are_not_kept_alive_by_the_manager():
    manager = ReleaseManager(create_instance({"name": "host"}), history_limit=1)
    first = manager.prepare(Remote("catalog", StaticContainer({".": lambda: object()}), type="module"))
    reference = weakref.ref(first)
    manager.retire(first)
    del first
    gc.collect()
    assert reference() is None
    assert manager.snapshot()["releases"] == []
    assert len(manager.snapshot()["retired"]) == 1
    manager.close(wait=True)


@pytest.mark.parametrize("asynchronous", [False, True])
def test_validator_cannot_wait_for_its_own_manager_shutdown(asynchronous):
    manager = ReleaseManager(create_instance({"name": "host"}))

    def validate(release):
        if asynchronous:
            asyncio.run(manager.aclose(wait=True))
        else:
            manager.close(wait=True)

    with pytest.raises(RuntimeError, match="Cannot wait for manager shutdown"):
        manager.prepare(Remote("catalog", StaticContainer({".": lambda: 1}), type="module"),
                        validate=validate)
    assert not manager.host.options.remotes
    manager.close(wait=True)


def test_cleanup_can_close_without_waiting_but_cannot_wait_for_itself():
    manager = ReleaseManager(create_instance({"name": "host"}))
    first = manager.prepare(Remote("first", StaticContainer({".": lambda: 1}), type="module"), cleanup=lambda release: manager.close())
    second = manager.prepare(Remote("second", StaticContainer({".": lambda: 2}), type="module"))
    manager.retire(first)
    assert first.status == second.status == "retired"
    assert not manager.host.options.remotes
    other = ReleaseManager(create_instance({"name": "other"}))
    release = other.prepare(Remote("catalog", StaticContainer({".": lambda: 1}), type="module"),
                            cleanup=lambda release: release.wait_retired())
    with pytest.raises(ReleaseCleanupError, match="Cannot wait for retirement"):
        other.retire(release)
    assert release.status == "retired"


def test_async_retirement_wait_is_notified_after_the_final_lease():
    async def scenario():
        manager = ReleaseManager(create_instance({"name": "host"}))
        release = await manager.aprepare(Remote("catalog", StaticContainer({".": lambda: 1}), type="module"))
        await manager.apromote(release)
        async with manager.alease("catalog"):
            await manager.aretire(release)
            waiting = asyncio.create_task(release.await_retired(timeout=5))
            await asyncio.sleep(0)
            assert not waiting.done()
        await waiting
        await manager.aclose(wait=True)

    asyncio.run(scenario())


def test_async_shutdown_does_not_occupy_the_worker_needed_to_release_a_lease():
    async def scenario():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
        manager = ReleaseManager(create_instance({"name": "host"}))
        release = await manager.aprepare(Remote("catalog", StaticContainer({".": lambda: 1}), type="module"))
        await manager.apromote(release)
        async with manager.alease("catalog"):
            closing = asyncio.create_task(manager.aclose(wait=True, timeout=2))
            while not manager.snapshot()["closed"]:
                await asyncio.sleep(0)
        await closing
        assert release.status == "retired"
        assert not manager.host.options.remotes

    asyncio.run(scenario())


def test_async_shutdown_waits_for_preparing_candidates_to_clean_up():
    async def scenario():
        manager = ReleaseManager(create_instance({"name": "host"}))
        started, finish = Event(), Event()
        cleaned = []

        def validate(release):
            started.set()
            assert finish.wait(5)

        preparing = asyncio.create_task(manager.aprepare(
            Remote("catalog", StaticContainer({".": lambda: 1}), type="module"),
            validate=validate, cleanup=lambda release: cleaned.append(release.registration),
        ))
        assert await asyncio.to_thread(started.wait, 5)
        closing = asyncio.create_task(manager.aclose(wait=True, timeout=2))
        while not manager.snapshot()["closed"]:
            await asyncio.sleep(0)
        assert not closing.done()
        finish.set()
        with pytest.raises(RuntimeError, match="closed while"):
            await preparing
        await closing
        assert len(cleaned) == 1
        assert not manager.host.options.remotes

    asyncio.run(scenario())

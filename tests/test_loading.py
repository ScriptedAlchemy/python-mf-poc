import threading

import pytest

from module_federation.runtime.errors import FederationError
from module_federation.runtime.types import Loading


def test_loading_runs_once_and_keeps_value():
    calls = []
    loading = Loading(lambda: calls.append(1) or "factory")
    assert loading.result() == "factory"
    assert loading.result() == "factory"
    assert calls == [1]


def test_loading_keeps_the_same_failure():
    failure = ValueError("getter failed")
    calls = []

    def fail():
        calls.append(1)
        raise failure

    loading = Loading(fail)
    for _ in range(2):
        with pytest.raises(ValueError) as info:
            loading.result()
        assert info.value is failure
    assert calls == [1]


def test_loading_reentry_is_a_federation_error():
    holder = {}
    holder["loading"] = Loading(lambda: holder["loading"].result())
    with pytest.raises(FederationError):
        holder["loading"].result()


def in_threads(*fns, timeout=5):
    """Runs each callable on its own thread; a callable still running at the timeout fails the test."""
    outcomes = [None] * len(fns)

    def run(index, fn):
        try:
            outcomes[index] = ("ok", fn())
        except BaseException as exc:  # noqa: BLE001 - the outcome is the assertion
            outcomes[index] = ("error", exc)

    threads = [threading.Thread(target=run, args=item, daemon=True) for item in enumerate(fns)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout)
    assert not any(thread.is_alive() for thread in threads), "a thread is still blocked"
    return outcomes


@pytest.mark.parametrize("fails", [False, True])
def test_a_second_thread_waits_for_the_first_threads_acquisition(fails):
    started, release = threading.Event(), threading.Event()
    failure = ValueError("getter failed")
    calls = []

    def acquire():
        calls.append(threading.get_ident())
        started.set()
        assert release.wait(5)
        if fails:
            raise failure
        return "factory"

    loading = Loading(acquire)

    def second():
        assert started.wait(5)
        threading.Timer(0.05, release.set).start()
        return loading.result()

    outcomes = in_threads(loading.result, second)
    assert len(calls) == 1
    assert outcomes == ([("error", failure)] * 2 if fails else [("ok", "factory")] * 2)


def test_a_circular_acquisition_across_threads_is_raised_not_hung():
    both_running = threading.Barrier(2, timeout=5)
    holder = {}

    def first():
        both_running.wait()
        return holder["second"].result()

    def second():
        both_running.wait()
        return holder["first"].result()

    holder["first"], holder["second"] = Loading(first), Loading(second)
    outcomes = in_threads(holder["first"].result, holder["second"].result)
    errors = [value for kind, value in outcomes if kind == "error"]
    assert errors and all(isinstance(error, FederationError) for error in errors)
    assert all(loading.settled for loading in holder.values())


def test_a_three_thread_cycle_is_raised_not_hung():
    all_running = threading.Barrier(3, timeout=5)
    loadings = []

    def waits_on(index):
        def acquire():
            all_running.wait()
            return loadings[(index + 1) % 3].result()

        return acquire

    loadings.extend(Loading(waits_on(index)) for index in range(3))
    outcomes = in_threads(*(loading.result for loading in loadings))
    assert any(kind == "error" and isinstance(value, FederationError) for kind, value in outcomes)

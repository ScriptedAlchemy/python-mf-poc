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

"""Release-checked host bindings for generated remote type contracts."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from .container.manifest import Manifest
from .runtime.core import ModuleFederation
from .runtime.hooks import call_sync, require_sync_callback


@dataclass(frozen=True)
class RemoteContract:
    request: str
    release_id: str
    remote_name: str
    expose: str
    version: str = ""


ReleaseValidator = Callable[[RemoteContract, Manifest], bool]


class ContractMismatchError(ValueError):
    """A selected release or fallback has not satisfied the generated contract."""


_active: ContextVar[object | None] = ContextVar("federation_contract_load", default=None)
_request_depth: ContextVar[int] = ContextVar("federation_contract_request_depth", default=0)
_validating_contracts: ContextVar[frozenset[tuple[int, str, str]]] = ContextVar(
    "federation_validating_contracts", default=frozenset(),
)


def load_checked(
    host: ModuleFederation,
    contract: RemoteContract,
    *,
    accept_release: ReleaseValidator | None = None,
) -> Any:
    """Load an expose after checking the exact container selected by the runtime.

    The check precedes expose execution. Container initialization and its
    runtime plugins can already have run. An optional validator explicitly
    accepts a different release; it receives metadata, not an executed expose.
    Error-hook fallbacks cannot bypass this check.
    """
    if accept_release is not None:
        require_sync_callback(accept_release, "Release validator")
    key = (id(host), contract.remote_name, contract.expose)
    if key in _validating_contracts.get():
        raise ContractMismatchError("A release validator must not recursively load its own contracted expose")
    operation = object()
    checked = False
    failure: ContractMismatchError | None = None
    validating = False
    finished = False

    def in_operation(args: Mapping[str, Any]) -> bool:
        return _active.get() is operation and args.get("origin") is host and not finished

    def before_request(args: Mapping[str, Any]) -> None:
        if in_operation(args):
            _request_depth.set(_request_depth.get() + 1)

    def matches(args: Mapping[str, Any]) -> bool:
        info = args.get("module_info", args.get("remote"))
        return (
            args.get("expose") == contract.expose
            and getattr(info, "name", None) == contract.remote_name
        )

    def before_get_expose(args: Mapping[str, Any]) -> None:
        nonlocal checked, failure, validating
        if not in_operation(args):
            return
        if validating and matches(args):
            failure = ContractMismatchError("A release validator must not recursively load its own contracted expose")
            raise failure
        if _request_depth.get() != 1:
            return
        if not matches(args):
            failure = ContractMismatchError(
                f"Remote {contract.request!r} was redirected to a different remote or expose; "
                "the selected factory has no generated release contract"
            )
            raise failure
        manifest = getattr(args.get("remote_entry_exports"), "manifest", None)
        actual = getattr(manifest, "release_id", None)
        if actual == contract.release_id and isinstance(actual, str):
            checked = True
            return
        if isinstance(manifest, Manifest) and accept_release is not None:
            validating = True
            validator_token = _validating_contracts.set(_validating_contracts.get() | {key})
            try:
                accepted = call_sync(accept_release, "Release validator", contract, manifest)
            finally:
                _validating_contracts.reset(validator_token)
                validating = False
            if failure is not None:
                raise failure
            if accepted is True:
                checked = True
                return
        failure = ContractMismatchError(
            f"Remote {contract.request!r} selected release {actual!r}; "
            f"generated types require {contract.release_id!r}. "
            "Regenerate types for the intended release or supply an explicit accept_release validator."
        )
        raise failure

    def after_load_remote(args: Mapping[str, Any]) -> None:
        nonlocal failure, finished
        if not in_operation(args):
            return
        depth = _request_depth.get()
        if depth == 1:
            finished = True
            if args.get("recovered"):
                failure = ContractMismatchError(
                    f"Remote {contract.request!r} returned an error-hook fallback without a verified release contract"
                )
        _request_depth.set(max(0, depth - 1))

    requests = host.remote_handler.hooks.lifecycle.before_request
    before = host.loader_hook.lifecycle.before_get_expose
    after = host.remote_handler.hooks.lifecycle.after_load_remote
    requests.on(before_request, prepend=True)
    before.on(before_get_expose, prepend=True)
    after.on(after_load_remote, prepend=True)
    token = _active.set(operation)
    depth_token = _request_depth.set(0)
    try:
        result = host.load_remote(contract.request)
        if failure is not None:
            raise failure
        if not checked:
            raise ContractMismatchError(
                f"Remote {contract.request!r} did not pass through its release check; "
                "a plugin may have redirected the request or supplied a fallback"
            )
        return result
    finally:
        _request_depth.reset(depth_token)
        _active.reset(token)
        requests.remove(before_request)
        before.remove(before_get_expose)
        after.remove(after_load_remote)


class BoundContracts:
    """Stable runtime support used by generated typed host packages."""

    def __init__(
        self,
        host: ModuleFederation,
        contracts: Mapping[str, RemoteContract],
        *,
        accept_release: ReleaseValidator | None = None,
    ) -> None:
        self._host = host
        self._contracts = dict(contracts)
        self._accept_release = accept_release

    def load(self, name: str) -> Any:
        return load_checked(self._host, self._contracts[name], accept_release=self._accept_release)

    async def aload(self, name: str) -> Any:
        return await asyncio.to_thread(self.load, name)

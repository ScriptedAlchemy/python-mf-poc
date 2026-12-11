"""Application-controlled remote deployment with leases over live Python objects.

Preparation uses a separate registration. Promotion changes only which release
new leases acquire; existing leases keep their registration and private imports
until they finish. Shared scopes retain normal federation semantics.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Iterable, Mapping
from collections import deque
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any
from uuid import uuid4

from .runtime.core import ModuleFederation
from .runtime.global_state import federation_lock
from .runtime.hooks import call_sync, require_sync_callback
from .runtime.module import compose_remote_request_id
from .runtime.types import Remote


class ReleaseValidationError(ValueError):
    """An application's validator rejected a prepared release."""


class ReleaseCleanupError(RuntimeError):
    def __init__(self, release: Release, cause: BaseException) -> None:
        super().__init__(f"Release {release.registration!r} was retired, but its cleanup failed: {cause}")
        self.release = release
        self.__cause__ = cause


@dataclass(frozen=True, eq=False)
class Release:
    """A prepared release. Keep a lease while using its exported objects."""

    name: str
    registration: str
    exports: Mapping[str, Any]
    release_id: str | None
    _manager: ReleaseManager = field(repr=False)
    _record: _State = field(repr=False)

    @property
    def status(self) -> str:
        return self._manager._state(self).status

    @property
    def leases(self) -> int:
        return self._manager._state(self).leases

    @property
    def cleanup_error(self) -> ReleaseCleanupError | None:
        return self._manager._state(self).error

    def wait_retired(self, timeout: float | None = None) -> None:
        """Wait for all leases and cleanup; raise a recorded cleanup error."""
        self._manager._wait(self, timeout)

    async def await_retired(self, timeout: float | None = None) -> None:
        await self._manager._await(self, timeout)


@dataclass
class _State:
    remote: Remote | None
    cleanup: Callable[[Release], Any] | None
    status: str = "prepared"
    leases: int = 0
    finalizing: bool = False
    preparing: bool = False
    preparer_thread: int | None = None
    finalizer_thread: int | None = None
    error: ReleaseCleanupError | None = None
    waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Future[None]]] = field(default_factory=list)


async def _finish(task: asyncio.Task[Any]) -> Any:
    """Finish already-started thread work even if cancellation is repeated."""
    while True:
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.done():
                return task.result()


class ReleaseManager:
    """Coordinate staged releases without imposing a web framework or executor.

    Callbacks are synchronous and run outside bookkeeping locks. The async
    methods run these same operations in worker threads. They defer cancellation
    until an operation finishes; a cancelled preparation retires its candidate.
    A completed promotion is never rolled back by cancellation.
    """

    def __init__(self, host: ModuleFederation, *, history_limit: int = 100) -> None:
        if history_limit < 0:
            raise ValueError("history_limit must be nonnegative")
        self.host = host
        self._condition = threading.Condition(threading.RLock())
        self._states: dict[Release, _State] = {}
        self._active: dict[str, Release] = {}
        self._closed = False
        self._preparing = 0
        self._preparing_threads: dict[int, int] = {}
        self._history: deque[dict[str, Any]] = deque(maxlen=history_limit)
        self._cleanup_failures: deque[str] = deque(maxlen=max(1, history_limit))
        self._close_waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Future[None]]] = []

    def _state(self, release: Release) -> _State:
        with self._condition:
            if release._manager is not self:
                raise ValueError("Release belongs to a different manager or was never prepared")
            return replace(release._record)

    def prepare(
        self,
        remote: Remote,
        *,
        exposes: Iterable[str] = (".",),
        validate: Callable[[Release], Any] | None = None,
        cleanup: Callable[[Release], Any] | None = None,
    ) -> Release:
        """Load and validate a candidate without changing the active release.

        A validator may raise or return ``False`` to reject it. A cleanup callback
        also runs for rejected candidates, before their import scopes are removed.
        Module import and shared-singleton side effects cannot be rolled back.
        """
        for label, callback in (("Release validator", validate), ("Release cleanup", cleanup)):
            if callback is not None:
                require_sync_callback(callback, label)
        requested = tuple(dict.fromkeys(exposes))
        if not requested or any(not isinstance(name, str) or not name for name in requested):
            raise ValueError("exposes must contain at least one nonempty expose name")
        staged = replace(remote, name=f"{remote.name}@{uuid4().hex}", alias=None)
        with self._condition:
            if self._closed:
                raise RuntimeError("Release manager is closed")
            self._preparing += 1
            thread = threading.get_ident()
            self._preparing_threads[thread] = self._preparing_threads.get(thread, 0) + 1
        candidate: Release | None = None
        try:
            self.host.register_remotes([staged])
            exports = {name: self.host.load_remote(compose_remote_request_id(staged.name, name)) for name in requested}
            with federation_lock:
                module = self.host.module_cache.get(staged.name)
                entry = module.remote_entry_exports if module is not None else None
            # Raw entries may implement attributes with application code.
            manifest = getattr(entry, "manifest", None)
            identity = getattr(manifest, "release_id", None)
            state = _State(staged, cleanup, status="preparing", preparing=True, preparer_thread=thread)
            candidate = Release(remote.name, staged.name, MappingProxyType(exports), identity, self, state)
            with self._condition:
                self._states[candidate] = state
                if self._closed:
                    raise RuntimeError("Release manager closed while the candidate was preparing")
            if validate is not None and call_sync(validate, "Release validator", candidate) is False:
                raise ReleaseValidationError(f"Release {candidate.registration!r} was rejected by its validator")
            with self._condition:
                if self._closed:
                    raise RuntimeError("Release manager closed while the candidate was preparing")
                state = self._states[candidate]
                if state.status != "preparing":
                    raise RuntimeError(f"Release {candidate.registration!r} was retired while the candidate was preparing")
                state.preparing, state.status = False, "prepared"
                state.preparer_thread = None
            return candidate
        except BaseException as failure:
            if candidate is None:
                self.host.remove_remote(staged)
            else:
                with self._condition:
                    self._states[candidate].preparing = False
                    self._states[candidate].preparer_thread = None
                try:
                    self.retire(candidate)
                except BaseException as cleanup_failure:
                    raise BaseExceptionGroup("Release preparation and cleanup both failed", [failure, cleanup_failure]) from None
            raise
        finally:
            with self._condition:
                self._preparing -= 1
                self._preparing_threads[thread] -= 1
                if not self._preparing_threads[thread]:
                    del self._preparing_threads[thread]
                self._condition.notify_all()
            self._notify_closed()

    async def aprepare(self, remote: Remote, **kwargs: Any) -> Release:
        task = asyncio.create_task(asyncio.to_thread(self.prepare, remote, **kwargs))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            try:
                candidate = await _finish(task)
            except BaseException:
                pass  # Preparation already cleaned its own registration.
            else:
                await _finish(asyncio.create_task(asyncio.to_thread(self.retire, candidate)))
            raise

    def active(self, name: str) -> Release | None:
        with self._condition:
            return self._active.get(name)

    def promote(self, release: Release) -> Release | None:
        """Atomically route new leases to this release, returning its predecessor.

        Retirement of the predecessor begins after the switch. If its cleanup
        raises, the promotion remains committed and the error names that retired
        release. Re-promoting the active release is a no-op.
        """
        with self._condition:
            if release._manager is not self:
                raise ValueError("Release belongs to a different manager")
            state = release._record
            if self._closed:
                raise RuntimeError("Release manager is closed")
            if self._active.get(release.name) is release:
                return release
            if state.status != "prepared":
                raise ValueError(f"Cannot promote a release in state {state.status!r}")
            previous = self._active.get(release.name)
            self._active[release.name] = release
            state.status = "active"
            if previous is not None:
                self._states[previous].status = "retiring"
        if previous is not None:
            self._finalize(previous, raise_errors=True)
        return previous

    async def apromote(self, release: Release) -> Release | None:
        return await self._async_operation(self.promote, release)

    def _acquire(self, name: str) -> Release:
        with self._condition:
            release = self._active.get(name)
            if release is None:
                raise LookupError(f"No active release for {name!r}")
            self._states[release].leases += 1
            return release

    def _release(self, release: Release) -> None:
        with self._condition:
            self._states[release].leases -= 1
        # A cleanup error must not replace the result/error of the leased work.
        # wait_retired(), close(), and inspection expose the recorded error.
        self._finalize(release, raise_errors=False)

    @contextmanager
    def lease(self, name: str):
        """Pin the active release for the entire operation, including streaming."""
        release = self._acquire(name)
        try:
            yield release
        finally:
            self._release(release)

    @asynccontextmanager
    async def alease(self, name: str):
        release = self._acquire(name)
        try:
            yield release
        finally:
            await self._async_operation(self._release, release)

    def retire(self, release: Release) -> None:
        """Stop issuing new leases; dispose after existing leases finish."""
        with self._condition:
            if release._manager is not self:
                raise ValueError("Release belongs to a different manager")
            state = release._record
            if self._active.get(release.name) is release:
                del self._active[release.name]
            if state.status != "retired":
                state.status = "retiring"
        self._finalize(release, raise_errors=True)

    async def aretire(self, release: Release) -> None:
        await self._async_operation(self.retire, release)

    def _finalize(self, release: Release, *, raise_errors: bool) -> None:
        with self._condition:
            state = release._record
            if state.status != "retiring" or state.leases or state.finalizing or state.preparing:
                return
            state.finalizing = True
            state.finalizer_thread = threading.get_ident()
        failures: list[BaseException] = []
        try:
            if state.cleanup is not None:
                call_sync(state.cleanup, "Release cleanup", release)
        except BaseException as exc:
            failures.append(exc)
        try:
            assert state.remote is not None
            self.host.remove_remote(state.remote)
        except BaseException as exc:
            failures.append(exc)
        error = None
        if failures:
            cause = failures[0] if len(failures) == 1 else BaseExceptionGroup("Release cleanup failed", failures)
            error = ReleaseCleanupError(release, cause)
        with self._condition:
            state.status, state.error = "retired", error
            state.finalizing = False
            state.finalizer_thread = None
            state.cleanup = None
            state.remote = None
            self._states.pop(release, None)
            self._history.append(self._describe(release, state))
            if error is not None:
                self._cleanup_failures.append(str(error))
            waiters, state.waiters = state.waiters, []
            self._condition.notify_all()
        self._notify_waiters(waiters)
        self._notify_closed()
        if error is not None and raise_errors:
            raise error

    def _notify_waiters(self, waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Future[None]]]) -> None:
        for loop, future in waiters:
            try:
                loop.call_soon_threadsafe(self._notify, future)
            except RuntimeError:
                pass  # A caller may have closed its event loop while retiring.

    def _notify_closed(self) -> None:
        with self._condition:
            if not self._closed or self._preparing or self._states:
                return
            waiters, self._close_waiters = self._close_waiters, []
        self._notify_waiters(waiters)

    @staticmethod
    def _notify(future: asyncio.Future[None]) -> None:
        if not future.done():
            future.set_result(None)

    def _wait(self, release: Release, timeout: float | None) -> None:
        with self._condition:
            if release._manager is not self:
                raise ValueError("Release belongs to a different manager")
            state = release._record
            self._check_wait(state)
            if not self._condition.wait_for(lambda: state.status == "retired", timeout):
                raise TimeoutError(f"Release {release.registration!r} still has active leases or cleanup")
            error = state.error
        if error is not None:
            raise error

    async def _await(self, release: Release, timeout: float | None) -> None:
        loop = asyncio.get_running_loop()
        future: asyncio.Future[None] = loop.create_future()
        waiter = loop, future
        with self._condition:
            if release._manager is not self:
                raise ValueError("Release belongs to a different manager")
            state = release._record
            self._check_wait(state)
            if state.status == "retired":
                future.set_result(None)
            else:
                state.waiters.append(waiter)
        try:
            await asyncio.wait_for(future, timeout)
        finally:
            with self._condition:
                if waiter in state.waiters:
                    state.waiters.remove(waiter)
        if state.error is not None:
            raise state.error

    @staticmethod
    def _check_wait(state: _State) -> None:
        if state.status != "retired" and threading.get_ident() in (state.preparer_thread, state.finalizer_thread):
            raise RuntimeError("Cannot wait for retirement from this release's own preparation or cleanup callback")

    def close(self, *, wait: bool = False, timeout: float | None = None) -> None:
        """Retire all releases. ``wait=True`` also waits for preparations and leases.

        Calling this repeatedly never repeats application cleanup. Do not wait
        while holding a lease that the same thread/task must release.
        """
        self._close_releases(self._start_close(wait))
        if wait:
            with self._condition:
                if not self._condition.wait_for(lambda: not self._preparing and not self._states, timeout):
                    raise TimeoutError("Release manager still has preparations, leases, or cleanup in progress")
        self._raise_cleanup_errors()

    def _start_close(self, wait: bool) -> list[Release]:
        with self._condition:
            if wait and (threading.get_ident() in self._preparing_threads or
                         any(state.finalizer_thread == threading.get_ident() for state in self._states.values())):
                raise RuntimeError("Cannot wait for manager shutdown from its own preparation or cleanup callback; use close(wait=False)")
            self._closed = True
            self._active.clear()
            releases = list(self._states)
            for state in self._states.values():
                if state.status != "retired":
                    state.status = "retiring"
            return releases

    def _close_releases(self, releases: list[Release]) -> None:
        for release in releases:
            self._finalize(release, raise_errors=False)

    def _raise_cleanup_errors(self) -> None:
        with self._condition:
            errors = [RuntimeError(message) for message in self._cleanup_failures]
        if errors:
            raise ExceptionGroup("Release cleanup failed", errors)

    async def aclose(self, *, wait: bool = False, timeout: float | None = None) -> None:
        releases = self._start_close(wait)

        async def finish() -> None:
            await asyncio.to_thread(self._close_releases, releases)
            if wait:
                await self._await_closed(timeout)
            self._raise_cleanup_errors()

        task = asyncio.create_task(finish())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await _finish(task)
            raise

    async def _await_closed(self, timeout: float | None) -> None:
        loop = asyncio.get_running_loop()
        future: asyncio.Future[None] = loop.create_future()
        waiter = loop, future
        with self._condition:
            if not self._preparing and not self._states:
                future.set_result(None)
            else:
                self._close_waiters.append(waiter)
        try:
            await asyncio.wait_for(future, timeout)
        except TimeoutError:
            raise TimeoutError("Release manager still has preparations, leases, or cleanup in progress") from None
        finally:
            with self._condition:
                if waiter in self._close_waiters:
                    self._close_waiters.remove(waiter)

    @staticmethod
    async def _async_operation(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        task = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await _finish(task)
            raise

    def snapshot(self) -> dict[str, Any]:
        with self._condition:
            return {
                "closed": self._closed,
                "preparing": self._preparing,
                "active": {name: release.registration for name, release in self._active.items()},
                "releases": [self._describe(release, state) for release, state in self._states.items()],
                "retired": [{**row, "exposes": list(row["exposes"])} for row in self._history],
            }

    @staticmethod
    def _describe(release: Release, state: _State) -> dict[str, Any]:
        return {"name": release.name, "registration": release.registration, "release_id": release.release_id,
                "exposes": list(release.exports), "status": state.status, "leases": state.leases,
                "cleanup_error": str(state.error) if state.error else None}

    def __enter__(self) -> ReleaseManager:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    async def __aenter__(self) -> ReleaseManager:
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.aclose()


__all__ = ["Release", "ReleaseManager", "ReleaseValidationError", "ReleaseCleanupError"]

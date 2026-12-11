"""Bounded, verified archive-byte caching independent of Python module identity."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from hashlib import sha256
from math import isfinite
from threading import BoundedSemaphore, RLock
from time import monotonic
from urllib.request import Request, urlopen

from ..runtime.types import Loading
from ..runtime.errors import RUNTIME_016, coded_error


def verify_archive(contents: bytes, digest: str, size: int, location: str | None = None) -> None:
    """Verify bytes before admitting them to any source archive or shared cache."""
    if not isinstance(contents, bytes):
        raise TypeError("Archive acquisition must return bytes")
    actual = sha256(contents).hexdigest()
    if actual != digest:
        coded_error(RUNTIME_016, {"archiveUrl": location, "expectedDigest": digest, "actualDigest": actual})
    if len(contents) != size:
        coded_error(RUNTIME_016, {"archiveUrl": location, "expectedSize": size, "actualSize": len(contents)})


class ArtifactCache:
    """An explicitly shared LRU cache of verified archive bytes.

    Every acquisition is verified before insertion. Only bytes are shared;
    every container still owns its import scope and initialized modules.
    Concurrent cache misses join one acquisition, and failed acquisitions can
    be retried. No callback, import, or wait runs under the cache lock.
    """

    def __init__(self, max_bytes: int = 64 * 1024 * 1024) -> None:
        if type(max_bytes) is not int or max_bytes < 0:
            raise ValueError("max_bytes must be a non-negative integer")
        self.max_bytes = max_bytes
        self._lock = RLock()
        self._entries: OrderedDict[tuple[str, int], bytes] = OrderedDict()
        self._pending: dict[tuple[str, int], Loading] = {}
        self._size = 0
        self._hits = self._misses = 0

    def get_or_load(self, digest: str, size: int, load: Callable[[], bytes], *, location: str | None = None) -> bytes:
        key = digest, size
        with self._lock:
            cached = self._entries.get(key)
            if cached is not None:
                self._entries.move_to_end(key)
                self._hits += 1
                return cached
            loading = self._pending.get(key)
            if loading is None:
                self._misses += 1

                def acquire() -> bytes:
                    try:
                        contents = load()
                        verify_archive(contents, digest, size, location)
                        with self._lock:
                            if len(contents) <= self.max_bytes:
                                self._entries[key] = contents
                                self._size += len(contents)
                                while self._size > self.max_bytes:
                                    _, previous = self._entries.popitem(last=False)
                                    self._size -= len(previous)
                        return contents
                    finally:
                        with self._lock:
                            if self._pending.get(key) is loading:
                                del self._pending[key]

                loading = Loading(acquire)
                self._pending[key] = loading
        return loading.result()

    def clear(self) -> None:
        """Discard retained bytes without interrupting active acquisitions."""
        with self._lock:
            self._entries.clear()
            self._size = 0

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                "entries": len(self._entries), "bytes": self._size,
                "pending": len(self._pending), "hits": self._hits,
                "misses": self._misses, "max_bytes": self.max_bytes,
            }


class FetchPolicy:
    """Timeout and concurrency bounds for the built-in HTTP transport.

    Plugin-provided fetch callbacks retain ownership of their own transport.
    No user callback runs while a built-in transport slot is held.
    """

    def __init__(self, timeout: float = 10.0, max_parallel: int = 4, cache: ArtifactCache | None = None) -> None:
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be a finite positive number")
        if type(max_parallel) is not int or max_parallel < 1:
            raise ValueError("max_parallel must be a positive integer")
        self.timeout = float(timeout)
        self.max_parallel = max_parallel
        self.cache = cache
        self._slots = BoundedSemaphore(max_parallel)

    def fetch(self, request: Request) -> bytes:
        started = monotonic()
        if not self._slots.acquire(timeout=self.timeout):
            raise TimeoutError("Timed out waiting for a federation transport slot")
        try:
            remaining = self.timeout - (monotonic() - started)
            if remaining <= 0:
                raise TimeoutError("Federation fetch deadline expired before connection")
            with urlopen(request, timeout=remaining) as response:
                return response.read()
        finally:
            self._slots.release()

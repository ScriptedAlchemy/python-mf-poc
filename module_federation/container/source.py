"""Read and verify a manifest and its source archive without running remote code."""

from __future__ import annotations

import json
import tokenize
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from http.client import HTTPException
from io import BytesIO
from threading import RLock
from typing import TYPE_CHECKING, Any, Literal
from zipfile import BadZipFile, ZipFile

from .._locations import file_path, is_url, resolve_entry
from ..runtime.errors import FederationError, RUNTIME_003, RUNTIME_008, RUNTIME_013, coded_error
from ..runtime.payloads import FetchOptions
from ..runtime.types import Loading
from .artifacts import FetchPolicy, verify_archive
from .manifest import Manifest

if TYPE_CHECKING:
    from ..runtime.core import ModuleFederation
    from ..runtime.types import RemoteInfo

TIMEOUT_SECONDS = 10.0


def _fetch(
    location: str,
    origin: ModuleFederation,
    remote_info: RemoteInfo | None,
    resource_type: Literal["manifest", "archive"],
    context: dict[str, Any] | None,
    policy: FetchPolicy | None = None,
) -> bytes:
    http = is_url(location)
    if http:
        init: FetchOptions = {"method": "GET", "headers": {}}
        resource_context = {**(context or {}), "url": location, "resource_type": resource_type}
        answered = origin.loader_hook.lifecycle.fetch.emit(location, init, remote_info, resource_context)
        if answered is not None and answered is not False:
            if isinstance(answered, str) and resource_type == "manifest":
                return answered.encode("utf-8")
            if isinstance(answered, bytes):
                return answered
            raise TypeError(f"A fetch hook must return bytes for {resource_type} at {location}")
    try:
        if not http:
            return file_path(location).read_bytes()
        request = urllib.request.Request(location, headers=init["headers"], method=init["method"])
        if policy is not None:
            return policy.fetch(request)
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return response.read()
    except (HTTPException, OSError, ValueError) as exc:
        if isinstance(exc, urllib.error.HTTPError):
            exc.close()
        detail = f"{type(exc).__name__}: {exc}"
        remote = remote_info.name if remote_info else None
        if resource_type == "manifest":
            coded_error(
                RUNTIME_003, {"manifestUrl": location, "moduleName": remote, "hostName": origin.name},
                detail, retry_entry=True,
            )
        coded_error(RUNTIME_008, {"remoteName": remote, "resourceUrl": location}, detail)


class ArchivedSources:
    loaded = True

    def __init__(self, location: str, archive: ZipFile) -> None:
        self.location = location
        self.archive = archive

    def read_bytes(self, member: str) -> bytes:
        """Read an archive member without assuming it is Python source."""
        return self.archive.read(member)

    def names(self) -> tuple[str, ...]:
        return tuple(self.archive.namelist())

    def read(self, member: str) -> tuple[str, str]:
        origin = f"{self.location}/{member}"
        try:
            data = self.archive.read(member)
            encoding, _ = tokenize.detect_encoding(BytesIO(data).readline)
            return data.decode(encoding), origin
        except (BadZipFile, NotImplementedError, RuntimeError, SyntaxError, UnicodeError) as exc:
            coded_error(RUNTIME_008, {"resourceUrl": origin}, f"{type(exc).__name__}: {exc}")


def load_sources(
    location: str,
    origin: ModuleFederation,
    remote_info: RemoteInfo | None = None,
    context: dict[str, Any] | None = None,
    *,
    policy: FetchPolicy | None = None,
    lazy: bool = False,
    validate_environment: bool = True,
) -> tuple[Manifest, ArchivedSources | LazyArchivedSources]:
    def read_manifest() -> Manifest:
        raw = _fetch(location, origin, remote_info, "manifest", context, policy)
        try:
            manifest = Manifest.parse(json.loads(raw), location)
            if validate_environment:
                manifest.check_environment()
            return manifest
        except ValueError as exc:
            coded_error(RUNTIME_013, {"manifestUrl": location}, f"{type(exc).__name__}: {exc}")

    def read_archive(manifest: Manifest) -> tuple[str, bytes]:
        file = manifest.archive.file
        url = resolve_entry(location, urllib.parse.quote(file) if is_url(location) else file)

        def acquire() -> bytes:
            return _fetch(url, origin, remote_info, "archive", context, policy)

        cache = policy.cache if policy is not None else None
        if cache is not None:
            contents = cache.get_or_load(manifest.archive.sha256, manifest.archive.size, acquire, location=url)
        else:
            contents = acquire()
            verify_archive(contents, manifest.archive.sha256, manifest.archive.size, url)
        return url, contents

    manifest = read_manifest()
    if lazy:
        # Capture this descriptor. Once its shares have been registered it is
        # never safe to silently substitute a newer manifest after a failed
        # archive acquisition. A caller can explicitly register a new release.
        pinned = manifest

        def acquire_pinned() -> ArchivedSources:
            try:
                url, contents = read_archive(pinned)
            except Exception as exc:
                exc.add_note(
                    f"Deferred archive belongs to release {pinned.release_id}. "
                    "Keep that release's artifacts available, or explicitly register its replacement."
                )
                raise
            return _open_archive(pinned, url, contents)

        archive_url = resolve_entry(location, urllib.parse.quote(manifest.archive.file) if is_url(location) else manifest.archive.file)
        return manifest, LazyArchivedSources(archive_url, acquire_pinned)
    try:
        archive_url, contents = read_archive(manifest)
    except (FederationError, FileNotFoundError, urllib.error.HTTPError) as exc:
        if isinstance(exc, FederationError) and exc.code != RUNTIME_008:
            raise
        # A rebuild may have retired the archive after we read its manifest.
        current = read_manifest()
        if current.archive == manifest.archive:
            raise
        manifest = current
        archive_url, contents = read_archive(manifest)
    return manifest, _open_archive(manifest, archive_url, contents)


def _open_archive(manifest: Manifest, archive_url: str, contents: bytes) -> ArchivedSources:
    try:
        archive = ZipFile(BytesIO(contents))
    except BadZipFile as exc:
        coded_error(RUNTIME_008, {"resourceUrl": archive_url}, str(exc))
    members = archive.namelist()
    files = set(members)
    missing = sorted({m.file for m in manifest.modules.values() if m.file is not None} - files)
    if missing or len(members) != len(files):
        archive.close()
        coded_error(RUNTIME_008, {"resourceUrl": archive_url}, f"Missing archive members: {missing!r}" if missing else "Duplicate archive members")
    return ArchivedSources(archive_url, archive)


class LazyArchivedSources:
    """One pinned descriptor's deferred, verified source acquisition."""

    def __init__(self, location: str, acquire: Callable[[], ArchivedSources]) -> None:
        self.location = location
        self._acquire = acquire
        self._lock = RLock()
        self._loading: Loading | None = None

    @property
    def loaded(self) -> bool:
        """Whether bytes are available, without acquiring or waiting for them."""
        loading = self._loading
        return loading is not None and loading.fulfilled_value is not None

    def preload(self) -> ArchivedSources:
        with self._lock:
            loading = self._loading
            if loading is None:
                loading = self._loading = Loading(self._acquire)
        try:
            return loading.result()
        except BaseException:
            with self._lock:
                if self._loading is loading and loading.settled:
                    self._loading = None
            raise

    @property
    def archive(self) -> ZipFile:
        return self.preload().archive

    def read(self, member: str) -> tuple[str, str]:
        return self.preload().read(member)

    def read_bytes(self, member: str) -> bytes:
        return self.preload().read_bytes(member)

    def names(self) -> tuple[str, ...]:
        return self.preload().names()

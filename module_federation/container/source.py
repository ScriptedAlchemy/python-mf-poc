"""Read and verify a manifest and its source archive without running remote code."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from hashlib import sha256
from http.client import HTTPException
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from zipfile import BadZipFile, ZipFile

from ..runtime.errors import FederationError, RUNTIME_003, RUNTIME_008, RUNTIME_013, RUNTIME_016, coded_error
from ..runtime.payloads import FetchOptions
from .manifest import Manifest

if TYPE_CHECKING:
    from ..runtime.core import ModuleFederation
    from ..runtime.types import RemoteInfo

TIMEOUT_SECONDS = 10.0


def is_url(location: str) -> bool:
    return urllib.parse.urlparse(location).scheme in ("http", "https")


def _file_path(location: str) -> Path:
    if location.startswith("file://"):
        parts = urllib.parse.urlsplit(location)
        path = f"//{parts.netloc}{parts.path}" if parts.netloc and parts.netloc != "localhost" else parts.path
        return Path(urllib.request.url2pathname(path))
    return Path(location)


def resolve_entry(location: str, entry: str) -> str:
    if is_url(entry) or entry.startswith("file://"):
        return entry
    if is_url(location):
        return urllib.parse.urljoin(location, entry)
    return str((_file_path(location).resolve().parent / entry).resolve())


def _fetch(
    location: str,
    origin: ModuleFederation,
    remote_info: RemoteInfo | None,
    resource_type: Literal["manifest", "archive"],
    context: dict[str, Any] | None,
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
            return _file_path(location).read_bytes()
        request = urllib.request.Request(location, headers=init["headers"], method=init["method"])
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
    def __init__(self, location: str, archive: ZipFile) -> None:
        self.location = location
        self.archive = archive

    def read(self, member: str) -> tuple[str, str]:
        origin = f"{self.location}/{member}"
        try:
            return self.archive.read(member).decode("utf-8"), origin
        except (BadZipFile, NotImplementedError, RuntimeError, UnicodeError) as exc:
            coded_error(RUNTIME_008, {"resourceUrl": origin}, f"{type(exc).__name__}: {exc}")


def load_sources(
    location: str,
    origin: ModuleFederation,
    remote_info: RemoteInfo | None = None,
    context: dict[str, Any] | None = None,
) -> tuple[Manifest, ArchivedSources]:
    def read_manifest() -> Manifest:
        raw = _fetch(location, origin, remote_info, "manifest", context)
        try:
            return Manifest.parse(json.loads(raw), location)
        except ValueError as exc:
            coded_error(RUNTIME_013, {"manifestUrl": location}, f"{type(exc).__name__}: {exc}")

    def read_archive(manifest: Manifest) -> tuple[str, bytes]:
        file = manifest.archive.file
        url = resolve_entry(location, urllib.parse.quote(file) if is_url(location) else file)
        return url, _fetch(url, origin, remote_info, "archive", context)

    manifest = read_manifest()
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
    digest = sha256(contents).hexdigest()
    if digest != manifest.archive.sha256:
        coded_error(RUNTIME_016, {"archiveUrl": archive_url, "expectedDigest": manifest.archive.sha256, "actualDigest": digest})
    if len(contents) != manifest.archive.size:
        coded_error(RUNTIME_016, {"archiveUrl": archive_url, "expectedSize": manifest.archive.size, "actualSize": len(contents)})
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
    return manifest, ArchivedSources(archive_url, archive)

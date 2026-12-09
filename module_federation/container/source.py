"""Where a container's files come from: an HTTP base URL or a directory.

HTTP reads go through the loading instance's ``fetch`` hook, so a plugin can
rewrite, authenticate or serve them; when no plugin answers, urllib fetches.
"""

from __future__ import annotations

import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from ..runtime.core import ModuleFederation
from ..runtime.errors import coded_error
from ..runtime.types import RemoteInfo

TIMEOUT_SECONDS = 10.0


def is_url(location: str) -> bool:
    return urllib.parse.urlparse(location).scheme in ("http", "https")


def fetch_text(
    url: str,
    origin: ModuleFederation,
    remote_info: RemoteInfo | None,
    code: str,
    args: dict[str, Any],
    resource_type: str,
    context: dict[str, Any] | None = None,
) -> str:
    init: dict[str, Any] = {"method": "GET", "headers": {}}
    resource_context = {**(context or {}), "url": url, "resource_type": resource_type}
    answered = origin.loader_hook.lifecycle.fetch.emit(url, init, remote_info, resource_context)
    if answered is not None and answered is not False:
        return answered.decode("utf-8") if isinstance(answered, bytes) else str(answered)
    request = urllib.request.Request(url, headers=init["headers"], method=init["method"])
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:  # noqa: S310 - remote code is trusted, as in JS MF
            return response.read().decode("utf-8")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        coded_error(code, args, f"{type(exc).__name__}: {exc}", retry_entry=resource_type == "manifest")


class Source:
    """Reads files relative to a container's manifest location."""

    def __init__(
        self,
        base: str,
        origin: ModuleFederation | None = None,
        remote_info: RemoteInfo | None = None,
        context: dict[str, Any] | None = None,
    ) -> None:
        self.base = base
        self.origin = origin
        self.remote_info = remote_info
        self.context = context

    @classmethod
    def for_manifest(
        cls, location: str, origin: ModuleFederation, remote_info: RemoteInfo | None, context: dict[str, Any] | None = None
    ) -> Source:
        if is_url(location):
            return cls(urllib.parse.urljoin(location, "."), origin, remote_info, context)
        path = Path(location.removeprefix("file://")).resolve()
        return cls(str(path.parent), origin, remote_info, context)

    def read(self, relative: str, code: str) -> tuple[str, str]:
        """Returns ``(text, origin)``; ``origin`` names the file in tracebacks."""
        if is_url(self.base):
            url = urllib.parse.urljoin(self.base, urllib.parse.quote(relative))
            assert self.origin is not None
            name = self.remote_info.name if self.remote_info else ""
            args = {"remoteName": name, "resourceUrl": url}
            return fetch_text(url, self.origin, self.remote_info, code, args, "module", self.context), url
        path = Path(self.base) / relative
        try:
            return path.read_text(encoding="utf-8"), str(path)
        except OSError as exc:
            name = self.remote_info.name if self.remote_info else ""
            coded_error(code, {"remoteName": name, "resourceUrl": str(path)}, f"{type(exc).__name__}: {exc}")

    def resolve_entry(self, entry: str) -> str:
        if is_url(entry) or entry.startswith("file://"):
            return entry
        if is_url(self.base):
            return urllib.parse.urljoin(self.base, entry)
        return str((Path(self.base) / entry).resolve())

"""Resolve local paths, file URIs and HTTP locations for manifest entries."""

import urllib.parse
import urllib.request
from pathlib import Path


def is_url(location: str) -> bool:
    return urllib.parse.urlparse(location).scheme in ("http", "https")


def file_path(location: str) -> Path:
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
    return str((file_path(location).resolve().parent / entry).resolve())

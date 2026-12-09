"""Retry HTTP manifest and Python source fetches."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from copy import copy
from dataclasses import replace
from http.client import HTTPException
from time import sleep
from typing import TYPE_CHECKING, Literal, TypedDict
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import Request, urlopen

from ..runtime.errors import RUNTIME_003, RUNTIME_008, coded_error
from ..runtime.payloads import FetchPayload, LoadEntryErrorPayload
from ..runtime.plugin import FederationRuntimePlugin
from ..runtime.types import RemoteEntryExports

if TYPE_CHECKING:
    from ..runtime.core import ModuleFederation

logger = logging.getLogger(__name__)
ResourceType = Literal["manifest", "module", "remote_entry"]


class RetryAttempt(TypedDict):
    times: int
    domains: tuple[str, ...]
    url: str
    resource_type: ResourceType


class RetryQuery(TypedDict):
    times: int
    original_query: str


class RetryFetchOptions(TypedDict, total=False):
    method: str
    headers: dict[str, str]
    timeout: float


class RetryOptions(TypedDict, total=False):
    retry_times: int
    retry_delay: float | Callable[[int], float]
    fetch_options: RetryFetchOptions
    domains: Sequence[str]
    manifest_domains: Sequence[str]
    fallback_entry: str
    add_query: bool | Callable[[RetryQuery], str]
    on_retry: Callable[[RetryAttempt], None]
    on_success: Callable[[RetryAttempt], None]
    on_error: Callable[[RetryAttempt], None]


def retry(options: RetryOptions | None = None) -> FederationRuntimePlugin:
    """Retry transport failures, with an optional alternate manifest entry."""
    return _Retry(options or {})


class _Retry(FederationRuntimePlugin):
    name = "retry-plugin"

    def __init__(self, options: RetryOptions) -> None:
        self._retry_times = options.get("retry_times", 3)
        if isinstance(self._retry_times, bool) or not isinstance(self._retry_times, int) or self._retry_times < 0:
            raise ValueError("retry_times must be a non-negative integer")
        self._retry_delay = options.get("retry_delay", 1000)
        self._fetch_options = options.get("fetch_options", {})
        self._domains = tuple(options.get("domains", ()))
        self._manifest_domains = tuple(options.get("manifest_domains", ())) or self._domains
        self._fallback_entry = options.get("fallback_entry")
        self._add_query = options.get("add_query", False)
        self._on_retry = options.get("on_retry")
        self._on_success = options.get("on_success")
        self._on_error = options.get("on_error")
        self._host_name: str | None = None

    def apply(self, instance: ModuleFederation) -> _Retry:
        bound = copy(self)
        bound._host_name = instance.name
        return bound

    def _notify(
        self, callback: Callable[[RetryAttempt], None] | None, times: int, domains: tuple[str, ...],
        url: str, resource_type: ResourceType,
    ) -> None:
        if callback is not None:
            event = RetryAttempt(times=times, domains=domains, url=url, resource_type=resource_type)
            try:
                callback(event)
            except Exception:
                logger.exception("Retry callback failed for %s", resource_type)

    def _delay(self, times: int) -> None:
        delay = self._retry_delay(times) if callable(self._retry_delay) else self._retry_delay
        if delay > 0:
            sleep(delay / 1000)

    def _next_url(self, url: str, original_url: str, domains: tuple[str, ...], times: int) -> str:
        original = urlsplit(original_url)
        current = urlsplit(url)
        candidates = [urlsplit(domain if "://" in domain else f"{current.scheme}://{domain}") for domain in domains]
        start = next((i + 1 for i, candidate in enumerate(candidates) if candidate.netloc == current.netloc), 0)
        target = next(
            (candidate for candidate in candidates[start:] + candidates[:start] if candidate.netloc != current.netloc),
            current,
        )
        query = original.query
        if self._add_query:
            params = [(key, value) for key, value in parse_qsl(query, keep_blank_values=True) if key != "retryCount"]
            query = (
                self._add_query({"times": times, "original_query": urlencode(params)}).removeprefix("?")
                if callable(self._add_query) else urlencode([*params, ("retryCount", str(times))])
            )
        return original._replace(scheme=target.scheme, netloc=target.netloc, query=query).geturl()

    def fetch(self, args: FetchPayload) -> str | None:
        context = args["resource_context"]
        resource_type = context["resource_type"]
        if resource_type not in ("manifest", "module"):
            return None
        domains = self._manifest_domains if resource_type == "manifest" else self._domains
        url = original_url = args["url"]
        method = self._fetch_options.get("method", args["init"]["method"])
        headers = {**args["init"]["headers"], **self._fetch_options.get("headers", {})}
        timeout = self._fetch_options.get("timeout", 10.0)
        original_error: Exception | None = None
        for times in range(self._retry_times + 1):
            if times:
                url = self._next_url(url, original_url, domains, times)
                self._notify(self._on_retry, times, domains, url, resource_type)
                self._delay(times)
            try:
                with urlopen(Request(url, headers=headers, method=method), timeout=timeout) as response:
                    text = response.read().decode("utf-8")
            except (HTTPException, OSError, ValueError) as exc:
                if isinstance(exc, HTTPError):
                    exc.close()
                if original_error is None:
                    original_error = exc
            else:
                if times:
                    self._notify(self._on_success, times, domains, url, resource_type)
                return text

        self._notify(self._on_error, self._retry_times, domains, url, resource_type)
        remote = args["remote_info"]
        detail = f"{type(original_error).__name__}: {original_error}"
        if resource_type == "manifest":
            coded_error(
                RUNTIME_003, {"manifestUrl": original_url, "moduleName": remote.name if remote else None, "hostName": self._host_name},
                detail, retry_entry=True,
            )
        coded_error(RUNTIME_008, {"remoteName": remote.name if remote else "", "resourceUrl": original_url}, detail)

    def load_entry_error(self, args: LoadEntryErrorPayload) -> RemoteEntryExports | None:
        info = args["remote_info"]
        fallback = self._fallback_entry
        if not fallback or info.type != "manifest" or fallback == info.entry:
            return None
        self._notify(self._on_retry, 1, (), fallback, "remote_entry")
        self._delay(1)
        try:
            entry = args["get_remote_entry"](
                origin=args["origin"], remote_info=replace(info, entry=fallback),
                resource_context=args["resource_context"],
            )
        except Exception:
            self._notify(self._on_error, 1, (), fallback, "remote_entry")
            return None
        self._notify(self._on_success, 1, (), fallback, "remote_entry")
        return entry

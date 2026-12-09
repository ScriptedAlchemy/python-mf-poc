"""Emit structured runtime events through logging and a callback."""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from threading import local
from time import perf_counter, time
from typing import TYPE_CHECKING, Literal, TypedDict
from uuid import uuid4

from ..runtime import payloads as hooks
from ..runtime.module import compose_remote_request_id
from ..runtime.plugin import FederationRuntimePlugin
from ..runtime.types import Shared

if TYPE_CHECKING:
    from ..runtime.core import ModuleFederation

Status = Literal["start", "success", "error", "complete"]


class ObservabilityEvent(TypedDict):
    event_name: str
    phase: str
    status: Status
    trace_id: str
    request_id: str
    host_name: str
    timestamp: float
    duration: float
    remote: str | None
    expose: str | None
    shared: str | None
    scope: str | None
    shared_version: str | None
    shared_provider: str | None
    error_code: str | None
    error_type: str | None
    recovered: bool
    cached: bool
    resource_type: hooks.ResourceType | None
    url: str | None


class ObservabilityOptions(TypedDict, total=False):
    enabled: bool
    level: Literal["error", "summary", "verbose"]
    logger: logging.Logger
    on_event: Callable[[ObservabilityEvent], None]


def observability(options: ObservabilityOptions | None = None) -> FederationRuntimePlugin:
    """Observe runtime phases without changing hook return values."""
    return _Observer(options or {})


@dataclass(eq=False)
class _Trace:
    request_id: str
    trace_id: str = field(default_factory=lambda: uuid4().hex)
    started: float = field(default_factory=perf_counter)
    aliases: set[str] = field(default_factory=set)
    stages: dict[str, list[float]] = field(default_factory=dict)
    matching: bool = False
    request_error: BaseException | None = None
    standalone: bool = False

    def finish(self, phase: str) -> float:
        starts = self.stages.get(phase)
        return (perf_counter() - starts.pop()) * 1000 if starts else 0.0


class _Observer(FederationRuntimePlugin):
    name = "observability-plugin"

    def __init__(self, options: ObservabilityOptions, host_name: str = "") -> None:
        self._options = options
        self._host_name = host_name
        self._local = local()
        self._logger = options.get("logger", logging.getLogger(__name__))
        self._on_event = options.get("on_event")
        self._level = options.get("level", "verbose")

    def apply(self, instance: ModuleFederation) -> FederationRuntimePlugin | dict[str, object]:
        if not self._options.get("enabled", True):
            return {}
        return _Observer(self._options, instance.name)

    @property
    def _traces(self) -> deque[_Trace]:
        if not hasattr(self._local, "traces"):
            self._local.traces = deque(maxlen=256)
        return self._local.traces

    def _begin(self, request_id: str) -> _Trace:
        trace = _Trace(request_id)
        self._traces.append(trace)
        return trace

    def _find(self, request_id: str) -> _Trace:
        for trace in reversed(self._traces):
            if trace.request_id == request_id or request_id in trace.aliases:
                return trace
        return self._begin(request_id)

    def _finish(self, trace: _Trace) -> None:
        if trace in self._traces:
            self._traces.remove(trace)

    def _emit(
        self, name: str, phase: str, trace: _Trace, status: Status = "success",
        *, duration: float = 0.0, remote: str | None = None, expose: str | None = None,
        shared: str | None = None, scope: str | None = None, selected: Shared | None = None,
        error: BaseException | None = None, recovered: bool = False, cached: bool = False,
        resource_type: hooks.ResourceType | None = None, url: str | None = None,
    ) -> None:
        if self._level == "error" and error is None or self._level == "summary" and status == "start":
            return
        if error is not None and not recovered:
            status = "error"
        event = ObservabilityEvent(
            event_name=name, phase=phase, status=status, trace_id=trace.trace_id,
            request_id=trace.request_id, host_name=self._host_name, timestamp=time() * 1000,
            duration=duration, remote=remote, expose=expose, shared=shared, scope=scope,
            shared_version=selected.version if selected else None,
            shared_provider=selected.from_ if selected else None,
            error_code=getattr(error, "code", None), error_type=type(error).__name__ if error is not None else None,
            cached=cached, recovered=recovered, resource_type=resource_type, url=url,
        )
        self._logger.log(
            logging.WARNING if status == "error" else logging.INFO,
            "%s %s (%s)", name, trace.request_id, status, extra={"federation_event": event},
        )
        if self._on_event is not None:
            try:
                self._on_event(event)
            except Exception:
                self._logger.exception("Observability callback failed for %s", name)

    def _stage_start(
        self, name: str, phase: str, trace: _Trace, remote: str, expose: str | None = None,
    ) -> None:
        trace.stages.setdefault(phase, []).append(perf_counter())
        self._emit(name, phase, trace, "start", remote=remote, expose=expose)

    def before_request(self, args: hooks.BeforeRequestPayload) -> None:
        trace = self._begin(args["id"])
        trace.matching = True
        self._emit("before_request", "load_remote", trace, "start")

    def after_match_remote(self, args: hooks.AfterMatchRemotePayload) -> None:
        request_id = args["id"]
        trace = next((item for item in reversed(self._traces) if item.matching), None)
        if trace is None:
            trace = self._find(request_id)
        trace.matching = False
        trace.aliases.add(request_id)
        remote = args["remote_info"]
        if remote is not None:
            trace.aliases.add(compose_remote_request_id(remote.name, args["expose"]))
        self._emit(
            "after_match_remote", "match_remote", trace, error=args["error"] or trace.request_error,
            remote=remote.name if remote is not None else None, expose=args["expose"],
            duration=(perf_counter() - trace.started) * 1000,
            recovered=args["error"] is None and trace.request_error is not None,
        )

    def error_load_remote(self, args: hooks.ErrorLoadRemotePayload) -> None:
        trace = self._find(args["id"])
        trace.matching = args["lifecycle"] == "before_request"
        if trace.matching:
            trace.request_error = args["error"]
        self._emit("error_load_remote", "load_remote", trace, error=args["error"], expose=args["expose"])

    def after_load_remote(self, args: hooks.AfterLoadRemotePayload) -> None:
        trace = self._find(args["id"])
        remote = args["remote"]
        self._finish(trace)
        self._emit(
            "after_load_remote", "load_remote", trace, "complete",
            duration=(perf_counter() - trace.started) * 1000, remote=remote.name if remote else None,
            expose=args["expose"], error=args["error"], recovered=args["recovered"],
        )

    def load_entry(self, args: hooks.LoadEntryPayload) -> None:
        context = args["resource_context"]
        remote = args["remote_info"].name
        trace = self._find(context.get("id", remote) if context else remote)
        trace.standalone = context is None or context.get("initiator") != "load_remote"
        self._stage_start("load_entry", "remote_entry", trace, remote, context.get("expose") if context else None)

    def fetch(self, args: hooks.FetchPayload) -> None:
        context = args["resource_context"]
        remote = args["remote_info"].name if args["remote_info"] else None
        request_id = context.get("id") or remote or args["url"]
        self._emit(
            "fetch", "fetch", self._find(request_id), "start",
            remote=remote, resource_type=context["resource_type"], url=args["url"],
        )

    def after_load_entry(self, args: hooks.AfterLoadEntryPayload) -> None:
        context = args["resource_context"]
        remote = args["remote_info"].name
        trace = self._find(context.get("id", remote) if context else remote)
        trace.standalone = context is None or context.get("initiator") != "load_remote"
        duration = trace.finish("remote_entry")
        if trace.standalone and args["error"] is not None and not args["recovered"]:
            self._finish(trace)
        self._emit(
            "after_load_entry", "remote_entry", trace, duration=duration, remote=remote,
            expose=context.get("expose") if context else None, error=args["error"],
            cached=args["cached"], recovered=args["recovered"],
        )

    def before_init_remote(self, args: hooks.BeforeInitRemotePayload) -> None:
        remote = args["remote_info"].name
        self._stage_start("before_init_remote", "remote_entry_init", self._find(args["id"] or remote), remote)

    def after_init_remote(self, args: hooks.AfterInitRemotePayload) -> None:
        remote = args["remote_info"].name
        trace = self._find(args["id"] or remote)
        if trace.standalone:
            self._finish(trace)
        self._emit(
            "after_init_remote", "remote_entry_init", trace, duration=trace.finish("remote_entry_init"),
            remote=remote, error=args["error"], cached=args["cached"],
        )

    def before_get_expose(self, args: hooks.BeforeGetExposePayload) -> None:
        self._stage_start("before_get_expose", "expose", self._find(args["id"]), args["module_info"].name, args["expose"])

    def after_get_expose(self, args: hooks.AfterGetExposePayload) -> None:
        trace = self._find(args["id"])
        self._emit(
            "after_get_expose", "expose", trace, duration=trace.finish("expose"),
            remote=args["module_info"].name, expose=args["expose"], error=args["error"],
        )

    def before_execute_factory(self, args: hooks.BeforeExecuteFactoryPayload) -> None:
        self._stage_start(
            "before_execute_factory", "module_factory", self._find(args["id"]), args["module_info"].name, args["expose"]
        )

    def after_execute_factory(self, args: hooks.AfterExecuteFactoryPayload) -> None:
        trace = self._find(args["id"])
        self._emit(
            "after_execute_factory", "module_factory", trace, duration=trace.finish("module_factory"),
            remote=args["module_info"].name, expose=args["expose"], error=args["error"],
        )

    def after_register_share(self, args: hooks.AfterRegisterSharePayload) -> None:
        pkg = args["pkg_name"]
        self._emit(
            "after_register_share", "shared_registration", _Trace(f"shared:{pkg}"), "complete",
            shared=pkg, scope=args["scope"], selected=args["registered_shared"],
        )

    def before_load_share(self, args: hooks.BeforeLoadSharePayload) -> None:
        pkg = args["pkg_name"]
        self._emit("before_load_share", "shared", self._begin(f"shared:{pkg}"), "start", shared=pkg)

    def resolve_share(self, args: hooks.ResolveSharePayload) -> hooks.ResolveSharePayload:
        pkg = args["pkg_name"]
        trace = self._find(f"shared:{pkg}")
        resolver = args["resolver"]

        def resolve() -> Shared | None:
            started = perf_counter()
            selected = None
            error = None
            try:
                selected = resolver()
                return selected
            except Exception as exc:
                error = exc
                raise
            finally:
                self._emit(
                    "resolve_share", "shared_resolution", trace, duration=(perf_counter() - started) * 1000,
                    shared=pkg, scope=args["scope"], selected=selected, error=error,
                )

        return {**args, "resolver": resolve}

    def after_load_share(self, args: hooks.AfterLoadSharePayload) -> None:
        pkg = args["pkg_name"]
        trace = self._find(f"shared:{pkg}")
        self._finish(trace)
        self._emit(
            "after_load_share", "shared", trace, "complete",
            duration=(perf_counter() - trace.started) * 1000, shared=pkg, selected=args["selected_shared"],
        )

    def error_load_share(self, args: hooks.ErrorLoadSharePayload) -> None:
        pkg = args["pkg_name"]
        trace = self._find(f"shared:{pkg}")
        self._finish(trace)
        self._emit(
            "error_load_share", "shared", trace, "complete",
            duration=(perf_counter() - trace.started) * 1000, shared=pkg,
            error=args["error"], recovered=bool(args["recovered"]),
        )

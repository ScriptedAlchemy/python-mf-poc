"""Port of runtime-core src/module/index.ts and src/utils/load.ts (entry loading)."""

from __future__ import annotations

import importlib
import weakref
from typing import TYPE_CHECKING, Any

from .errors import (
    RUNTIME_001,
    RUNTIME_002,
    RUNTIME_008,
    RUNTIME_014,
    RUNTIME_015,
    FederationError,
    assert_,
    coded_error,
)
from .global_state import GLOBAL_LOADING, EntryLoading, ScopedEntry, federation_lock
from .hooks import call_sync, require_sync_callback
from .types import (
    DEFAULT_SCOPE,
    CircularLoading,
    InitScope,
    Loading,
    Remote,
    RemoteEntryExports,
    RemoteEntryInitOptions,
    RemoteInfo,
    ShareScope,
    ShareScopeMap,
    js_falsy,
)

if TYPE_CHECKING:
    from .core import ModuleFederation

_loading_origins: weakref.WeakKeyDictionary[Loading, Any] = weakref.WeakKeyDictionary()


def compose_remote_request_id(remote_name: str, expose: str | None = None) -> str:
    if not expose or expose == ".":
        return remote_name
    return f"{remote_name}/{expose[2:] if expose.startswith('./') else expose}"


def get_remote_info(remote: Remote) -> RemoteInfo:
    return RemoteInfo(
        name=remote.name,
        entry=remote.entry if remote.entry is not None else "",
        type=remote.type,
        share_scope=DEFAULT_SCOPE if js_falsy(remote.share_scope) else remote.share_scope,
        alias=remote.alias,
        version=remote.version,
    )


def get_remote_entry_unique_key(remote_info: RemoteInfo) -> str:
    entry = remote_info.entry
    return f"{remote_info.name}:{entry if isinstance(entry, str) else f'<object {id(entry):#x}>'}"


def _entry_url(remote_info: RemoteInfo) -> str:
    entry = remote_info.entry
    return entry if isinstance(entry, str) else repr(entry)


def _entry_error_args(remote_info: RemoteInfo) -> dict[str, Any]:
    return {"remoteName": remote_info.name, "remoteEntryUrl": _entry_url(remote_info), "remoteEntryKey": remote_info.name}


def _load_module_entry(remote_info: RemoteInfo) -> RemoteEntryExports:
    """``type="module"``: the entry is an object with init/get, or a ``pkg.mod:attr`` reference."""
    entry = remote_info.entry
    if not isinstance(entry, str):
        return entry
    module_name, _, attr = entry.partition(":")
    try:
        target: Any = importlib.import_module(module_name)
        for part in filter(None, attr.split(".")):
            target = getattr(target, part)
    except (ImportError, AttributeError) as exc:
        coded_error(RUNTIME_001, _entry_error_args(remote_info), f"{type(exc).__name__}: {exc}")
    return target


def _load_entry(
    origin: ModuleFederation,
    remote_info: RemoteInfo,
    resource_context: Any,
    in_error_handling: bool,
    loading: EntryLoading,
) -> Any:
    loader_hook = origin.loader_hook.lifecycle
    try:
        res = origin.remote_handler.hooks.lifecycle.load_entry.emit(
            {
                "origin": origin,
                "loader_hook": origin.loader_hook,
                "remote_info": remote_info,
                "remote_entry_exports": None,
                "resource_context": resource_context,
            }
        )
        if js_falsy(res):
            if remote_info.type != "module":
                coded_error(
                    RUNTIME_001,
                    _entry_error_args(remote_info),
                    f'No load_entry plugin loaded a remote of type "{remote_info.type}".',
                )
            res = _load_module_entry(remote_info)
        loader_hook.after_load_entry.emit(
            {
                "origin": origin, "remote_info": remote_info, "remote_entry_exports": _bind_entry(res, origin, remote_info),
                "resource_context": resource_context, "error": None, "recovered": False, "cached": False,
            }
        )
        return res
    except Exception as load_error:
        is_load_error = isinstance(load_error, FederationError) and (load_error.retry_entry or load_error.code == RUNTIME_008)
        if is_load_error and not in_error_handling:
            retries: list[tuple[RemoteEntryExports, ScopedEntry]] = []

            def retry_entry(**kwargs: Any) -> RemoteEntryExports:
                entry, cached = _get_remote_entry(**kwargs, _retry_from=loading)
                if isinstance(cached, ScopedEntry):
                    retries.append((entry, cached))
                return entry

            recovered = loader_hook.load_entry_error.emit(
                {
                    "get_remote_entry": retry_entry,
                    "origin": origin,
                    "remote_info": remote_info,
                    "remote_entry_exports": None,
                    "global_loading": GLOBAL_LOADING,
                    "unique_key": loading.key,
                    "resource_context": resource_context,
                }
            )
            if not js_falsy(recovered):
                loader_hook.after_load_entry.emit(
                    {
                        "origin": origin,
                        "remote_info": remote_info,
                        "remote_entry_exports": recovered,
                        "resource_context": resource_context,
                        "error": load_error,
                        "recovered": True,
                        "cached": False,
                    }
                )
                return next((cached for entry, cached in retries if entry is recovered), recovered)
        loader_hook.after_load_entry.emit(
            {
                "origin": origin, "remote_info": remote_info, "resource_context": resource_context,
                "error": load_error, "remote_entry_exports": None, "recovered": False, "cached": False,
            }
        )
        raise


def _bind_entry(entry: Any, origin: ModuleFederation, remote_info: RemoteInfo) -> RemoteEntryExports:
    return entry.get(origin, remote_info) if isinstance(entry, ScopedEntry) else entry


def _get_remote_entry(
    origin: ModuleFederation,
    remote_info: RemoteInfo,
    remote_entry_exports: RemoteEntryExports | None = None,
    resource_context: Any = None,
    *,
    _retry_from: EntryLoading | None = None,
    _module: Module | None = None,
) -> tuple[RemoteEntryExports, Any]:
    """Get the bound entry and the value shared across addresses in ``globalLoading``."""
    if not js_falsy(remote_entry_exports):
        origin.loader_hook.lifecycle.after_load_entry.emit(
            {
                "origin": origin,
                "remote_info": remote_info,
                "remote_entry_exports": remote_entry_exports,
                "resource_context": resource_context,
                "cached": True,
                "error": None,
                "recovered": False,
            }
        )
        return remote_entry_exports, None

    key = get_remote_entry_unique_key(remote_info)

    def load() -> Any:
        try:
            return _load_entry(origin, remote_info, resource_context, _retry_from is not None, acquisition)
        except BaseException:
            # A rejected load is dropped so a later call can retry; only this
            # attempt's own record is removed, never a newer one.
            with federation_lock:
                if GLOBAL_LOADING.get(key) is loading:
                    del GLOBAL_LOADING[key]
            raise

    with federation_lock:
        loading = GLOBAL_LOADING.get(key)
        publish = _retry_from is None or GLOBAL_LOADING.get(_retry_from.key) is _retry_from
        if loading is None:
            loading = acquisition = EntryLoading(key, load)
            if publish:
                GLOBAL_LOADING[key] = loading
            _loading_origins[loading] = origin
        if _retry_from is not None and publish:
            _retry_from.fallbacks[key] = loading
        if _module is not None:
            _module._entry_loading = loading
        started_here = _loading_origins.get(loading) is origin
    if started_here:
        cached = loading.result()
        return _bind_entry(cached, origin, remote_info), cached
    try:
        cached = loading.result()
        result = _bind_entry(cached, origin, remote_info)
    except BaseException as load_error:
        origin.loader_hook.lifecycle.after_load_entry.emit(
            {
                "origin": origin, "remote_info": remote_info, "resource_context": resource_context,
                "error": load_error, "remote_entry_exports": None, "recovered": False, "cached": False,
            }
        )
        raise
    origin.loader_hook.lifecycle.after_load_entry.emit(
        {
            "origin": origin, "remote_info": remote_info, "remote_entry_exports": result,
            "resource_context": resource_context, "error": None, "recovered": False, "cached": True,
        }
    )
    return result, cached


def create_remote_entry_init_options(
    remote_info: RemoteInfo, host_share_scope_map: ShareScopeMap, raw_init_scope: InitScope | None = None
) -> tuple[RemoteEntryInitOptions, ShareScope, InitScope]:
    scope_keys = remote_info.share_scope or DEFAULT_SCOPE
    keys = list(scope_keys) if isinstance(scope_keys, list) else [scope_keys]
    with federation_lock:
        for key in keys:
            if js_falsy(host_share_scope_map.get(key)):
                host_share_scope_map[key] = {}
        scope = host_share_scope_map[keys[0]]
    options = RemoteEntryInitOptions(
        version=remote_info.version or "",
        share_scope_keys=keys if isinstance(remote_info.share_scope, list) else keys[0],
        share_scope_map=host_share_scope_map,
    )
    return options, scope, raw_init_scope if raw_init_scope is not None else []


class Module:
    def __init__(self, remote_info: RemoteInfo, host: ModuleFederation) -> None:
        self.remote_info = remote_info
        self.host = host
        self.inited = False
        self._init: Loading | None = None
        self.remote_entry_exports: RemoteEntryExports | None = None
        self.injected = False
        self._entry_loading: Loading | None = None
        self._entry_cache_value: ScopedEntry | RemoteEntryExports | None = None
        self.lib: RemoteEntryExports | None = None

    def get_entry(self, expose: str | None = None, resource_context: Any = None) -> RemoteEntryExports:
        context = resource_context or {
            "initiator": "load_remote",
            "id": compose_remote_request_id(self.remote_info.name, expose),
            "resource_type": "remote_entry",
            "url": self.remote_info.entry,
            "expose": expose,
        }
        entry, cached = _get_remote_entry(
            origin=self.host,
            remote_info=self.remote_info,
            remote_entry_exports=self.remote_entry_exports,
            resource_context=context,
            _module=self,
        )
        assert_(not js_falsy(entry), f"remoteEntryExports is undefined \n {self.remote_info}")
        with federation_lock:
            self.remote_entry_exports = entry
            if cached is not None:
                self._entry_cache_value = cached
        return entry

    @property
    def initing(self) -> bool:
        return self._init is not None

    @property
    def initing_here(self) -> bool:
        loading = self._init
        return loading is not None and loading.running_here

    def init(
        self,
        id: str | None = None,
        raw_init_scope: InitScope | None = None,
        expose: str | None = None,
        resource_context: Any = None,
        *,
        skip_circular: bool = False,
    ) -> RemoteEntryExports:
        """Runs the container's ``init`` once. Another thread waits for the
        running init, as a JS caller awaits ``initPromise``; a re-entrant call
        on the thread running it sees the init as cached.

        ``skip_circular`` serves ``initialize_sharing``: when the thread
        running this init is itself waiting on the caller, return without
        waiting, as JS skips a module that is ``initing``.
        """
        loader = self.host.loader_hook.lifecycle
        entry = self.get_entry(expose, resource_context)
        event = {"id": id, "remote_info": self.remote_info, "remote_entry_exports": entry, "origin": self.host}
        with federation_lock:
            loading = None if self.inited else self._init
            first = not self.inited and loading is None
            if first:
                loading = self._init = Loading(lambda: self._run_init(entry, id, raw_init_scope))
        if loading is None or loading.running_here:
            loader.after_init_remote.emit({**event, "cached": True, "error": None})
            return entry
        cached = {"cached": not first}
        try:
            loading.result()
        except Exception as init_error:
            if skip_circular and isinstance(init_error, CircularLoading) and init_error.loading is loading:
                return entry
            loader.after_init_remote.emit({**event, **cached, "error": init_error})
            raise
        loader.after_init_remote.emit({**event, **cached, "error": None})
        return entry

    def _run_init(self, entry: RemoteEntryExports, id: str | None, raw_init_scope: InitScope | None) -> None:
        loader = self.host.loader_hook.lifecycle
        try:
            loader.before_init_remote.emit({"id": id, "remote_info": self.remote_info, "origin": self.host})
            init_options, share_scope, init_scope = create_remote_entry_init_options(
                self.remote_info, self.host.share_scope_map, raw_init_scope
            )
            container_options = self.host.hooks.lifecycle.before_init_container.emit(
                {
                    "share_scope": share_scope,
                    "remote_entry_init_options": init_options,
                    "init_scope": init_scope,
                    "remote_info": self.remote_info,
                    "origin": self.host,
                }
            )
            error_args = {
                "hostName": self.host.name,
                "remoteName": self.remote_info.name,
                "remoteEntryUrl": _entry_url(self.remote_info),
                "remoteEntryKey": self.remote_info.name,
            }
            if not callable(getattr(entry, "init", None)):
                coded_error(RUNTIME_002, error_args)
            try:
                call_sync(
                    entry.init, f"Remote {self.remote_info.name!r} init",
                    container_options["share_scope"],
                    container_options["init_scope"],
                    container_options["remote_entry_init_options"],
                )
            except Exception as init_error:
                try:
                    coded_error(
                        RUNTIME_015,
                        {**error_args, "shareScope": self.remote_info.share_scope},
                        f"{type(init_error).__name__}: {init_error}",
                    )
                except FederationError as wrapped:
                    raise wrapped from init_error
            self.host.hooks.lifecycle.init_container.emit(
                {**container_options, "id": id, "remote_entry_exports": entry}
            )
            self.inited = True
        finally:
            self._init = None

    def get(self, id: str, expose: str, load_factory: bool = True) -> Any:
        loader = self.host.loader_hook.lifecycle
        entry = self.init(id, None, expose)
        self.lib = entry
        loader.before_get_expose.emit(
            {"id": id, "expose": expose, "module_info": self.remote_info, "remote_entry_exports": entry, "origin": self.host}
        )
        try:
            hook_factory = loader.get_module_factory.emit(
                {"remote_entry_exports": entry, "expose": expose, "module_info": self.remote_info}
            )
            factory = hook_factory if callable(hook_factory) else None
            if js_falsy(factory):
                factory = call_sync(entry.get, f"Remote {self.remote_info.name!r} get({expose!r})", expose)
            if js_falsy(factory):
                exposes = getattr(entry, "exposes", None)
                coded_error(
                    RUNTIME_014,
                    {
                        "hostName": self.host.name,
                        "remoteName": self.remote_info.name,
                        "remoteEntryUrl": _entry_url(self.remote_info),
                        "expose": expose,
                        "requestId": id,
                        "availableExposes": ",".join(exposes) if exposes else None,
                    },
                )
            loader.after_get_expose.emit(
                {
                    "id": id,
                    "expose": expose,
                    "module_info": self.remote_info,
                    "remote_entry_exports": entry,
                    "module_factory": factory,
                    "error": None,
                    "origin": self.host,
                }
            )
        except Exception as get_error:
            loader.after_get_expose.emit(
                {
                    "id": id,
                    "expose": expose,
                    "module_info": self.remote_info,
                    "remote_entry_exports": entry,
                    "error": get_error,
                    "module_factory": None,
                    "origin": self.host,
                }
            )
            raise

        require_sync_callback(factory, f"Remote {self.remote_info.name!r} factory for {expose!r}")
        if not load_factory:
            return factory
        context = {"id": id, "expose": expose, "module_info": self.remote_info, "load_factory": load_factory, "origin": self.host}
        loader.before_execute_factory.emit(dict(context))
        try:
            content = call_sync(factory, f"Remote {self.remote_info.name!r} factory for {expose!r}")
            loader.after_execute_factory.emit({**context, "expose_module": content, "error": None})
        except Exception as execute_error:
            loader.after_execute_factory.emit({**context, "expose_module": None, "error": execute_error})
            raise
        return content

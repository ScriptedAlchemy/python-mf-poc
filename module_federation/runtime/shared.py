"""Port of runtime-core src/shared/index.ts (SharedHandler).

JS ``loadShare`` and ``loadShareSync`` collapse into one synchronous
``load_share`` with ``loadShare``'s rules: a miss returns ``False``, and a
provider's ``loading`` is a ``Loading`` that runs once. The federation lock
covers only the reads and writes of the share scope; hooks, getters and remote
entry loads run with it released.
"""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any

from .errors import assert_, warn
from .global_state import FEDERATION, federation_lock
from .hooks import PluginSystem, SeriesHook, SyncHook, SyncWaterfallHook, call_sync, require_sync_callback
from .share_utils import (
    acquiring_elsewhere,
    add_use_in,
    get_registered_share,
    get_shared_versions,
    get_target_shared_options,
    is_default_share,
)
from .types import (
    DEFAULT_SCOPE,
    CallFrom,
    Factory,
    InitScope,
    InitToken,
    LoadShareExtraOptions,
    Loading,
    Shared,
    ShareRequest,
    ShareInfos,
    ShareScope,
    ShareScopeMap,
    ShareStrategy,
    js_falsy,
)

if TYPE_CHECKING:
    from .core import ModuleFederation


class SharedHandler:
    def __init__(self, host: ModuleFederation) -> None:
        self.host = host
        self.share_scope_map: ShareScopeMap = {}
        self.init_tokens: dict[str, InitToken] = {}
        self.hooks = PluginSystem(
            {
                "before_register_share": SyncWaterfallHook("beforeRegisterShare"),
                "after_register_share": SyncHook("afterRegisterShare"),
                "after_resolve": SyncWaterfallHook("afterResolve"),
                "before_load_share": SyncWaterfallHook("beforeLoadShare"),
                "load_share": SeriesHook(),
                "after_load_share": SyncHook("afterLoadShare"),
                "error_load_share": SyncHook("errorLoadShare"),
                "resolve_share": SyncWaterfallHook("resolveShare"),
                "init_container_share_scope_map": SyncWaterfallHook("initContainerShareScopeMap"),
            }
        )
        identifier = host.options.id or host.options.name
        if identifier and identifier not in FEDERATION.share:
            FEDERATION.share[identifier] = self.share_scope_map

    def _emit_after_register_share(
        self, pkg_name: str, scope: str, shared: Shared, previous: Shared | None, registered: Shared | None, trigger: str
    ) -> None:
        self.hooks.lifecycle.after_register_share.emit(
            {
                "pkg_name": pkg_name,
                "scope": scope,
                "shared": shared,
                "previous_shared": previous,
                "registered_shared": registered,
                "trigger": trigger,
                "share_scope_map": self.share_scope_map,
                "origin": self.host,
            }
        )

    def _emit_after_load_share(
        self, pkg_name: str, share_info: Shared | ShareRequest | None, selected: Shared | None, load_context: Any
    ) -> None:
        try:
            self.hooks.lifecycle.after_load_share.emit(
                {
                    "pkg_name": pkg_name,
                    "share_info": share_info,
                    "selected_shared": selected,
                    "shared": self.host.options.shared,
                    "share_scope_map": self.share_scope_map,
                    "lifecycle": "load_share",
                    "load_context": load_context,
                    "origin": self.host,
                }
            )
        except Exception as exc:  # noqa: BLE001 - observers never break a load
            warn(exc)

    def _emit_error_load_share(
        self,
        pkg_name: str,
        share_info: Shared | ShareRequest | None,
        load_context: Any,
        error: BaseException | None = None,
        recovered: bool | None = None,
    ) -> None:
        try:
            self.hooks.lifecycle.error_load_share.emit(
                {
                    "pkg_name": pkg_name,
                    "share_info": share_info,
                    "shared": self.host.options.shared,
                    "share_scope_map": self.share_scope_map,
                    "lifecycle": "load_share",
                    "origin": self.host,
                    "error": error,
                    "recovered": recovered,
                    "load_context": load_context,
                }
            )
        except Exception as exc:  # noqa: BLE001
            warn(exc)

    def register_shared(self, name: str, new_share_infos: ShareInfos) -> None:
        for infos in new_share_infos.values():
            for info in infos:
                info._provider = self.host._share_identity
        for pkg_name, infos in new_share_infos.items():
            for info in infos:
                for sc in info.scope:
                    self.hooks.lifecycle.before_register_share.emit(
                        {"origin": self.host, "pkg_name": pkg_name, "shared": info}
                    )
                    with federation_lock:
                        registered = get_shared_versions(self.share_scope_map.get(sc), pkg_name)
                        previous = registered.get(info.version) if registered is not None else None
                        if registered is None:
                            self.set_shared(
                                pkg_name,
                                info,
                                from_=name,
                                lib=info.lib,
                                get=info.get,
                                loaded=info.loaded or bool(info.lib),
                            )
                        now = get_shared_versions(self.share_scope_map.get(sc), pkg_name)
                        current = now.get(info.version) if now else None
                    self._emit_after_register_share(pkg_name, sc, info, previous, current, "runtime")

    def load_share(self, pkg_name: str, extra_options: LoadShareExtraOptions | None = None) -> Any:
        host = self.host
        host_name = host.options.name
        load_context = extra_options.context if extra_options else None
        share_options = get_target_shared_options(pkg_name, extra_options, host.options.shared)
        share_options_res: Shared | ShareRequest | None = share_options
        try:
            for share_scope in share_options.scope or []:
                self.initialize_sharing(share_scope, strategy=share_options.strategy, context=load_context)
            res = self.hooks.lifecycle.before_load_share.emit(
                {
                    "pkg_name": pkg_name,
                    "share_info": share_options,
                    "shared": host.options.shared,
                    "origin": host,
                    "load_context": load_context,
                }
            )
            share_options_res = res["share_info"]
            load_context = load_context if js_falsy(res.get("load_context")) else res["load_context"]
            assert_(
                share_options_res,
                f'Cannot find shared "{pkg_name}" in host "{host_name}". Ensure the shared config for '
                f'"{pkg_name}" is declared in the federation plugin options and the host has been '
                "initialized before loading shares.",
            )
            resolved = share_options_res
            self.hooks.lifecycle.load_share.emit({**res, "load_context": load_context})
            while True:
                registered, by_default = get_registered_share(
                    self.share_scope_map, pkg_name, resolved, self.hooks.lifecycle.resolve_share, load_context
                )
                if registered is None and extra_options is not None and extra_options.custom_share_info is not None:
                    self._emit_error_load_share(pkg_name, resolved, load_context, recovered=True)
                    return False
                target = registered
                if target is None and isinstance(resolved, Shared):
                    target = resolved
                published: list[Shared] = []

                def acquire(target: Shared | None = target, published: list[Shared] = published) -> Any:
                    assert target is not None and target.get is not None
                    acquired = call_sync(target.get, f"Shared provider {pkg_name!r} getter")
                    if callable(acquired):
                        require_sync_callback(acquired, f"Shared provider {pkg_name!r} factory")
                    with federation_lock:
                        target.lib = acquired
                        target.loaded = True
                        add_use_in(target, host_name, host._share_identity)
                        # Complete the records that still own this acquisition across all scopes.
                        for record in published:
                            if record.loading is loading and js_falsy(record.lib):
                                record.lib = acquired
                                record.loaded = True
                    return acquired

                # Selection ran with the lock released, because a plugin can take part in it. JS has no
                # await between selecting a record and claiming it, so claim only what is still selected.
                with federation_lock:
                    if by_default and not is_default_share(self.share_scope_map, pkg_name, resolved, registered):
                        continue
                    factory: Factory | None = None
                    loading: Loading | None = None
                    if registered is not None and not js_falsy(registered.lib):
                        add_use_in(registered, host_name, host._share_identity)
                        factory = registered.lib
                    elif registered is not None and registered.loading is not None and not registered.loaded:
                        loading = registered.loading
                    elif target is not None and callable(target.get):
                        loading = Loading(acquire)
                        self.set_shared(
                            pkg_name,
                            target,
                            from_=host_name,
                            lib=None,
                            loaded=False,
                            loading=loading,
                            published=None if registered is not None else published,
                        )
                break
            if factory is None and loading is None:
                self._emit_error_load_share(pkg_name, resolved, load_context, recovered=True)
                return False
            assert target is not None
            if loading is not None:
                factory = loading.result()
                with federation_lock:
                    target.loaded = True
                    if js_falsy(target.lib):
                        target.lib = factory
                    add_use_in(target, host_name, host._share_identity)
            if callable(factory):
                require_sync_callback(factory, f"Shared provider {pkg_name!r} factory")
            self._emit_after_load_share(pkg_name, resolved, target, load_context)
            return factory
        except Exception as exc:
            self._emit_error_load_share(pkg_name, share_options_res, load_context, error=exc)
            raise

    def initialize_sharing(
        self,
        share_scope_name: str = DEFAULT_SCOPE,
        init_scope: InitScope | None = None,
        from_: CallFrom | None = None,
        strategy: ShareStrategy | None = None,
        context: dict[str, Any] | None = None,
    ) -> None:
        host = self.host
        trigger = (context or {}).get("trigger") or from_ or "runtime"
        registered: list[tuple[str, Shared, Shared | None, Shared | None]] = []
        with federation_lock:
            if from_ != "build":
                if init_scope is None:
                    init_scope = []
                token = self.init_tokens.get(share_scope_name)
                if token is None:
                    token = self.init_tokens[share_scope_name] = InitToken(from_=host.name)
                if any(t is token for t in init_scope):
                    return
                init_scope.append(token)

            host_name = host.options.name
            scope = self.share_scope_map.get(share_scope_name)
            if scope is None:
                scope = self.share_scope_map[share_scope_name] = {}

            for name, infos in list(host.options.shared.items()):
                for shared in infos:
                    if share_scope_name not in shared.scope:
                        continue
                    versions = get_shared_versions(scope, name, create=True)
                    active = versions.get(shared.version)
                    active_eager = bool(active and active.share_config.eager)
                    # Upstream reads the incoming eager flag from a legacy top-level `shared.eager`
                    # that formatShare never sets, so an incoming share always counts as not eager.
                    incoming_eager = False
                    should_replace = active is None or (
                        active.strategy != "loaded-first"
                        and not active.loaded
                        and not acquiring_elsewhere(active)
                        and (incoming_eager if (not incoming_eager) != (not active_eager) else host_name > active.from_)
                    )
                    if should_replace:
                        versions[shared.version] = shared
                    registered.append((name, shared, active, versions.get(shared.version)))

            declared = (context or {}).get("share_scope_dispatch") == "declared"
            remotes = [
                remote.name
                for remote in host.options.remotes
                if (host.options.share_strategy == "version-first" or strategy == "version-first")
                and (
                    remote.share_scope == share_scope_name
                    or (declared and isinstance(remote.share_scope, list) and share_scope_name in remote.share_scope)
                )
            ]

        def init_remote_module(key: str) -> None:
            module = host.remote_handler.get_remote_module_and_options(key)[0]
            resource_context = {
                "initiator": "load_share",
                "id": key,
                "resource_type": "remote_entry",
                "url": module.remote_info.entry,
            }
            entry = None
            try:
                entry = module.get_entry(None, resource_context)
            except Exception as exc:  # noqa: BLE001 - errorLoadRemote may recover
                entry = host.remote_handler.hooks.lifecycle.error_load_remote.emit(
                    {
                        "id": key,
                        "error": exc,
                        "from_": "runtime",
                        "lifecycle": "before_load_share",
                        "options": host.options,
                        "expose": None,
                        "remote": module.remote_info,
                        "origin": host,
                    }
                )
                if js_falsy(entry):
                    return
            finally:
                # prevent a self load loop: a host loading itself has a different init token
                if not js_falsy(entry) and callable(getattr(entry, "init", None)) and not module.initing_here:
                    module.remote_entry_exports = entry
                    module.init(None, init_scope, None, resource_context, skip_circular=True)

        for name, shared, active, current in registered:
            self._emit_after_register_share(name, share_scope_name, shared, active, current, trigger)
        for key in remotes:
            init_remote_module(key)

    def init_share_scope_map(
        self, scope_name: str, share_scope: ShareScope, host_share_scope_map: ShareScopeMap | None = None
    ) -> None:
        with federation_lock:
            self.share_scope_map[scope_name] = share_scope
        self.hooks.lifecycle.init_container_share_scope_map.emit(
            {
                "share_scope": share_scope,
                "options": self.host.options,
                "origin": self.host,
                "scope_name": scope_name,
                "host_share_scope_map": host_share_scope_map,
            }
        )

    def set_shared(
        self,
        pkg_name: str,
        shared: Shared,
        from_: str,
        lib: Any,
        loaded: bool | None = None,
        loading: Loading | None = None,
        get: Any = None,
        published: list[Shared] | None = None,
    ) -> None:
        """Writes one provider record into each of its scopes. The caller holds the federation lock."""
        version = shared.version
        for sc in shared.scope:
            scope_entry = self.share_scope_map.get(sc)
            if scope_entry is None:
                scope_entry = self.share_scope_map[sc] = {}
            versions = get_shared_versions(scope_entry, pkg_name, create=True)
            record = versions.get(version)
            if record is None:
                # `{version, scope: [sc], ...shareInfo, lib}`: a shallow copy, so use_in stays shared
                record = copy.copy(shared)
                record.version, record.scope, record.lib = version, [sc], lib
                versions[version] = record
            for attr, value in (("loaded", loaded), ("loading", loading), ("get", get), ("lib", lib)):
                if not js_falsy(value) and js_falsy(getattr(record, attr)):
                    setattr(record, attr, value)
            if loading is not None and record.loading is loading and published is not None:
                published.append(record)
            if from_ and record.from_ != from_:
                record.from_ = from_

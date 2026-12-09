"""Port of runtime-core src/core.ts (the ModuleFederation instance)."""

from __future__ import annotations

import asyncio
from typing import Any

from .errors import RUNTIME_010, coded_error
from .global_state import FEDERATION, federation_lock
from .hooks import FetchHook, PluginSystem, ResolveImportHook, SeriesHook, SyncHook, SyncWaterfallHook
from .module import Module
from .plugin import register_plugins
from .remote import RemoteHandler
from .share_utils import format_share_configs, merge_share_infos
from .shared import SharedHandler
from .types import (
    DEFAULT_SCOPE,
    CallFrom,
    InitScope,
    LoadShareExtraOptions,
    Options,
    PreloadRemoteArgs,
    Remote,
    RemoteEntryExports,
    ShareArgs,
    ShareScope,
    ShareScopeMap,
    ShareStrategy,
    UserOptions,
    UserOptionsInput,
    as_user_options,
)

RUNTIME_VERSION = "2.9.7"


class ModuleFederation:
    def __init__(self, user_options: UserOptionsInput) -> None:
        user_options = as_user_options(user_options)
        self.hooks = PluginSystem(
            {
                "before_init": SyncWaterfallHook("beforeInit"),
                "init": SyncHook(),
                "before_init_container": SyncWaterfallHook("beforeInitContainer"),
                "init_container": SyncWaterfallHook("initContainer"),
            }
        )
        self.loader_hook = PluginSystem(
            {
                "fetch": FetchHook(),
                "resolve_import": ResolveImportHook(),
                "load_entry_error": SeriesHook(),
                "after_load_entry": SeriesHook("afterLoadEntry"),
                "before_init_remote": SeriesHook("beforeInitRemote"),
                "after_init_remote": SeriesHook("afterInitRemote"),
                "before_get_expose": SeriesHook("beforeGetExpose"),
                "after_get_expose": SeriesHook("afterGetExpose"),
                "before_execute_factory": SeriesHook("beforeExecuteFactory"),
                "after_execute_factory": SeriesHook("afterExecuteFactory"),
                "get_module_factory": SeriesHook(),
            }
        )
        self.version = RUNTIME_VERSION
        self.name = user_options.name
        self._share_identity = object()
        self.module_cache: dict[str, Module] = {}
        default_options = Options(id="", name=user_options.name)
        self.options = default_options
        self.shared_handler = SharedHandler(self)
        self.remote_handler = RemoteHandler(self)
        self.share_scope_map: ShareScopeMap = self.shared_handler.share_scope_map
        self.register_plugins([*default_options.plugins, *(user_options.plugins or [])])
        with federation_lock:
            FEDERATION.live_instances.add(self)
        self.format_options(user_options)

    def init_options(self, user_options: UserOptionsInput) -> Options:
        user_options = as_user_options(user_options)
        if user_options.name and user_options.name != self.options.name:
            coded_error(RUNTIME_010)
        self.register_plugins(user_options.plugins)
        return self.format_options(user_options)

    def load_share(self, pkg_name: str, extra_options: LoadShareExtraOptions | None = None) -> Any:
        """Returns the provider's factory (call it for the module), or ``False`` when nothing provides it."""
        return self.shared_handler.load_share(pkg_name, extra_options)

    async def aload_share(self, pkg_name: str, extra_options: LoadShareExtraOptions | None = None) -> Any:
        return await asyncio.to_thread(self.load_share, pkg_name, extra_options)

    def initialize_sharing(
        self,
        share_scope_name: str = DEFAULT_SCOPE,
        init_scope: InitScope | None = None,
        from_: CallFrom | None = None,
        strategy: ShareStrategy | None = None,
        context: dict[str, Any] | None = None,
    ) -> None:
        self.shared_handler.initialize_sharing(share_scope_name, init_scope, from_, strategy, context)

    def init_raw_container(self, name: str, url: str, container: RemoteEntryExports) -> Module:
        return self.remote_handler.init_raw_container(name, url, container)

    def load_remote(self, id: str, load_factory: bool = True, from_: CallFrom = "runtime") -> Any:
        return self.remote_handler.load_remote(id, load_factory=load_factory, from_=from_)

    async def aload_remote(self, id: str, load_factory: bool = True, from_: CallFrom = "runtime") -> Any:
        return await asyncio.to_thread(self.load_remote, id, load_factory, from_)

    def preload_remote(self, preload_options: list[PreloadRemoteArgs | str]) -> None:
        self.remote_handler.preload_remote(preload_options)

    def init_share_scope_map(
        self, scope_name: str, share_scope: ShareScope, host_share_scope_map: ShareScopeMap | None = None
    ) -> None:
        self.shared_handler.init_share_scope_map(scope_name, share_scope, host_share_scope_map)

    def format_options(self, user_options: UserOptions) -> Options:
        preview = format_share_configs(user_options)
        with federation_lock:
            global_options = self.options
            original_shared = global_options.shared
            share_info = merge_share_infos(original_shared, preview)
        res = self.hooks.lifecycle.before_init.emit(
            {"origin": self, "user_options": user_options, "options": global_options, "share_info": share_info}
        )
        user_res: UserOptions = res["user_options"]
        global_res: Options = res["options"]
        self.remote_handler.format_and_register_remote(global_res, user_res)
        additions = format_share_configs(user_res)
        self.shared_handler.register_shared(user_res.name, additions)

        with federation_lock:
            current = self.options
            base = current if global_res is global_options else global_res
            shared = base.shared
            if shared is not current.shared:
                concurrent = {name: infos for name, infos in current.shared.items() if name not in original_shared}
                shared = merge_share_infos(shared, concurrent)
            plugins = list(base.plugins)
            for plugin in user_res.plugins or []:
                if not any(p is plugin for p in plugins):
                    plugins.append(plugin)
            options = self.options = Options(
                name=user_options.name or current.name,
                id=user_res.id or current.id,
                version=user_options.version if user_options.version is not None else current.version,
                remotes=base.remotes,
                shared=merge_share_infos(shared, additions),
                plugins=plugins,
                share_strategy=user_options.share_strategy or current.share_strategy,
            )
        self.hooks.lifecycle.init.emit({"origin": self, "options": options})
        return options

    def register_plugins(self, plugins: list[Any] | None) -> None:
        self.options.plugins = register_plugins(plugins, self)

    def register_remotes(self, remotes: list[Remote], force: bool = False) -> None:
        self.remote_handler.register_remotes(remotes, force=force)

    def remove_remote(self, remote: Remote) -> None:
        """Unregister a remote by name and release entries no other module still uses."""
        self.remote_handler.remove_remote(remote)

    def register_shared(self, shared: dict[str, ShareArgs | list[ShareArgs]]) -> None:
        additions = format_share_configs(as_user_options({"name": self.name, "shared": shared}))
        self.shared_handler.register_shared(self.name, additions)
        with federation_lock:
            self.options.shared = merge_share_infos(self.options.shared, additions)

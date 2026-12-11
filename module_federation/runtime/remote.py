"""Port of runtime-core src/remote/index.ts (RemoteHandler) and src/utils/manifest.ts (id matching)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ._loads import load_frame
from .errors import RUNTIME_004, FederationError, assert_, coded_error, logger, warn
from .global_state import FEDERATION, GLOBAL_LOADING, ScopedEntry, federation_lock, forget_entry_loading
from .hooks import PluginSystem, SeriesHook, SyncWaterfallHook
from .module import Module, get_remote_entry_unique_key, get_remote_info
from .share_utils import remove_shared_version
from .types import (
    DEFAULT_SCOPE,
    CallFrom,
    Options,
    PreloadRemoteArgs,
    Remote,
    RemoteInfo,
    Shared,
    UserOptions,
    js_falsy,
)

if TYPE_CHECKING:
    from .core import ModuleFederation


@dataclass
class RemoteMatch:
    pkg_name_or_alias: str
    expose: str
    remote: Remote


def match_remote_with_name_and_expose(remotes: list[Remote], id: str) -> RemoteMatch | None:
    """``name/expose`` or ``alias/expose``; the expose comes back as ``./expose`` (or ``.``)."""
    for remote in remotes:
        if id.startswith(remote.name):
            expose = id.replace(remote.name, "", 1)
            if expose.startswith("/"):
                return RemoteMatch(remote.name, f".{expose}", remote)
            if expose == "":
                return RemoteMatch(remote.name, ".", remote)
        alias = remote.alias
        if alias and id.startswith(alias):
            expose = id.replace(alias, "", 1)
            if expose.startswith("/"):
                return RemoteMatch(alias, f".{expose}", remote)
            if expose == "":
                return RemoteMatch(alias, ".", remote)
    return None


def match_remote(remotes: list[Remote], name_or_alias: str) -> Remote | None:
    for remote in remotes:
        if name_or_alias == remote.name or (remote.alias and name_or_alias == remote.alias):
            return remote
    return None


def _same_remote_info(left: RemoteInfo, right: RemoteInfo) -> bool:
    return (
        get_remote_entry_unique_key(left) == get_remote_entry_unique_key(right)
        and left.type == right.type
        and left.share_scope == right.share_scope
        and left.alias == right.alias
        and left.version == right.version
    )


class RemoteHandler:
    def __init__(self, host: ModuleFederation) -> None:
        self.host = host
        self.id_to_remote_map: dict[str, dict[str, str]] = {}
        self._registrations: dict[str, object] = {}
        self.hooks = PluginSystem(
            {
                "before_register_remote": SyncWaterfallHook("beforeRegisterRemote"),
                "register_remote": SyncWaterfallHook("registerRemote"),
                "before_request": SyncWaterfallHook("before_request"),
                "after_match_remote": SeriesHook("afterMatchRemote"),
                "on_load": SeriesHook("on_load"),
                "after_load_remote": SeriesHook("afterLoadRemote"),
                "error_load_remote": SeriesHook("errorLoadRemote"),
                "before_preload_remote": SeriesHook("beforePreloadRemote"),
                "after_preload_remote": SeriesHook("afterPreloadRemote"),
                "load_entry": SeriesHook(),
            }
        )

    def format_and_register_remote(self, global_options: Options, user_options: UserOptions) -> list[Remote]:
        remotes = global_options.remotes
        for remote in user_options.remotes or []:
            self.register_remote(remote, remotes, force=False)
        return remotes

    def set_id_to_remote_map(self, id: str, match: dict[str, Any], module: Module) -> None:
        remote, expose = match["remote"], match["expose"]
        name, alias = remote.name, remote.alias
        with federation_lock:
            if module not in self.host.module_cache.values():
                return
            self.id_to_remote_map[id] = {"name": name, "expose": expose}
            if alias and id.startswith(name):
                self.id_to_remote_map[id.replace(name, alias, 1)] = {"name": name, "expose": expose}
            elif alias and id.startswith(alias):
                self.id_to_remote_map[id.replace(alias, name, 1)] = {"name": name, "expose": expose}

    def load_remote(self, id: str, load_factory: bool = True, from_: CallFrom = "runtime") -> Any:
        with load_frame(self.host, id):
            return self._load_remote(id, load_factory, from_)

    def _load_remote(self, id: str, load_factory: bool, from_: CallFrom) -> Any:
        host = self.host
        lifecycle = self.hooks.lifecycle
        with federation_lock:
            start = match_remote_with_name_and_expose(host.options.remotes, id)
        request_id = id
        expose = start.expose if start is not None else None
        remote_info = get_remote_info(start.remote) if start is not None else None
        options = {"load_factory": load_factory, "from_": from_}
        after_args: dict[str, Any] | None = None
        try:
            module, module_options, match = self.get_remote_module_and_options(id)
            request_id, expose, remote_info = match["id"], match["expose"], module_options["remote_info"]
            module_or_factory = module.get(request_id, expose, load_factory=load_factory)
            wrapper = lifecycle.on_load.emit(
                {
                    "id": request_id,
                    "pkg_name_or_alias": match["pkg_name_or_alias"],
                    "expose": expose,
                    "expose_module": module_or_factory if load_factory else None,
                    "expose_module_factory": None if load_factory else module_or_factory,
                    "remote": match["remote"],
                    "options": module_options,
                    "module_instance": module,
                    "origin": host,
                }
            )
            self.set_id_to_remote_map(id, match, module)
            after_args = {
                "id": request_id, "expose": expose, "remote": remote_info, "options": options,
                "origin": host, "error": None, "recovered": False,
            }
            return wrapper if callable(wrapper) else module_or_factory
        except Exception as load_error:
            try:
                fail_over = lifecycle.error_load_remote.emit(
                    {
                        "id": id,
                        "error": load_error,
                        "from_": from_,
                        "lifecycle": "on_load",
                        "options": host.options,
                        "expose": expose,
                        "remote": remote_info,
                        "origin": host,
                    }
                )
            except Exception as hook_error:
                after_args = {
                    "id": request_id,
                    "expose": expose,
                    "remote": remote_info,
                    "options": options,
                    "error": hook_error,
                    "recovered": False,
                    "origin": host,
                }
                raise
            if js_falsy(fail_over):
                after_args = {
                    "id": request_id,
                    "expose": expose,
                    "remote": remote_info,
                    "options": options,
                    "error": load_error,
                    "recovered": False,
                    "origin": host,
                }
                raise
            after_args = {
                "id": request_id,
                "expose": expose,
                "remote": remote_info,
                "options": options,
                "error": load_error,
                "origin": host,
                "recovered": True,
            }
            return fail_over
        finally:
            if after_args is not None:
                lifecycle.after_load_remote.emit(after_args)

    def preload_remote(self, preload_options: list[PreloadRemoteArgs | str]) -> None:
        """Loads and inits each remote's entry without executing any expose factory."""
        host = self.host
        lifecycle = self.hooks.lifecycle
        lifecycle.before_preload_remote.emit({"preload_ops": preload_options, "options": host.options, "origin": host})
        results: list[dict[str, Any]] = []
        preload_error: BaseException | None = None
        for item in preload_options:
            name = item if isinstance(item, str) else item.name_or_alias
            with federation_lock:
                remote = match_remote(host.options.remotes, name)
                module = self._module(remote.name, get_remote_info(remote)) if remote is not None else None
            try:
                if remote is None or module is None:
                    coded_error(RUNTIME_004, {"hostName": host.options.name, "requestId": name})
                preload_id = f"{remote.name}/*"
                module.init(preload_id, None, None, {"initiator": "preload_remote", "id": preload_id, "resource_type": "remote_entry", "url": remote.entry})
                results.append({"remote": remote, "id": preload_id, "status": "success"})
            except Exception as exc:  # noqa: BLE001 - collected and raised after the hook
                results.append({"remote": remote, "id": f"{name}/*", "status": "error", "error": exc})
                preload_error = exc if preload_error is None else preload_error
        lifecycle.after_preload_remote.emit(
            {"preload_ops": preload_options, "options": host.options, "origin": host, "results": results, "error": preload_error}
        )
        if preload_error is not None:
            raise preload_error

    def register_remotes(self, remotes: list[Remote], force: bool = False) -> None:
        for remote in remotes:
            self.register_remote(remote, self.host.options.remotes, force=force)

    def init_raw_container(self, name: str, url: str, container: Any) -> Module:
        module = Module(get_remote_info(Remote(name=name, entry=url)), self.host)
        module.remote_entry_exports = container
        module.injected = True
        with federation_lock:
            previous = self.host.module_cache.get(name)
            self.host.module_cache[name] = module
            self._registrations[name] = object()
            released = self._release_module(previous) if previous is not None else []
        _dispose(released)
        return module

    def _get_registration(self, name_or_alias: str) -> object | None:
        """Identify one registration so container import namespaces can follow replacements."""
        with federation_lock:
            remote = match_remote(self.host.options.remotes, name_or_alias)
            return self._registrations.get(remote.name) if remote is not None else None

    def _module(self, name: str, remote_info: RemoteInfo) -> Module:
        """Gets or creates the registered remote's module with the federation lock held."""
        module = self.host.module_cache.get(name)
        if module is None:
            module = self.host.module_cache[name] = Module(remote_info, self.host)
        return module

    def get_remote_module_and_options(self, id: str) -> tuple[Module, dict[str, Any], dict[str, Any]]:
        host = self.host
        lifecycle = self.hooks.lifecycle
        try:
            args = lifecycle.before_request.emit({"id": id, "options": host.options, "origin": host})
        except Exception as request_error:
            args = lifecycle.error_load_remote.emit(
                {
                    "id": id,
                    "options": host.options,
                    "origin": host,
                    "from_": "runtime",
                    "error": request_error,
                    "lifecycle": "before_request",
                    "expose": None,
                    "remote": None,
                }
            )
            if js_falsy(args):
                raise
        id_res = args["id"]
        while True:
            with federation_lock:
                options = host.options
                split = match_remote_with_name_and_expose(options.remotes, id_res)
                registration = self._registrations.get(split.remote.name) if split is not None else None
            match, rewritten = self._resolve_match(id_res, options, split)
            assert split is not None
            remote_info = match["remote_info"]
            name = split.remote.name
            released: list[Any] = []
            with federation_lock:
                # Match hooks can run concurrently with a force registration.
                if registration is not self._registrations.get(name) or options.remotes is not host.options.remotes:
                    continue
                cached = host.module_cache.get(name)
                if cached is not None and (rewritten or not cached.injected) and not _same_remote_info(cached.remote_info, remote_info):
                    del host.module_cache[name]
                    released = self._release_module(cached)
                module = self._module(name, remote_info)
            self._dispose_removed(released)
            return module, {"host": host, "remote_info": remote_info}, match

    def _resolve_match(self, id_res: str, options: Options, split: RemoteMatch | None) -> tuple[dict[str, Any], bool]:
        host = self.host
        lifecycle = self.hooks.lifecycle
        if split is None:
            try:
                coded_error(RUNTIME_004, {"hostName": options.name, "requestId": id_res})
            except FederationError as match_error:
                lifecycle.after_match_remote.emit(
                    {
                        "id": id_res, "options": options, "error": match_error, "origin": host,
                        "pkg_name_or_alias": None, "expose": None, "remote": None, "remote_info": None,
                    }
                )
                raise
        remote_info = get_remote_info(split.remote)
        found = {
            "id": id_res,
            "pkg_name_or_alias": split.pkg_name_or_alias,
            "expose": split.expose,
            "remote": split.remote,
            "options": options,
            "origin": host,
            "remote_info": remote_info,
        }
        lifecycle.after_match_remote.emit({**found, "error": None})
        match = host.shared_handler.hooks.lifecycle.after_resolve.emit(found)
        remote, expose = match.get("remote"), match.get("expose")
        assert_(
            remote and expose,
            "The 'beforeRequest' hook was executed, but it failed to return the correct 'remote' and "
            f"'expose' values while loading {id_res}.",
        )
        resolved_info = match["remote_info"]
        if remote is not split.remote and resolved_info is remote_info:
            resolved_info = get_remote_info(remote)
            match = {**match, "remote_info": resolved_info}
        return match, resolved_info is not remote_info

    def register_remote(self, remote: Remote, target_remotes: list[Remote], force: bool = False) -> None:
        host = self.host

        def normalize(registered: Remote | None) -> None:
            if remote.alias:
                clash = next(
                    (
                        item
                        for item in target_remotes
                        if item is not registered
                        and (item.name.startswith(remote.alias) or (item.alias and item.alias.startswith(remote.alias)))
                    ),
                    None,
                )
                assert_(
                    clash is None,
                    f"The alias {remote.alias} of remote {remote.name} is not allowed to be the prefix of "
                    f"{clash.name if clash else 'undefined'} name or alias",
                )
            if js_falsy(remote.share_scope):
                remote.share_scope = DEFAULT_SCOPE

        lifecycle = self.hooks.lifecycle
        remote = lifecycle.before_register_remote.emit({"remote": remote, "origin": host})["remote"]
        released: list[Any] = []
        try:
            with federation_lock:
                registered = next((item for item in target_remotes if item.name == remote.name), None)
                if registered is not None and not force:
                    return
                normalize(registered)
                if registered is not None:
                    released = self._remove(registered)
                target_remotes.append(remote)
                self._registrations[remote.name] = object()
        finally:
            self._dispose_removed(released)
        lifecycle.register_remote.emit({"remote": remote, "origin": host})
        if registered is not None:
            warn(
                f'The remote "{remote.name}" is already registered. '
                "Please note that overriding it may cause unexpected errors."
            )

    def remove_remote(self, remote: Remote) -> None:
        released: list[Any] = []
        try:
            with federation_lock:
                released = self._remove(remote)
        except Exception as exc:
            logger.error(f"removeRemote failed: {exc}")
        self._dispose_removed(released)

    @staticmethod
    def _dispose_removed(released: list[Any]) -> None:
        try:
            _dispose(released)
        except Exception as exc:
            logger.error(f"removeRemote failed: {exc}")

    def _remove(self, remote: Remote) -> list[Any]:
        """Forgets a remote and returns the entries nothing holds any more. The caller holds the federation lock."""
        self._registrations.pop(remote.name, None)
        self.host.options.remotes[:] = [item for item in self.host.options.remotes if item.name != remote.name]
        for id, match in list(self.id_to_remote_map.items()):
            if match["name"] == remote.name:
                del self.id_to_remote_map[id]
        module = self.host.module_cache.pop(remote.name, None)
        return self._release_module(module) if module is not None else []

    def _release_module(self, module: Module) -> list[Any]:
        """Drops what ``module`` alone kept alive and returns the entries to dispose once the lock is released."""
        instances = list(FEDERATION.live_instances)
        entry = module.remote_entry_exports
        cached_entry = module._entry_cache_value if module._entry_cache_value is not None else entry
        key = get_remote_entry_unique_key(module.remote_info)
        peers = [cached for instance in instances for cached in instance.module_cache.values()]
        if cached_entry is not None:
            for address, loading in list(GLOBAL_LOADING.items()):
                if loading.fulfilled_value is cached_entry:
                    del GLOBAL_LOADING[address]
        else:
            loading = GLOBAL_LOADING.get(key)
            if loading is not None and (
                loading is module._entry_loading
                or not any(get_remote_entry_unique_key(peer.remote_info) == key for peer in peers)
            ):
                forget_entry_loading(key, loading)
        if entry is None or any(peer.remote_entry_exports is entry for peer in peers):
            return []

        released: list[Any] = []
        owner = getattr(entry, "instance", None)
        if owner in instances:
            scopes = {
                id(scope): scope
                for scope_map in [*FEDERATION.share.values(), *(instance.share_scope_map for instance in instances)]
                for scope in scope_map.values()
            }
            identity = owner._share_identity
            retained = False
            for scope in scopes.values():
                for package, versions in list(scope.items()):
                    for version, shared in list(versions.items()):
                        if shared._provider is not identity:
                            continue
                        _forget_consumer(shared, identity, owner.name)
                        if (shared.loaded or shared.loading) and shared.use_in:
                            retained = True
                        else:
                            remove_shared_version(scope, package, version)
            if retained:
                return []

            for scope in scopes.values():
                for versions in scope.values():
                    for shared in versions.values():
                        if identity in shared._consumers:
                            _forget_consumer(shared, identity, owner.name)
            if owner in FEDERATION.instances:
                FEDERATION.instances.remove(owner)
            for identifier, scope_map in list(FEDERATION.share.items()):
                if scope_map is owner.share_scope_map:
                    del FEDERATION.share[identifier]
            dependencies = list(owner.module_cache.values())
            owner.module_cache.clear()
            for dependency in dependencies:
                released += self._release_module(dependency)
        if isinstance(cached_entry, ScopedEntry):
            cached_entry.forget(entry)
        return [*released, entry]


def _dispose(entries: list[Any]) -> None:
    for entry in entries:
        dispose = getattr(entry, "dispose", None)
        if callable(dispose):
            dispose()


def _forget_consumer(shared: Shared, identity: object, name: str) -> None:
    shared._consumers.pop(identity, None)
    if name in shared.use_in and name not in shared._consumers.values():
        shared.use_in.remove(name)


__all__ = ["RemoteHandler", "RemoteMatch", "match_remote", "match_remote_with_name_and_expose"]

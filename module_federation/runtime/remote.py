"""Port of runtime-core src/remote/index.ts (RemoteHandler) and src/utils/manifest.ts (id matching)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .errors import RUNTIME_004, FederationError, assert_, coded_error, logger, warn
from .global_state import FEDERATION, GLOBAL_LOADING, federation_lock
from .hooks import PluginSystem, SeriesHook, SyncWaterfallHook
from .module import Module, compose_remote_request_id, get_remote_entry_unique_key, get_remote_info
from .share_utils import js_keys, remove_shared_version
from .types import (
    DEFAULT_REMOTE_TYPE,
    DEFAULT_SCOPE,
    CallFrom,
    Options,
    PreloadRemoteArgs,
    Remote,
    ShareScope,
    UserOptions,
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


def _js_falsy(value: Any) -> bool:
    return value is None or value is False or (isinstance(value, (int, float, str)) and not value)


class RemoteHandler:
    def __init__(self, host: ModuleFederation) -> None:
        self.host = host
        self.id_to_remote_map: dict[str, dict[str, str]] = {}
        self.hooks = PluginSystem(
            {
                "before_register_remote": SyncWaterfallHook("beforeRegisterRemote"),
                "register_remote": SyncWaterfallHook("registerRemote"),
                "before_request": SyncWaterfallHook("beforeRequest"),
                "after_match_remote": SeriesHook("afterMatchRemote"),
                "on_load": SeriesHook("onLoad"),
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

    def set_id_to_remote_map(self, id: str, match: dict[str, Any]) -> None:
        remote, expose = match["remote"], match["expose"]
        name, alias = remote.name, remote.alias
        self.id_to_remote_map[id] = {"name": name, "expose": expose}
        if alias and id.startswith(name):
            self.id_to_remote_map[id.replace(name, alias, 1)] = {"name": name, "expose": expose}
            return
        if alias and id.startswith(alias):
            self.id_to_remote_map[id.replace(alias, name, 1)] = {"name": name, "expose": expose}

    def load_remote(self, id: str, load_factory: bool = True, from_: CallFrom = "runtime") -> Any:
        with federation_lock:
            return self._load_remote(id, load_factory, from_)

    def _load_remote(self, id: str, load_factory: bool, from_: CallFrom) -> Any:
        host = self.host
        lifecycle = self.hooks.lifecycle
        start = match_remote_with_name_and_expose(host.options.remotes, id)
        request_id = id
        expose = start.expose if start else None
        remote_info = get_remote_info(start.remote) if start else None
        options = {"load_factory": load_factory, "from_": from_}
        after_args: dict[str, Any] | None = None
        try:
            module, module_options, match = self.get_remote_module_and_options(id)
            request_id, expose, remote_info = match["id"], match["expose"], get_remote_info(match["remote"])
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
            self.set_id_to_remote_map(id, match)
            after_args = {"id": request_id, "expose": expose, "remote": remote_info, "options": options, "origin": host}
            return wrapper if callable(wrapper) else module_or_factory
        except Exception as load_error:
            try:
                fail_over = lifecycle.error_load_remote.emit(
                    {
                        "id": id,
                        "error": load_error,
                        "from_": from_,
                        "lifecycle": "onLoad",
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
                    "origin": host,
                }
                raise
            if _js_falsy(fail_over):
                after_args = {
                    "id": request_id,
                    "expose": expose,
                    "remote": remote_info,
                    "options": options,
                    "error": load_error,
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
        with federation_lock:
            host = self.host
            lifecycle = self.hooks.lifecycle
            lifecycle.before_preload_remote.emit({"preload_ops": preload_options, "options": host.options, "origin": host})
            results: list[dict[str, Any]] = []
            preload_error: BaseException | None = None
            for item in preload_options:
                name = item if isinstance(item, str) else item.name_or_alias
                remote = match_remote(host.options.remotes, name)
                try:
                    if remote is None:
                        coded_error(RUNTIME_004, {"hostName": host.options.name, "requestId": name})
                    module = host.module_cache.get(remote.name)
                    if module is None:
                        module = host.module_cache[remote.name] = Module(get_remote_info(remote), host)
                    preload_id = f"{remote.name}/*"
                    module.init(preload_id, None, None, {"initiator": "preloadRemote", "id": preload_id, "resource_type": "remoteEntry", "url": remote.entry})
                    results.append({"remote": remote, "id": preload_id, "status": "success"})
                except Exception as exc:  # noqa: BLE001 - collected and raised after the hook
                    results.append({"remote": remote, "id": f"{name}/*", "status": "error", "error": exc})
                    preload_error = preload_error or exc
            lifecycle.after_preload_remote.emit(
                {"preload_ops": preload_options, "options": host.options, "origin": host, "results": results, "error": preload_error}
            )
            if preload_error is not None:
                raise preload_error

    def register_remotes(self, remotes: list[Remote], force: bool = False) -> None:
        with federation_lock:
            for remote in remotes:
                self.register_remote(remote, self.host.options.remotes, force=force)

    def init_raw_container(self, name: str, url: str, container: Any) -> Module:
        with federation_lock:
            module = Module(get_remote_info(Remote(name=name, entry=url)), self.host)
            module.remote_entry_exports = container
            self.host.module_cache[name] = module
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
                    "lifecycle": "beforeRequest",
                }
            )
            if not args:
                raise
        id_res = args["id"]
        split = match_remote_with_name_and_expose(host.options.remotes, id_res)
        if split is None:
            try:
                coded_error(RUNTIME_004, {"hostName": host.options.name, "requestId": id_res})
            except FederationError as match_error:
                lifecycle.after_match_remote.emit(
                    {"id": id_res, "options": host.options, "error": match_error, "origin": host}
                )
                raise
        remote_info = get_remote_info(split.remote)
        found = {
            "id": id_res,
            "pkg_name_or_alias": split.pkg_name_or_alias,
            "expose": split.expose,
            "remote": split.remote,
            "options": host.options,
            "origin": host,
            "remote_info": remote_info,
        }
        lifecycle.after_match_remote.emit(dict(found))
        match = host.shared_handler.hooks.lifecycle.after_resolve.emit(found)
        remote, expose = match.get("remote"), match.get("expose")
        assert_(
            remote and expose,
            "The 'beforeRequest' hook was executed, but it failed to return the correct 'remote' and "
            f"'expose' values while loading {id_res}.",
        )
        module = host.module_cache.get(remote.name)
        module_options = {"host": host, "remote_info": remote_info}
        if module is None:
            module = host.module_cache[remote.name] = Module(remote_info, host)
        return module, module_options, match

    def register_remote(self, remote: Remote, target_remotes: list[Remote], force: bool = False) -> None:
        host = self.host

        def normalize() -> None:
            if remote.alias:
                clash = next(
                    (
                        item
                        for item in target_remotes
                        if item.name.startswith(remote.alias) or (item.alias and item.alias.startswith(remote.alias))
                    ),
                    None,
                )
                assert_(
                    clash is None,
                    f"The alias {remote.alias} of remote {remote.name} is not allowed to be the prefix of "
                    f"{clash.name if clash else 'undefined'} name or alias",
                )
            if not remote.share_scope:
                remote.share_scope = DEFAULT_SCOPE
            if not remote.type:
                remote.type = DEFAULT_REMOTE_TYPE

        lifecycle = self.hooks.lifecycle
        lifecycle.before_register_remote.emit({"remote": remote, "origin": host})
        registered = next((item for item in target_remotes if item.name == remote.name), None)
        if registered is None:
            normalize()
            target_remotes.append(remote)
            lifecycle.register_remote.emit({"remote": remote, "origin": host})
        elif force:
            self.remove_remote(registered)
            normalize()
            target_remotes.append(remote)
            lifecycle.register_remote.emit({"remote": remote, "origin": host})
            warn(
                f'The remote "{remote.name}" is already registered. '
                "Please note that overriding it may cause unexpected errors."
            )

    def remove_remote(self, remote: Remote) -> None:
        try:
            self._remove_remote(remote)
        except Exception as exc:  # noqa: BLE001 - upstream logs and carries on
            logger.error(f"removeRemote failed: {exc}")

    def _remove_remote(self, remote: Remote) -> None:
        host = self.host
        name = remote.name
        host.options.remotes[:] = [item for item in host.options.remotes if item.name != name]
        loaded = host.module_cache.get(name)
        if loaded is None:
            return
        remote_info = loaded.remote_info
        GLOBAL_LOADING.pop(get_remote_entry_unique_key(remote_info), None)
        entry = loaded.remote_entry_exports
        if callable(getattr(entry, "dispose", None)):
            # The Python counterpart of deleting the container's global in JS.
            entry.dispose()

        instance_index = next(
            (i for i, ins in enumerate(FEDERATION.instances) if ins.name == remote_info.name), -1
        )
        if instance_index != -1:
            remote_ins = FEDERATION.instances[instance_index]
            remote_ins_id = remote_ins.options.id or remote_info.name
            all_unused = True
            doomed: list[tuple[ShareScope, str, str]] = []
            for share_scope_map in list(FEDERATION.share.values()):
                for scope in share_scope_map.values():
                    for pkg_name in js_keys(scope):
                        versions = scope[pkg_name]
                        for version in js_keys(versions):
                            shared = versions[version]
                            if shared.from_ != remote_info.name:
                                continue
                            if shared.loaded or shared.loading:
                                shared.use_in[:] = [h for h in shared.use_in if h != remote_info.name]
                                if shared.use_in:
                                    all_unused = False
                                    continue
                            doomed.append((scope, pkg_name, version))
            if all_unused:
                remote_ins.share_scope_map = {}
                FEDERATION.share.pop(remote_ins_id, None)
            for scope, pkg_name, version in doomed:
                remove_shared_version(scope, pkg_name, version)
            del FEDERATION.instances[instance_index]
        del host.module_cache[name]


__all__ = ["RemoteHandler", "RemoteMatch", "compose_remote_request_id", "match_remote", "match_remote_with_name_and_expose"]

"""Read-only snapshots, default-policy explanations, and observed runtime events.

Inspection never loads an entry, imports a provider, or invokes a resolver hook.
A preview describes the default policy; arbitrary plugin decisions are observable
with RuntimeTrace but cannot be predicted without running application code.
"""

from __future__ import annotations

import copy
import threading
import time
from collections import deque
from typing import Any

from .runtime.core import ModuleFederation
from .runtime.global_state import FEDERATION, federation_lock
from .runtime.semver import satisfy
from .runtime.share_utils import _default_share, _first_versions, get_target_shared_options, is_loaded, js_keys
from .runtime.types import ShareConfig, ShareRequest, Shared, ShareStrategy


def _provider(record: Shared) -> dict[str, Any]:
    return {
        "provider": record.from_, "version": record.version, "scopes": list(record.scope),
        "loaded": is_loaded(record), "acquisition": record.loading._state if record.loading else None,
        "consumers": list(record.use_in), "strategy": record.strategy,
        "singleton": record.share_config.singleton, "required_version": record.share_config.required_version,
        "strict_version": record.share_config.strict_version,
        "provider_identity": f"provider-{id(record._provider):x}" if record._provider is not None else None,
    }


def _manifest(entry: Any) -> dict[str, Any]:
    # Outside federation_lock: a raw/custom container may define properties.
    manifest = getattr(entry, "manifest", None)
    if manifest is None:
        return {}
    source = getattr(entry, "source", None)
    owner = getattr(entry, "instance", None)
    identity = getattr(owner, "_share_identity", None)
    return {
        "release_id": getattr(manifest, "release_id", None),
        "schema_version": getattr(manifest, "schema_version", None),
        "container_name": getattr(manifest, "name", None),
        "container_version": getattr(manifest, "version", None),
        "archive_loaded": getattr(source, "loaded", None),
        "provider_identity": f"provider-{id(identity):x}" if identity is not None else None,
    }


def snapshot(host: ModuleFederation) -> dict[str, Any]:
    """Return JSON-safe current registrations and scopes without initializing them.

    Scope IDs are opaque process-local identities, useful for finding which
    instances share the same scope object. Artifact metadata is best-effort if
    another thread replaces a remote while inspection is in progress.
    """
    with federation_lock:
        scopes = {
            name: {
                "identity": f"scope-{id(scope):x}",
                "packages": {package: [_provider(versions[v]) for v in js_keys(versions)] for package, versions in scope.items()},
            }
            for name, scope in host.share_scope_map.items()
        }
        declarations = {package: [_provider(record) for record in records] for package, records in host.options.shared.items()}
        remotes = []
        entries = []
        for remote in host.options.remotes:
            module = host.module_cache.get(remote.name)
            entry = module.remote_entry_exports if module is not None else None
            remotes.append({
                "name": remote.name, "alias": remote.alias,
                "entry": remote.entry if isinstance(remote.entry, str) else None,
                "type": remote.type, "share_scope": copy.copy(remote.share_scope), "version": remote.version,
                "status": "initialized" if module is not None and module.inited else "entry_loaded" if entry is not None else "registered",
            })
            entries.append(entry)
        result = {"schema_version": 1, "name": host.name, "id": host.options.id,
                  "strategy": host.options.share_strategy, "remotes": remotes, "scopes": scopes, "declarations": declarations}
        bound_entries = {id(module.remote_entry_exports): module.remote_entry_exports
                         for instance in FEDERATION.live_instances for module in instance.module_cache.values()
                         if module.remote_entry_exports is not None}
    for remote_info, entry in zip(remotes, entries):
        remote_info.update(_manifest(entry))
    provider_releases = {}
    for entry in bound_entries.values():
        info = _manifest(entry)
        if info.get("provider_identity"):
            provider_releases[info["provider_identity"]] = info
    result["provider_releases"] = provider_releases
    return result


def explain_share(
    host: ModuleFederation,
    package: str,
    *,
    scope: str | None = None,
    required_version: str | bool | None = None,
    singleton: bool | None = None,
    strategy: ShareStrategy | None = None,
) -> dict[str, Any]:
    """Preview the default selection against providers already registered.

    Omitted arguments inherit the host's declaration. This does not initialize
    version-first remotes. ``required_version=False`` disables the range check.
    Plugins may override the preview when an actual load runs.
    """
    if required_version is True:
        raise ValueError("required_version must be a range, False, or None")
    if strategy not in (None, "version-first", "loaded-first"):
        raise ValueError("strategy must be version-first or loaded-first")
    with federation_lock:
        # No custom resolver is passed. The default options resolver reads only
        # records and ordering, so this call cannot run a plugin or a provider.
        request = get_target_shared_options(package, None, host.options.shared)
        declared = request.share_config is not None
        request = copy.copy(request)
        config = copy.copy(request.share_config) if request.share_config is not None else ShareConfig(required_version=False)
        request.share_config = config
        if scope is not None:
            request.scope = [scope]
        elif request.scope is None:
            request.scope = ["default"]
        if required_version is not None:
            config.required_version = required_version
        if singleton is not None:
            config.singleton = singleton
        request.strategy = strategy or request.strategy or host.options.share_strategy
        plugins = any(
            getattr(host.shared_handler.hooks.lifecycle, name).listeners
            for name in ("before_load_share", "resolve_share")
        )
        result = _explain(host, package, request)
        result.update({"declared": declared, "plugin_override_possible": plugins,
                       "mode": "default_policy_preview", "discovery_performed": False})
        return result


def _explain(host: ModuleFederation, package: str, request: Shared | ShareRequest) -> dict[str, Any]:
    """Called with federation_lock held; all operations inspect internal records."""
    config = request.share_config
    assert config is not None
    result: dict[str, Any] = {
        "package": package, "requested_scopes": list(request.scope or []), "strategy": request.strategy,
        "required_version": config.required_version, "singleton": config.singleton,
        "strict_version": config.strict_version, "selected": None, "scope": None, "candidates": [],
    }
    found = _first_versions(host.share_scope_map, package, request)
    if found is None:
        result.update(status="unavailable", reason="No provider is registered in the requested scopes.")
        return result
    scope, versions, preferred = found
    selected = _default_share(host.share_scope_map, scope, package, request, versions, preferred)
    result.update(scope=scope, candidates=[_provider(versions[v]) for v in js_keys(versions)])
    if selected is None:
        result.update(status="unsatisfied", reason="No registered provider satisfies the requested range; a consumer may use its own fallback.")
        return result
    result["selected"] = _provider(selected)
    if config.singleton and isinstance(config.required_version, str) and not satisfy(preferred, config.required_version):
        result.update(status="error" if config.strict_version else "warning",
                      reason="The scoped singleton wins despite a range mismatch; strict_version rejects it." if config.strict_version
                      else "The scoped singleton wins despite a range mismatch; loading emits a warning.")
    else:
        if config.singleton and is_loaded(selected):
            reason = "An already loaded singleton retains its provider in this scope."
        elif config.singleton and selected.loading and not selected.loading.settled:
            reason = "Another acquisition has already claimed this scoped singleton."
        elif request.strategy == "loaded-first" and (selected.loading or is_loaded(selected)):
            reason = "loaded-first prefers a provider that is loading or already loaded."
        elif selected.version != preferred:
            reason = "The preferred version misses the range; the first satisfying provider in JavaScript key order is selected."
        elif config.required_version is False or config.required_version == "*":
            reason = "The preferred provider is selected without a version-range restriction."
        else:
            reason = "The preferred provider satisfies the declared version range."
        result.update(status="selected", reason=reason)
    return result


class RuntimeTrace:
    """A bounded observer of actual loads, including custom resolver outcomes.

    Use ``with RuntimeTrace(host) as trace`` and ``trace.events()``. Events contain
    scalar metadata only; no module objects, callback arguments, or source bytes.
    Observers do not change hook results and can be detached with ``close()``.
    """

    def __init__(self, host: ModuleFederation, *, capacity: int = 100) -> None:
        if capacity < 1:
            raise ValueError("Trace capacity must be positive")
        self.host = host
        self._lock = threading.Lock()
        self._events: deque[dict[str, Any]] = deque(maxlen=capacity)
        self._bindings = [
            (host.shared_handler.hooks.lifecycle.after_load_share, self._share),
            (host.shared_handler.hooks.lifecycle.error_load_share, self._share_error),
            (host.remote_handler.hooks.lifecycle.after_load_remote, self._remote),
            (host.loader_hook.lifecycle.after_get_expose, self._expose),
        ]
        for hook, observer in self._bindings:
            hook.on(observer)

    def _append(self, event: dict[str, Any]) -> None:
        event["time"] = time.monotonic()
        with self._lock:
            self._events.append(event)

    def _share(self, args: dict[str, Any]) -> None:
        selected = args.get("selected_shared")
        request = args.get("share_info")
        with federation_lock:
            scopes = [name for name, scope in self.host.share_scope_map.items()
                      if any(record is selected for record in scope.get(args["pkg_name"], {}).values())]
            event = {"kind": "share", "package": args["pkg_name"], "scopes": scopes,
                     "selected": _provider(selected) if selected else None,
                     "required_version": request.share_config.required_version if request and request.share_config else None,
                     "strategy": request.strategy if request else None}
        self._append(event)

    def _share_error(self, args: dict[str, Any]) -> None:
        error = args.get("error")
        self._append({"kind": "share_error", "package": args["pkg_name"],
                      "error": str(error) if error else None, "recovered": bool(args.get("recovered"))})

    def _remote(self, args: dict[str, Any]) -> None:
        error = args.get("error")
        self._append({"kind": "remote", "id": args.get("id"), "error": str(error) if error else None,
                      "recovered": bool(args.get("recovered")), "release_id": None, "provenance": "unavailable"})

    def _expose(self, args: dict[str, Any]) -> None:
        error = args.get("error")
        self._append({"kind": "expose", "id": args.get("id"), "expose": args.get("expose"),
                      "error": str(error) if error else None, "provenance": "bound_entry",
                      **_manifest(args.get("remote_entry_exports"))})

    def events(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(list(self._events))

    def close(self) -> None:
        for hook, observer in self._bindings:
            hook.remove(observer)

    def __enter__(self) -> RuntimeTrace:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


__all__ = ["snapshot", "explain_share", "RuntimeTrace"]

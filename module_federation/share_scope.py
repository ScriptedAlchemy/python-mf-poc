"""Shared scope dict + singleton/version negotiation (JS MF-shaped)."""

from __future__ import annotations

import logging
import warnings
from typing import Any, Callable

from .semver import Version, pick_highest_compatible, satisfies

log = logging.getLogger("module_federation.share")

# share_scope[pkg][version] = {get, loaded, from, module?}
ShareEntry = dict[str, Any]
ShareScope = dict[str, dict[str, ShareEntry]]


def create_share_scope() -> ShareScope:
    return {}


def register_shared(
    scope: ShareScope,
    name: str,
    version: str,
    *,
    get: Callable[[], Any],
    from_id: str,
    singleton: bool = True,
    required_version: str | None = None,
) -> None:
    """Register a shared package provider into *scope* (called during init)."""
    bucket = scope.setdefault(name, {})
    if version in bucket:
        existing = bucket[version]
        if existing.get("from") != from_id:
            log.debug(
                "shared %s@%s already registered by %s; skipping %s",
                name,
                version,
                existing.get("from"),
                from_id,
            )
        return
    bucket[version] = {
        "get": get,
        "loaded": False,
        "from": from_id,
        "singleton": singleton,
        "requiredVersion": required_version,
        "module": None,
    }


def resolve_shared(
    scope: ShareScope,
    name: str,
    *,
    required_version: str | None = None,
    singleton: bool = True,
) -> Any:
    """Resolve a shared module: highest compatible version; singleton => one instance."""
    bucket = scope.get(name)
    if not bucket:
        raise ImportError(f"shared package {name!r} not in share scope")

    versions = list(bucket.keys())
    chosen = pick_highest_compatible(versions, required_version)
    if chosen is None:
        chosen = str(max(Version.parse(v) for v in versions))
        warnings.warn(
            f"module_federation: no version of {name!r} satisfies requiredVersion={required_version!r}; "
            f"using {chosen} (available={versions})",
            RuntimeWarning,
            stacklevel=2,
        )
    elif required_version:
        for v, entry in bucket.items():
            if not satisfies(v, required_version):
                warnings.warn(
                    f"module_federation: shared {name}@{v} from {entry.get('from')} "
                    f"does not satisfy requiredVersion={required_version!r}",
                    RuntimeWarning,
                    stacklevel=2,
                )

    entry = bucket[chosen]

    # singleton: if any version already loaded for this name, reuse that instance
    if singleton or entry.get("singleton", True):
        for v, e in bucket.items():
            if e.get("loaded") and e.get("module") is not None:
                if v != chosen:
                    warnings.warn(
                        f"module_federation: singleton {name}: reusing already-loaded {v} "
                        f"(wanted {chosen}, required={required_version!r})",
                        RuntimeWarning,
                        stacklevel=2,
                    )
                return e["module"]

    if entry.get("loaded") and entry.get("module") is not None:
        return entry["module"]

    factory = entry["get"]
    module = factory()
    entry["module"] = module
    entry["loaded"] = True
    log.info("loaded shared %s@%s from %s (id=%s)", name, chosen, entry.get("from"), id(module))
    return module

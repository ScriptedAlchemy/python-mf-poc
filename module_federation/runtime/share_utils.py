"""Port of runtime-core src/utils/share.ts (without layers and tree shaking)."""

from __future__ import annotations

import copy
import math
import re
from collections.abc import Callable, Mapping
from typing import Any

from .errors import error, warn
from .global_state import federation_lock
from .hooks import SyncWaterfallHook
from .semver import js_number, satisfy
from .types import (
    DEFAULT_SCOPE,
    LoadShareExtraOptions,
    Options,
    Shared,
    ShareConfig,
    ShareInfos,
    ShareScope,
    ShareScopeMap,
    ShareStrategy,
    UserOptions,
    as_shared_config,
    js_falsy,
)

_ARRAY_INDEX = re.compile(r"^(0|[1-9][0-9]*)$")


def js_keys(entries: Mapping[str, Any]) -> list[str]:
    """``Object.keys`` order: array-index keys ascending, then the rest in insertion order."""
    keys = list(entries)
    index = sorted((k for k in keys if _ARRAY_INDEX.match(k) and int(k) < 2**32 - 1), key=int)
    return index + [k for k in keys if k not in index]


def get_shared_versions(scope: ShareScope | None, pkg_name: str, create: bool = False) -> dict[str, Shared] | None:
    if scope is None:
        return None
    versions = scope.get(pkg_name)
    if versions is None and create:
        versions = scope[pkg_name] = {}
    return versions


def remove_shared_version(scope: ShareScope, pkg_name: str, version: str) -> None:
    versions = scope.get(pkg_name)
    if versions is None:
        return
    versions.pop(version, None)
    if not versions:
        scope.pop(pkg_name, None)


def array_options(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value]


def format_share(share_args: Shared, from_: str, name: str, share_strategy: ShareStrategy | None) -> Shared:
    if share_args.get is not None:
        get = share_args.get
    elif share_args.lib is not None:
        lib = share_args.lib
        get = lambda: lib  # noqa: E731
    else:

        def get() -> Callable[[], Any]:
            return lambda: error(
                f'Cannot get shared "{name}" from "{from_}": neither "get" nor "lib" is provided in the share config.'
            )

    config: dict[str, Any] = {
        "required_version": f"^{share_args.version if share_args.version is not None else 'undefined'}",
        "singleton": False,
        "eager": False,
        "strict_version": False,
    }
    config.update(as_shared_config(share_args.share_config))
    scope = share_args.scope
    formatted = copy.copy(share_args)
    formatted.from_ = share_args.from_ or from_
    formatted.share_config = ShareConfig(**config)
    formatted.get = get
    formatted.loaded = True if (share_args.loaded or share_args.lib is not None) else None
    formatted.version = share_args.version if share_args.version is not None else "0"
    formatted.scope = list(scope) if isinstance(scope, list) else [DEFAULT_SCOPE if scope is None else scope]
    strategy = share_args.strategy if share_args.strategy is not None else share_strategy
    formatted.strategy = "version-first" if js_falsy(strategy) else strategy
    formatted.use_in = list(share_args.use_in)
    formatted._consumers = {}
    formatted.deps = list(share_args.deps)
    return formatted


def format_share_configs(prev_options: Options, new_options: UserOptions) -> tuple[ShareInfos, ShareInfos]:
    """Returns ``(all_share_infos, new_share_infos)``.

    Like the JS, ``all_share_infos`` is a shallow copy whose lists are the
    previous options' lists, so appending a new version mutates them too.
    """
    from_ = new_options.name
    new_infos: ShareInfos = {}
    for pkg_name, args in (new_options.shared or {}).items():
        new_infos[pkg_name] = [format_share(a, from_, pkg_name, new_options.share_strategy) for a in array_options(args)]

    all_infos: ShareInfos = dict(prev_options.shared)
    for key, infos in new_infos.items():
        if key not in all_infos:
            all_infos[key] = infos
            continue
        for info in infos:
            if not any(existing.version == info.version for existing in all_infos[key]):
                all_infos[key].append(info)
    return all_infos, new_infos


def _number_like(version: str) -> bool:
    return not math.isnan(js_number(version))


def version_lt(a: str, b: str) -> bool:
    """True when ``a <= b`` (the upstream name says "lt"; the comparison is ``<=``)."""

    def transform(version: str) -> str:
        if _number_like(version):
            return version + ".0" * max(0, 3 - len(version.split(".")))
        return version

    return satisfy(transform(a), f"<={transform(b)}")


def find_version(versions: Mapping[str, Shared], cb: Callable[[str, str], bool] | None = None) -> Any:
    callback = cb or version_lt
    prev: Any = 0
    for cur in js_keys(versions):
        if not prev:
            prev = cur
        elif callback(prev, cur) or prev == "0":
            # webpack's default provided version is "0" (ProvideSharedModule)
            prev = cur
    return prev


def is_loaded(shared: Shared) -> bool:
    return bool(shared.loaded) or callable(shared.lib)


def acquiring_elsewhere(shared: Shared) -> bool:
    """Another thread is acquiring this record right now.

    JS decides on ``loaded`` alone because its callers interleave only at an
    ``await``. A thread can arrive in the middle of another thread's
    acquisition, and it must decide as if that acquisition had finished, or
    one singleton would be loaded twice. The thread running an acquisition
    still sees its own record as not loaded, as JS does.
    """
    return shared.loading is not None and shared.loading.in_flight_elsewhere


def _is_loading_or_loaded(shared: Shared) -> bool:
    return is_loaded(shared) or bool(shared.loading)


def find_singleton_version_order_by_version(versions: Mapping[str, Shared]) -> Any:
    def callback(prev: str, cur: str) -> bool:
        claimed = is_loaded(versions[prev]) or acquiring_elsewhere(versions[prev])
        return not claimed and version_lt(prev, cur)

    return find_version(versions, callback)


def find_singleton_version_order_by_loaded(versions: Mapping[str, Shared]) -> Any:
    def callback(prev: str, cur: str) -> bool:
        if _is_loading_or_loaded(versions[cur]):
            if _is_loading_or_loaded(versions[prev]):
                return version_lt(prev, cur)
            return True
        if _is_loading_or_loaded(versions[prev]):
            return False
        return version_lt(prev, cur)

    return find_version(versions, callback)


def _first_versions(
    share_scope_map: ShareScopeMap, pkg_name: str, share_info: Shared
) -> tuple[str, dict[str, Shared], Any] | None:
    """The first of the share's scopes that has the package, with its preferred version. The caller holds the lock."""
    scope = DEFAULT_SCOPE if share_info.scope is None else share_info.scope
    for sc in scope if isinstance(scope, list) else [scope]:
        versions = get_shared_versions(share_scope_map.get(sc), pkg_name)
        if share_info.share_config is None or not versions:
            continue
        find = (
            find_singleton_version_order_by_loaded
            if share_info.strategy == "loaded-first"
            else find_singleton_version_order_by_version
        )
        return sc, versions, find(versions)
    return None


def _default_share(
    share_scope_map: ShareScopeMap, sc: str, pkg_name: str, share_info: Shared, versions: dict[str, Shared], max_version: Any
) -> Shared | None:
    """What the default resolver selects, before its singleton version check. The caller holds the lock."""
    shared = share_scope_map[sc][pkg_name].get(max_version)
    config = share_info.share_config
    required = config.required_version
    if config.singleton or required is False or required == "*" or satisfy(max_version, required):
        return shared
    return next((versions[key] for key in js_keys(versions) if satisfy(key, required)), None)


def is_default_share(share_scope_map: ShareScopeMap, pkg_name: str, share_info: Shared, shared: Shared | None) -> bool:
    """Whether default resolution selects ``shared`` right now. The caller holds the lock."""
    found = _first_versions(share_scope_map, pkg_name, share_info)
    if found is None:
        return shared is None
    return _default_share(share_scope_map, found[0], pkg_name, share_info, found[1], found[2]) is shared


def get_registered_share(
    local_share_scope_map: ShareScopeMap | None,
    pkg_name: str,
    share_info: Shared,
    resolve_share: SyncWaterfallHook,
    load_context: dict[str, Any] | None = None,
) -> tuple[Shared | None, bool]:
    """Returns the selected record and whether default resolution selected it.

    The resolver returns the record directly; JS wraps it with a tree-shaking flag.
    """
    if local_share_scope_map is None:
        return None, False
    with federation_lock:
        found = _first_versions(local_share_scope_map, pkg_name, share_info)
    if found is None:
        return None, True
    sc, versions, max_version = found
    share_config = share_info.share_config
    required = share_config.required_version
    defaults: list[Shared | None] = []

    def default_resolver() -> Shared | None:
        with federation_lock:
            shared = _default_share(params["share_scope_map"], sc, pkg_name, share_info, versions, max_version)
        if params["share_scope_map"] is local_share_scope_map:
            defaults.append(shared)
        if share_config.singleton and isinstance(required, str) and not satisfy(max_version, required):
            msg = (
                f"Version {max_version} from {max_version and shared.from_} of shared singleton module "
                f"{pkg_name} does not satisfy the requirement of {share_info.from_} which needs {required})"
            )
            if share_config.strict_version:
                error(msg)
            warn(msg)
        return shared

    params: dict[str, Any] = {
        "share_scope_map": local_share_scope_map,
        "scope": sc,
        "pkg_name": pkg_name,
        "version": max_version,
        "share_info": share_info,
        "resolver": default_resolver,
        "load_context": load_context,
    }
    resolved = resolve_share.emit(params) or params
    shared = resolved["resolver"]()
    return shared, bool(defaults) and defaults[-1] is shared


def _merge_custom(base: Shared | None, custom: Mapping[str, Any] | None) -> Shared:
    """The JS deep merge in getTargetSharedOptions: a new object, nested config merged, arrays by reference."""
    out = copy.copy(base) if base is not None else Shared()
    for key, value in (custom or {}).items():
        if value is None:
            continue
        if key == "share_config":
            merged = as_shared_config(out.share_config) if out.share_config is not None else {}
            merged.update(as_shared_config(value))
            out.share_config = ShareConfig(**merged)
        else:
            setattr(out, key, value)
    return out


def get_target_shared_options(
    pkg_name: str, extra_options: LoadShareExtraOptions | None, share_infos: ShareInfos
) -> Shared:
    def default_resolver(shared_options: list[Shared] | None) -> Shared | None:
        if shared_options is None:
            return None
        version_map = {s.version: s for s in shared_options}
        version = find_version(
            version_map, lambda prev, cur: not is_loaded(version_map[prev]) and version_lt(prev, cur)
        )
        return version_map.get(version)

    resolver = (extra_options.resolver if extra_options else None) or default_resolver
    custom = extra_options.custom_share_info if extra_options else None
    return _merge_custom(resolver(share_infos.get(pkg_name)), custom)


def add_use_in(shared: Shared, from_: str, consumer: object) -> None:
    shared._consumers[consumer] = from_
    if shared.use_in is None:
        shared.use_in = []
    if from_ not in shared.use_in:
        shared.use_in.append(from_)

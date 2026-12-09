"""Discover remotes via entry points, then config / registry fallback.

Entry-point group: ``python_federation.remotes`` (name → manifest URL string
or zero-arg callable). Works after ``pip install -e`` of a host project that
declares the group. Example host does this; see README.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

log = logging.getLogger("python_federation.discovery")

ENTRY_POINT_GROUP = "python_federation.remotes"


def discover_via_entry_points() -> dict[str, str]:
    try:
        from importlib.metadata import entry_points
    except ImportError:
        return {}
    eps = entry_points()
    selected = eps.select(group=ENTRY_POINT_GROUP) if hasattr(eps, "select") else eps.get(ENTRY_POINT_GROUP, [])
    found: dict[str, str] = {}
    for ep in selected:
        target = ep.load()
        found[ep.name] = target() if callable(target) else str(target)
    if found:
        log.info("discovered remotes via entry points: %s", sorted(found))
    return found


def load_registry(path: str | Path) -> dict[str, str]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    remotes = data.get("remotes", data)
    return {str(k): str(v) for k, v in remotes.items()}


def discover_remotes(
    *,
    config_remotes: dict[str, str] | None = None,
    registry_path: str | Path | None = None,
) -> dict[str, str]:
    found = discover_via_entry_points()
    if config_remotes:
        merged = dict(config_remotes)
        merged.update(found)  # installed EPs win on overlap
        return merged
    if found:
        return found
    if registry_path is not None:
        return load_registry(registry_path)
    return {}

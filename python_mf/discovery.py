"""Discover remotes: entry points first, explicit config fallback.

Entry points (group ``python_mf.remotes``) need the host package installed so
``importlib.metadata`` can see them. This PoC does **not** ship a packaging
layer. Use ``examples/host/remotes.json`` (or ``--manifest``) instead.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

log = logging.getLogger("python_mf.discovery")

ENTRY_POINT_GROUP = "python_mf.remotes"


def discover_via_entry_points() -> dict[str, str]:
    """Return {remote_name: manifest_url} from installed entry points, or {}."""
    try:
        from importlib.metadata import entry_points
    except ImportError:
        return {}
    eps = entry_points()
    selected = eps.select(group=ENTRY_POINT_GROUP) if hasattr(eps, "select") else eps.get(ENTRY_POINT_GROUP, [])
    found: dict[str, str] = {}
    for ep in selected:
        # entry point value is the manifest URL string (or callable returning it)
        target = ep.load()
        found[ep.name] = target() if callable(target) else str(target)
    if found:
        log.info("discovered remotes via entry points: %s", sorted(found))
    return found


def load_config(path: str | Path) -> dict[str, str]:
    """Load explicit remotes config: JSON ``{"remotes": {"name": "url"}}``."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    remotes = data.get("remotes", data)
    return {str(k): str(v) for k, v in remotes.items()}


def discover_remotes(config_path: str | Path | None = None) -> dict[str, str]:
    """Entry points if present, else explicit config. Config wins on key overlap only if EPs empty."""
    found = discover_via_entry_points()
    if found:
        return found
    if config_path is None:
        return {}
    log.info("entry points empty; using config %s", config_path)
    return load_config(config_path)

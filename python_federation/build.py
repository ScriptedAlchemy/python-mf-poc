"""Generate mf-manifest.json and host registry from FederationConfig."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from .config import FederationConfig, load_config, resolve_module_file

log = logging.getLogger("python_federation.build")


def _rel(root: Path, path: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def build_manifest(config: FederationConfig) -> dict[str, Any]:
    """Remote-side manifest: exposes + shared file URLs (relative paths)."""
    exposes = {
        public: _rel(config.root, resolve_module_file(config.root, module))
        for public, module in config.exposes.items()
    }
    shared: dict[str, Any] = {}
    for name, spec in config.shared.items():
        mod = spec.module or name
        shared[name] = {
            "version": spec.version,
            "singleton": spec.singleton,
            "eager": spec.eager,
            "requiredVersion": spec.required_version,
            "file": _rel(config.root, resolve_module_file(config.root, mod)),
        }
    return {
        "name": config.name,
        "version": config.version,
        "exposes": exposes,
        "shared": shared,
    }


def build_registry(config: FederationConfig) -> dict[str, Any]:
    """Host-side registry: remotes + local shared metadata."""
    shared = {
        name: {
            "version": spec.version,
            "singleton": spec.singleton,
            "eager": spec.eager,
            "requiredVersion": spec.required_version,
            "module": spec.module or name,
        }
        for name, spec in config.shared.items()
    }
    return {
        "name": config.name,
        "version": config.version,
        "remotes": dict(config.remotes),
        "shared": shared,
    }


def write_build_artifacts(config: FederationConfig) -> dict[str, Path]:
    """Write ``.federation/`` artifacts (and root ``mf-manifest.json`` for remotes)."""
    out_dir = config.federation_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    written: dict[str, Path] = {}

    if config.exposes:
        manifest = build_manifest(config)
        path = out_dir / "mf-manifest.json"
        path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        written["manifest"] = path
        root_copy = config.root / "mf-manifest.json"
        root_copy.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        written["manifest_root"] = root_copy
        log.info("wrote %s", path)

    if config.remotes or (config.shared and not config.exposes):
        registry = build_registry(config)
        path = out_dir / "registry.json"
        path.write_text(json.dumps(registry, indent=2) + "\n", encoding="utf-8")
        written["registry"] = path
        log.info("wrote %s", path)

    if not written:
        raise ValueError(
            "nothing to build: set [tool.federation.exposes] (remote) "
            "and/or [tool.federation.remotes] (host)"
        )
    return written


def build_project(path: str | Path | None = None) -> dict[str, Path]:
    return write_build_artifacts(load_config(path))

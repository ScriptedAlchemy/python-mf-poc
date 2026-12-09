"""Host runtime: fetch manifest, init share scope, get() exposed modules."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

from . import shadow
from .container import RemoteContainer
from .discovery import discover_remotes
from .loader import load_module_from_path
from .share_scope import create_share_scope, register_shared, resolve_shared

log = logging.getLogger("python_mf.host")

HOST_ID = shadow.HOST_ID
ROOT = Path(__file__).resolve().parents[1]
HOST_DIR = ROOT / "examples" / "host"


def register_host_shared(scope: dict, host_dir: Path = HOST_DIR) -> ModuleType:
    """Provide host's mathutil into the share scope (compatible version)."""
    path = host_dir / "mathutil.py"
    version = "1.1.0"

    def get() -> ModuleType:
        with shadow.container_context(HOST_ID):
            mod = load_module_from_path("mathutil", str(path))
            shadow.put_module(HOST_ID, "mathutil", mod)
            return mod

    register_shared(
        scope,
        "mathutil",
        version,
        get=get,
        from_id="host",
        singleton=True,
        required_version="^1.0.0",
    )
    # Eager-load host shared so negotiation has a concrete singleton candidate.
    return resolve_shared(scope, "mathutil", required_version="^1.0.0", singleton=True)


def load_host_theme(host_dir: Path = HOST_DIR) -> ModuleType:
    """Non-shared package: host's own theme (shadow demo)."""
    with shadow.container_context(HOST_ID):
        mod = load_module_from_path("theme", str(host_dir / "theme.py"))
        shadow.put_module(HOST_ID, "theme", mod)
        return mod


def load_remote(manifest_url: str, share_scope: dict | None = None) -> tuple[RemoteContainer, dict]:
    scope = share_scope if share_scope is not None else create_share_scope()
    container = RemoteContainer.from_manifest_url(manifest_url)
    container.init(scope)
    return container, scope


def run_host_demo(manifest_url: str, *, host_dir: Path = HOST_DIR) -> dict[str, Any]:
    """End-to-end demo. Returns a proof dict for tests/logs."""
    shadow.ensure_shadow_finder()
    scope = create_share_scope()

    host_math = register_host_shared(scope, host_dir=host_dir)
    host_theme = load_host_theme(host_dir=host_dir)

    print(f"[host] loaded remote manifest from {manifest_url}", flush=True)
    container, scope = load_remote(manifest_url, share_scope=scope)
    print(f"[host] container.init(share_scope) ok for {container.name}@{container.version}", flush=True)

    factory = container.get("remote.widget")
    print("[host] container.get('remote.widget') -> factory", flush=True)
    widget = factory()
    print("[host] factory() executed exposed module", flush=True)

    rendered = widget.render()
    remote_math_id = widget.mathutil_instance_id()
    remote_math_oid = widget.mathutil_object_id()
    host_math_id = host_math.INSTANCE_ID
    host_math_oid = id(host_math)

    print(f"[host] widget.render() => {rendered!r}", flush=True)
    print(f"[host] mathutil INSTANCE_ID={host_math_id} id(module)={host_math_oid}", flush=True)
    print(f"[remote via widget] mathutil INSTANCE_ID={remote_math_id} id(module)={remote_math_oid}", flush=True)

    dedup_ok = host_math_id == remote_math_id and host_math_oid == remote_math_oid
    print(f"[proof] shared mathutil deduped to ONE instance: {dedup_ok}", flush=True)
    if not dedup_ok:
        raise AssertionError(
            f"shared mathutil not deduped: host=({host_math_id},{host_math_oid}) "
            f"remote=({remote_math_id},{remote_math_oid})"
        )

    # Per-container shadowing: same name `theme`, different impls.
    remote_theme = container.import_local("theme", "modules/theme.py")
    host_label = host_theme.label()
    remote_label = remote_theme.label()
    print(f"[host] theme.label() => {host_label!r}", flush=True)
    print(f"[remote] theme.label() => {remote_label!r}", flush=True)
    shadow_ok = host_label != remote_label
    print(f"[proof] per-container shadowing (theme differs): {shadow_ok}", flush=True)
    if not shadow_ok:
        raise AssertionError("expected host and remote theme labels to differ")

    return {
        "manifest_url": manifest_url,
        "remote": container.name,
        "rendered": rendered,
        "host_math_id": host_math_id,
        "remote_math_id": remote_math_id,
        "host_math_oid": host_math_oid,
        "remote_math_oid": remote_math_oid,
        "dedup_ok": dedup_ok,
        "host_theme": host_label,
        "remote_theme": remote_label,
        "shadow_ok": shadow_ok,
    }


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(description="Python MF host")
    p.add_argument(
        "--manifest",
        default=None,
        help="remote mf-manifest.json URL (http://host:port/mf-manifest.json)",
    )
    p.add_argument(
        "--config",
        default=str(HOST_DIR / "remotes.json"),
        help="explicit remotes JSON (used when entry points unavailable)",
    )
    p.add_argument("--remote-name", default="remote_app")
    args = p.parse_args(argv)

    manifest = args.manifest
    if not manifest:
        remotes = discover_remotes(args.config)
        if args.remote_name not in remotes:
            print(
                "no manifest URL: pass --manifest or put it in remotes.json "
                "(entry points need an install step; see README)",
                file=sys.stderr,
            )
            return 2
        manifest = remotes[args.remote_name]

    run_host_demo(manifest)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

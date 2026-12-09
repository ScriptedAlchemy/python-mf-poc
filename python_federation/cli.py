"""``pyfederation`` CLI: build | serve | run."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path


def cmd_build(args: argparse.Namespace) -> int:
    from .build import build_project

    project = Path(args.project).resolve() if args.project else None
    cfg_path = None if project is None else _config_path(project)
    written = build_project(cfg_path)
    for kind, path in written.items():
        print(f"built {kind}: {path}", flush=True)
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    from .build import build_project
    from .remote_server import serve

    project = Path(args.project or ".").resolve()
    cfg_path = _config_path(project)
    build_project(cfg_path)
    server, base = serve(project, host=args.host, port=args.port)
    print(f"serving {project} at {base}", flush=True)
    print(f"manifest: {base}mf-manifest.json", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down", flush=True)
    finally:
        server.server_close()
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    """Load host config and fetch one exposed module (smoke / proof helper)."""
    from .runtime import Federation

    project = Path(args.project or ".").resolve()
    fed = Federation.load(_config_path(project))
    remote = args.remote
    expose = args.expose
    if remote is None:
        remotes = fed.remotes()
        if len(remotes) != 1:
            print("pass --remote (and --expose)", file=sys.stderr)
            return 2
        remote = next(iter(remotes))
    if expose is None:
        print("pass --expose (e.g. remote.widget)", file=sys.stderr)
        return 2

    for name in fed.config.shared:
        mod = fed.shared(name)
        print(f"[host] shared {name} id={id(mod)}", flush=True)

    print(f"[host] loading {remote}/{expose}", flush=True)
    mod = fed.get(remote, expose)
    print(f"[host] loaded {expose} from {remote}", flush=True)
    if hasattr(mod, "render"):
        print(f"[host] render => {mod.render()!r}", flush=True)
    return 0


def _config_path(project: Path) -> Path:
    for name in ("pyproject.toml", "federation.toml"):
        p = project / name
        if p.is_file():
            return p
    raise FileNotFoundError(f"no config in {project}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pyfederation", description="Python Module Federation")
    sub = p.add_subparsers(dest="command", required=True)

    b = sub.add_parser("build", help="generate mf-manifest.json / registry from config")
    b.add_argument("--project", "-p", default=None, help="project directory")
    b.set_defaults(func=cmd_build)

    s = sub.add_parser("serve", help="build + HTTP-serve a remote project")
    s.add_argument("--project", "-p", default=".")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8765)
    s.set_defaults(func=cmd_serve)

    r = sub.add_parser("run", help="host smoke: load config, get one expose")
    r.add_argument("--project", "-p", default=".")
    r.add_argument("--remote", default=None)
    r.add_argument("--expose", default=None)
    r.set_defaults(func=cmd_run)

    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))

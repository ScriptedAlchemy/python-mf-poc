"""Build, serve, and generate type stubs for Python containers."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import FederationError
from .build import BuildError, build_project
from .config import load_config
from .server import serve
from .stubs import generate_types


def _remotes(pairs: list[str]) -> dict[str, str]:
    out = {}
    for pair in pairs:
        name, sep, url = pair.partition("=")
        if not sep or not name.strip() or not url.strip():
            raise ValueError(f"--remote expects non-empty NAME=URL, got {pair!r}")
        out[name] = url
    return out


def _port(value: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("port must be an integer from 0 to 65535") from exc
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be an integer from 0 to 65535")
    return port


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="federation", description="Module Federation for Python")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("build", "write the manifest and source archive to dist/"),
        ("serve", "build, then serve dist/ over HTTP"),
        ("types", "generate remote type stubs in .federation/types"),
    ):
        cmd = sub.add_parser(name, help=text)
        cmd.add_argument("--project", "-p", default=".", help="directory with a pyproject.toml [tool.federation]")
        if name != "types":
            cmd.add_argument("--out", "-o", default=None, help="output directory (default: <project>/dist)")
        cmd.add_argument("--remote", action="append", default=[], metavar="NAME=URL", help="override a remote's entry")
        if name == "serve":
            cmd.add_argument("--host", default="127.0.0.1")
            cmd.add_argument("--port", type=_port, default=8001)
    args = parser.parse_args(argv)

    try:
        project = Path(args.project)
        overrides = _remotes(args.remote)
        if args.command == "types":
            output = generate_types(load_config(project), overrides)
            print(f"wrote {output}")
            return 0
        dist = build_project(project, args.out, overrides)
        print(f"built {dist / 'mf-manifest.json'}", flush=True)
        if args.command == "serve":
            server, base = serve(dist, args.host, args.port)
            print(f"serving {dist} at {base}mf-manifest.json", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                server.server_close()
    except (BuildError, FederationError, ValueError, OSError, SyntaxError) as exc:
        print(f"federation: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

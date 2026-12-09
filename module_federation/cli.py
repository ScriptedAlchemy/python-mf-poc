"""``federation build`` and ``federation serve``."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .build import BuildError, build_project
from .server import serve


def _remotes(pairs: list[str]) -> dict[str, str]:
    out = {}
    for pair in pairs:
        name, sep, url = pair.partition("=")
        if not sep:
            raise SystemExit(f"--remote expects name=url, got {pair!r}")
        out[name] = url
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="federation", description="Module Federation for Python")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, text in (("build", "write dist/ with mf-manifest.json"), ("serve", "build, then serve dist/ over HTTP")):
        cmd = sub.add_parser(name, help=text)
        cmd.add_argument("--project", "-p", default=".", help="directory with a pyproject.toml [tool.federation]")
        cmd.add_argument("--out", "-o", default=None, help="output directory (default: <project>/dist)")
        cmd.add_argument("--remote", action="append", default=[], metavar="NAME=URL", help="override a remote's entry")
        if name == "serve":
            cmd.add_argument("--host", default="127.0.0.1")
            cmd.add_argument("--port", type=int, default=8001)
    args = parser.parse_args(argv)

    try:
        dist = build_project(Path(args.project), args.out, _remotes(args.remote))
    except (BuildError, ValueError, FileNotFoundError) as exc:
        print(f"federation: {exc}", file=sys.stderr)
        return 1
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
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

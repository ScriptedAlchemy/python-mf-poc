"""Build, serve, and generate type stubs for Python containers."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import FederationError, create_instance
from .build import BuildError, build_project
from .config import load_config
from .development import ConsumerWatcher, positive_interval, run_dev, watch_loop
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


def _interval(value: str) -> float:
    try:
        return positive_interval(float(value))
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="federation", description="Module Federation for Python")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("build", "write the manifest and source archive to dist/"),
        ("serve", "build, then serve dist/ over HTTP"),
        ("types", "generate remote type stubs in .federation/types"),
        ("dev", "rebuild and serve a remote when its inputs change"),
        ("inspect", "inspect configured federation state as JSON"),
        ("explain", "explain the default policy for selecting a shared dependency"),
    ):
        cmd = sub.add_parser(name, help=text)
        cmd.add_argument("--project", "-p", default=".", help="directory with a pyproject.toml [tool.federation]")
        if name in ("build", "serve", "dev"):
            cmd.add_argument("--out", "-o", default=None, help="output directory (default: <project>/dist)")
        cmd.add_argument("--remote", action="append", default=[], metavar="NAME=URL", help="override a remote's entry")
        if name in ("serve", "dev"):
            cmd.add_argument("--host", default="127.0.0.1")
            cmd.add_argument("--port", type=_port, default=8001)
        if name in ("types", "dev"):
            cmd.add_argument("--facade", help="generate an importable typed host package at this project-relative path")
            cmd.add_argument("--interval", type=_interval, default=0.5, help="local watch interval in seconds (default: 0.5)")
        if name == "types":
            cmd.add_argument("--watch", action="store_true", help="refresh types when local manifests or configuration change")
            cmd.add_argument("--poll-remote", type=_interval, metavar="SECONDS", help="explicitly poll HTTP manifests while watching")
        if name == "dev":
            cmd.add_argument("--consumer", action="append", default=[], metavar="PROJECT", help="refresh this consumer's types after a release changes")
        if name in ("inspect", "explain"):
            cmd.add_argument("--load", action="store_true", help="explicitly preload remote entries before inspecting")
        if name == "explain":
            cmd.add_argument("package", help="shared package to explain")
            cmd.add_argument("--scope", help="share scope (default: configured scope)")
            versions = cmd.add_mutually_exclusive_group()
            versions.add_argument("--required-version", help="version range (default: configured requirement)")
            versions.add_argument("--any-version", action="store_true", help="disable the version requirement for this preview")
            cmd.add_argument("--singleton", action="store_true", default=None, help="preview singleton selection")
            cmd.add_argument("--strategy", choices=("loaded-first", "version-first"), help="selection strategy (default: configured strategy)")
    args = parser.parse_args(argv)

    try:
        project = Path(args.project)
        overrides = _remotes(args.remote)
        if args.command == "types":
            if args.poll_remote is not None and not args.watch:
                raise ValueError("--poll-remote requires --watch")
            if args.watch:
                watcher = ConsumerWatcher(project, overrides, facade=args.facade, poll_remote=args.poll_remote)
                output = watcher.start()
                print(f"wrote {output}", flush=True)
                try:
                    watch_loop(watcher.poll, args.interval, on_change=lambda path: print(f"wrote {path}", flush=True))
                except KeyboardInterrupt:
                    pass
                return 0
            output = generate_types(load_config(project), overrides, facade=args.facade)
            print(f"wrote {output}")
            return 0
        if args.command == "dev":
            if args.facade and not args.consumer:
                raise ValueError("dev --facade requires at least one --consumer project")
            run_dev(
                project, args.out, overrides, host=args.host, port=args.port,
                interval=args.interval, consumers=args.consumer, facade=args.facade,
            )
            return 0
        if args.command in ("inspect", "explain"):
            from .inspection import explain_share, snapshot

            instance = create_instance(load_config(project).user_options(remotes=overrides))
            try:
                if args.load:
                    instance.preload_remote([remote.name for remote in instance.options.remotes])
                result = snapshot(instance) if args.command == "inspect" else explain_share(
                    instance, args.package, scope=args.scope,
                    required_version=False if args.any_version else args.required_version,
                    singleton=args.singleton, strategy=args.strategy,
                )
                print(json.dumps(result, indent=2))
            finally:
                for remote in list(instance.options.remotes):
                    instance.remove_remote(remote)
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

"""Serve a remote's manifest + module SOURCE over stdlib http.server."""

from __future__ import annotations

import argparse
import http.server
import logging
import threading
from pathlib import Path

log = logging.getLogger("module_federation.remote_server")


def _handler_for(root: Path):
    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(root), **kwargs)

        def log_message(self, fmt: str, *args) -> None:
            log.debug("%s - %s", self.address_string(), fmt % args)

    return Handler


def serve(root: str | Path, host: str = "127.0.0.1", port: int = 0) -> tuple[http.server.HTTPServer, str]:
    """Start serving *root*. port=0 picks a free port. Returns (server, base_url)."""
    root = Path(root).resolve()
    server = http.server.HTTPServer((host, port), _handler_for(root))
    bound = server.server_address[1]
    base = f"http://{host}:{bound}/"
    log.info("serving remote from %s at %s", root, base)
    return server, base


def serve_in_thread(root: str | Path, host: str = "127.0.0.1", port: int = 0) -> tuple[http.server.HTTPServer, str, threading.Thread]:
    server, base = serve(root, host=host, port=port)
    t = threading.Thread(target=server.serve_forever, name="mf-remote-http", daemon=True)
    t.start()
    return server, base, t


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(description="Serve a Python MF remote directory")
    p.add_argument(
        "--root",
        default=str(Path(__file__).resolve().parents[1] / "examples" / "remote"),
        help="directory containing mf-manifest.json and modules/",
    )
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    args = p.parse_args(argv)
    server, base = serve(args.root, host=args.host, port=args.port)
    print(f"python-mf remote listening at {base}", flush=True)
    print(f"manifest: {base}mf-manifest.json", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down", flush=True)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

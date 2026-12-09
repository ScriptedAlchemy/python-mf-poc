"""Serve a built container directory over the standard library's http.server."""

from __future__ import annotations

import functools
import http.server
import threading
from pathlib import Path


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - stdlib signature
        return None


def serve(directory: str | Path, host: str = "127.0.0.1", port: int = 0) -> tuple[http.server.ThreadingHTTPServer, str]:
    """Binds (``port=0`` picks a free port) and returns ``(server, base_url)``; call ``serve_forever``."""
    handler = functools.partial(_QuietHandler, directory=str(Path(directory).resolve()))
    server = http.server.ThreadingHTTPServer((host, port), handler)
    return server, f"http://{host}:{server.server_address[1]}/"


def serve_in_thread(directory: str | Path, host: str = "127.0.0.1", port: int = 0) -> tuple[http.server.ThreadingHTTPServer, str]:
    server, base = serve(directory, host, port)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, name=f"federation-serve-{base}", daemon=True).start()
    return server, base

"""Builds and serves the storefront remotes, starts the shell, and shows what federation does.

    python examples/storefront/run_demo.py
"""

from __future__ import annotations

import json
import socket
import sys
import tempfile
import threading
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "shell"))

from module_federation.build import build_project  # noqa: E402
from module_federation.server import serve_in_thread  # noqa: E402

REMOTES = ("catalog", "catalog_v2", "checkout", "reviews")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@dataclass
class Stack:
    urls: dict[str, str]
    down_url: str
    servers: list

    def stop(self) -> None:
        for server in self.servers:
            server.shutdown()
            server.server_close()


def start_remotes(workdir: Path) -> Stack:
    """Serves each remote's dist/ on its own port; checkout is built against the served catalog."""
    servers, urls = [], {}
    for name in REMOTES:
        server, base = serve_in_thread(workdir / name)
        servers.append(server)
        urls[name] = f"{base}mf-manifest.json"
    for name in REMOTES:
        overrides = {"catalog": urls["catalog"]} if name == "checkout" else None
        build_project(HERE / name, workdir / name, overrides)
    return Stack(urls, f"http://127.0.0.1:{free_port()}/mf-manifest.json", servers)


def shell_remotes(stack: Stack) -> dict[str, str]:
    return {"catalog": stack.urls["catalog"], "checkout": stack.urls["checkout"], "recommendations": stack.down_url}


def _http(method: str, url: str, body: dict | None = None) -> tuple[int, str]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def main() -> int:
    import pydantic
    import uvicorn

    import module_federation
    from module_federation import Remote
    from shell_app import create_app

    with tempfile.TemporaryDirectory() as tmp:
        stack = start_remotes(Path(tmp))
        app = create_app(shell_remotes(stack))
        federation = app.state.federation
        port = free_port()
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        threading.Thread(target=server.run, daemon=True).start()
        while not server.started:
            time.sleep(0.05)
        shell = f"http://127.0.0.1:{port}"
        order = {"items": [{"sku": "mug", "qty": 3}, {"sku": "rack", "qty": 1200}]}

        def show(method: str, path: str, body: dict | None = None) -> str:
            status, text = _http(method, shell + path, body)
            print(f"$ {method} {path} -> {status}\n{text}\n")
            return text

        print("== 1. one shell, routes from two remotes ==")
        show("GET", "/catalog/products/mug")
        show("POST", "/checkout/orders", order)

        print("== 2. one pydantic, models cross remote boundaries ==")
        catalog_models = federation.load_remote("catalog/models")
        product = federation.load_remote("catalog/pricing").product("rack")

        class Featured(pydantic.BaseModel):
            product: catalog_models.Product

        print("catalog BaseModel is host BaseModel:", json.loads(show("GET", "/catalog/about"))["pydantic_base_model_id"] == id(pydantic.BaseModel))
        print("checkout BaseModel is host BaseModel:", json.loads(show("GET", "/checkout/about"))["pydantic_base_model_id"] == id(pydantic.BaseModel))
        print("host isinstance(catalog product, BaseModel):", isinstance(product, pydantic.BaseModel))
        print("host model validates the catalog instance:", Featured(product=product).product is product, "\n")

        print("== 3. each remote runs its own bundled tabulate ==")
        show("GET", "/catalog/price-list")
        show("POST", "/checkout/receipt", order)

        print("== 4. private modules stay private ==")
        checkout_models = federation.load_remote("checkout/models")
        print("catalog models module:", catalog_models.__name__)
        print("checkout models module:", checkout_models.__name__)
        print("distinct objects:", catalog_models is not checkout_models)
        print("host sys.modules has models/settings/services:", [n for n in ("models", "settings", "services") if n in sys.modules], "\n")

        print("== 5. hot swap catalog to v2 without a restart ==")
        show("POST", "/admin/remotes", {"name": "catalog", "entry": stack.urls["catalog_v2"]})
        show("GET", "/catalog/about")
        show("GET", "/catalog/price-list")

        print("== 6. a remote that is down degrades through error_load_remote ==")
        show("GET", "/recommendations/for/mug")
        print("fetched by the shell's fetch hook:")
        for url in app.state.plugin.fetched:
            print("  ", url)
        print()

        print("== 7. a strictVersion conflict fails loudly with the MF runtime error ==")
        federation.register_remotes([Remote(name="reviews", entry=stack.urls["reviews"])])
        try:
            federation.load_remote("reviews/routes")
        except module_federation.FederationError as exc:
            print(f"FederationError: {exc}")

        server.should_exit = True
        stack.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

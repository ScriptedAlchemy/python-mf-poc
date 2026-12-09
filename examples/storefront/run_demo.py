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
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "shell"))

from module_federation import Remote  # noqa: E402
from module_federation.build import build_project  # noqa: E402
from module_federation.cli import main as federation_cli  # noqa: E402
from module_federation.server import serve_in_thread  # noqa: E402

REMOTES = ("catalog", "catalog_v2", "checkout", "checkout_v2", "reviews")


@dataclass
class Stack:
    urls: dict[str, str]
    servers: list

    @property
    def down_url(self) -> str:
        return self.urls["recommendations"]

    def stop(self) -> None:
        for server in self.servers:
            server.shutdown()
            server.server_close()


def start_remotes(workdir: Path) -> Stack:
    stack = Stack({}, [])
    try:
        for name in (*REMOTES, "recommendations"):
            server, base = serve_in_thread(workdir / name)
            stack.servers.append(server)
            stack.urls[name] = f"{base}mf-manifest.json"
        for name in REMOTES:
            if name == "checkout_v2":
                status = federation_cli([
                    "build", "--project", str(HERE / "checkout"), "--out", str(workdir / name),
                    "--remote", f"catalog={stack.urls['catalog_v2']}",
                ])
                if status:
                    raise RuntimeError("Building the checkout release against catalog v2 failed")
            else:
                overrides = {"catalog": stack.urls["catalog"]} if name == "checkout" else None
                build_project(HERE / name, workdir / name, overrides)
    except BaseException:
        stack.stop()
        raise
    return stack


def shell_remotes(stack: Stack) -> dict[str, str]:
    return {"catalog": stack.urls["catalog"], "checkout": stack.urls["checkout"], "recommendations": stack.down_url}


def shell_releases(stack: Stack) -> dict[str, Remote]:
    return {f"{name}-v2": Remote(name, stack.urls[f"{name}_v2"]) for name in ("catalog", "checkout")}


@contextmanager
def running_shell(app):
    import uvicorn

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", ws="none"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() >= deadline:
                    raise RuntimeError("The storefront shell failed to start")
                time.sleep(0.01)
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            if thread.is_alive():
                raise RuntimeError("The storefront shell failed to stop")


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

    import module_federation
    from module_federation.plugins import observability, retry
    from module_federation.plugins.observability import ObservabilityEvent
    from module_federation.plugins.retry import RetryAttempt
    from shell_app import create_app

    with tempfile.TemporaryDirectory() as tmp, ExitStack() as resources:
        stack = start_remotes(Path(tmp))
        resources.callback(stack.stop)
        retries: list[RetryAttempt] = []
        events: list[ObservabilityEvent] = []
        app = create_app(
            shell_remotes(stack),
            shell_releases(stack),
            plugins=[
                retry({"retry_times": 1, "retry_delay": 0, "on_retry": retries.append}),
                observability({"on_event": events.append}),
            ],
        )
        federation = app.state.federation
        shell = resources.enter_context(running_shell(app))
        order = {"items": [{"sku": "mug", "qty": 3}, {"sku": "rack", "qty": 1200}]}

        def show(method: str, path: str, body: dict | None = None, expected_status: int = 200) -> str:
            status, text = _http(method, shell + path, body)
            print(f"$ {method} {path} -> {status}\n{text}\n")
            if status != expected_status:
                raise RuntimeError(f"{method} {path} returned {status}, expected {expected_status}")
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
        old_catalog = catalog_models.__package__
        show("POST", "/admin/remotes", {"release": "catalog-v2"})
        show("GET", "/catalog/about")
        show("GET", "/catalog/price-list")
        show("POST", "/checkout/orders", order)
        print("catalog v1 namespace still loaded:", old_catalog in sys.modules, "\n")

        print("== 6. swap checkout to the release built against catalog v2 ==")
        show("POST", "/admin/remotes", {"release": "checkout-v2"})
        show("POST", "/checkout/orders", order)
        print("catalog v1 namespace still loaded:", old_catalog in sys.modules, "\n")

        print("== 7. a remote that is down degrades through error_load_remote ==")
        show("GET", "/recommendations/for/mug", expected_status=503)
        for attempt in retries:
            if attempt["url"] == stack.down_url:
                print(f"retry-plugin attempt {attempt['times']} for the recommendations manifest")
                break
        degraded = next(
            event for event in events
            if event["event_name"] == "after_load_remote" and event["request_id"] == "recommendations/routes"
        )
        print(f"observability-plugin {degraded['request_id']} recovered={degraded['recovered']} code={degraded['error_code']}")
        completed = next(
            event for event in events
            if event["event_name"] == "after_load_remote" and event["request_id"] == "catalog/routes"
        )
        same_trace = [event["event_name"] for event in events if event["trace_id"] == completed["trace_id"]]
        print(f"observability-plugin {completed['request_id']} in {completed['duration']:.1f} ms: {', '.join(same_trace)}")
        print("fetched by the shell's fetch hook:")
        for url, resource_type in app.state.plugin.fetched:
            print(f"  {resource_type:8} {url}")
        print()

        print("== 8. a strictVersion conflict fails loudly with the MF runtime error ==")
        federation.register_remotes([Remote(name="reviews", entry=stack.urls["reviews"])])
        try:
            federation.load_remote("reviews/routes")
        except module_federation.FederationError as exc:
            print(f"FederationError: {exc}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

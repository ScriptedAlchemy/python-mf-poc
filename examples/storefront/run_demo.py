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
from module_federation.build import build, build_project  # noqa: E402
from module_federation.config import load_config  # noqa: E402
from module_federation.server import serve_in_thread  # noqa: E402

REMOTES = ("catalog", "catalog_v2", "checkout", "checkout_v2", "reviews", "recommendations_live")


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
                release = load_config(HERE / "checkout")
                release.version = "2.0.0"
                release.share_scope = ["default", "catalog-v2", "checkout-v2"]
                release.shared["tabulate"].share_scope = "checkout-v2"
                build(release, workdir / name, {"catalog": stack.urls["catalog_v2"]})
            elif name == "recommendations_live":
                build_project(HERE / "recommendations", workdir / name)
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
    releases = {f"{name}-v2": Remote(name, stack.urls[f"{name}_v2"]) for name in ("catalog", "checkout")}
    releases["reviews-preview"] = Remote("recommendations", stack.urls["reviews"])
    releases["recommendations-v1"] = Remote("recommendations", stack.urls["recommendations_live"])
    return releases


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


def _http(method: str, url: str, body: dict | None = None, *, key: str | None = None) -> tuple[int, str]:
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Idempotency-Key"] = key
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def main() -> int:
    import pydantic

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
            database=Path(tmp) / "orders.sqlite3",
            plugins=[
                retry({"retry_times": 1, "retry_delay": 0, "on_retry": retries.append}),
                observability({"on_event": events.append}),
            ],
        )
        federation = app.state.federation
        shell = resources.enter_context(running_shell(app))
        order = {"items": [{"sku": "mug", "qty": 3}, {"sku": "tee", "qty": 2}]}

        def request(method, path, body=None, *, key=None, expected=200):
            status, text = _http(method, shell + path, body, key=key)
            print(f"{method} {path} -> {status}")
            if status != expected:
                raise RuntimeError(f"Expected {expected}, received {status}: {text}")
            return json.loads(text)

        print("Place an order at the regular catalog price")
        first = request("POST", "/checkout/orders", order, key="purchase-001")
        assert first["subtotal_cents"] == 8600 and first["priced_by_catalog"] == ["1.0.0"]
        print(f"Order {first['order_id']}: {first['subtotal_cents']} cents before tax")

        catalog = request("GET", "/catalog/about")
        checkout = request("GET", "/checkout/about")
        assert catalog["pydantic_base_model_id"] == checkout["pydantic_base_model_id"] == id(pydantic.BaseModel)
        assert (catalog["tabulate"], checkout["tabulate"]) == ("0.8.10", "0.10.0")
        models = federation.load_remote("catalog/models")
        product = federation.load_remote("catalog/pricing").product("mug")
        assert federation.load_remote("checkout/models").OrderLine(product=product, qty=1).product is product
        assert models.Product is type(product)
        print(f"Shared Pydantic models, private tabulate versions {catalog['tabulate']} and {checkout['tabulate']}")

        print("Reject a reviews release that requires Pydantic 1")
        rejected = request("POST", "/admin/remotes", {"release": "reviews-preview"}, expected=409)
        assert "pydantic" in rejected["detail"] and "^1.10.0" in rejected["detail"], rejected
        assert request("POST", "/checkout/orders", order, key="purchase-001") == first
        down = request("GET", "/recommendations/for/mug", expected=503)
        assert down["remote"] == "recommendations/routes"
        assert any(attempt["url"] == stack.down_url for attempt in retries)
        assert any(event["event_name"] == "after_load_remote" and event["recovered"]
                   and event["request_id"] == "recommendations/routes" for event in events)

        request("POST", "/admin/remotes", {"release": "recommendations-v1"})
        assert request("GET", "/recommendations/for/mug")["related"] == ["tee"]
        assert request("GET", "/")["degraded"] == {}

        print("Promote the sale catalog while checkout still quotes its pinned release")
        request("POST", "/admin/remotes", {"release": "catalog-v2"})
        assert request("GET", "/catalog/about")["sale_percent"] == 20
        quote = request("POST", "/checkout/quotes", order)
        assert quote["subtotal_cents"] == first["subtotal_cents"] and quote["priced_by_catalog"] == ["1.0.0"]

        print("Promote checkout, then replay the original purchase after a client timeout")
        request("POST", "/admin/remotes", {"release": "checkout-v2"})
        assert request("GET", "/checkout/about")["catalog_models_module"] == request("GET", "/catalog/about")["models_module"]
        replay = request("POST", "/checkout/orders", order, key="purchase-001")
        assert replay == first
        sale = request("POST", "/checkout/orders", order, key="purchase-002")
        assert sale["order_id"] != first["order_id"]
        assert sale["subtotal_cents"] == 6880 and sale["priced_by_catalog"] == ["2.0.0"]
        print(f"Replayed order {replay['order_id']}: {replay['subtotal_cents']} cents; "
              f"new order {sale['order_id']}: {sale['subtotal_cents']} cents before tax")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

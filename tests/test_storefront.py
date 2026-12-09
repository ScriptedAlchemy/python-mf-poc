"""The storefront example with both shell and remotes served over HTTP."""

import importlib.util
import sys
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("uvicorn")

import httpx  # noqa: E402
import pydantic  # noqa: E402

from module_federation import FederationError, Remote  # noqa: E402

DEMO = Path(__file__).resolve().parents[1] / "examples" / "storefront" / "run_demo.py"
ORDER = {"items": [{"sku": "mug", "qty": 3}, {"sku": "rack", "qty": 1200}]}


def load_demo():
    spec = importlib.util.spec_from_file_location("storefront_demo", DEMO)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def storefront(tmp_path):
    demo = load_demo()
    stack = demo.start_remotes(tmp_path)
    from shell_app import create_app

    try:
        app = create_app(demo.shell_remotes(stack), demo.shell_releases(stack))
        with demo.running_shell(app) as url, httpx.Client(base_url=url, timeout=10) as client:
            yield app, client, stack
    finally:
        stack.stop()


def test_shell_serves_routes_from_both_remotes(storefront):
    _, client, _ = storefront
    product = client.get("/catalog/products/mug")
    assert product.status_code == 200
    assert product.json() == {"sku": "mug", "name": "Federated Mug", "price_cents": 1200, "tags": ["kitchen"]}
    order = client.post("/checkout/orders", json=ORDER).json()
    assert order["subtotal_cents"] == 3 * 1200 + 1200 * 1_234_500
    assert order["priced_by_catalog"] == ["1.0.0"]


def test_one_pydantic_and_models_cross_remote_boundaries(storefront):
    app, client, _ = storefront
    federation = app.state.federation
    assert client.get("/catalog/about").json()["pydantic_base_model_id"] == id(pydantic.BaseModel)
    assert client.get("/checkout/about").json()["pydantic_base_model_id"] == id(pydantic.BaseModel)

    # checkout validated catalog's Product instances in its own OrderLine model
    assert client.post("/checkout/orders", json=ORDER).json()["products_are_base_models"] is True

    catalog_models = federation.load_remote("catalog/models")
    product = federation.load_remote("catalog/pricing").product("rack")

    class Featured(pydantic.BaseModel):
        product: catalog_models.Product

    assert isinstance(product, pydantic.BaseModel)
    assert isinstance(product, catalog_models.Product)
    assert Featured(product=product).product is product
    checkout_models = federation.load_remote("checkout/models")
    assert checkout_models.OrderLine(product=product, qty=1).product is product


def test_each_remote_runs_its_own_bundled_tabulate(storefront):
    _, client, _ = storefront
    catalog, checkout = client.get("/catalog/about").json(), client.get("/checkout/about").json()
    assert catalog["tabulate"] == "0.8.10" and catalog["tabulate_file"].endswith("/tabulate.py")
    assert checkout["tabulate"] == "0.10.0" and checkout["tabulate_file"].endswith("/tabulate/__init__.py")
    # 0.10 formats thousands with intfmt; 0.8.10 has no intfmt
    assert "1,481,400,000" in client.post("/checkout/receipt", json=ORDER).text
    assert "1234500" in client.get("/catalog/price-list").text


def test_private_modules_stay_private(storefront):
    app, _, _ = storefront
    federation = app.state.federation
    catalog_models = federation.load_remote("catalog/models")
    checkout_models = federation.load_remote("checkout/models")
    assert catalog_models is not checkout_models
    assert catalog_models.__name__.endswith(".models") and checkout_models.__name__.endswith(".models")
    assert catalog_models.__name__ != checkout_models.__name__
    assert [n for n in ("models", "settings", "services", "routes") if n in sys.modules] == []


def test_catalog_and_checkout_roll_out_independently(storefront):
    app, client, _ = storefront
    prefix = app.state.federation.load_remote("catalog/models").__package__
    def old_catalog_names():
        return [name for name in list(sys.modules) if name == prefix or name.startswith(prefix + ".")]

    assert old_catalog_names()
    assert client.get("/catalog/about").json()["version"] == "1.0.0"
    assert client.get("/catalog/products/mug").status_code == 200
    swapped = client.post("/admin/remotes", json={"release": "catalog-v2"})
    assert swapped.status_code == 200
    assert swapped.json() == {"swapped": "catalog", "release": "catalog-v2"}
    about = client.get("/catalog/about").json()
    assert about["version"] == "2.0.0" and about["sale_percent"] == 20
    assert "| Federated Mug |     960 |" in client.get("/catalog/price-list").text
    order = client.post("/checkout/orders", json=ORDER).json()
    assert order["subtotal_cents"] == 3 * 1200 + 1200 * 1_234_500
    assert order["priced_by_catalog"] == ["1.0.0"]
    assert old_catalog_names()

    swapped = client.post("/admin/remotes", json={"release": "checkout-v2"})
    assert swapped.status_code == 200
    assert swapped.json() == {"swapped": "checkout", "release": "checkout-v2"}
    order = client.post("/checkout/orders", json=ORDER).json()
    assert order["subtotal_cents"] == 3 * 960 + 1200 * 987_600
    assert order["priced_by_catalog"] == ["2.0.0"]
    assert not old_catalog_names()


def test_admin_swap_accepts_only_configured_release_names(storefront):
    _, client, _ = storefront
    assert client.post("/admin/remotes", json={"release": "unknown"}).status_code == 404
    assert client.post("/admin/remotes", json={
        "release": "catalog-v2", "entry": "http://caller.invalid/mf-manifest.json",
    }).status_code == 422
    assert client.get("/catalog/about").json()["version"] == "1.0.0"


def test_a_down_remote_degrades_through_error_load_remote(storefront):
    app, client, stack = storefront
    response = client.get("/recommendations/for/mug")
    assert response.status_code == 503
    assert response.json() == {
        "status": "unavailable",
        "remote": "recommendations/routes",
        "reason": "[ Federation Runtime ]: Failed to get manifest. #RUNTIME-003",
    }
    assert (stack.down_url, "manifest") in app.state.plugin.fetched
    assert client.get("/").json()["degraded"] == {"recommendations/routes": response.json()["reason"]}


def test_a_strict_version_conflict_raises_the_runtime_error(storefront):
    app, _, stack = storefront
    federation = app.state.federation
    federation.register_remotes([Remote(name="reviews", entry=stack.urls["reviews"])])
    with pytest.raises(FederationError) as info:
        federation.load_remote("reviews/routes")
    message = str(info.value)
    assert message.startswith("[ Federation Runtime ]: Version 2.")
    assert message.endswith(
        "of shared singleton module pydantic does not satisfy the requirement of reviews which needs ^1.10.0)"
    )


def test_shell_plugin_records_the_manifest_and_archive_for_each_remote(storefront):
    app, _, stack = storefront
    for remote in ("catalog", "checkout"):
        manifest_url = stack.urls[remote]
        base = manifest_url.removesuffix("mf-manifest.json")
        (manifest, manifest_type), (archive, archive_type) = [
            (url, kind) for url, kind in app.state.plugin.fetched if url.startswith(base)
        ]
        assert (manifest, manifest_type) == (manifest_url, "manifest")
        assert archive.startswith(base + remote + ".") and archive.endswith(".zip")
        assert archive_type == "archive"

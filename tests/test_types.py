import os
import subprocess
import sys
from pathlib import Path

import pytest

from module_federation.build import build_project
from module_federation.cli import main
from module_federation.server import serve_in_thread

STOREFRONT = Path(__file__).resolve().parents[1] / "examples" / "storefront"


def test_storefront_consumer_type_checks_catalog_imports(tmp_path, monkeypatch):
    pytest.importorskip("mypy")
    pytest.importorskip("pydantic")
    pytest.importorskip("fastapi")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "pyproject.toml").write_bytes((STOREFRONT / "checkout" / "pyproject.toml").read_bytes())
    dist = build_project(STOREFRONT / "catalog", tmp_path / "catalog")
    server, base = serve_in_thread(dist)
    try:
        assert main(["types", "--project", str(checkout), "--remote", f"catalog={base}mf-manifest.json"]) == 0
    finally:
        server.shutdown()
        server.server_close()

    stubs = checkout / ".federation" / "types"
    assert (stubs / "catalog" / "pricing.pyi").is_file()
    monkeypatch.setenv("MYPYPATH", str(stubs))
    consumer = checkout / "consumer.py"
    consumer.write_text(
        "import catalog.pricing\nfrom catalog.models import Product\n"
        "def price(item: Product) -> int:\n    return catalog.pricing.unit_price_cents(item.sku)\n"
        "bad = catalog.pricing.unit_price_cents(42)\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "mypy", "--no-incremental", "--cache-dir", os.devnull, str(consumer)],
        cwd=checkout,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    errors = [line for line in result.stdout.splitlines() if ": error:" in line]
    assert len(errors) == 1, result.stdout + result.stderr
    assert 'Argument 1 to "unit_price_cents" has incompatible type "int"; expected "str"' in errors[0]


def test_types_preserves_declarations_without_running_sources(tmp_path):
    import ast

    provider = tmp_path / "provider"
    provider.mkdir()
    (provider / "pyproject.toml").write_text(
        '[tool.federation]\nname = "provider"\n[tool.federation.exposes]\n"./nested/api" = "api"\n'
    )
    (provider / "api.py").write_text(
        '"""Remote API."""\n'
        'from typing import final\n'
        '__all__ = ["Document"]\n'
        '@final\nclass Document:\n'
        '    """Stores a title."""\n'
        '    title: str\n'
        '    async def save(self, count: int = 1) -> bool:\n'
        '        """Writes the document."""\n'
        '        return True\n'
        'raise RuntimeError("exported sources must never run during stub generation")\n'
    )
    build_project(provider)
    (tmp_path / "pyproject.toml").write_text(
        '[tool.federation]\nname = "consumer"\n[tool.federation.remotes]\n'
        'provider = { entry = "provider/dist/mf-manifest.json", alias = "docs" }\n'
    )
    assert main(["types", "--project", str(tmp_path)]) == 0
    root = tmp_path / ".federation" / "types" / "docs"
    exposed = root / "nested" / "api.pyi"
    assert exposed.is_file()
    stub = next(p for p in root.rglob("api.pyi") if p != exposed)
    tree = ast.parse(stub.read_text(encoding="utf-8"))
    assert ast.get_docstring(tree) == "Remote API."
    imported, exports, cls = tree.body[1:]
    assert ast.unparse(imported) == "from typing import final as final"
    assert ast.literal_eval(exports.value) == ["Document"]
    assert ast.get_docstring(cls) == "Stores a title."
    assert ast.unparse(cls.decorator_list[0]) == "final"
    assert ast.unparse(cls.body[1]) == "title: str"
    method = cls.body[2]
    assert isinstance(method, ast.AsyncFunctionDef)
    assert ast.unparse(method.args) == "self, count: int=..."
    assert ast.unparse(method.returns) == "bool"
    assert ast.get_docstring(method) == "Writes the document."
    assert ast.unparse(method.body[-1]) == "..."

    (tmp_path / "pyproject.toml").write_text('[tool.federation]\nname = "consumer"\n')
    assert main(["types", "--project", str(tmp_path)]) == 0
    assert list(root.parent.iterdir()) == []


@pytest.mark.parametrize("encoding", ["latin-1", "utf-8-sig"])
def test_local_host_and_types_load_python_source_encodings(tmp_path, monkeypatch, encoding):
    from module_federation import create_instance
    from module_federation.config import load_config

    provider = tmp_path / "catalog"
    provider.mkdir()
    (provider / "pyproject.toml").write_text('[tool.federation]\nname="catalog"\n[tool.federation.exposes]\n"./api"="api"\n')
    cookie = "# coding: latin-1\n" if encoding == "latin-1" else ""
    (provider / "api.py").write_bytes((cookie + 'def café() -> str:\n    return "café"\n').encode(encoding))
    build_project(provider)
    consumer = tmp_path / "host"
    consumer.mkdir()
    (consumer / "pyproject.toml").write_text(
        '[tool.federation]\nname="host"\n[tool.federation.remotes]\ncatalog={entry="../catalog/dist/mf-manifest.json",alias="shop"}\n'
    )
    monkeypatch.chdir(tmp_path)
    host = create_instance(load_config(consumer).user_options())
    assert host.load_remote("shop/api").café() == "café"
    assert main(["types", "--project", str(consumer)]) == 0
    assert "def café() -> str:" in (consumer / ".federation/types/shop/_mf_sources/api.pyi").read_text(encoding="utf-8")


def test_type_aliases_and_generics_check_consumer_arguments(tmp_path, monkeypatch):
    pytest.importorskip("mypy")
    remote = tmp_path / "remote"
    remote.mkdir()
    (remote / "pyproject.toml").write_text('[tool.federation]\nname="catalog"\n[tool.federation.exposes]\n"./api"="api"\n')
    pep695_alias = "type SKU = str" if sys.version_info >= (3, 12) else "SKU = str"
    (remote / "api.py").write_text(
        'from typing import TypeAlias as Alias, TypeVar\n'
        'UserId: Alias = int\n'
        'T = TypeVar("T")\n'
        f'{pep695_alias}\n'
        'def first(items: list[T]) -> T: return items[0]\n'
        'def lookup(user: UserId, sku: SKU) -> str: return sku\n'
    )
    build_project(remote)
    (tmp_path / "pyproject.toml").write_text(
        '[tool.federation]\nname="shop"\n[tool.federation.remotes]\ncatalog="remote/dist/mf-manifest.json"\n'
    )
    assert main(["types", "--project", str(tmp_path)]) == 0
    monkeypatch.setenv("MYPYPATH", str(tmp_path / ".federation/types"))
    (tmp_path / "consumer.py").write_text(
        'from catalog.api import first, lookup\n'
        'ok: str = lookup(1, first(["mug"]))\n'
        'bad = lookup(1, first([42]))\n'
    )
    result = subprocess.run(
        [sys.executable, "-m", "mypy", "--no-incremental", "--cache-dir", os.devnull, "consumer.py"],
        cwd=tmp_path, capture_output=True, text=True,
    )
    errors = [line for line in result.stdout.splitlines() if ": error:" in line]
    assert result.returncode == 1 and len(errors) == 1, result.stdout + result.stderr
    assert "consumer.py:3:" in errors[0] and '"int"' in errors[0] and '"str"' in errors[0]


def test_types_preserve_public_imports_and_compatibility_fallbacks(tmp_path, monkeypatch):
    pytest.importorskip("mypy")
    provider = tmp_path / "provider"
    (provider / "helpers").mkdir(parents=True)
    (provider / "pyproject.toml").write_text(
        '[tool.federation]\nname="catalog"\n[tool.federation.exposes]\n"./api"="api"\n'
    )
    (provider / "models.py").write_text(
        'class Product:\n    def __init__(self, sku: str) -> None: self.sku = sku\n'
    )
    (provider / "helpers" / "pricing.py").write_text('def price(sku: str) -> int: return 1\n')
    (provider / "api.py").write_text(
        'from __future__ import annotations\n'
        'from models import Product\n'
        'from .models import Product as RelativeProduct\n'
        'import models\n'
        'import helpers.pricing\n'
        'import pathlib\n'
        'import xml.etree.ElementTree\n'
        'from datetime import date\n'
        'try:\n'
        '    from typing import Self\n'
        'except ImportError:\n'
        '    from typing_extensions import Self\n'
        'class Builder:\n'
        '    def copy(self) -> Self: return self\n'
        'raise RuntimeError("stub generation must not import remote sources")\n'
    )
    build_project(provider)
    (tmp_path / "pyproject.toml").write_text(
        '[tool.federation]\nname="shop"\n[tool.federation.remotes]\ncatalog="provider/dist/mf-manifest.json"\n'
    )
    assert main(["types", "--project", str(tmp_path)]) == 0
    monkeypatch.setenv("MYPYPATH", str(tmp_path / ".federation/types"))
    (tmp_path / "consumer.py").write_text(
        'from catalog.api import Product, RelativeProduct, models, helpers, pathlib, xml, date, Builder\n'
        'good: Product = models.Product("mug")\n'
        'relative: RelativeProduct = good\n'
        'cents: int = helpers.pricing.price("mug")\n'
        'path: pathlib.Path = pathlib.Path("mug")\n'
        'element: xml.etree.ElementTree.Element = xml.etree.ElementTree.Element("mug")\n'
        'today: date = date.today()\n'
        'builder: Builder = Builder().copy()\n'
        'bad = Product(42)\n'
    )
    result = subprocess.run(
        [sys.executable, "-m", "mypy", "--no-incremental", "--cache-dir", os.devnull, "consumer.py"],
        cwd=tmp_path, capture_output=True, text=True,
    )
    errors = [line for line in result.stdout.splitlines() if ": error:" in line]
    assert result.returncode == 1 and len(errors) == 1, result.stdout + result.stderr
    assert "consumer.py:9:" in errors[0] and '"int"' in errors[0] and '"str"' in errors[0]


def test_types_remain_valid_when_finally_contains_only_executable_code(tmp_path):
    import ast

    provider = tmp_path / "provider"
    provider.mkdir()
    (provider / "pyproject.toml").write_text(
        '[tool.federation]\nname="catalog"\n[tool.federation.exposes]\n"./api"="api"\n'
    )
    (provider / "api.py").write_text(
        'try:\n    from datetime import date\n'
        'finally:\n    raise AssertionError("type generation must not execute sources")\n'
    )
    build_project(provider)
    (tmp_path / "pyproject.toml").write_text(
        '[tool.federation]\nname="shop"\n[tool.federation.remotes]\ncatalog="provider/dist/mf-manifest.json"\n'
    )

    assert main(["types", "--project", str(tmp_path)]) == 0
    stubs = list((tmp_path / ".federation/types").rglob("*.pyi"))
    assert stubs
    for stub in stubs:
        ast.parse(stub.read_text(encoding="utf-8"), filename=str(stub))

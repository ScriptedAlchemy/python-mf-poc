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
    assert ast.unparse(imported) == "from typing import final"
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

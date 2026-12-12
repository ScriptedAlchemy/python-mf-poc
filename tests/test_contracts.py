import ast
import asyncio
import importlib.util
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from threading import Barrier

import pytest

from module_federation import Remote, create_instance
from module_federation.build import _write_archive, build_project
from module_federation.config import load_config
from module_federation.container.manifest import Manifest, OwnedModule
from module_federation.contracts import BoundContracts, ContractMismatchError, RemoteContract, load_checked
from module_federation.stubs import CONTRACTS_FILE, generate_types
from support import in_threads


def provider(root, text="VALUE = 42\n", *, version="1.0.0", expose="./api"):
    root.mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(
        f'[tool.federation]\nname="catalog"\nversion="{version}"\n[tool.federation.exposes]\n{json.dumps(expose)}="api"\n'
    )
    (root / "api.py").write_text(text)
    entry = build_project(root) / "mf-manifest.json"
    manifest = Manifest.parse(json.loads(entry.read_text()), str(entry))
    request = "catalog" if expose == "." else "catalog/" + expose[2:]
    return entry, RemoteContract(request, manifest.release_id, "catalog", expose, manifest.version)


def host(entry, *plugins):
    return create_instance({"name": "host", "remotes": [Remote("catalog", str(entry))], "plugins": list(plugins)})


def test_contract_rejects_changed_release_before_expose_execution_and_allows_explicit_approval(tmp_path):
    entry, old = provider(tmp_path / "provider")
    marker = tmp_path / "executed"
    _, current = provider(
        tmp_path / "provider", f"from pathlib import Path\nPath({str(marker)!r}).write_text('yes')\nVALUE = 99\n",
        version="1.1.0",
    )
    instance = host(entry)
    before = instance.loader_hook.lifecycle.before_get_expose
    after = instance.remote_handler.hooks.lifecycle.after_load_remote
    listeners = (len(before.listeners), len(after.listeners))
    with pytest.raises(ContractMismatchError, match="generated types require"):
        load_checked(instance, old)
    assert not marker.exists()
    assert (len(before.listeners), len(after.listeners)) == listeners
    seen = []
    result = load_checked(instance, old, accept_release=lambda expected, actual: seen.append((expected, actual.release_id)) or True)
    assert result.VALUE == 99 and marker.read_text() == "yes"
    assert seen == [(old, current.release_id)]
    assert (len(before.listeners), len(after.listeners)) == listeners


def test_contract_detects_manifest_only_changes(tmp_path):
    entry, contract = provider(tmp_path)
    data = json.loads(entry.read_text())
    original_archive = data["python"]["archive"].copy()
    data["metaData"]["buildInfo"]["buildName"] = "different-deployment"
    data["python"].pop("releaseId", None)
    entry.write_text(json.dumps(data))
    with pytest.raises(ContractMismatchError):
        load_checked(host(entry), contract)
    assert json.loads(entry.read_text())["python"]["archive"] == original_archive


def test_contract_error_hooks_cannot_return_an_unchecked_fallback(tmp_path):
    entry, contract = provider(tmp_path)
    instance = host(entry, {"name": "fallback", "error_load_remote": lambda args: {"VALUE": "fallback"}})
    with pytest.raises(ContractMismatchError):
        load_checked(instance, replace(contract, release_id="0" * 64))


def test_contract_guard_precedes_short_circuiting_plugin_hooks(tmp_path):
    marker = tmp_path / "executed"
    entry, contract = provider(
        tmp_path / "provider", f"from pathlib import Path\nPath({str(marker)!r}).write_text('yes')\nVALUE = 42\n",
    )
    instance = host(entry, {
        "name": "short-circuit", "before_get_expose": lambda args: False,
        "after_load_remote": lambda args: False,
        "error_load_remote": lambda args: {"VALUE": "fallback"},
    })
    before = instance.loader_hook.lifecycle.before_get_expose
    after = instance.remote_handler.hooks.lifecycle.after_load_remote
    listeners = (list(before.listeners), list(after.listeners))
    with pytest.raises(ContractMismatchError):
        load_checked(instance, replace(contract, release_id="0" * 64))
    assert not marker.exists()
    assert (list(before.listeners), list(after.listeners)) == listeners
    assert load_checked(instance, contract).VALUE == 42
    assert marker.read_text() == "yes"
    assert (list(before.listeners), list(after.listeners)) == listeners


def test_contract_checks_the_selected_container_even_if_a_hook_replaces_the_registration(tmp_path):
    old_entry, _ = provider(tmp_path / "old")
    new_entry, expected = provider(tmp_path / "new", "VALUE = 99\n", version="2.0.0")

    def replace_registration(args):
        args["origin"].register_remotes([Remote("catalog", str(new_entry))], force=True)

    instance = host(old_entry, {"name": "swap-during-load", "before_get_expose": replace_registration})
    with pytest.raises(ContractMismatchError):
        load_checked(instance, expected)


def test_contract_rejects_a_redirect_before_the_selected_factory_executes(tmp_path):
    entry, contract = provider(tmp_path / "expected")
    marker = tmp_path / "redirect-executed"
    redirected, _ = provider(
        tmp_path / "redirected", f"from pathlib import Path\nPath({str(marker)!r}).write_text('yes')\nVALUE = 99\n",
    )
    instance = create_instance({
        "name": "host", "remotes": [Remote("catalog", str(entry)), Remote("other", str(redirected))],
        "plugins": [{"name": "redirect", "before_request": lambda args: {**args, "id": "other/api"}}],
    })
    with pytest.raises(ContractMismatchError, match="redirected"):
        load_checked(instance, contract)
    assert not marker.exists()


def test_contract_allows_other_loads_during_initialization_and_after_completion(tmp_path):
    entry, contract = provider(tmp_path / "expected")
    helper, _ = provider(tmp_path / "helper", "VALUE = 99\n")
    observed = []

    def initialize(args):
        if args["remote_info"].name == "catalog":
            observed.append(args["origin"].load_remote("helper/api").VALUE)

    def after(args):
        if args["remote"].name == "catalog":
            observed.append(args["origin"].load_remote("helper/api").VALUE)

    instance = create_instance({
        "name": "host", "remotes": [Remote("catalog", str(entry)), Remote("helper", str(helper))],
        "plugins": [{"name": "nested-loads", "before_init_remote": initialize, "after_load_remote": after}],
    })
    assert load_checked(instance, contract).VALUE == 42
    assert observed == [99, 99]


@pytest.mark.parametrize("expose", ["./api", "."])
def test_share_discovery_during_initialization_cannot_skip_the_contract_guard(tmp_path, expose):
    from module_federation.runtime._loads import current_load

    entry, contract = provider(tmp_path / "provider", expose=expose)
    marker = tmp_path / "unverified-executed"
    _, current = provider(
        tmp_path / "provider", f"from pathlib import Path\nPath({str(marker)!r}).write_text('yes')\nVALUE = 99\n",
        expose=expose,
    )
    observed = []

    def initialize(args):
        observed.append(args["origin"].load_share("utility")())

    instance = create_instance({
        "name": "host", "remotes": [Remote("catalog", str(entry))],
        "shared": {"utility": {"version": "1.0.0", "get": lambda: lambda: "provided"}},
        "plugins": [{"name": "initialize-shared", "before_init_remote": initialize}],
    })
    with pytest.raises(ContractMismatchError, match="generated types require"):
        load_checked(instance, contract)
    assert observed == ["provided"] and not marker.exists()
    assert current_load() is None
    assert load_checked(instance, current).VALUE == 99
    assert current_load() is None


@pytest.mark.parametrize("checked", [False, True])
def test_release_validator_rejects_recursive_loading_without_executing_expose(tmp_path, checked):
    entry, contract = provider(tmp_path / "provider")
    marker = tmp_path / "recursive-executed"
    provider(tmp_path / "provider", f"from pathlib import Path\nPath({str(marker)!r}).write_text('yes')\nVALUE = 99\n")
    instance = host(entry)

    def accept(expected, manifest):
        if checked:
            load_checked(instance, expected, accept_release=accept)
        else:
            instance.load_remote(expected.request)
        return True

    with pytest.raises(ContractMismatchError, match="recursively"):
        load_checked(instance, contract, accept_release=accept)
    assert not marker.exists()


def test_concurrent_contracts_do_not_interfere_and_remove_temporary_hooks(tmp_path):
    entry, contract = provider(tmp_path)
    rendezvous = Barrier(2)

    def rendezvous_before_selection(args):
        rendezvous.wait(timeout=5)

    instance = host(entry, {"name": "parallel-loads", "before_request": rendezvous_before_selection})
    before = len(instance.loader_hook.lifecycle.before_get_expose.listeners)
    outcomes = in_threads(
        lambda: load_checked(instance, contract).VALUE,
        lambda: load_checked(instance, replace(contract, release_id="0" * 64)),
    )
    assert outcomes[0] == ("ok", 42)
    assert outcomes[1][0] == "error" and isinstance(outcomes[1][1], ContractMismatchError)
    assert len(instance.loader_hook.lifecycle.before_get_expose.listeners) == before


def test_bound_contract_supports_aliases_and_async_callers(tmp_path):
    entry, contract = provider(tmp_path)
    instance = create_instance({"name": "host", "remotes": [Remote("catalog", str(entry), alias="shop")]})
    bound = BoundContracts(instance, {"api": replace(contract, request="shop/api")})
    assert asyncio.run(bound.aload("api")).VALUE == 42


def test_generated_host_facade_is_typed_and_does_not_register_global_remote_aliases(tmp_path, monkeypatch):
    pytest.importorskip("mypy")
    entry, contract = provider(
        tmp_path / "provider",
        'class Product:\n    def __init__(self, sku: str) -> None:\n        self.sku = sku\n'
        'def total_cents(quantity: int) -> int:\n    return 1200 * quantity\n'
        'async def async_price(sku: str) -> int:\n    return 1200\n',
    )
    (tmp_path / "pyproject.toml").write_text(
        '[tool.federation]\nname="shop"\n[tool.federation.remotes]\ncatalog="provider/dist/mf-manifest.json"\n'
    )
    output = generate_types(load_config(tmp_path), {}, facade="host_remotes")
    records = json.loads((output / CONTRACTS_FILE).read_text())
    assert records["remotes"][0]["release_id"] == contract.release_id
    spec = importlib.util.spec_from_file_location("host_remotes", tmp_path / "host_remotes" / "__init__.py")
    generated = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generated)
    bound = generated.bind(host(entry))
    assert bound.load_catalog_api().Product("mug").sku == "mug"
    assert asyncio.run(bound.aload_catalog_api()).total_cents(2) == 2400
    assert asyncio.run(bound.load_catalog_api().async_price("mug")) == 1200
    assert "catalog" not in sys.modules

    monkeypatch.setenv("MYPYPATH", os.pathsep.join([str(output), str(Path(__file__).resolve().parents[1])]))
    (tmp_path / "mypy.ini").write_text("[mypy]\n[mypy-module_federation.*]\nfollow_imports = silent\n")
    (tmp_path / "consumer.py").write_text(
        'from module_federation import create_instance\n'
        'from host_remotes import bind\n'
        'api = bind(create_instance({"name": "host"})).load_catalog_api()\n'
        'sku: str = api.Product("mug").sku\n'
        'cents: int = api.total_cents(3)\n'
        'api.Product(42)\n'
        'api.total_cents("3")\n'
        'api.totla_cents(3)\n'
    )
    result = subprocess.run(
        [sys.executable, "-m", "mypy", "--no-incremental", "--cache-dir", os.devnull, "consumer.py"],
        cwd=tmp_path, capture_output=True, text=True,
    )
    errors = [line for line in result.stdout.splitlines() if ": error:" in line]
    assert result.returncode == 1 and len(errors) == 3, result.stdout + result.stderr
    assert all("consumer.py:" in line for line in errors), result.stdout


def test_authored_stubs_take_precedence_and_preserve_private_imports(tmp_path, monkeypatch):
    pytest.importorskip("mypy")
    remote = tmp_path / "remote"
    remote.mkdir()
    archive = _write_archive(remote, "catalog", {
        "api.py": b"raise RuntimeError('types must not execute source')\n",
        "api.pyi": b"from datetime import date\nclass Product:\n    sku: str\ndef product(sku: str) -> Product: ...\n",
    })
    manifest = Manifest(
        "catalog", "catalog", "1.0.0", "version-first", "default", {"./api": "api"}, [], [], archive,
        {"api": OwnedModule("api", "api.py", False)},
    )
    (remote / "mf-manifest.json").write_text(json.dumps(manifest.to_json()))
    (tmp_path / "pyproject.toml").write_text('[tool.federation]\nname="host"\n[tool.federation.remotes]\ncatalog="remote/mf-manifest.json"\n')
    output = generate_types(load_config(tmp_path), {})
    stub = (output / "catalog" / "_mf_sources" / "api.pyi").read_text()
    assert "sku: str" in stub and "from datetime import date\n" in stub
    assert "date as date" not in stub and "__all__" not in stub
    monkeypatch.setenv("MYPYPATH", str(output))
    (tmp_path / "consumer.py").write_text('from catalog.api import product, date\nvalue: str = product("mug").sku\n')
    result = subprocess.run(
        [sys.executable, "-m", "mypy", "--no-incremental", "--cache-dir", os.devnull, "consumer.py"],
        cwd=tmp_path, capture_output=True, text=True,
    )
    errors = [line for line in result.stdout.splitlines() if ": error:" in line]
    assert result.returncode == 1 and len(errors) == 1 and '"date"' in errors[0], result.stdout + result.stderr


def test_facade_generation_preserves_unowned_directories(tmp_path):
    provider(tmp_path / "provider")
    (tmp_path / "pyproject.toml").write_text('[tool.federation]\nname="host"\n[tool.federation.remotes]\ncatalog="provider/dist/mf-manifest.json"\n')
    folder = tmp_path / "host_remotes"
    folder.mkdir()
    original = folder / "__init__.py"
    original.write_text("CUSTOM = True\n")
    with pytest.raises(ValueError, match="not owned"):
        generate_types(load_config(tmp_path), {}, facade="host_remotes")
    assert original.read_text() == "CUSTOM = True\n"


@pytest.mark.parametrize("explicit", [False, True])
def test_facade_respects_authored_stub_import_exports(tmp_path, explicit):
    root = tmp_path / "provider"
    provider(root)
    (root / "models.py").write_text("class Product: pass\n")
    (root / "api.pyi").write_text(
        "from models import Product as Item, Product as Product\n"
        "import models as models, models as helpers\n"
        + ('__all__ = ["Item", "helpers"]\n' if explicit else "")
    )
    build_project(root)
    (tmp_path / "pyproject.toml").write_text(
        '[tool.federation]\nname="host"\n[tool.federation.remotes]\ncatalog="provider/dist/mf-manifest.json"\n'
    )
    output = generate_types(load_config(tmp_path), {}, facade="bindings")
    expose = json.loads((output / CONTRACTS_FILE).read_text())["remotes"][0]["exposes"]["./api"]
    assert expose["exports"] == ({"Item": "class", "helpers": "unknown"} if explicit
                                 else {"Product": "class", "models": "unknown"})


def test_facade_remains_valid_when_literal_exports_have_no_python_identifiers(tmp_path):
    provider(tmp_path / "provider", '__all__ = ["not-a-name", "class"]\n')
    (tmp_path / "pyproject.toml").write_text('[tool.federation]\nname="host"\n[tool.federation.remotes]\ncatalog="provider/dist/mf-manifest.json"\n')
    generate_types(load_config(tmp_path), {}, facade="host_remotes")
    tree = ast.parse((tmp_path / "host_remotes" / "__init__.pyi").read_text())
    view = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name.startswith("_RemoteAPI"))
    assert len(view.body) == 1 and ast.unparse(view.body[0]) == "..."


def test_failed_facade_publication_restores_previous_types_and_bindings(tmp_path, monkeypatch):
    remote = tmp_path / "provider"
    provider(remote)
    (tmp_path / "pyproject.toml").write_text('[tool.federation]\nname="host"\n[tool.federation.remotes]\ncatalog="provider/dist/mf-manifest.json"\n')
    config = load_config(tmp_path)
    output = generate_types(config, {}, facade="host_remotes")
    facade = tmp_path / "host_remotes"
    old_types = (output / CONTRACTS_FILE).read_bytes()
    old_facade = (facade / "__init__.py").read_bytes()
    provider(remote, "VALUE = 99\n")
    original = Path.replace

    def replace(path, target):
        if Path(target) == facade and path.name == "output":
            raise OSError("could not publish generated facade")
        return original(path, target)

    monkeypatch.setattr(Path, "replace", replace)
    with pytest.raises(OSError, match="could not publish"):
        generate_types(config, {}, facade="host_remotes")
    assert (output / CONTRACTS_FILE).read_bytes() == old_types
    assert (facade / "__init__.py").read_bytes() == old_facade
    assert not list(output.parent.glob(".types-*"))
    assert not list(facade.parent.glob(".facade-*"))


def test_concurrent_generators_publish_complete_types_and_facades(tmp_path):
    _, expected = provider(tmp_path / "provider")
    (tmp_path / "pyproject.toml").write_text('[tool.federation]\nname="host"\n[tool.federation.remotes]\ncatalog="provider/dist/mf-manifest.json"\n')
    config = load_config(tmp_path)
    results = in_threads(*[lambda: generate_types(config, {}, facade="host_remotes") for _ in range(2)])
    assert all(status == "ok" for status, _ in results), results
    output = results[0][1]
    assert json.loads((output / CONTRACTS_FILE).read_text())["remotes"][0]["release_id"] == expected.release_id
    assert expected.release_id in (tmp_path / "host_remotes" / "__init__.py").read_text()


def test_constructor_inference_ignores_reassigned_and_transformed_values(tmp_path):
    provider(
        tmp_path / "provider",
        'class Product:\n'
        '    def __init__(self, sku: str, count: int) -> None:\n'
        '        self.sku = sku\n'
        '        self.transformed = sku.upper()\n'
        '        self.ambiguous = sku\n'
        '        self.ambiguous = 42\n'
        '        count = "changed"\n'
        '        self.reassigned = count\n'
        '        self.explicit: int = 1\n',
    )
    (tmp_path / "pyproject.toml").write_text('[tool.federation]\nname="host"\n[tool.federation.remotes]\ncatalog="provider/dist/mf-manifest.json"\n')
    output = generate_types(load_config(tmp_path), {})
    text = (output / "catalog" / "_mf_sources" / "api.pyi").read_text()
    assert "sku: str" in text and "explicit: int" in text
    assert "transformed" not in text and "ambiguous" not in text and "reassigned" not in text


def test_src_layout_build_ships_authored_contract_without_executing_provider(tmp_path):
    root = tmp_path / "provider"
    package = root / "src" / "catalog"
    package.mkdir(parents=True)
    (root / "pyproject.toml").write_text(
        '[tool.federation]\nname="catalog"\nsourceRoots=["src"]\n'
        '[tool.federation.exposes]\n"./api"="catalog.api"\n'
    )
    (package / "__init__.py").write_text("")
    (package / "api.py").write_text("raise RuntimeError('contract extraction must not run this')\n")
    (package / "api.pyi").write_text("class Product:\n    sku: str\ndef price(sku: str) -> int: ...\n")
    build_project(root)
    (tmp_path / "pyproject.toml").write_text('[tool.federation]\nname="host"\n[tool.federation.remotes]\ncatalog="provider/dist/mf-manifest.json"\n')
    output = generate_types(load_config(tmp_path), {}, facade="host_remotes")
    stub = (output / "catalog" / "_mf_sources" / "catalog" / "api.pyi").read_text()
    assert "sku: str" in stub and "def price(sku: str) -> int:" in stub
    assert "RuntimeError" not in stub


@pytest.mark.parametrize("helper", ["models.pyi", "models/__init__.pyi"])
def test_authored_contract_can_reexport_classes_from_types_only_modules(tmp_path, monkeypatch, helper):
    pytest.importorskip("mypy")
    root = tmp_path / "provider"
    package = root / "src" / "catalog"
    package.mkdir(parents=True)
    (root / "pyproject.toml").write_text(
        '[tool.federation]\nname="catalog"\nsourceRoots=["src"]\n'
        '[tool.federation.exposes]\n"./api"="catalog.api"\n'
    )
    (package / "__init__.py").write_text("")
    (package / "api.py").write_text("raise RuntimeError('contract extraction must not run this')\n")
    (package / "api.pyi").write_text(
        'from .models import Product, Private\n__all__ = ["Product", "price"]\n'
        'def price(sku: str) -> int: ...\n'
    )
    model = package / helper
    model.parent.mkdir(parents=True, exist_ok=True)
    model.write_text(
        'class Product:\n    sku: str\n    def __init__(self, sku: str) -> None: ...\n'
        'class Private: ...\n'
    )
    entry = build_project(root) / "mf-manifest.json"
    manifest = Manifest.parse(json.loads(entry.read_text()), str(entry))
    assert "catalog.models" not in manifest.modules
    (tmp_path / "pyproject.toml").write_text('[tool.federation]\nname="host"\n[tool.federation.remotes]\ncatalog="provider/dist/mf-manifest.json"\n')
    output = generate_types(load_config(tmp_path), {}, facade="host_remotes")
    exports = json.loads((output / CONTRACTS_FILE).read_text())["remotes"][0]["exposes"]["./api"]["exports"]
    assert exports["Product"] == "class" and "Private" not in exports
    monkeypatch.setenv("MYPYPATH", os.pathsep.join([str(output), str(Path(__file__).resolve().parents[1])]))
    (tmp_path / "mypy.ini").write_text("[mypy]\n[mypy-module_federation.*]\nfollow_imports = silent\n")
    (tmp_path / "consumer.py").write_text(
        'from module_federation import create_instance\nfrom host_remotes import bind\n'
        'api = bind(create_instance({"name": "host"})).load_catalog_api()\n'
        'sku: str = api.Product("mug").sku\n'
        'api.Product(42)\napi.Private\n'
    )
    result = subprocess.run(
        [sys.executable, "-m", "mypy", "--no-incremental", "--cache-dir", os.devnull, "consumer.py"],
        cwd=tmp_path, capture_output=True, text=True,
    )
    errors = [line for line in result.stdout.splitlines() if ": error:" in line]
    assert result.returncode == 1 and len(errors) == 2, result.stdout + result.stderr
    assert all("consumer.py:" in error for error in errors), result.stdout

"""federation build + serve, then a host loading the container over HTTP. Standard library only."""

import importlib.metadata
import json
import sys

import pytest

from module_federation import FederationError, Remote, create_instance
from module_federation.build import BuildError, build_project
from module_federation.cli import main
from module_federation.config import share_installed
from module_federation.server import serve_in_thread

INICONFIG = importlib.metadata.version("iniconfig")

FILES = {
    "api.py": (
        "import iniconfig\n"
        "import pluggy\n"
        "from . import stock\n"
        "from .stock.levels import level\n"
        "def report():\n"
        "    return {'level': level('widget'), 'bundled': iniconfig.__name__, 'pluggy': pluggy}\n"
    ),
    "stock/__init__.py": "from .levels import level\n",
    "stock/levels.py": "from .. import settings\ndef level(item):\n    return f'{item}:{settings.WAREHOUSE}'\n",
    "settings.py": "WAREHOUSE = 'north'\n",
    "tests/test_api.py": "raise RuntimeError('tests are not part of the container')\n",
}


def write_project(root, exposes=None):
    (root / "pyproject.toml").write_text(
        "[tool.federation]\n"
        'name = "inventory"\n'
        'version = "1.2.0"\n'
        "[tool.federation.exposes]\n"
        + "".join(f'"{k}" = "{v}"\n' for k, v in (exposes or {"./api": "api"}).items())
        + "[tool.federation.shared]\n"
        f'iniconfig = {{ import = "bundled", version = "{INICONFIG}", requiredVersion = false }}\n'
        "pluggy = { singleton = true }\n"
    )
    for rel, src in FILES.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(src)
    return root


def test_build_writes_the_manifest_and_sources(tmp_path):
    dist = build_project(write_project(tmp_path))
    manifest = json.loads((dist / "mf-manifest.json").read_text())
    assert manifest["name"] == "inventory"
    assert manifest["metaData"]["buildInfo"]["buildVersion"] == "1.2.0"
    assert [e["path"] for e in manifest["exposes"]] == ["./api"]
    modules = {m["name"]: m for m in manifest["python"]["modules"]}
    assert {"api", "settings", "stock", "stock.levels", "iniconfig", "__federation__"} <= set(modules)
    assert "SHARED = {'iniconfig'" in (dist / "__federation__.py").read_text()
    assert modules["stock"]["package"] is True and modules["stock"]["file"] == "stock/__init__.py"
    assert "tests" not in modules and not (dist / "tests").exists()
    shared = {s["name"]: s for s in manifest["shared"]}
    assert shared["iniconfig"]["import"] == "bundled"
    assert shared["pluggy"]["import"] == "installed" and shared["pluggy"]["singleton"] is True
    assert (dist / "iniconfig" / "__init__.py").is_file()


def test_a_missing_expose_module_fails_the_build(tmp_path):
    with pytest.raises(BuildError, match="BUILD-001"):
        build_project(write_project(tmp_path, {"./nope": "nope"}))


def test_cli_build(tmp_path, capsys):
    assert main(["build", "--project", str(write_project(tmp_path)), "--remote", "other=http://x/mf-manifest.json"]) == 0
    manifest = json.loads((tmp_path / "dist" / "mf-manifest.json").read_text())
    assert manifest["remotes"] == [
        {"federationContainerName": "other", "moduleName": "*", "alias": "other", "entry": "http://x/mf-manifest.json"}
    ]
    assert "built" in capsys.readouterr().out


def test_a_host_loads_the_built_container_over_http(tmp_path):
    dist = build_project(write_project(tmp_path))
    server, base = serve_in_thread(dist)
    fetched = []
    try:
        host = create_instance(
            {
                "name": "host",
                "remotes": [Remote(name="inventory", entry=f"{base}mf-manifest.json")],
                "plugins": [{"name": "record-fetch", "fetch": lambda url, init, info: fetched.append(url)}],
            }
        )
        report = host.load_remote("inventory/api").report()
    finally:
        server.shutdown()
        server.server_close()
    assert report["level"] == "widget:north"
    assert report["bundled"].startswith("__mf__.inventory") and report["bundled"].endswith(".iniconfig")
    assert report["pluggy"] is sys.modules["pluggy"]
    assert fetched[0] == f"{base}mf-manifest.json"
    assert f"{base}api.py" in fetched and f"{base}stock/levels.py" in fetched
    assert "settings" not in sys.modules and "stock" not in sys.modules


def test_the_fetch_hook_can_serve_the_container(tmp_path):
    dist = build_project(write_project(tmp_path))
    cdn = "http://cdn.invalid/inventory/"

    def fetch(url, init, info):
        return (dist / url.removeprefix(cdn)).read_text() if url.startswith(cdn) else None

    host = create_instance(
        {"name": "host", "remotes": [Remote(name="inventory", entry=f"{cdn}mf-manifest.json")], "plugins": [{"name": "cdn", "fetch": fetch}]}
    )
    assert host.load_remote("inventory/api").report()["level"] == "widget:north"


def test_an_unreachable_manifest_is_runtime_003(tmp_path):
    host = create_instance({"name": "host", "remotes": [Remote(name="down", entry="http://127.0.0.1:9/mf-manifest.json")]})
    with pytest.raises(FederationError) as info:
        host.load_remote("down/api")
    assert info.value.code == "RUNTIME-003"


def test_a_manifest_file_path_is_an_entry(tmp_path):
    dist = build_project(write_project(tmp_path))
    host = create_instance({"name": "host", "remotes": [Remote(name="inventory", entry=str(dist / "mf-manifest.json"))]})
    assert host.load_remote("inventory/api").report()["level"] == "widget:north"


def test_consume_only_without_required_version_uses_the_host_provider(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[tool.federation]\nname = "consumer"\n'
        '[tool.federation.exposes]\n"./api" = "api"\n'
        '[tool.federation.shared.pluggy]\nimport = false\n'
    )
    (tmp_path / "api.py").write_text("import pluggy\nVALUE = pluggy.PluginManager")
    manifest = build_project(tmp_path) / "mf-manifest.json"
    host = create_instance({
        "name": "host",
        "remotes": [Remote("consumer", str(manifest))],
        "shared": {"pluggy": share_installed("pluggy")},
    })

    assert host.load_remote("consumer/api").VALUE is sys.modules["pluggy"].PluginManager

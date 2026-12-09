"""federation build + serve, then a host loading the container over HTTP. Standard library only."""

import importlib.metadata
import json
import sys
from pathlib import Path
from zipfile import ZipFile

import pytest

from module_federation import FederationError, Remote, create_instance
from module_federation import build as builder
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


def test_build_writes_the_manifest_and_archive(tmp_path):
    dist = build_project(write_project(tmp_path))
    manifest = json.loads((dist / "mf-manifest.json").read_text())
    assert manifest["name"] == "inventory"
    assert manifest["metaData"]["buildInfo"]["buildVersion"] == "1.2.0"
    assert [e["path"] for e in manifest["exposes"]] == ["./api"]
    modules = {m["name"]: m for m in manifest["python"]["modules"]}
    assert {"api", "settings", "stock", "stock.levels", "iniconfig", "__federation__"} <= set(modules)
    archive = dist / manifest["python"]["archive"]["file"]
    assert sorted(path.name for path in dist.iterdir()) == sorted([archive.name, "mf-manifest.json"])
    with ZipFile(archive) as sources:
        assert b"SHARED = {'iniconfig'" in sources.read("__federation__.py")
        assert "iniconfig/__init__.py" in sources.namelist()
    assert modules["stock"]["package"] is True and modules["stock"]["file"] == "stock/__init__.py"
    assert "tests" not in modules
    shared = {s["name"]: s for s in manifest["shared"]}
    assert shared["iniconfig"]["import"] == "bundled"
    assert shared["pluggy"]["import"] == "installed" and shared["pluggy"]["singleton"] is True


def test_a_missing_expose_module_fails_the_build(tmp_path):
    with pytest.raises(BuildError, match="BUILD-001"):
        build_project(write_project(tmp_path, {"./nope": "nope"}))


def test_bundle_reads_distribution_files_from_a_zip(tmp_path, monkeypatch):
    wheel = tmp_path / "zipped_dep-1.0-py3-none-any.whl"
    with ZipFile(wheel, "w") as archive:
        archive.writestr("zipped_dep.py", "VALUE = 42\n")
        archive.writestr("zipped_dep-1.0.dist-info/METADATA", "Name: zipped-dep\nVersion: 1.0\n")
        archive.writestr("zipped_dep-1.0.dist-info/RECORD", "zipped_dep.py,,\n")
    monkeypatch.syspath_prepend(str(wheel))
    (tmp_path / "pyproject.toml").write_text(
        '[tool.federation]\nname="provider"\n[tool.federation.exposes]\n"./dep"="zipped_dep"\n'
        '[tool.federation.shared]\nzipped_dep={import="bundled",version="1.0",distribution="zipped-dep"}\n'
    )
    entry = build_project(tmp_path) / "mf-manifest.json"
    host = create_instance({"name": "shop", "remotes": [Remote("provider", str(entry))]})
    assert host.load_remote("provider/dep").VALUE == 42


@pytest.mark.parametrize(
    ("files", "conflict"),
    [
        (["iniconfig/__init__.py", "api.py"], r"archive path 'api\.py'"),
        (["iniconfig/__init__.py", "stock/__init__.py"], r"archive path 'stock/__init__\.py'"),
        (["iniconfig/__init__.py", "api/__init__.py"], r"module 'api'"),
        (["iniconfig/__init__.py", "stock.py"], r"module 'stock'"),
        (["iniconfig/__init__.py", "api/extra.py"], r"module 'api'"),
        (["iniconfig/__init__.py", "stock"], r"archive paths 'stock' and 'stock/__init__\.py'"),
        (["iniconfig/__init__.py", "__federation__.py"], r"reserved module '__federation__'"),
        (["iniconfig/__init__.py", "__federation__/helper.py"], r"reserved module '__federation__'"),
        (["unrelated.py"], r"does not provide the module 'iniconfig'"),
    ],
)
def test_vendored_files_cannot_replace_project_or_generated_sources(tmp_path, monkeypatch, files, conflict):
    project = write_project(tmp_path)
    admin = tmp_path / ".vendor"
    monkeypatch.setattr(builder, "vendor", lambda spec, cache: [(admin / rel, rel) for rel in files])
    with pytest.raises(BuildError, match=conflict):
        build_project(project)
    assert not (project / "dist").exists()


@pytest.mark.parametrize("file", ["__federation__.py", "__federation__/__init__.py", "__federation__/helper.py"])
def test_project_cannot_define_the_generated_module(tmp_path, file):
    project = write_project(tmp_path)
    path = project / file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    with pytest.raises(BuildError, match="reserved module '__federation__'"):
        build_project(project)


@pytest.mark.parametrize("same_source", [False, True])
def test_overlapping_vendored_distributions_cannot_replace_each_other(tmp_path, monkeypatch, same_source):
    project = write_project(tmp_path)
    config = project / "pyproject.toml"
    config.write_text(config.read_text() + 'other = { import = "bundled", version = "1" }\n')

    def vendor(spec, cache):
        root = tmp_path / ".vendor" / spec.name
        data = (root.parent if same_source else root) / "data.txt"
        return [(root / f"{spec.name}.py", f"{spec.name}.py"), (data, "data.txt")]

    monkeypatch.setattr(builder, "vendor", vendor)
    with pytest.raises(BuildError, match="Conflicting archive path 'data.txt'"):
        build_project(project)


@pytest.mark.parametrize(
    ("installed", "requested", "wire_version"),
    [
        ("1.0", "1.0.0", "1.0.0"),
        ("1!2.0rc1.post0.dev0+linux.1", "v01!02.0.0-preview_01-r-dev+LINUX-01", "2.0.0-rc.1.dev.0"),
    ],
)
def test_bundling_matches_equivalent_installed_versions_without_pip(tmp_path, monkeypatch, installed, requested, wire_version):
    site = tmp_path / ".site"
    metadata = site / "example_share-1.0.dist-info"
    metadata.mkdir(parents=True)
    (metadata / "METADATA").write_text(f"Name: example-share\nVersion: {installed}\n")
    (metadata / "RECORD").write_text("example_share.py,,\n")
    (site / "example_share.py").write_text("VALUE = 7\n")
    monkeypatch.syspath_prepend(str(site))
    monkeypatch.setattr(builder.subprocess, "run", lambda *args, **kwargs: pytest.fail("attempted to run pip"))

    (tmp_path / "pyproject.toml").write_text(
        '[tool.federation]\nname = "inventory"\n'
        '[tool.federation.exposes]\n"./api" = "example_share"\n'
        '[tool.federation.shared.example_share]\nimport = "bundled"\n'
        f'distribution = "example_share"\nversion = "{requested}"\n'
    )
    entry = build_project(tmp_path) / "mf-manifest.json"
    assert json.loads(entry.read_text())["shared"][0]["version"] == wire_version
    host = create_instance({"name": "host", "remotes": [Remote("inventory", str(entry))]})
    assert host.load_remote("inventory/api").VALUE == 7


@pytest.mark.parametrize("candidate", ["1.0.post1", "1!1.0", "1.0.0.1", "1.0+linux"])
def test_bundled_version_lookup_keeps_distinct_pep440_versions(candidate, monkeypatch):
    class Distribution:
        metadata = {"Name": "example-share"}
        version = candidate

    monkeypatch.setattr(importlib.metadata, "distributions", lambda **kwargs: [Distribution()])
    assert builder._find_distribution("example_share", "1.0.0") is None


def test_two_shares_can_bundle_the_same_distribution(tmp_path, monkeypatch):
    (tmp_path / "pyproject.toml").write_text(
        '[tool.federation]\nname = "inventory"\n'
        '[tool.federation.shared]\n'
        'first = { import = "bundled", distribution = "example-share", version = "1.0" }\n'
        'second = { import = "bundled", distribution = "example_share", version = "1.0.0" }\n'
    )
    vendored = tmp_path / ".vendor"
    vendored.mkdir()
    for name in ("first.py", "second.py"):
        (vendored / name).touch()
    calls = []

    def vendor(spec, cache):
        calls.append(spec.distribution_name)
        return [(vendored / name, name) for name in ("first.py", "second.py")]

    monkeypatch.setattr(builder, "vendor", vendor)
    entry = build_project(tmp_path) / "mf-manifest.json"
    assert calls == ["example-share"]
    assert {share["name"] for share in json.loads(entry.read_text())["shared"]} == {"first", "second"}


@pytest.mark.parametrize(
    ("with_module", "exclude", "selected", "includes_child"),
    [
        (False, ["api/__init__.py"], None, True),
        (True, ["api/__init__.py"], "api.py", False),
        (True, [], "api/__init__.py", True),
        (True, None, "api.py", False),
        (True, ["api.py", "api/__init__.py"], None, True),
    ],
)
def test_build_matches_cpython_package_precedence_after_exclusions(tmp_path, with_module, exclude, selected, includes_child):
    (tmp_path / "pyproject.toml").write_text(
        f'[tool.federation]\nname = "inventory"\nexclude = {json.dumps(exclude or [])}\n'
        '[tool.federation.exposes]\n"./api" = "api"\n'
    )
    (tmp_path / "api").mkdir()
    if exclude is not None:
        (tmp_path / "api" / "__init__.py").write_text("VALUE = 'package'")
    (tmp_path / "api" / "child.py").write_text("VALUE = 'child'")
    if with_module:
        (tmp_path / "api.py").write_text("VALUE = 'module'")
    dist = build_project(tmp_path)
    manifest = json.loads((dist / "mf-manifest.json").read_text())["python"]
    modules = {module["name"]: module for module in manifest["modules"]}
    assert modules["api"]["file"] == selected
    assert modules["api"]["package"] == (selected != "api.py")
    assert ("api.child" in modules) is includes_child
    with ZipFile(dist / manifest["archive"]["file"]) as archive:
        assert set(archive.namelist()) == {
            path for path in ("__federation__.py", selected, "api/child.py" if includes_child else None) if path
        }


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
                "plugins": [{"name": "record-fetch", "fetch": lambda args: fetched.append(args["url"])}],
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
    archive, = dist.glob("*.zip")
    assert fetched == [f"{base}mf-manifest.json", f"{base}{archive.name}"]
    assert "settings" not in sys.modules and "stock" not in sys.modules


def test_the_fetch_hook_can_serve_the_container(tmp_path):
    dist = build_project(write_project(tmp_path))
    cdn = "http://cdn.invalid/inventory/"

    def fetch(url, init, info):
        return (dist / url.removeprefix(cdn)).read_bytes() if url.startswith(cdn) else None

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


def test_failed_rebuild_preserves_the_last_usable_output(tmp_path):
    out = build_project(write_project(tmp_path))
    manifest = (out / "mf-manifest.json").read_bytes()
    write_project(tmp_path, {"./api": "missing"})
    with pytest.raises(BuildError, match="BUILD-001"):
        build_project(tmp_path)
    assert (out / "mf-manifest.json").read_bytes() == manifest
    host = create_instance({"name": "host", "remotes": [Remote("inventory", str(out / "mf-manifest.json"))]})
    assert host.load_remote("inventory/api").report()["level"] == "widget:north"


def test_build_refuses_to_replace_an_unrelated_output_directory(tmp_path):
    project = tmp_path / "src"
    project.mkdir()
    write_project(project)
    out = tmp_path / "other"
    out.mkdir()
    data = out / "notes.txt"
    data.write_text("keep this")
    (out / "mf-manifest.json").write_text("{}")
    with pytest.raises(BuildError, match="not a federation build"):
        build_project(project, out)
    assert data.read_text() == "keep this"


def test_successful_rebuild_replaces_old_sources(tmp_path):
    out = build_project(write_project(tmp_path))
    old, = out.glob("*.zip")
    (tmp_path / "settings.py").unlink()
    build_project(tmp_path)
    new, = out.glob("*.zip")
    assert not old.exists() and new != old
    with ZipFile(new) as archive:
        assert "settings.py" not in archive.namelist()


@pytest.mark.parametrize("replaced_by_operator", [False, True])
def test_committed_rebuild_retries_retirement_without_deleting_operator_files(tmp_path, monkeypatch, replaced_by_operator):
    dist = build_project(write_project(tmp_path))
    old, = dist.glob("*.zip")
    entry = dist / "mf-manifest.json"
    operator = builder._write_archive(dist, "inventory", {"operator.txt": b"keep"})
    unlink = Path.unlink

    def busy(path, *args, **kwargs):
        if path == old:
            raise PermissionError("archive is still open")
        return unlink(path, *args, **kwargs)

    (tmp_path / "settings.py").write_text("WAREHOUSE = 'south'")
    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", busy)
        assert build_project(tmp_path) == dist
    new = dist / json.loads(entry.read_text())["python"]["archive"]["file"]
    assert old.is_file() and new != old
    host = create_instance({"name": "host", "remotes": [Remote("inventory", str(entry))]})
    assert host.load_remote("inventory/api").report()["level"] == "widget:south"

    if replaced_by_operator:
        old.write_bytes(b"x" * old.stat().st_size)
    assert build_project(tmp_path) == dist
    remaining = {entry, new, dist / operator.file}
    if replaced_by_operator:
        remaining.add(old)
    assert set(dist.iterdir()) == remaining
    with ZipFile(dist / operator.file) as archive:
        assert archive.read("operator.txt") == b"keep"
    assert (dist.parent / f".{dist.name}.lock").stat().st_size == 0


def test_committed_rebuild_reports_staging_cleanup_failure_without_failing(tmp_path, monkeypatch, caplog):
    dist = build_project(write_project(tmp_path))
    old, = dist.glob("*.zip")
    cleanup = builder.tempfile.TemporaryDirectory.cleanup
    failed = []

    def busy(directory):
        failed.append(directory)
        raise PermissionError("staging cleanup failed")

    (tmp_path / "settings.py").write_text("WAREHOUSE = 'south'")
    with monkeypatch.context() as patch:
        patch.setattr(builder.tempfile.TemporaryDirectory, "cleanup", busy)
        assert build_project(tmp_path) == dist
    staging, = failed
    assert Path(staging.name).is_dir()
    cleanup(staging)
    assert staging.name in caplog.text and "staging cleanup failed" in caplog.text
    current, = dist.glob("*.zip")
    assert current != old


def test_manifest_points_to_readable_archive_at_every_publish_step(tmp_path, monkeypatch):
    dist = build_project(write_project(tmp_path))
    entry = dist / "mf-manifest.json"
    settings = tmp_path / "settings.py"
    original = settings.read_bytes()
    observed = []
    replace = Path.replace

    def observe(path, target):
        result = replace(path, target)
        archive = json.loads(entry.read_bytes())["python"]["archive"]["file"]
        with ZipFile(dist / archive) as contents:
            observed.append(contents.read("settings.py"))
        return result

    monkeypatch.setattr(Path, "replace", observe)
    settings.write_text("WAREHOUSE = 'south'")
    build_project(tmp_path)
    assert observed == [original, settings.read_bytes()]


def test_failed_manifest_switch_leaves_previous_release_readable(tmp_path, monkeypatch):
    dist = build_project(write_project(tmp_path))
    entry = dist / "mf-manifest.json"
    previous = entry.read_bytes()
    old, = dist.glob("*.zip")
    replace = Path.replace

    def interrupt(path, target):
        if target == entry:
            assert entry.read_bytes() == previous and old.is_file()
            raise OSError("interrupted before manifest switch")
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", interrupt)
    (tmp_path / "settings.py").write_text("WAREHOUSE = 'south'")
    with pytest.raises(OSError, match="interrupted before manifest switch"):
        build_project(tmp_path)
    assert entry.read_bytes() == previous
    assert set(dist.iterdir()) == {entry, old}


@pytest.mark.parametrize("initial_build", [False, True])
def test_rebuild_retries_cleanup_of_an_unpublished_archive(tmp_path, monkeypatch, initial_build):
    dist = write_project(tmp_path) / "dist"
    if initial_build:
        dist.mkdir()
    else:
        build_project(tmp_path)
    entry = dist / "mf-manifest.json"
    before = set(dist.iterdir())
    replace = Path.replace
    unlink = Path.unlink

    def interrupt(path, target):
        if target == entry:
            raise OSError("interrupted before manifest switch")
        return replace(path, target)

    def busy(path, *args, **kwargs):
        if path.parent == dist and path not in before:
            raise PermissionError("archive is still open")
        return unlink(path, *args, **kwargs)

    (tmp_path / "settings.py").write_text("WAREHOUSE = 'south'")
    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", interrupt)
        patch.setattr(Path, "unlink", busy)
        with pytest.raises(OSError, match="interrupted before manifest switch"):
            build_project(tmp_path)
    orphan, = set(dist.iterdir()) - before

    (tmp_path / "settings.py").write_text("WAREHOUSE = 'west'")
    assert build_project(tmp_path) == dist
    current, = dist.glob("*.zip")
    assert not orphan.exists() and current not in before
    assert set(dist.iterdir()) == {entry, current}


def test_http_load_overlapping_rebuild_uses_one_complete_release(tmp_path):
    dist = build_project(write_project(tmp_path))
    old, = dist.glob("*.zip")
    server, base = serve_in_thread(dist)
    requests = []

    def fetch(args):
        url = args["url"]
        requests.append(url)
        if url == base + old.name:
            (tmp_path / "settings.py").write_text("WAREHOUSE = 'south'")
            build_project(tmp_path)

    try:
        host = create_instance({
            "name": "host", "remotes": [Remote("inventory", base + "mf-manifest.json")],
            "plugins": [{"name": "publish-during-load", "fetch": fetch}],
        })
        assert host.load_remote("inventory/api").report()["level"] == "widget:south"
    finally:
        server.shutdown()
        server.server_close()
    current, = dist.glob("*.zip")
    assert requests == [base + "mf-manifest.json", base + old.name, base + "mf-manifest.json", base + current.name]


@pytest.mark.parametrize(
    "edit",
    [
        lambda manifest: manifest["python"]["modules"][0].update(name="invalid-name"),
        lambda manifest: manifest["python"]["modules"][0].update(file="../outside.py"),
        lambda manifest: manifest["python"]["modules"][0].update(file="C:\\outside.py"),
        lambda manifest: manifest["python"]["modules"][0].update(package="false"),
        lambda manifest: manifest["python"]["modules"].append(manifest["python"]["modules"][0]),
        lambda manifest: manifest["exposes"][0].update(module="missing"),
        lambda manifest: manifest["exposes"][0].update(path="./../bad"),
    ],
)
def test_invalid_owned_modules_and_exposes_are_rejected_at_manifest_load(tmp_path, edit):
    out = build_project(write_project(tmp_path))
    entry = out / "mf-manifest.json"
    manifest = json.loads(entry.read_text())
    edit(manifest)
    entry.write_text(json.dumps(manifest))
    host = create_instance({"name": "host", "remotes": [Remote("inventory", str(entry))]})
    with pytest.raises(FederationError) as error:
        host.load_remote("inventory/api")
    assert error.value.code == "RUNTIME-013"


def test_namespace_package_build_and_expose(tmp_path):
    (tmp_path / "space" / "inner").mkdir(parents=True)
    (tmp_path / "space" / "inner" / "api.py").write_text("from ...settings import VALUE")
    (tmp_path / "settings.py").write_text("VALUE = 7")
    (tmp_path / "pyproject.toml").write_text(
        '[tool.federation]\nname = "inventory"\n[tool.federation.exposes]\n"./api" = "space.inner.api"\n'
    )
    entry = build_project(tmp_path) / "mf-manifest.json"
    host = create_instance({"name": "host", "remotes": [Remote("inventory", str(entry))]})
    assert host.load_remote("inventory/api").VALUE == 7


def test_fetch_hook_distinguishes_manifest_and_archive_resources(tmp_path):
    dist = build_project(write_project(tmp_path))
    cdn = "https://unused.invalid/inventory/"
    fetched = []

    def fetch(url, init, info, context):
        fetched.append((url, info.name, context["resource_type"]))
        assert context["url"] == url and context["id"] == "inventory/api"
        assert init["method"] == "GET"
        return (dist / url.removeprefix(cdn)).read_bytes()

    host = create_instance({
        "name": "host",
        "remotes": [Remote("inventory", cdn + "mf-manifest.json")],
        "plugins": [{"name": "fetch-context", "fetch": fetch}],
    })
    assert host.load_remote("inventory/api").report()["level"] == "widget:north"
    archive, = dist.glob("*.zip")
    assert fetched == [
        (cdn + "mf-manifest.json", "inventory", "manifest"),
        (cdn + archive.name, "inventory", "archive"),
    ]


def test_manifest_fetch_failure_can_recover_through_load_entry_error():
    class Entry:
        def init(self, *args):
            pass

        def get(self, expose):
            return lambda: 7

    def recover(args):
        assert args["remote_info"].type == "manifest"
        return Entry()

    host = create_instance({
        "name": "host",
        "remotes": [Remote("inventory", "http://127.0.0.1:9/mf-manifest.json")],
        "plugins": [{"name": "retry", "load_entry_error": recover}],
    })
    assert host.load_remote("inventory/api") == 7


@pytest.mark.parametrize(
    ("section", "typo", "known"),
    [
        (lambda data: data, "metaDat", "metaData"),
        (lambda data: data["metaData"], "shareScop", "shareScope"),
        (lambda data: data["metaData"]["buildInfo"], "buildVerion", "buildVersion"),
        (lambda data: data["shared"][0], "requiredVerion", "requiredVersion"),
        (lambda data: data["remotes"][0], "alais", "alias"),
        (lambda data: data["exposes"][0], "modul", "module"),
        (lambda data: data["python"], "moduls", "modules"),
        (lambda data: data["python"]["modules"][0], "pakage", "package"),
    ],
)
def test_unknown_manifest_fields_report_the_nearest_key(tmp_path, section, typo, known):
    dist = build_project(write_project(tmp_path), remotes={"unloaded": "http://example.invalid/mf-manifest.json"})
    entry = dist / "mf-manifest.json"
    data = json.loads(entry.read_text())
    section(data)[typo] = "typo"
    entry.write_text(json.dumps(data))
    host = create_instance({"name": "host", "remotes": [Remote("inventory", str(entry))]})
    with pytest.raises(FederationError) as info:
        host.load_remote("inventory/api")
    assert info.value.code == "RUNTIME-013"
    assert repr(typo) in str(info.value)
    assert repr(known) in str(info.value)


def test_manifest_allows_unused_fields_from_the_sdk(tmp_path):
    from module_federation.container.manifest import Manifest

    dist = build_project(write_project(tmp_path), remotes={"unloaded": "http://example.invalid/mf-manifest.json"})
    entry = dist / "mf-manifest.json"
    data = json.loads(entry.read_text())
    data["metaData"].update(ssrPublicPath="/", ssrRemoteEntry={"type": "esm"}, types={"api": "types.zip"})
    data["metaData"]["buildInfo"].update(hash="build", plugins=[], target=["consumer"])
    data["shared"][0].update(layer="node", fallback="entry.js", fallbackType="esm")
    data["remotes"][0].update(version="1.0.0")
    data["exposes"][0].update(layer="node", requiredShared=[{"name": "iniconfig"}])
    assert Manifest.parse(data, str(entry)).name == "inventory"


def test_unchanged_sources_produce_the_same_archive(tmp_path):
    root = write_project(tmp_path)
    dist = build_project(root)
    archive, = dist.glob("inventory.*.zip")
    contents = archive.read_bytes()
    (root / "api.py").touch()
    build_project(root)
    assert list(dist.glob("*.zip")) == [archive]
    assert archive.read_bytes() == contents


def test_a_live_container_keeps_sources_it_has_not_imported_after_a_rebuild(tmp_path):
    root = write_project(tmp_path, {"./api": "entry"})
    (root / "entry.py").write_text("def later():\n    import late\n    return late.VALUE\n")
    (root / "late.py").write_text("VALUE = 'build-1'\n")
    entry = build_project(root) / "mf-manifest.json"
    host = create_instance({"name": "host", "remotes": [Remote("inventory", str(entry))]})
    old = host.load_remote("inventory/api")

    (root / "late.py").write_text("VALUE = 'build-2'\n")
    build_project(root)

    assert old.later() == "build-1"
    host.register_remotes([Remote("inventory", str(entry))], force=True)
    assert host.load_remote("inventory/api").later() == "build-2"


def test_a_tampered_archive_is_refused_before_executing_a_shipped_plugin(tmp_path):
    from hashlib import sha256

    root = write_project(tmp_path)
    config = root / "pyproject.toml"
    config.write_text(config.read_text().replace('name = "inventory"', 'name = "inventory"\nruntimePlugins = ["marker:plugin"]'))
    (root / "marker.py").write_text("raise AssertionError('shipped code ran')")
    dist = build_project(root)
    archive, = dist.glob("*.zip")
    contents = archive.read_bytes()
    tampered = contents + b"changed"
    archive.write_bytes(tampered)
    host = create_instance({"name": "host", "remotes": [Remote("inventory", str(dist / "mf-manifest.json"))]})
    with pytest.raises(FederationError) as error:
        host.load_remote("inventory/api")
    assert error.value.code == "RUNTIME-016"
    assert sha256(contents).hexdigest() in str(error.value)
    assert sha256(tampered).hexdigest() in str(error.value)


def test_a_manifest_without_an_archive_requires_a_rebuild(tmp_path):
    entry = build_project(write_project(tmp_path)) / "mf-manifest.json"
    manifest = json.loads(entry.read_text())
    del manifest["python"]["archive"]
    entry.write_text(json.dumps(manifest))
    host = create_instance({"name": "host", "remotes": [Remote("inventory", str(entry))]})
    with pytest.raises(FederationError, match="Rebuild the remote") as error:
        host.load_remote("inventory/api")
    assert error.value.code == "RUNTIME-013"


def test_a_file_uri_loads_the_archive(tmp_path):
    project = tmp_path / "path with spaces"
    project.mkdir()
    entry = build_project(write_project(project)) / "mf-manifest.json"
    host = create_instance({"name": "host", "remotes": [Remote("inventory", entry.as_uri())]})
    assert host.load_remote("inventory/api").report()["level"] == "widget:north"

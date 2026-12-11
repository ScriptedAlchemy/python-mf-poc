"""Source layouts and packaging inputs become ordinary scoped archive modules."""

import csv
import importlib.metadata
import json
import subprocess
import sys
import threading
from concurrent.futures import TimeoutError
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import pytest

from module_federation import Remote, create_instance
from module_federation import _build_packages as resolver
from module_federation import _packaging as packaging
from module_federation.build import BuildError, build
from module_federation.config import FederationConfig, parse_table
from module_federation.container.manifest import Manifest

from support import spawn


def _write(root, files):
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))


def _wheel(root, name, version, files, *, requires=(), requires_python=None, pure=True, tag="py3-none-any"):
    root.mkdir(parents=True, exist_ok=True)
    normalized = name.replace("-", "_")
    info = f"{normalized}-{version}.dist-info"
    contents = dict(files)
    contents[f"{info}/METADATA"] = (
        f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
        + "".join(f"Requires-Dist: {dependency}\n" for dependency in requires)
        + (f"Requires-Python: {requires_python}\n" if requires_python else "")
    )
    contents[f"{info}/WHEEL"] = f"Wheel-Version: 1.0\nRoot-Is-Purelib: {str(pure).lower()}\nTag: {tag}\n"
    contents[f"{info}/RECORD"] = "".join(f"{name},,\n" for name in contents) + f"{info}/RECORD,,\n"
    path = root / f"{normalized}-{version}-{tag}.whl"
    with ZipFile(path, "w") as archive:
        for name, text in contents.items():
            archive.writestr(name, text)
    return path


def _archive(output):
    data = json.loads((output / "mf-manifest.json").read_text())
    manifest = Manifest.parse(data, str(output / "mf-manifest.json"))
    with ZipFile(output / manifest.archive.file) as archive:
        contents = {name: archive.read(name) for name in archive.namelist()}
    return manifest, contents


def _load(output, name="provider"):
    host = create_instance({"name": f"host-{name}", "remotes": [Remote(name, str(output / "mf-manifest.json"))]})
    return host.load_remote(f"{name}/api")


def test_src_layout_maps_modules_types_and_selected_resources(tmp_path):
    _write(tmp_path, {
        "src/sample/__init__.py": "from .api import VALUE\n",
        "src/sample/api.py": "from .constants import VALUE\n",
        "src/sample/api.pyi": "VALUE: int\n",
        "src/sample/constants.py": "VALUE = 42\n",
        "src/sample/py.typed": "",
        "src/sample/assets/config.json": '{"enabled": true}\n',
        "src/sample/assets/operator.txt": "excluded by omission\n",
        "src/sample/private.json": "{}\n",
        "tooling.py": "raise RuntimeError('not part of the remote')\n",
    })
    config = parse_table({
        "name": "provider", "sourceRoots": ["src"], "include": ["sample/assets/*.json"],
        "exposes": {"./api": "sample.api"},
    }, tmp_path)
    output = build(config)
    manifest, files = _archive(output)
    assert manifest.modules["sample"].file == "sample/__init__.py"
    assert manifest.modules["sample.api"].file == "sample/api.py"
    assert files["sample/api.pyi"] == b"VALUE: int\n"
    assert files["sample/py.typed"] == b""
    assert files["sample/assets/config.json"] == b'{"enabled": true}\n'
    assert not any(name.startswith("src/") for name in files)
    assert "sample/private.json" not in files and "sample/assets/operator.txt" not in files
    assert "tooling" not in manifest.modules
    assert _load(output).VALUE == 42


def test_explicit_package_directory_and_namespace_prefix(tmp_path):
    _write(tmp_path, {
        "python_impl/__init__.py": "from .api import VALUE\n",
        "python_impl/api.py": "VALUE = 27\n",
        "python_impl/api.pyi": "VALUE: int\n",
        "python_impl/data/message.txt": "hello\n",
        "unrelated.py": "VALUE = 'not packaged'\n",
    })
    config = parse_table({
        "name": "provider", "packages": {"company.remote": "python_impl"},
        "include": ["company/remote/data/*"], "exposes": {"./api": "company.remote"},
    }, tmp_path)
    assert config.source_roots == []
    output = build(config)
    manifest, files = _archive(output)
    assert manifest.modules["company"].file is None
    assert manifest.modules["company.remote"].file == "company/remote/__init__.py"
    assert files["company/remote/data/message.txt"] == b"hello\n"
    assert "company/remote/api.pyi" in files
    assert "unrelated" not in manifest.modules
    assert _load(output).VALUE == 27


@pytest.mark.parametrize("exclude", ["sample/secret.py", "src/sample/secret.py"])
def test_exclude_matches_normalized_or_project_relative_paths(tmp_path, exclude):
    _write(tmp_path, {"src/sample/__init__.py": "", "src/sample/secret.py": "SECRET = 1"})
    output = build(parse_table({"name": "provider", "sourceRoots": ["src"], "exclude": [exclude]}, tmp_path))
    assert "sample.secret" not in _archive(output)[0].modules


def test_two_source_roots_cannot_silently_choose_one_module(tmp_path):
    _write(tmp_path, {"one/api.py": "VALUE = 1", "two/api.py": "VALUE = 2"})
    with pytest.raises(BuildError, match="Conflicting archive path.*api.py"):
        build(parse_table({"name": "provider", "sourceRoots": ["one", "two"]}, tmp_path))
    assert not (tmp_path / "dist").exists()


def test_missing_source_directory_is_actionable(tmp_path):
    with pytest.raises(BuildError, match="Source directory 'src'.*does not exist"):
        build(parse_table({"name": "provider", "sourceRoots": ["src"]}, tmp_path))


@pytest.mark.parametrize("marker,expected", [
    ("module-federation typed facade v1\n", False),
    ("another tool's generated code\n", True),
])
def test_flat_discovery_excludes_only_the_known_generated_facade(tmp_path, marker, expected):
    _write(tmp_path, {
        "federation_remotes/.federation-generated": marker,
        "federation_remotes/__init__.py": "",
        "federation_remotes/api.py": "VALUE = 1\n",
        "federation_remotes/api.pyi": "VALUE: int\n",
    })
    manifest, files = _archive(build(parse_table({"name": "provider"}, tmp_path)))
    assert ("federation_remotes.api" in manifest.modules) is expected
    assert ("federation_remotes/api.pyi" in files) is expected


@pytest.mark.parametrize("compression,method", [("stored", ZIP_STORED), ("deflated", ZIP_DEFLATED)])
def test_archive_compression_is_deterministic(tmp_path, compression, method):
    _write(tmp_path, {"sample.py": "VALUE = " + repr("repeat " * 1000)})
    config = parse_table({"name": "provider", "compression": compression}, tmp_path)
    first = build(config, tmp_path / "first")
    manifest, _ = _archive(first)
    payload = (first / manifest.archive.file).read_bytes()
    (tmp_path / "sample.py").touch()
    second = build(config, tmp_path / "second")
    second_manifest, _ = _archive(second)
    assert manifest.archive == second_manifest.archive
    assert (second / second_manifest.archive.file).read_bytes() == payload
    with ZipFile(first / manifest.archive.file) as archive:
        assert all(info.compress_type == method for info in archive.infolist())
    if compression == "deflated":
        assert len(payload) < 1000


def test_wheel_keeps_exact_metadata_data_types_and_relocated_purelib(tmp_path):
    version = "1!2.3.post4+vendor.7"
    info = f"sample_project-{version}.dist-info"
    wheel = _wheel(tmp_path / "wheelhouse", "sample-project", version, {
        "sample/__init__.py": "from .api import VALUE\n",
        "sample/api.py": "from auxiliary import VALUE\n",
        "sample/api.pyi": "VALUE: int\n",
        "sample/py.typed": "",
        "sample/data/message.txt": "packaged data\n",
        f"sample_project-{version}.data/purelib/auxiliary.py": "VALUE = 42\n",
        f"{info}/entry_points.txt": "[sample.plugins]\napi = sample.api:VALUE\n",
    }, requires_python=">=3.11")
    config = parse_table({
        "name": "provider", "wheels": [str(wheel.relative_to(tmp_path))], "manifestVersion": 1,
        "exposes": {"./api": "sample"},
    }, tmp_path)
    output = build(config)
    manifest, files = _archive(output)
    assert manifest.distributions == {"sample-project": version}
    assert manifest.requires_python == ">=3.11"
    assert f"Version: {version}\n".encode() in files[f"{info}/METADATA"]
    assert b"[sample.plugins]" in files[f"{info}/entry_points.txt"]
    assert files["sample/api.pyi"] == b"VALUE: int\n"
    assert files["sample/data/message.txt"] == b"packaged data\n"
    assert files["auxiliary.py"] == b"VALUE = 42\n"
    assert not any(".data/" in path for path in files)
    recorded = {row[0] for row in csv.reader(StringIO(files[f"{info}/RECORD"].decode()))}
    assert recorded == set(files) - {"__federation__.py"}
    assert _load(output).VALUE == 42


def test_installed_vendor_keeps_metadata_when_record_omits_it(tmp_path, monkeypatch):
    site = tmp_path / ".site"
    _write(site, {
        "sample.py": "VALUE = 42\n",
        "sample_project-1.2.post3.dist-info/METADATA": "Name: sample-project\nVersion: 1.2.post3\n",
        "sample_project-1.2.post3.dist-info/RECORD": "sample.py,,\n",
        "sample_project-1.2.post3.dist-info/entry_points.txt": "[sample.plugins]\napi = sample:VALUE\n",
    })
    monkeypatch.syspath_prepend(str(site))
    config = parse_table({
        "name": "provider", "manifestVersion": 1, "exposes": {"./api": "sample"},
        "shared": {"sample": {"import": "bundled", "distribution": "sample-project", "version": "1.2.post3"}},
    }, tmp_path)
    manifest, files = _archive(build(config))
    assert manifest.distributions == {"sample-project": "1.2.post3"}
    assert manifest.shared[0].version == "1.2.0"
    assert files["sample_project-1.2.post3.dist-info/entry_points.txt"].startswith(b"[sample.plugins]")


def test_built_wheels_read_resources_and_metadata_inside_their_own_scopes(tmp_path):
    code = (
        "from importlib import resources, metadata\n"
        "def report():\n"
        "    resource = resources.files('scope_demo').joinpath('message.txt')\n"
        "    with resources.as_file(resource) as path:\n"
        "        materialized = path.read_text(encoding='utf-8')\n"
        "    point = next(iter(metadata.entry_points(group='mf.packaging.test')))\n"
        "    recorded = next(item for item in metadata.files('mf-scoped-demo') if str(item) == 'scope_demo/message.txt')\n"
        "    return metadata.version('mf-scoped-demo'), resource.read_text(encoding='utf-8'), materialized, point.load(), recorded.locate().read_text(encoding='utf-8')\n"
    )
    outputs = []
    for name, version, answer in (("first", "1.0.post1", 1), ("second", "1.0.post2", 2)):
        root = tmp_path / name
        wheel = _wheel(root / "wheelhouse", "mf-scoped-demo", version, {
            "scope_demo/__init__.py": code + f"ANSWER = {answer}\n",
            "scope_demo/message.txt": name,
            f"mf_scoped_demo-{version}.dist-info/entry_points.txt": "[mf.packaging.test]\nanswer = scope_demo:ANSWER\n",
        })
        outputs.append(build(parse_table({
            "name": name, "wheels": [str(wheel)], "manifestVersion": 1,
            "requiredCapabilities": ["package-resources", "distribution-metadata"],
            "exposes": {"./api": "scope_demo"},
        }, root)))
    host = create_instance({"name": "host", "remotes": [
        Remote(name, str(output / "mf-manifest.json")) for name, output in zip(("first", "second"), outputs)
    ]})
    first, second = host.load_remote("first/api"), host.load_remote("second/api")
    assert first.report() == ("1.0.post1", "first", "first", 1, "first")
    assert second.report() == ("1.0.post2", "second", "second", 2, "second")
    assert first is not second
    assert "scope_demo" not in sys.modules
    with pytest.raises(importlib.metadata.PackageNotFoundError):
        importlib.metadata.version("mf-scoped-demo")


@pytest.mark.parametrize("pure,tag,file", [
    (False, "cp311-cp311-manylinux_2_17_x86_64", "sample.py"),
    (True, "py3-none-any", "sample/_native.so"),
    (True, "py3-none-any", "sample/library.so.1"),
])
def test_native_wheel_inputs_explain_host_prerequisite(tmp_path, pure, tag, file):
    wheel = _wheel(tmp_path / "wheelhouse", "sample", "1.0", {file: "native placeholder"}, pure=pure, tag=tag)
    with pytest.raises(BuildError, match='import = "installed", singleton = true'):
        build(parse_table({"name": "provider", "wheels": [str(wheel)]}, tmp_path))
    assert not (tmp_path / "dist").exists()


def test_wheel_data_outside_import_tree_is_not_silently_lost(tmp_path):
    wheel = _wheel(tmp_path / "wheelhouse", "sample", "1.0", {"sample-1.0.data/data/share/sample.txt": "data"})
    with pytest.raises(BuildError, match="outside its import tree"):
        build(parse_table({"name": "provider", "wheels": [str(wheel)]}, tmp_path))


@pytest.mark.parametrize("file,tag,match", [
    ("editable.pth", "py3-none-any", ".pth installation hook"),
    ("sample.py", "py2-none-any", "Python 3 interpreter tag"),
])
def test_wheel_inputs_reject_unsupported_installation_semantics(tmp_path, file, tag, match):
    wheel = _wheel(tmp_path / "wheelhouse", "sample", "1.0", {file: "placeholder"}, tag=tag)
    with pytest.raises(BuildError, match=match):
        build(parse_table({"name": "provider", "wheels": [str(wheel)]}, tmp_path))


def test_version_specific_python_wheel_tag_checks_builder_and_versioned_host(tmp_path, monkeypatch):
    wheel = _wheel(tmp_path / "wheelhouse", "sample", "1.0", {"sample.py": "VALUE = 42\n"}, tag="py312-none-any")
    config = parse_table({"name": "provider", "wheels": [str(wheel)], "manifestVersion": 1}, tmp_path)
    monkeypatch.setattr(packaging, "sys", SimpleNamespace(version_info=(3, 11, 0)))
    with pytest.raises(BuildError, match=r"requires Python >=3\.12"):
        build(config)
    monkeypatch.setattr(packaging, "sys", SimpleNamespace(version_info=(3, 12, 0)))
    manifest, files = _archive(build(config))
    assert manifest.requires_python == ">=3.12"
    assert b"Requires-Python" not in files["sample-1.0.dist-info/METADATA"]
    assert ">=3.12" in json.loads((tmp_path / "dist" / "mf-manifest.json").read_text())["python"]["requiresPython"]


def test_compound_generic_tags_use_the_oldest_supported_minor(tmp_path):
    wheel = _wheel(tmp_path / "wheelhouse", "sample", "1.0", {"sample.py": "VALUE = 42\n"}, tag="py310.py311-none-any")
    manifest, _ = _archive(build(parse_table({
        "name": "provider", "wheels": [str(wheel)], "manifestVersion": 1,
    }, tmp_path)))
    assert manifest.requires_python == ">=3.10"


def test_project_asset_selection_rejects_versioned_native_libraries(tmp_path):
    _write(tmp_path, {"sample/__init__.py": "", "sample/libsolver.so.1": "native placeholder"})
    with pytest.raises(BuildError, match="compiled extension or native library"):
        build(parse_table({"name": "provider", "include": ["sample/*"]}, tmp_path))


def test_python_build_backend_output_is_used_without_scanning_project(tmp_path, monkeypatch):
    wheel = _wheel(tmp_path / ".fixture", "backend-sample", "1.0", {"sample.py": "VALUE = 42\n"})
    _write(tmp_path, {"tooling.py": "raise RuntimeError('must not ship')\n"})
    calls = []
    find_spec = resolver.importlib.util.find_spec
    monkeypatch.setattr(resolver.importlib.util, "find_spec", lambda name: object() if name == "build" else find_spec(name))

    def frontend(command, **kwargs):
        calls.append(command)
        directory = Path(command[command.index("--outdir") + 1])
        (directory / wheel.name).write_bytes(wheel.read_bytes())
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(resolver.subprocess, "run", frontend)
    output = build(parse_table({"name": "provider", "buildBackend": True, "exposes": {"./api": "sample"}}, tmp_path))
    assert calls[0][:4] == [sys.executable, "-m", "build", "--wheel"]
    assert calls[0][-1] == str(tmp_path)
    assert not Path(calls[0][calls[0].index("--outdir") + 1]).exists()
    assert "tooling" not in _archive(output)[0].modules
    assert _load(output).VALUE == 42


def test_offline_pip_resolves_transitive_wheel_dependencies_and_constraints(tmp_path, monkeypatch):
    wheelhouse = tmp_path / "wheelhouse"
    _wheel(wheelhouse, "mf-transitive", "1.0", {"mf_transitive.py": "VALUE = 1\n"})
    _wheel(wheelhouse, "mf-transitive", "2.0", {"mf_transitive.py": "VALUE = 42\n"})
    wheel = _wheel(wheelhouse, "mf-provider", "1.0", {
        "mf_provider.py": "from mf_transitive import VALUE\n",
    }, requires=["mf-transitive>=1"])
    _write(tmp_path, {"constraints.txt": "-c pins.txt\n", "pins.txt": "mf-transitive==2.0\n"})
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    monkeypatch.setenv("PIP_FIND_LINKS", str(wheelhouse))
    config = parse_table({
        "name": "provider", "wheels": [str(wheel)], "bundleDependencies": True, "constraints": ["constraints.txt"],
        "manifestVersion": 1, "exposes": {"./api": "mf_provider"},
    }, tmp_path)
    output = build(config)
    assert _archive(output)[0].distributions == {"mf-provider": "1.0", "mf-transitive": "2.0"}
    assert _load(output).VALUE == 42
    with pytest.raises(importlib.metadata.PackageNotFoundError):
        importlib.metadata.version("mf-transitive")

    run = resolver.subprocess.run
    monkeypatch.setattr(resolver.subprocess, "run", lambda *args, **kwargs: pytest.fail("completed resolution ran pip again"))
    first_manifest = _archive(output)[0]
    assert _archive(build(config, tmp_path / "another-output"))[0].archive == first_manifest.archive

    monkeypatch.setattr(resolver.subprocess, "run", run)
    (tmp_path / "pins.txt").write_text("mf-transitive==1.0\n")
    revised = build(config, tmp_path / "revised-output")
    assert _archive(revised)[0].distributions["mf-transitive"] == "1.0"
    assert _archive(revised)[0].archive != first_manifest.archive


def test_installed_native_prerequisite_constrains_resolution_without_being_bundled(tmp_path, monkeypatch):
    wheelhouse = tmp_path / "wheelhouse"
    for version in ("1.0", "2.0"):
        _wheel(wheelhouse, "mf-host-native", version, {
            "mf_host_native.py": "VALUE = 'resolved copy must not be loaded'\n",
            "mf_host_native_lib.so": "native placeholder",
        })
    wheel = _wheel(wheelhouse, "mf-engine", "1.0", {
        "engine.py": "from mf_host_native import VALUE\n",
    }, requires=["mf-host-native>=1"])
    site = tmp_path / ".host"
    _write(site, {
        "mf_host_native.py": "VALUE = 'host provider'\n",
        "mf_host_native-1.0.dist-info/METADATA": "Name: mf-host-native\nVersion: 1.0\n",
    })
    monkeypatch.syspath_prepend(str(site))
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    monkeypatch.setenv("PIP_FIND_LINKS", str(wheelhouse))
    config = parse_table({
        "name": "provider", "wheels": [str(wheel)], "bundleDependencies": True, "manifestVersion": 1,
        "installedRequirements": {"mf-host-native": "1.0"}, "exposes": {"./api": "engine"},
        "shared": {"mf_host_native": {"distribution": "mf-host-native", "import": "installed", "singleton": True}},
    }, tmp_path)
    output = build(config)
    manifest, files = _archive(output)
    assert manifest.distributions == {"mf-engine": "1.0"}
    assert manifest.installed_requirements == {"mf-host-native": "1.0"}
    assert not any("mf_host_native" in path for path in files)
    resolutions = list((tmp_path / ".federation" / "resolved").glob("*/.federation-resolution.json"))
    assert len(resolutions) == 1
    assert {"name": "mf-host-native", "version": "1.0"} in json.loads(resolutions[0].read_text())
    assert _load(output).VALUE == "host provider"


def _installed_fixture(target, *, complete=True):
    _write(target, {
        "sample.py": "VALUE = 42\n",
        "sample-1.0.dist-info/METADATA": "Name: sample\nVersion: 1.0\n",
        "sample-1.0.dist-info/RECORD": "sample.py,,\n",
    } if complete else {"sample.py": "VALUE = 'unfinished'\n"})


def test_concurrent_outputs_share_one_complete_dependency_resolution(tmp_path, monkeypatch):
    config = parse_table({
        "name": "provider", "bundleDependencies": True,
        "shared": {"sample": {"import": "bundled", "version": "1.0"}}, "exposes": {"./api": "sample"},
    }, tmp_path)
    installing, release = threading.Event(), threading.Event()
    calls = []

    def pip(command, **kwargs):
        target = Path(command[command.index("--target") + 1])
        calls.append(target)
        _installed_fixture(target, complete=False)
        installing.set()
        assert release.wait(10)
        _installed_fixture(target)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(resolver.subprocess, "run", pip)
    first = spawn(lambda: build(config, tmp_path / "first"))
    second = None
    try:
        assert installing.wait(5)
        second = spawn(lambda: build(config, tmp_path / "second"))
        with pytest.raises(TimeoutError):
            second.result(timeout=0.2)
    finally:
        release.set()
    outputs = [first.result(timeout=10), second.result(timeout=10)]
    assert len(calls) == 1 and not calls[0].exists()
    assert _archive(outputs[0])[0].archive == _archive(outputs[1])[0].archive
    assert _load(outputs[0]).VALUE == 42


@pytest.mark.parametrize("failure", ["interrupted", "pip-error", "incomplete"])
def test_failed_dependency_resolution_is_not_published(tmp_path, monkeypatch, failure):
    config = parse_table({
        "name": "provider", "bundleDependencies": True,
        "shared": {"sample": {"import": "bundled", "version": "1.0"}},
    }, tmp_path)
    stages = []

    def pip(command, **kwargs):
        target = Path(command[command.index("--target") + 1])
        stages.append(target)
        _installed_fixture(target, complete=False)
        if failure == "interrupted":
            raise KeyboardInterrupt()
        return subprocess.CompletedProcess(command, 1 if failure == "pip-error" else 0, "", "install failed")

    monkeypatch.setattr(resolver.subprocess, "run", pip)
    with pytest.raises(KeyboardInterrupt if failure == "interrupted" else BuildError):
        build(config)
    assert stages and not stages[0].exists()
    assert not (tmp_path / "dist").exists()
    assert all(path.name.endswith(".lock") for path in (tmp_path / ".federation" / "resolved").iterdir())


def test_compatibility_config_requires_versioned_manifest(tmp_path):
    with pytest.raises(BuildError, match="manifestVersion = 1"):
        build(parse_table({"name": "provider", "requiresPython": ">=3.11"}, tmp_path))


def test_packaging_config_defaults_and_python_api_are_consistent(tmp_path):
    assert parse_table({"name": "provider"}, tmp_path).source_roots == ["."]
    assert parse_table({"name": "provider", "sourceRoots": []}, tmp_path).source_roots == []
    assert FederationConfig("provider", tmp_path).source_roots == ["."]
    assert FederationConfig("provider", tmp_path, packages={"sample": "src/sample"}).source_roots == []


@pytest.mark.parametrize("fields,match", [
    ({"sourceRoots": "src"}, "sourceRoots"),
    ({"include": [3]}, "include"),
    ({"wheels": [""]}, "wheels"),
    ({"packages": {"bad-name": "src"}}, "invalid import name"),
    ({"packages": {"sample": False}}, "packages"),
    ({"buildBackend": "yes"}, "buildBackend"),
    ({"bundleDependencies": 1}, "bundleDependencies"),
    ({"constraints": ["pins.txt"]}, "requires bundleDependencies"),
    ({"compression": "gzip"}, "compression"),
    ({"manifestVersion": True}, "manifestVersion"),
    ({"installedRequirements": {"numpy": ">=2"}}, "exact PEP 440"),
])
def test_packaging_config_rejects_malformed_inputs(tmp_path, fields, match):
    with pytest.raises(ValueError, match=match):
        parse_table({"name": "provider", **fields}, tmp_path)

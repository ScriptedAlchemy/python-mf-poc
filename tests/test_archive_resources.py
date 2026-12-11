import importlib.metadata
import importlib.resources
import json
import sys

import pytest

from module_federation import Remote, create_instance
from module_federation.build import _write_archive
from module_federation.container import Manifest, ManifestShared, OwnedModule
from module_federation.container.scope import ContainerScope


def artifact(tmp_path, version, *, shared=False):
    path = tmp_path / version
    path.mkdir()
    info = f"resource_demo-{version}.dist-info"
    files = {
        "widget.py": b"import pkg\nfrom importlib.metadata import version, entry_points\nfrom importlib.resources import files\ndef resource_from_consumer():\n    return files('pkg').joinpath('data/value.txt').read_text()\ndef metadata_version():\n    return version('resource-demo')\ndef extension():\n    return next(iter(entry_points(group='mf.test'))).load()()\n",
        "pkg/__init__.py": b"import importlib.resources as resources\nimport importlib.metadata as metadata\ndef read():\n    return resources.files('pkg').joinpath('data/value.txt').read_text(encoding='utf-8')\ndef version():\n    return metadata.version('Resource_Demo')\ndef plugin():\n    return read()\n",
        "pkg/data/value.txt": version.encode(),
        "pkg/data/binary.bin": b"\x00\xff",
        f"{info}/METADATA": f"Metadata-Version: 2.1\nName: resource-demo\nVersion: {version}\nRequires-Dist: other>=1\n".encode(),
        f"{info}/top_level.txt": b"pkg\n",
        f"{info}/entry_points.txt": b"[mf.test]\nread = pkg:plugin\n",
    }
    files[f"{info}/RECORD"] = "".join(f"{name},,\n" for name in [*files, f"{info}/RECORD"]).encode()
    archive = _write_archive(path, "resources", files)
    modules = {"widget": OwnedModule("widget", "widget.py", False), "pkg": OwnedModule("pkg", "pkg/__init__.py", True)}
    shares = [ManifestShared("pkg", version, "bundled", required_version=False)] if shared else []
    manifest = Manifest("resources", "resources", version, "version-first", "default", {"./widget": "widget"}, shares, [], archive, modules)
    entry = path / "mf-manifest.json"
    entry.write_text(json.dumps(manifest.to_json()))
    return str(entry)


def test_resources_and_exact_metadata_belong_to_the_container(tmp_path, monkeypatch):
    installed = tmp_path / "installed"
    installed.mkdir()
    info = installed / "resource_demo-9.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: resource-demo\nVersion: 9.0\n")
    monkeypatch.syspath_prepend(str(installed))
    original_path = list(sys.path)
    host = create_instance({"name": "host", "remotes": [Remote("left", artifact(tmp_path, "1.0.post1")), Remote("right", artifact(tmp_path, "2.0"))]})
    left, right = host.load_remote("left/widget"), host.load_remote("right/widget")
    assert left.pkg.read() == left.pkg.version() == left.metadata_version() == left.extension() == "1.0.post1"
    assert right.pkg.read() == right.pkg.version() == right.metadata_version() == right.extension() == "2.0"
    assert importlib.metadata.version("resource-demo") == "9.0"
    assert sys.path == original_path
    assert "pkg" not in sys.modules
    reader = importlib.resources.files(left.pkg)
    assert [child.name for child in reader.joinpath("data").iterdir()] == ["binary.bin", "value.txt"]
    assert reader.joinpath("data", "binary.bin").read_bytes() == b"\x00\xff"
    with importlib.resources.as_file(reader.joinpath("data/value.txt")) as extracted:
        assert extracted.read_text() == "1.0.post1"
    proxy = left.pkg.metadata
    distribution = proxy.distribution("resource_demo")
    assert distribution.metadata["Version"] == "1.0.post1"
    assert distribution.requires == ["other>=1"]
    member = next(file for file in distribution.files if str(file) == "pkg/data/value.txt")
    assert member.locate().read_text() == "1.0.post1"
    assert proxy.packages_distributions()["pkg"] == ["resource-demo"]
    assert [dist.version for dist in proxy.distributions(name="resource-demo")] == ["1.0.post1"]
    assert proxy.version("pytest") == importlib.metadata.version("pytest")
    host.remove_remote(host.options.remotes[0])
    with pytest.raises(ImportError, match="released"):
        reader.joinpath("data/value.txt").read_text()
    with pytest.raises(ImportError, match="released"):
        distribution.version


def test_resource_paths_are_read_only_and_missing_files_are_explicit(tmp_path):
    host = create_instance({"name": "host", "remotes": [Remote("remote", artifact(tmp_path, "1.0"))]})
    root = importlib.resources.files(host.load_remote("remote/widget").pkg)
    with pytest.raises(FileNotFoundError):
        root.joinpath("missing").read_bytes()
    with pytest.raises(IsADirectoryError):
        root.joinpath("data").read_bytes()
    with pytest.raises(ValueError, match="read-only"):
        root.joinpath("data/value.txt").open("w")


def test_scope_construction_does_not_acquire_a_lazy_resource_archive():
    class Source:
        def names(self):
            raise AssertionError("resource archive was acquired during construction")

        def read_bytes(self, member):
            raise AssertionError("resource archive was acquired during construction")

    scope = ContainerScope("lazy", {}, lambda member: ("", member), create_instance({"name": "host"}), (), lambda name: None, resources=Source())
    assert scope.importlib.resources is not None
    assert scope.importlib.metadata is not None
    scope.dispose()


def test_string_resource_anchors_follow_the_selected_shared_provider(tmp_path):
    host = create_instance({"name": "host", "remotes": [Remote("left", artifact(tmp_path, "1.0", shared=True)),
                                                          Remote("right", artifact(tmp_path, "2.0", shared=True))]})
    host.preload_remote(["left", "right"])
    widget = host.load_remote("left/widget")
    assert widget.pkg.read() == "2.0"
    assert widget.resource_from_consumer() == "2.0"

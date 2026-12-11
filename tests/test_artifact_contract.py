import copy
import json
from dataclasses import replace

import pytest

from module_federation import create_instance
from module_federation.build import build_project
from module_federation.container.compatibility import python_satisfies
from module_federation.container.manifest import Manifest, release_identity
from module_federation.container.source import load_sources
from module_federation.runtime.errors import FederationError


def artifact(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[tool.federation]\nname="catalog"\n[tool.federation.exposes]\n"./api"="api"\n')
    (tmp_path / "api.py").write_text('def value(): return 7\n')
    output = build_project(tmp_path)
    location = output / "mf-manifest.json"
    return location, json.loads(location.read_text())


def test_release_identity_covers_manifest_semantics_and_ignores_self_hash(tmp_path):
    location, data = artifact(tmp_path)
    manifest = Manifest.parse(data, str(location))
    assert manifest.release_id == data["metaData"]["buildInfo"]["hash"]
    unchanged = copy.deepcopy(data)
    unchanged["metaData"]["buildInfo"]["hash"] = "different self hash"
    unchanged["metaData"]["pluginVersion"] = "future-builder"
    assert release_identity(unchanged) == manifest.release_id
    changed = copy.deepcopy(data)
    changed["shared"] = [{"name": "pydantic", "version": "2.0.0", "import": False}]
    assert release_identity(changed) != manifest.release_id
    changed = copy.deepcopy(data)
    changed["remotes"] = [{"federationContainerName": "other", "entry": "other.json"}]
    assert release_identity(changed) != manifest.release_id
    changed = copy.deepcopy(data)
    changed["exposes"][0]["path"] = "./renamed"
    assert release_identity(changed) != manifest.release_id
    assert replace(manifest, version="2.0.0").release_id != manifest.release_id


def test_versioned_contract_round_trips_full_distribution_identity(tmp_path):
    location, data = artifact(tmp_path)
    manifest = replace(
        Manifest.parse(data, str(location)), schema_version=1, requires_python=">=3.11,<4",
        required_capabilities=("release-identity",), installed_requirements={"pytest": "*"},
        distributions={"example": "1!1.0.post2+custom.7"},
    )
    wire = manifest.to_json()
    parsed = Manifest.parse(wire, str(location))
    parsed.check_environment()
    assert parsed.distributions == {"example": "1!1.0.post2+custom.7"}
    assert parsed.release_id == manifest.release_id == wire["python"]["releaseId"]
    wire["exposes"][0]["path"] = "./different"
    with pytest.raises(FederationError, match="releaseId"):
        Manifest.parse(wire, str(location))


@pytest.mark.parametrize("fields", [
    {"schemaVersion": 99},
    {"schemaVersion": 1, "requiredCapabilities": "not-a-list"},
    {"schemaVersion": 1, "installedRequirements": []},
    {"schemaVersion": 1, "installedRequirements": {"pytest": ">=7"}},
    {"schemaVersion": 1, "requiresPython": ">=3.11 || <4"},
    {"requiresPython": ">=3.11"},
])
def test_invalid_compatibility_contracts_fail_clearly(tmp_path, fields):
    location, data = artifact(tmp_path)
    data["python"].update(fields)
    with pytest.raises(FederationError):
        Manifest.parse(data, str(location))


@pytest.mark.parametrize("fields, message", [
    ({"requiresPython": ">=999"}, "requires Python"),
    ({"requiredCapabilities": ["unimplemented-capability"]}, "unsupported federation capabilities"),
    ({"installedRequirements": {"not-an-installed-federation-test-package": "*"}}, "requires installed distribution"),
    ({"installedRequirements": {"pytest": "999.0"}}, "requires installed pytest"),
])
def test_prerequisites_fail_before_fetching_or_executing_archive(tmp_path, fields, message):
    location, data = artifact(tmp_path)
    data["python"].update({"schemaVersion": 1, **fields})
    location.write_text(json.dumps(data))
    (location.parent / data["python"]["archive"]["file"]).unlink()
    host = create_instance({"name": "host"})
    with pytest.raises(FederationError, match=message):
        load_sources(str(location), host)


@pytest.mark.parametrize("specifier, version, expected", [
    (">=3.11,<4", (3, 11, 0), True),
    (">=3.11,<4", (3, 10, 9), False),
    (">=3.11,<4", (4, 0, 0), False),
    ("~=3.11", (3, 15, 1), True),
    ("~=3.11.2", (3, 12, 0), False),
    ("~=3.11.2", (3, 11, 9), True),
    ("==3.11.*", (3, 11, 5), True),
    ("!=3.11.*", (3, 11, 5), False),
    ("==3.11", (3, 11, 1), False),
])
def test_interpreter_release_constraints(specifier, version, expected):
    assert python_satisfies(specifier, version) is expected

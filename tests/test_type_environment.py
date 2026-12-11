"""Static contracts can be generated outside the provider's runtime environment."""

import pytest

from module_federation import FederationError, create_instance
from module_federation.build import build_project
from module_federation.config import load_config
from module_federation.stubs import generate_types


@pytest.mark.parametrize("requirement", [
    'requiresPython = ">=999"',
    'installedRequirements = { unavailable_federation_distribution = "1.0.0" }',
    'requiredCapabilities = ["future-runtime-capability"]',
])
def test_static_types_skip_environment_prerequisites_but_runtime_enforces_them(tmp_path, requirement):
    provider = tmp_path / "provider"
    provider.mkdir()
    (provider / "pyproject.toml").write_text(
        '[tool.federation]\nname="provider"\nmanifestVersion=1\n'
        f'{requirement}\n[tool.federation.exposes]\n"./api"="api"\n',
        encoding="utf-8",
    )
    (provider / "api.py").write_text("raise AssertionError('do not execute while reading types')\n", encoding="utf-8")
    (provider / "api.pyi").write_text("def quote(quantity: int) -> int: ...\n", encoding="utf-8")
    build_project(provider)
    (tmp_path / "pyproject.toml").write_text(
        '[tool.federation]\nname="host"\n[tool.federation.remotes]\nprovider="provider/dist/mf-manifest.json"\n',
        encoding="utf-8",
    )
    config = load_config(tmp_path)
    output = generate_types(config, {}, facade="host_remotes")
    assert "def quote(quantity: int) -> int" in (output / "provider" / "_mf_sources" / "api.pyi").read_text()
    host = create_instance(config.user_options())
    with pytest.raises(FederationError) as rejected:
        host.load_remote("provider/api")
    assert rejected.value.code == "RUNTIME-013"

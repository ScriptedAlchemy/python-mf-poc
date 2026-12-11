import pytest

from module_federation.config import installed_version, parse_table, semver_from_pep440, share_installed


@pytest.mark.parametrize(
    ("pep440", "semver"),
    [
        ("2.7", "2.7.0"),
        ("3", "3.0.0"),
        ("1.2.3.4", "1.2.3"),
        ("01.02.03", "1.2.3"),
        ("2.0rc1", "2.0.0-rc.1"),
        ("2.0.0b2", "2.0.0-b.2"),
        ("1.0a", "1.0.0-a.0"),
        ("1.0.dev3", "1.0.0-dev.3"),
        ("1.0.post2", "1.0.0"),
        ("1.0+local.7", "1.0.0"),
        ("1!2.0", "2.0.0"),
    ],
)
def test_pep440_versions_become_semver_triples(pep440, semver):
    assert semver_from_pep440(pep440) == semver


def test_installed_version_reads_the_distribution():
    assert installed_version("pytest") == semver_from_pep440(__import__("pytest").__version__)
    assert installed_version("no_such_module_here") is None


def test_an_installed_share_imports_the_real_package():
    share = share_installed("pytest", singleton=True)
    assert share.get()() is __import__("pytest")
    assert share.share_config == {"singleton": True}


def test_a_missing_package_is_consume_only():
    share = share_installed("no_such_module_here")
    assert share.get is None


def test_wire_keys_keep_mf_camel_case():
    config = parse_table(
        {
            "name": "shop",
            "shareStrategy": "loaded-first",
            "shared": {
                "fastapi": {"singleton": True, "requiredVersion": ">=0.100", "strictVersion": True},
                "yaml": {"distribution": "PyYAML", "import": False},
                "tabulate": {"import": "bundled", "version": "0.8.10"},
            },
        },
        root=__import__("pathlib").Path("."),
    )
    assert config.share_strategy == "loaded-first"
    assert config.shared["fastapi"].config == {"singleton": True, "required_version": ">=0.100", "strict_version": True}
    assert config.shared["yaml"].distribution_name == "PyYAML" and config.shared["yaml"].import_ is False
    assert config.shared["tabulate"].import_ == "bundled"


def test_a_bundled_share_needs_a_version():
    with pytest.raises(ValueError, match="needs the version"):
        parse_table({"name": "x", "shared": {"tabulate": {"import": "bundled"}}}, root=__import__("pathlib").Path("."))


@pytest.mark.parametrize(
    ("fields", "key", "suggestion"),
    [
        ({"runtimePlugin": []}, "runtimePlugin", "runtimePlugins"),
        ({"shared": {"sample": {"requiredVerion": "*"}}}, "requiredVerion", "requiredVersion"),
        ({"remotes": {"sample": {"entry": "url", "shareScop": "test"}}}, "shareScop", "shareScope"),
    ],
)
def test_unknown_config_keys_report_the_nearest_key(tmp_path, fields, key, suggestion):
    with pytest.raises(ValueError) as info:
        parse_table({"name": "demo", **fields}, root=tmp_path)
    assert repr(key) in str(info.value)
    assert repr(suggestion) in str(info.value)


@pytest.mark.parametrize("reference", ["missing_colon", "mod:invalid-attribute", ["mod:plugin", 3], ["mod:plugin"]])
def test_config_checks_plugin_reference_shape(tmp_path, reference):
    with pytest.raises(ValueError, match=r"runtimePlugins\[0\]"):
        parse_table({"name": "demo", "runtimePlugins": [reference]}, root=tmp_path)


@pytest.mark.parametrize(("setting", "field"), [
    ("shared.package = 5", "shared.package"),
    ("remotes = true", "remotes"),
    ("shared.package.import = 0", "shared.package.import"),
    ('shared.package.singleton = "false"', "shared.package.singleton"),
    ('shared.package.version = 2', "shared.package.version"),
    ('remotes.catalog = {entry="somewhere",shareScope=[1]}', "shareScope"),
    ('remotes.catalog = ""', "remotes.catalog"),
    ('remotes.catalog = {entry="somewhere",alias=""}', "alias"),
    ('version = 1.2', "version"),
    ('exposes."./api" = 3', "exposes"),
    ('exclude = "tests"', "exclude"),
])
def test_cli_rejects_malformed_tables_without_publishing(tmp_path, capsys, setting, field):
    from module_federation.cli import main

    (tmp_path / "pyproject.toml").write_text(f'[tool.federation]\nname="test"\n{setting}\n')
    assert main(["build", "--project", str(tmp_path)]) == 1
    assert field in capsys.readouterr().err
    assert not (tmp_path / "dist").exists()


@pytest.mark.parametrize("name", [True, 42, [], "   "])
def test_config_requires_a_string_name(tmp_path, name):
    with pytest.raises(ValueError, match="name"):
        parse_table({"name": name}, root=tmp_path)

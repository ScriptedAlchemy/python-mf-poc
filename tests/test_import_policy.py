import pytest

from module_federation import Remote, create_instance
from module_federation.build import build_project
from module_federation.container import load_container
from module_federation.runtime.global_state import federation_lock


def project(root, source, plugin=None, **files):
    config = '[tool.federation]\nname = "guarded"\n'
    if plugin:
        config += f'runtimePlugins = ["{plugin}"]\n'
    config += '[tool.federation.exposes]\n"./entry" = "entry"\n'
    (root / "pyproject.toml").write_text(config)
    (root / "entry.py").write_text(source)
    for name, body in files.items():
        (root / f"{name}.py").write_text(body)
    return str(build_project(root) / "mf-manifest.json")


def test_resolve_import_aliases_absolute_imports_on_the_container_instance(tmp_path):
    path = project(
        tmp_path,
        "def load():\n    import original\n    return original.VALUE\n",
        replacement="VALUE = 42\n",
    )
    host = create_instance({"name": "host"})
    container = load_container(path, host)
    entry = container.get("./entry")()
    seen = []

    def alias(payload):
        assert not federation_lock._is_owned()
        seen.append(payload)
        return {**payload, "name": "replacement"}

    container.instance.register_plugins([{"name": "alias", "resolve_import": alias}])

    assert entry.load() == 42
    assert seen == [{"name": "original", "importer": entry.__name__, "kind": "external", "origin": container.instance}]
    container.instance.loader_hook.remove_plugin("alias")
    with pytest.raises(ImportError, match="original"):
        entry.load()


def test_a_shipped_import_policy_denies_external_imports_and_leaves_owned_and_relative_imports(tmp_path):
    entry = project(
        tmp_path,
        "from . import relative\nimport private\nimport json\n"
        "VALUE = (relative.VALUE, private.VALUE, json.loads('42'))\n"
        "def deny():\n    import functools\n"
        "def outside_allowlist():\n    import fractions\n",
        "policy:plugin",
        relative="VALUE = 'relative'\n",
        private="VALUE = 'owned'\n",
        policy=(
            "from module_federation.plugins import import_policy\n"
            "plugin = import_policy({'allow': ['json', 'functools'], 'deny': ['functools', 'private', 'relative']})\n"
        ),
    )
    host = create_instance({"name": "host", "remotes": [Remote("guarded", entry)]})
    module = host.load_remote("guarded/entry")
    assert module.VALUE == ("relative", "owned", 42)
    with pytest.raises(ImportError, match="import-policy.*functools"):
        module.deny()
    with pytest.raises(ImportError, match="import-policy.*fractions"):
        module.outside_allowlist()

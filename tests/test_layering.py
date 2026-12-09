"""module_federation/runtime/ is the port of runtime-core: standard library only,
and it imports nothing from the rest of the package."""

import ast
import sys
from pathlib import Path

RUNTIME = Path(__file__).resolve().parents[1] / "module_federation" / "runtime"


def imports(path):
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield 0, alias.name
        elif isinstance(node, ast.ImportFrom):
            yield node.level, node.module or ""


def test_runtime_imports_only_the_standard_library_and_itself():
    offenders = []
    for path in RUNTIME.glob("*.py"):
        for level, name in imports(path):
            if level == 1:
                continue
            if level > 1 or name.split(".")[0] not in sys.stdlib_module_names | {"__future__"}:
                offenders.append(f"{path.name}: {'.' * level}{name}")
    assert offenders == []


def test_runtime_leaves_an_unspecified_remote_type_for_the_entry_plugin():
    from module_federation.runtime.core import ModuleFederation
    from support import StaticContainer

    def load(args):
        assert args["remote_info"].type is None
        return StaticContainer({"./value": lambda: 7})

    instance = ModuleFederation({
        "name": "host",
        "remotes": [{"name": "custom", "entry": "plugin-specific"}],
        "plugins": [{"name": "loader", "load_entry": load}],
    })
    assert instance.load_remote("custom/value") == 7

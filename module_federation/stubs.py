"""Generate type stubs from a remote's source archive."""

from __future__ import annotations

import ast
import copy
import json
import re
import sys
from contextlib import ExitStack
from importlib.util import resolve_name
from keyword import iskeyword
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from ._facades import FACADE_MARKER, FACADE_VERSION, write_facade
from .build import _publication_lock
from .config import FederationConfig
from .container.manifest import Manifest, OwnedModule
from .container.source import ArchivedSources, LazyArchivedSources, load_sources
from .runtime.core import ModuleFederation
from .runtime.module import get_remote_info

_RESERVED = re.compile(r"CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]", re.IGNORECASE)
CONTRACTS_FILE = "federation-contracts.json"


def _valid_parts(parts: list[str], label: str) -> None:
    if any(not part.isidentifier() or iskeyword(part) or _RESERVED.fullmatch(part) for part in parts):
        raise ValueError(f"{label} has no portable Python import path. Use an importable name or alias.")


def _ellipsis() -> ast.Expr:
    return ast.Expr(value=ast.Constant(value=Ellipsis))


def _docstring(body: list[ast.stmt]) -> list[ast.stmt]:
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
        return body[:1]
    return []


def _typing_names(tree: ast.Module) -> dict[str, str]:
    declarations = {"TypeAlias", "TypeVar", "ParamSpec", "TypeVarTuple", "NewType", "TypedDict", "NamedTuple"}
    names: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in ("typing", "typing_extensions"):
            names.update((name.asname or name.name, name.name) for name in node.names if name.name in declarations)
        elif isinstance(node, ast.Import):
            for name in node.names:
                if name.name in ("typing", "typing_extensions"):
                    names.update((f"{name.asname or name.name}.{decl}", decl) for decl in declarations)
    return names


def _constructor_fields(body: list[ast.stmt]) -> list[ast.AnnAssign]:
    """Infer only direct, unambiguous assignments from annotated parameters."""
    declared = {
        part.id for node in body if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        for part in ast.walk(node) if isinstance(part, ast.Name) and isinstance(part.ctx, ast.Store)
    }
    declared.update(node.name for node in body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)))
    fields: dict[str, ast.expr] = {}
    for init in body:
        if not isinstance(init, ast.FunctionDef) or init.name != "__init__" or init.decorator_list:
            continue
        positional = [*init.args.posonlyargs, *init.args.args]
        if not positional:
            continue
        owner = positional[0].arg
        parameters = {arg.arg: arg.annotation for arg in [*positional[1:], *init.args.kwonlyargs] if arg.annotation is not None}
        candidates: dict[str, tuple[ast.expr, ast.AST]] = {}
        for statement in init.body:
            if isinstance(statement, ast.Assign) and isinstance(statement.value, ast.Name):
                annotation = parameters.get(statement.value.id)
                if annotation is not None:
                    for target in statement.targets:
                        if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == owner:
                            candidates[target.attr] = (annotation, target)
            elif isinstance(statement, ast.AnnAssign):
                target = statement.target
                if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == owner:
                    candidates[target.attr] = (statement.annotation, target)
            # A reassigned parameter no longer establishes an attribute's type.
            for part in ast.walk(statement):
                if isinstance(part, ast.Name) and isinstance(part.ctx, (ast.Store, ast.Del)):
                    parameters.pop(part.id, None)
        for part in ast.walk(init):
            if (
                isinstance(part, ast.Attribute) and isinstance(part.ctx, (ast.Store, ast.Del))
                and isinstance(part.value, ast.Name) and part.value.id == owner
                and part.attr in candidates and part is not candidates[part.attr][1]
            ):
                candidates.pop(part.attr)
        fields.update((name, annotation) for name, (annotation, _) in candidates.items() if name not in declared)
    return [
        ast.AnnAssign(target=ast.Name(id=name, ctx=ast.Store()), annotation=copy.deepcopy(annotation), value=None, simple=1)
        for name, annotation in fields.items()
    ]


def _declarations(body: list[ast.stmt], typing_names: dict[str, str]) -> list[ast.stmt]:
    kept = _docstring(body)
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            node.body = [*_docstring(node.body), _ellipsis()]
            node.args.defaults = [ast.Constant(value=Ellipsis) for _ in node.args.defaults]
            node.args.kw_defaults = [None if value is None else ast.Constant(value=Ellipsis) for value in node.args.kw_defaults]
        elif isinstance(node, ast.ClassDef):
            fields = _constructor_fields(node.body)
            node.body = _declarations(node.body, typing_names)
            position = len(_docstring(node.body))
            node.body[position:position] = fields
            node.body = node.body or [_ellipsis()]
        elif isinstance(node, ast.AnnAssign):
            is_alias = typing_names.get(ast.unparse(node.annotation)) == "TypeAlias"
            if node.value is not None and not is_alias and not (isinstance(node.target, ast.Name) and node.target.id == "__all__"):
                node.value = ast.Constant(value=Ellipsis)
        elif isinstance(node, ast.If):
            node.body = _declarations(node.body, typing_names)
            node.orelse = _declarations(node.orelse, typing_names)
            if not node.body and not node.orelse:
                continue
            node.body = node.body or [_ellipsis()]
        elif isinstance(node, ast.Try):
            had_finally = bool(node.finalbody)
            node.body = _declarations(node.body, typing_names)
            node.orelse = _declarations(node.orelse, typing_names)
            node.finalbody = _declarations(node.finalbody, typing_names)
            for handler in node.handlers:
                handler.body = _declarations(handler.body, typing_names)
            if not (node.body or node.orelse or node.finalbody or any(handler.body for handler in node.handlers)):
                continue
            node.body = node.body or [_ellipsis()]
            if had_finally and not node.finalbody:
                node.finalbody = [_ellipsis()]
            for handler in node.handlers:
                handler.body = handler.body or [_ellipsis()]
        elif isinstance(node, ast.Assign):
            if not all(isinstance(target, ast.Name) for target in node.targets):
                continue
            # Unannotated assignments like SKU = str and Items = list[SKU] can define types.
            alias_expr = isinstance(node.value, (ast.Name, ast.Attribute, ast.Subscript)) or (
                isinstance(node.value, ast.BinOp) and isinstance(node.value.op, ast.BitOr)
            )
            declaration = isinstance(node.value, ast.Call) and ast.unparse(node.value.func) in typing_names
            if not alias_expr and not declaration and not any(isinstance(target, ast.Name) and target.id == "__all__" for target in node.targets):
                node.value = ast.Constant(value=Ellipsis)
        elif not isinstance(node, (ast.Import, ast.ImportFrom)) and not (
            sys.version_info >= (3, 12) and isinstance(node, ast.TypeAlias)
        ):
            continue
        kept.append(node)
    return kept


def _implicit_exports(body: list[ast.stmt]) -> set[str] | None:
    """The public bindings of a module without an explicit or dynamic export list."""
    names: set[str] = set()
    for node in body:
        nested: list[ast.stmt] = []
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Import):
            names.update(alias.asname or alias.name.partition(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module != "__future__":
            if any(alias.name == "*" for alias in node.names):
                # Resolving external wildcard exports would require importing
                # code. Leave them implicit instead of narrowing their API.
                return None
            names.update(alias.asname or alias.name for alias in node.names)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) or (
            sys.version_info >= (3, 12) and isinstance(node, ast.TypeAlias)
        ):
            names.update(part.id for part in ast.walk(node) if isinstance(part, ast.Name) and isinstance(part.ctx, ast.Store))
        elif isinstance(node, ast.If):
            nested = [*node.body, *node.orelse]
        elif isinstance(node, ast.Try):
            nested = [*node.body, *node.orelse, *node.finalbody, *(stmt for handler in node.handlers for stmt in handler.body)]
        if nested:
            exports = _implicit_exports(nested)
            if exports is None:
                return None
            names.update(exports)
    if "__all__" in names:
        return None
    return {name for name in names if not name.startswith("_")}


class _Imports(ast.NodeTransformer):
    def __init__(self, manifest: Manifest, prefix: str, modules: dict[str, OwnedModule]) -> None:
        self.modules = modules
        self.prefix = prefix
        self.external = {s.name for s in manifest.shared} | {
            name for r in manifest.remotes for name in (r.name, r.alias) if name is not None
        }
        self.package = prefix
        self.pending: set[str] = set()
        self.authored_stub = False

    def _require(self, name: str) -> None:
        while name:
            if name in self.modules:
                self.pending.add(name)
            name = name.rpartition(".")[0]

    def _is_private(self, name: str) -> bool:
        top = name.partition(".")[0]
        return top in self.modules and top not in self.external

    def visit_ImportFrom(self, node: ast.ImportFrom) -> ast.ImportFrom:
        name = node.module or ""
        if node.level:
            target = resolve_name("." * node.level + name, self.package)
            private = target == self.prefix or target.startswith(self.prefix + ".")
        elif self._is_private(name):
            target = node.module = f"{self.prefix}.{name}"
            private = True
        else:
            private = False
        if private:
            local = target.removeprefix(self.prefix).lstrip(".")
            self._require(local)
            for alias in node.names:
                self._require(f"{local}.{alias.name}" if local else alias.name)
        if node.module != "__future__" and not self.authored_stub:
            for alias in node.names:
                if alias.name != "*" and alias.asname is None:
                    alias.asname = alias.name
        return node

    def visit_Import(self, node: ast.Import) -> list[ast.stmt]:
        imports: list[ast.stmt] = []
        for alias in node.names:
            if not self._is_private(alias.name):
                # Unlike .py sources, stubs only reexport imports with an
                # explicit alias. Preserve the binding of dotted imports too.
                if alias.asname is None and "." not in alias.name and not self.authored_stub:
                    alias.asname = alias.name
                if alias.asname is None and not self.authored_stub:
                    top = alias.name.partition(".")[0]
                    imports.append(ast.Import(names=[ast.alias(name=top, asname=top)]))
                imports.append(ast.Import(names=[alias]))
                continue
            self._require(alias.name)
            top, dot, _ = alias.name.partition(".")
            if alias.asname or dot:
                imports.append(ast.Import(names=[ast.alias(name=f"{self.prefix}.{alias.name}", asname=alias.asname)]))
            if not alias.asname:
                imports.append(ast.ImportFrom(
                    module=self.prefix, names=[ast.alias(name=top, asname=None if self.authored_stub else top)], level=0,
                ))
        return imports


def _write_stub(path: Path, contents: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents, encoding="utf-8", newline="\n")


def _export_details(trees: dict[str, tuple[ast.Module, str]], module: str) -> dict[str, str]:
    """Classify statically known bindings without importing provider code."""
    definitions: dict[str, dict[str, tuple[str, str, str]]] = {}
    public: dict[str, set[str]] = {}
    for name, (tree, package) in trees.items():
        bindings: dict[str, tuple[str, str, str]] = {}
        visible: set[str] = set()
        explicit: set[str] | None = None

        def visit(body: list[ast.stmt]) -> None:
            nonlocal explicit
            for node in body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    bindings[node.name] = ("function", "", "")
                    visible.add(node.name)
                elif isinstance(node, ast.ClassDef):
                    bindings[node.name] = ("class", "", "")
                    visible.add(node.name)
                elif isinstance(node, ast.ImportFrom) and node.module != "__future__":
                    target = resolve_name("." * node.level + (node.module or ""), package) if node.level else node.module or ""
                    for alias in node.names:
                        if alias.name != "*":
                            bindings[alias.asname or alias.name] = ("import", target, alias.name)
                            if alias.asname is not None:
                                visible.add(alias.asname)
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        bindings[alias.asname or alias.name.partition(".")[0]] = ("unknown", "", "")
                        if alias.asname is not None:
                            visible.add(alias.asname)
                elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    for binding_target in targets:
                        if isinstance(binding_target, ast.Name):
                            bindings[binding_target.id] = ("value", "", "")
                            visible.add(binding_target.id)
                            if binding_target.id == "__all__":
                                try:
                                    exports = ast.literal_eval(node.value) if node.value is not None else None
                                except (ValueError, TypeError, SyntaxError):
                                    exports = None
                                if isinstance(exports, (list, tuple)) and all(isinstance(item, str) for item in exports):
                                    explicit = set(exports)
                elif isinstance(node, ast.If):
                    visit([*node.body, *node.orelse])
                elif isinstance(node, ast.Try):
                    visit([*node.body, *node.orelse, *node.finalbody, *(stmt for handler in node.handlers for stmt in handler.body)])

        visit(tree.body)
        definitions[name] = bindings
        public[name] = explicit if explicit is not None else {key for key in visible if not key.startswith("_")}

    def kind(name: str, member: str, seen: set[tuple[str, str]]) -> str:
        key = (name, member)
        if key in seen:
            return "unknown"
        category, target, imported = definitions.get(name, {}).get(member, ("unknown", "", ""))
        return kind(target, imported, seen | {key}) if category == "import" else category

    return {name: kind(module, name, set()) for name in sorted(public.get(module, set()))}


def _dynamic_exports(tree: ast.Module | None) -> bool:
    if tree is None:
        return False
    pending = list(tree.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "__getattr__":
            return True
        if isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names):
            return True
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and any(
            isinstance(target, ast.Name) and target.id == "__all__" for target in targets
        ):
            try:
                exports = ast.literal_eval(node.value) if node.value is not None else None
            except (ValueError, TypeError, SyntaxError):
                return True
            if not isinstance(exports, (list, tuple)) or not all(isinstance(item, str) for item in exports):
                return True
        if isinstance(node, ast.If):
            pending.extend([*node.body, *node.orelse])
        elif isinstance(node, ast.Try):
            pending.extend([*node.body, *node.orelse, *node.finalbody, *(part for handler in node.handlers for part in handler.body)])
    return False


def _stub_modules(manifest: Manifest, members: set[str]) -> dict[str, OwnedModule]:
    """Index declarations separately from executable manifest modules.

    A producer may compose an API contract with .pyi-only helper modules.
    They must be available to the checker without becoming runtime imports.
    """
    modules = dict(manifest.modules)
    for name, module in tuple(modules.items()):
        if module.file is not None:
            authored = module.file.removesuffix(".py") + ".pyi"
            if authored in members:
                modules[name] = OwnedModule(name, authored, module.package)
    for member in sorted(members, key=lambda item: (not item.endswith("/__init__.pyi"), item)):
        if not member.endswith(".pyi"):
            continue
        parts = member.removesuffix(".pyi").split("/")
        package = parts[-1] == "__init__"
        if package:
            parts.pop()
        if not parts or not all(part.isidentifier() and not iskeyword(part) for part in parts):
            continue
        name = ".".join(parts)
        parents = [".".join(parts[:index]) for index in range(1, len(parts))]
        if any(parent in modules and not modules[parent].package for parent in parents):
            continue
        existing = modules.get(name)
        if existing is None or (existing.package and existing.file is None and package):
            modules[name] = OwnedModule(name, member, package)
            for parent in parents:
                modules.setdefault(parent, OwnedModule(parent, None, True))
    return modules


def _write_remote(directory: Path, namespace: str, manifest: Manifest, source: ArchivedSources | LazyArchivedSources) -> dict[str, Any]:
    exposes = {tuple(path[2:].split("/")) if path != "." else (): module for path, module in manifest.exposes.items()}
    packages = {parts[:i] for parts in exposes for i in range(len(parts))} | {()}
    packages.update(parts for parts, module in exposes.items() if manifest.modules[module].package)
    for parts in exposes:
        _valid_parts(list(parts), f"Expose {'.'.join(parts)!r}")
    private = "_mf_sources"
    while any(parts and parts[0].casefold() == private for parts in exposes):
        private += "_"
    prefix = f"{namespace}.{private}"
    modules = _stub_modules(manifest, set(source.names()))
    transformer = _Imports(manifest, prefix, modules)
    root = directory / namespace
    _write_stub(root / private / "__init__.pyi", "")

    for parts in sorted(packages | exposes.keys()):
        path = root.joinpath(*parts)
        path = path / "__init__.pyi" if parts in packages else path.with_suffix(".pyi")
        exposed = exposes.get(parts)
        if exposed is None:
            _write_stub(path, "")
        else:
            _write_stub(path, f"from {prefix}.{exposed} import *\n")
            transformer._require(exposed)

    written: set[str] = set()
    trees: dict[str, tuple[ast.Module, str]] = {}
    while transformer.pending - written:
        name = min(transformer.pending - written)
        written.add(name)
        module = modules[name]
        source_parts = name.split(".")
        _valid_parts(source_parts, f"Source module {name!r}")
        path = root / private / Path(*source_parts)
        path = path / "__init__.pyi" if module.package else path.with_suffix(".pyi")
        stub = ""
        if module.file is not None:
            transformer.authored_stub = module.file.endswith(".pyi")
            text, origin = source.read(module.file)
            tree = ast.parse(text, filename=origin)
            tree.body = _declarations(tree.body, _typing_names(tree))
            exports = None if transformer.authored_stub else _implicit_exports(tree.body)
            if exports is not None:
                tree.body.append(ast.Assign(
                    targets=[ast.Name(id="__all__", ctx=ast.Store())],
                    value=ast.List(elts=[ast.Constant(value=name) for name in sorted(exports)], ctx=ast.Load()),
                ))
            package = name if module.package else name.rpartition(".")[0]
            transformer.package = f"{prefix}.{package}" if package else prefix
            transformed = ast.fix_missing_locations(transformer.visit(tree))
            trees[f"{prefix}.{name}"] = (transformed, transformer.package)
            stub = ast.unparse(transformed) + "\n"
        _write_stub(path, stub)
    return {
        expose: {
            "module": f"{prefix}.{module}", "exports": _export_details(trees, f"{prefix}.{module}"),
            "dynamic": _dynamic_exports(trees.get(f"{prefix}.{module}", (None, ""))[0]),
        }
        for expose, module in manifest.exposes.items()
    }


def _check_facade(path: Path, output: Path) -> None:
    _valid_parts([path.name], "Facade package")
    resolved, types_directory = path.resolve(), output.resolve()
    if resolved == types_directory or resolved in types_directory.parents or types_directory in resolved.parents:
        raise ValueError("The generated facade and types must use separate directories")
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        raise ValueError(f"{path} must be a generated facade directory")
    if not path.exists():
        return
    marker = path / FACADE_MARKER
    allowed = {FACADE_MARKER, "__init__.py", "__init__.pyi", "py.typed", "__pycache__"}
    if not marker.is_file() or marker.is_symlink() or marker.read_text(encoding="utf-8") != FACADE_VERSION:
        raise ValueError(f"{path} is not owned by federation types; choose a new facade directory")
    if any(item.name not in allowed or item.is_symlink() for item in path.iterdir()):
        raise ValueError(f"{path} contains non-generated files; preserve them before regenerating the facade")


def _publish(staged: list[tuple[Path, Path]]) -> None:
    moved: list[tuple[Path, Path, Path | None]] = []
    try:
        for stage, output in staged:
            displaced = stage.parent / "displaced" if output.exists() else None
            if displaced is not None:
                output.replace(displaced)
            try:
                stage.replace(output)
            except OSError:
                if displaced is not None:
                    displaced.replace(output)
                raise
            moved.append((stage, output, displaced))
    except OSError:
        for stage, output, displaced in reversed(moved):
            output.replace(stage)
            if displaced is not None:
                displaced.replace(output)
        raise


def generate_types(config: FederationConfig, overrides: dict[str, str], *, facade: str | Path | None = None) -> Path:
    origin = ModuleFederation({"name": config.name})
    output = config.root / ".federation" / "types"
    if output.is_symlink() or (output.exists() and not output.is_dir()):
        raise ValueError(f"{output} must be a generated types directory")
    facade_path = (config.root / facade).absolute() if facade is not None else None
    if facade_path is not None:
        _check_facade(facade_path, output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        directory = stack.enter_context(TemporaryDirectory(prefix=".types-", dir=output.parent))
        stage = Path(directory) / "output"
        stage.mkdir()
        records: list[dict[str, Any]] = []
        names: set[str] = set()
        for remote in config.resolved_remotes(overrides):
            namespace = remote.alias or remote.name
            _valid_parts([namespace], f"Remote {namespace!r}")
            if namespace.casefold() in names:
                raise ValueError(f"Duplicate remote import name {namespace!r}")
            if facade_path is not None and namespace.casefold() == facade_path.name.casefold():
                raise ValueError(f"Facade package {namespace!r} conflicts with a remote import name")
            names.add(namespace.casefold())
            manifest, source = load_sources(remote.entry, origin, get_remote_info(remote), validate_environment=False)
            with source.archive:
                details = _write_remote(stage, namespace, manifest, source)
            records.append({
                "name": remote.name, "namespace": namespace, "entry": remote.entry,
                "release_id": manifest.release_id, "version": manifest.version, "exposes": details,
            })
        if records:
            _write_stub(stage / CONTRACTS_FILE, json.dumps({"schema_version": 1, "host": config.name, "remotes": records}, indent=2) + "\n")
        staged = [(stage, output)]
        if facade_path is not None:
            facade_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = stack.enter_context(TemporaryDirectory(prefix=".facade-", dir=facade_path.parent))
            facade_stage = Path(temporary) / "output"
            facade_stage.mkdir()
            write_facade(facade_stage, records)
            staged.append((facade_stage, facade_path))
        # Providers may update the same consumer from separate dev processes.
        # Only publication is serialized; fetch/parse/generation stays outside
        # the lock. Sort both targets so overlapping outputs cannot deadlock.
        with ExitStack() as locks:
            for target in sorted({target.resolve() for _, target in staged}):
                locks.enter_context(_publication_lock(target))
            if facade_path is not None:
                _check_facade(facade_path, output)
            _publish(staged)
    return output

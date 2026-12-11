"""Generate type stubs from a remote's source archive."""

from __future__ import annotations

import ast
import re
import sys
from importlib.util import resolve_name
from keyword import iskeyword
from pathlib import Path
from tempfile import TemporaryDirectory

from .config import FederationConfig
from .container.manifest import Manifest
from .container.source import ArchivedSources, load_sources
from .runtime.core import ModuleFederation
from .runtime.module import get_remote_info

_RESERVED = re.compile(r"CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]", re.IGNORECASE)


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
    names = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in ("typing", "typing_extensions"):
            names.update((name.asname or name.name, name.name) for name in node.names if name.name in declarations)
        elif isinstance(node, ast.Import):
            for name in node.names:
                if name.name in ("typing", "typing_extensions"):
                    names.update((f"{name.asname or name.name}.{decl}", decl) for decl in declarations)
    return names


def _declarations(body: list[ast.stmt], typing_names: dict[str, str]) -> list[ast.stmt]:
    kept = _docstring(body)
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            node.body = [*_docstring(node.body), _ellipsis()]
            node.args.defaults = [ast.Constant(value=Ellipsis) for _ in node.args.defaults]
            node.args.kw_defaults = [None if value is None else ast.Constant(value=Ellipsis) for value in node.args.kw_defaults]
        elif isinstance(node, ast.ClassDef):
            node.body = _declarations(node.body, typing_names) or [_ellipsis()]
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
    def __init__(self, manifest: Manifest, prefix: str) -> None:
        self.manifest = manifest
        self.prefix = prefix
        self.external = {s.name for s in manifest.shared} | {
            name for r in manifest.remotes for name in (r.name, r.alias) if name is not None
        }
        self.package = prefix
        self.pending: set[str] = set()

    def _require(self, name: str) -> None:
        while name:
            if name in self.manifest.modules:
                self.pending.add(name)
            name = name.rpartition(".")[0]

    def _is_private(self, name: str) -> bool:
        top = name.partition(".")[0]
        return top in self.manifest.modules and top not in self.external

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
        if node.module != "__future__":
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
                if alias.asname is None and "." not in alias.name:
                    alias.asname = alias.name
                if alias.asname is None:
                    top = alias.name.partition(".")[0]
                    imports.append(ast.Import(names=[ast.alias(name=top, asname=top)]))
                imports.append(ast.Import(names=[alias]))
                continue
            self._require(alias.name)
            top, dot, _ = alias.name.partition(".")
            if alias.asname or dot:
                imports.append(ast.Import(names=[ast.alias(name=f"{self.prefix}.{alias.name}", asname=alias.asname)]))
            if not alias.asname:
                imports.append(ast.ImportFrom(module=self.prefix, names=[ast.alias(name=top, asname=top)], level=0))
        return imports


def _write_stub(path: Path, contents: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents, encoding="utf-8", newline="\n")


def _write_remote(directory: Path, namespace: str, manifest: Manifest, source: ArchivedSources) -> None:
    exposes = {tuple(path[2:].split("/")) if path != "." else (): module for path, module in manifest.exposes.items()}
    packages = {parts[:i] for parts in exposes for i in range(len(parts))} | {()}
    packages.update(parts for parts, module in exposes.items() if manifest.modules[module].package)
    for parts in exposes:
        _valid_parts(list(parts), f"Expose {'.'.join(parts)!r}")
    private = "_mf_sources"
    while any(parts and parts[0].casefold() == private for parts in exposes):
        private += "_"
    prefix = f"{namespace}.{private}"
    transformer = _Imports(manifest, prefix)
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
    while transformer.pending - written:
        name = min(transformer.pending - written)
        written.add(name)
        module = manifest.modules[name]
        source_parts = name.split(".")
        _valid_parts(source_parts, f"Source module {name!r}")
        path = root / private / Path(*source_parts)
        path = path / "__init__.pyi" if module.package else path.with_suffix(".pyi")
        stub = ""
        if module.file is not None:
            text, origin = source.read(module.file)
            tree = ast.parse(text, filename=origin)
            tree.body = _declarations(tree.body, _typing_names(tree))
            exports = _implicit_exports(tree.body)
            if exports is not None:
                tree.body.append(ast.Assign(
                    targets=[ast.Name(id="__all__", ctx=ast.Store())],
                    value=ast.List(elts=[ast.Constant(value=name) for name in sorted(exports)], ctx=ast.Load()),
                ))
            package = name if module.package else name.rpartition(".")[0]
            transformer.package = f"{prefix}.{package}" if package else prefix
            stub = ast.unparse(ast.fix_missing_locations(transformer.visit(tree))) + "\n"
        _write_stub(path, stub)


def generate_types(config: FederationConfig, overrides: dict[str, str]) -> Path:
    origin = ModuleFederation({"name": config.name})
    output = config.root / ".federation" / "types"
    if output.is_symlink() or (output.exists() and not output.is_dir()):
        raise ValueError(f"{output} must be a generated types directory")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".types-", dir=output.parent) as directory:
        stage = Path(directory) / "output"
        stage.mkdir()
        names: set[str] = set()
        for remote in config.resolved_remotes(overrides):
            namespace = remote.alias or remote.name
            _valid_parts([namespace], f"Remote {namespace!r}")
            if namespace.casefold() in names:
                raise ValueError(f"Duplicate remote import name {namespace!r}")
            names.add(namespace.casefold())
            manifest, source = load_sources(remote.entry, origin, get_remote_info(remote))
            with source.archive:
                _write_remote(stage, namespace, manifest, source)
        if output.exists():
            displaced = Path(directory) / "displaced"
            output.replace(displaced)
            try:
                stage.replace(output)
            except OSError:
                displaced.replace(output)
                raise
        else:
            stage.replace(output)
    return output

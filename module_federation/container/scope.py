"""A container's import scope: the Python counterpart of ``__webpack_require__``.

Every module a container executes gets this scope's ``__import__`` through its
``__builtins__``, so ``import x`` inside remote code resolves per container,
including imports in functions, threads and coroutines that run later. Each
module is also a real module named ``__mf__.<container>.<module>`` in
``sys.modules``, found by a ``sys.meta_path`` finder, so pickle, typing
introspection and ``importlib.import_module`` of those names work. Host entries
in ``sys.modules`` are never replaced.

Resolution of the top-level name of an absolute import:

1. a remote name or alias on the container's instance: ``load_remote``
2. a package in the container's shared config: consume-shared
3. a module the container owns (manifest ``python.modules``)
4. otherwise the real import system

Relative imports resolve against ``__package__`` and stay inside the container.
"""

from __future__ import annotations

import builtins
import importlib
import importlib.abc
import importlib.util
import linecache
import re
import sys
from collections.abc import Callable
from importlib.machinery import ModuleSpec
from itertools import count
from types import ModuleType
from typing import Any

from ..runtime.core import ModuleFederation
from ..runtime.global_state import federation_lock
from .manifest import OwnedModule

ROOT = "__mf__"

_scopes: dict[str, ContainerScope] = {}
_prefix_serial = count(1)


class _Require(importlib.abc.Loader):
    def __init__(self, scope: ContainerScope, local: str) -> None:
        self.scope, self.local = scope, local

    def create_module(self, spec: ModuleSpec) -> ModuleType:
        return self.scope.require(self.local)

    def exec_module(self, module: ModuleType) -> None:
        return None


class _Finder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname: str, path: Any = None, target: Any = None) -> ModuleSpec | None:
        if not fullname.startswith(ROOT + "."):
            return None
        parts = fullname.split(".")
        scope = _scopes.get(".".join(parts[:2]))
        local = ".".join(parts[2:])
        if scope is None or local not in scope.owned:
            return None
        return ModuleSpec(fullname, _Require(scope, local), is_package=scope.owned[local].package)


_FINDER = _Finder()


def _install_root() -> None:
    if ROOT not in sys.modules:
        root = ModuleType(ROOT)
        root.__path__ = []
        root.__package__ = ROOT
        sys.modules[ROOT] = root
    if _FINDER not in sys.meta_path:
        sys.meta_path.insert(0, _FINDER)


def _allocate_prefix(name: str) -> str:
    ident = re.sub(r"\W", "_", name, flags=re.ASCII) or "container"
    if ident[0].isdigit():
        ident = f"_{ident}"
    return f"{ROOT}.{ident}_{next(_prefix_serial)}"


class RemoteNamespace(ModuleType):
    """``import catalog`` inside a container: attributes load ``catalog/<attr>``."""

    def __init__(self, scope: ContainerScope, request: str, fullname: str) -> None:
        super().__init__(fullname)
        self.__dict__["_mf_scope"] = scope
        self.__dict__["_mf_request"] = request

    def __getattr__(self, attr: str) -> Any:
        if attr.startswith("__"):
            raise AttributeError(attr)
        with federation_lock:
            self._mf_scope._check_live()
            value = self._mf_scope.instance.load_remote(f"{self._mf_request}/{attr}")
            self.__dict__[attr] = value
            return value


class ContainerScope:
    def __init__(
        self,
        name: str,
        owned: dict[str, OwnedModule],
        read: Callable[[str], tuple[str, str]],
        instance: ModuleFederation,
        shared_names: set[str],
        consume: Callable[[str], ModuleType],
    ) -> None:
        self.prefix = _allocate_prefix(name)
        self.owned = owned
        self.instance = instance
        self.shared_names = shared_names
        self._read = read
        self._consume = consume
        self.modules: dict[str, ModuleType] = {}
        self._released = False
        self._source_lines: dict[str, tuple[int, None, list[str], str]] = {}
        self._remote_namespaces: dict[str, RemoteNamespace] = {}
        self.builtins = dict(vars(builtins))
        self.builtins["__import__"] = self._import
        self.root = ModuleType(self.prefix)
        self.root.__path__ = []
        self.root.__package__ = self.prefix
        with federation_lock:
            _install_root()
            sys.modules[self.prefix] = self.root
            setattr(sys.modules[ROOT], self.prefix.rpartition(".")[2], self.root)
            _scopes[self.prefix] = self

    def require(self, local: str) -> ModuleType:
        """Executes an owned module once (the ``__webpack_require__(id)`` of this container)."""
        with federation_lock:
            self._check_live()
            module = self.modules.get(local)
            if module is not None:
                return module
            record = self.owned.get(local)
            fullname = f"{self.prefix}.{local}"
            if record is None:
                raise ModuleNotFoundError(f"No module named {fullname!r}", name=fullname)
            parent_local, _, leaf = local.rpartition(".")
            parent = self.require(parent_local) if parent_local else self.root
            if local in self.modules:
                return self.modules[local]
            source, origin = self._read(record.file) if record.file is not None else ("", None)
            spec = ModuleSpec(fullname, _Require(self, local), origin=origin, is_package=record.package)
            spec.has_location = origin is not None
            module = ModuleType(fullname)
            module.__spec__ = spec
            module.__loader__ = spec.loader
            module.__file__ = origin
            module.__package__ = fullname if record.package else fullname.rpartition(".")[0]
            if record.package:
                module.__path__ = []
                spec.submodule_search_locations = []
            module.__builtins__ = self.builtins
            self.modules[local] = module
            sys.modules[fullname] = module
            try:
                if origin is not None:
                    lines = len(source), None, source.splitlines(True), origin
                    self._source_lines[origin] = linecache.cache[origin] = lines
                    exec(compile(source, origin, "exec", dont_inherit=True), module.__dict__)  # noqa: S102 - remote code runs with full trust, as in JS MF
            except BaseException:
                del self.modules[local]
                sys.modules.pop(fullname, None)
                raise
            setattr(parent, leaf, module)
            return module

    def dispose(self) -> None:
        """Purges this container's ``__mf__`` modules; the prefix is never reused."""
        with federation_lock:
            self._released = True
            self.modules.clear()
            _scopes.pop(self.prefix, None)
            root = sys.modules.get(ROOT)
            name = self.prefix.rpartition(".")[2]
            if root is not None and vars(root).get(name) is self.root:
                delattr(root, name)
            for name in list(sys.modules):
                if name == self.prefix or name.startswith(self.prefix + "."):
                    sys.modules.pop(name, None)
            for origin, lines in self._source_lines.items():
                if linecache.cache.get(origin) is lines:
                    replacement = next(
                        (scope._source_lines[origin] for scope in _scopes.values() if origin in scope._source_lines),
                        None,
                    )
                    if replacement is None:
                        linecache.cache.pop(origin, None)
                    else:
                        linecache.cache[origin] = replacement
            self._source_lines.clear()

    def _check_live(self) -> None:
        if self._released:
            raise ImportError(f"Federation import scope {self.prefix!r} has been released")

    def _import(self, name: str, globals: Any = None, locals: Any = None, fromlist: Any = (), level: int = 0) -> Any:
        self._check_live()
        globals = globals or {}
        if level > 0:
            package = globals.get("__package__") or ""
            absolute = importlib.util.resolve_name("." * level + name, package)
            if absolute == self.prefix:
                return self._from_local("", fromlist)
            if absolute.startswith(self.prefix + "."):
                local = absolute[len(self.prefix) + 1 :]
                return self._from_local(local, fromlist) if fromlist else self.require(local)
            return builtins.__import__(name, globals, locals, fromlist, level)

        top, _, rest = name.partition(".")
        if self._is_remote(top):
            return self._import_remote(top, rest, fromlist)
        if top in self.shared_names and not self._inside_provider(globals, top):
            return self._import_shared(top, rest, fromlist)
        if top in self.owned:
            self.require(name)
            return self._from_local(name, fromlist) if fromlist else self.require(top)
        return builtins.__import__(name, globals, locals, fromlist, level)

    def _inside_provider(self, globals: Any, top: str) -> bool:
        """A bundled package importing itself by absolute name stays on its own copy."""
        importer = globals.get("__name__", "")
        if not importer.startswith(self.prefix + "."):
            return False
        return importer[len(self.prefix) + 1 :].partition(".")[0] == top and top in self.owned

    def _from_local(self, local: str, fromlist: Any) -> ModuleType:
        module = self.root if local == "" else self.require(local)
        names = list(fromlist or ())
        if "*" in names:
            names = [n for n in getattr(module, "__all__", ()) if isinstance(n, str)]
        for attr in names:
            sub = f"{local}.{attr}" if local else attr
            if not hasattr(module, attr) and sub in self.owned:
                self.require(sub)
        return module

    def _is_remote(self, top: str) -> bool:
        return any(top in (r.name, r.alias) for r in self.instance.options.remotes)

    def _import_remote(self, top: str, rest: str, fromlist: Any) -> Any:
        with federation_lock:
            self._check_live()
            namespace = self._remote_namespaces.get(top)
            if namespace is None:
                namespace = RemoteNamespace(self, top, f"{self.prefix}.__remotes__.{top}")
                self._remote_namespaces[top] = namespace
            if not rest:
                return namespace
            module = self.instance.load_remote(f"{top}/{rest.replace('.', '/')}")
            if fromlist:
                return module
            parent = namespace
            request = top
            parts = rest.split(".")
            for part in parts[:-1]:
                request = f"{request}/{part}"
                child = vars(parent).get(part)
                if not isinstance(child, ModuleType):
                    child = RemoteNamespace(self, request, f"{parent.__name__}.{part}")
                    vars(parent)[part] = child
                parent = child
            vars(parent)[parts[-1]] = module
            return namespace

    def _import_shared(self, top: str, rest: str, fromlist: Any) -> Any:
        top_module = self._consume(top)
        module = importlib.import_module(f"{top_module.__name__}.{rest}") if rest else top_module
        if not fromlist:
            return top_module
        for attr in fromlist:
            if attr != "*" and not hasattr(module, attr):
                try:
                    importlib.import_module(f"{module.__name__}.{attr}")
                except ModuleNotFoundError:
                    pass
        return module

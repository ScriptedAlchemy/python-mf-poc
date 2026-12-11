"""A container's import scope: the Python counterpart of ``__webpack_require__``.

Every module a container owns is a real module named
``__mf__.<container>.<module>``. A ``sys.meta_path`` finder returns its spec
and the import system executes it: Python inserts it in ``sys.modules``, holds
the per-module lock while it runs, makes other threads wait for it, binds it on
its parent and removes it again if it fails. So pickle, typing introspection
and ``importlib.import_module`` of those names work, and host entries in
``sys.modules`` are never replaced.

Before a module runs, the loader gives it this scope's ``__import__`` through
its ``__builtins__``, so ``import x`` inside remote code resolves per
container, including imports in functions, threads and coroutines that run
later. ``import importlib`` gives remote code a per-container ``importlib``
whose ``import_module`` resolves the same way.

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
from collections.abc import Callable, Collection, Iterable
from importlib.machinery import ModuleSpec
from itertools import count
from types import ModuleType
from typing import Any

from ..runtime.core import ModuleFederation
from ..runtime.global_state import federation_lock
from ..runtime.payloads import ImportKind, ResolveImportPayload
from .manifest import OwnedModule
from .resources import ArchiveReader, ContainerMetadata, ContainerResources, ResourceSource

ROOT = "__mf__"

_scopes: dict[str, ContainerScope] = {}
_prefix_serial = count(1)


class _Loader(importlib.abc.Loader):
    """Reads an owned module's source and runs it with the container's ``__import__``."""

    def __init__(self, scope: ContainerScope, record: OwnedModule) -> None:
        self.scope, self.record = scope, record

    def get_resource_reader(self, fullname: str) -> ArchiveReader | None:
        if not self.record.package or self.scope.resources is None:
            return None
        path = self.record.file.rpartition("/")[0] if self.record.file else self.record.name.replace(".", "/")
        return ArchiveReader(self.scope.resources, path, self.scope._check_live)

    def exec_module(self, module: ModuleType) -> None:
        scope, file = self.scope, self.record.file
        module.__dict__["__builtins__"] = scope.builtins
        if file is None:
            return
        source, origin = scope._read(file)
        module.__file__ = module.__spec__.origin = origin
        module.__spec__.has_location = True
        lines = len(source), None, source.splitlines(True), origin
        with federation_lock:
            scope._check_live()
            scope._source_lines[origin] = linecache.cache[origin] = lines
        exec(compile(source, origin, "exec", dont_inherit=True), module.__dict__)  # noqa: S102 - remote code runs with full trust, as in JS MF
        scope._check_live()


class _Finder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname: str, path: Any = None, target: Any = None) -> ModuleSpec | None:
        if not fullname.startswith(ROOT + "."):
            return None
        parts = fullname.split(".")
        scope = _scopes.get(".".join(parts[:2]))
        record = scope.owned.get(".".join(parts[2:])) if scope is not None else None
        if record is None:
            return None
        return ModuleSpec(fullname, _Loader(scope, record), is_package=record.package)


_FINDER = _Finder()


def _install_root() -> None:
    if ROOT not in sys.modules:
        root = ModuleType(ROOT)
        root.__path__ = []
        root.__package__ = ROOT
        sys.modules[ROOT] = root
    if _FINDER not in sys.meta_path:
        sys.meta_path.insert(0, _FINDER)


def is_initializing(module: Any) -> bool:
    """Whether the import system is still executing ``module``, here or on another thread."""
    return getattr(getattr(module, "__spec__", None), "_initializing", False)


def _allocate_prefix(name: str) -> str:
    ident = re.sub(r"\W", "_", name, flags=re.ASCII) or "container"
    if ident[0].isdigit():
        ident = f"_{ident}"
    return f"{ROOT}.{ident}_{next(_prefix_serial)}"


class RemoteNamespace(ModuleType):
    """``import catalog`` inside a container: attributes load ``catalog/<attr>``."""

    def __init__(self, scope: ContainerScope, request: str, fullname: str, registration: object | None) -> None:
        super().__init__(fullname)
        self.__dict__["_mf_scope"] = scope
        self.__dict__["_mf_request"] = request
        self.__dict__["_mf_registration"] = registration

    def __getattr__(self, attr: str) -> Any:
        if attr.startswith("__"):
            raise AttributeError(attr)
        self._mf_scope._check_live()
        value = self._mf_scope.instance.load_remote(f"{self._mf_request}/{attr}")
        self.__dict__[attr] = value
        return value


class ContainerImportlib(ModuleType):
    """``import importlib`` inside a container.

    ``import_module`` and ``__import__`` resolve a name the way an ``import``
    statement in the calling module does. Everything else is the real
    ``importlib``, submodules included.
    """

    def __init__(self, scope: ContainerScope) -> None:
        super().__init__("importlib", importlib.__doc__)
        for attr in ("__package__", "__loader__", "__spec__"):
            self.__dict__[attr] = getattr(importlib, attr)
        self.__dict__["_mf_scope"] = scope
        self.__dict__["__import__"] = scope._import
        self.__dict__["resources"] = ContainerResources(scope)
        if scope.resources is not None:
            self.__dict__["metadata"] = ContainerMetadata(scope, scope.resources)

    def __getattr__(self, attr: str) -> Any:
        return getattr(importlib, attr)

    def import_module(self, name: str, package: str | None = None) -> ModuleType:
        scope = self._mf_scope
        if not name.startswith("."):
            importer = sys._getframe(1).f_globals.get("__name__", "")
            # A fromlist makes __import__ return the named module instead of its top-level package.
            return scope._import(name, {"__name__": importer}, None, ("__name__",))
        if not package:
            raise TypeError(f"the 'package' argument is required to perform a relative import for {name!r}")
        absolute = importlib.util.resolve_name(name, package)
        if absolute.startswith(scope._inside):
            return scope.require(absolute[len(scope._inside) :])
        return importlib.import_module(absolute)


class ContainerScope:
    def __init__(
        self,
        name: str,
        owned: dict[str, OwnedModule],
        read: Callable[[str], tuple[str, str]],
        instance: ModuleFederation,
        shared_names: Collection[str],
        consume: Callable[[str], ModuleType],
        *,
        resources: ResourceSource | None = None,
    ) -> None:
        self.prefix = _allocate_prefix(name)
        self.owned = owned
        self.instance = instance
        self.shared_names = shared_names
        self._read = read
        self._consume = consume
        self.resources = resources
        self._inside = self.prefix + "."
        # Owned modules that finished executing, so a repeated import skips the import system.
        self._ready: dict[str, ModuleType] = {}
        self._released = False
        self._source_lines: dict[str, tuple[int, None, list[str], str]] = {}
        self._remote_namespaces: dict[str, RemoteNamespace] = {}
        self.builtins = dict(vars(builtins))
        self._import = self._import_default
        self.importlib = ContainerImportlib(self)
        self._resolve_import = instance.loader_hook.lifecycle.resolve_import
        self._resolve_import.bind(self._set_import_hook)
        self.root = ModuleType(self.prefix)
        self.root.__path__ = []
        self.root.__package__ = self.prefix
        with federation_lock:
            _install_root()
            sys.modules[self.prefix] = self.root
            setattr(sys.modules[ROOT], self.prefix.rpartition(".")[2], self.root)
            _scopes[self.prefix] = self

    def require(self, local: str) -> ModuleType:
        """Imports an owned module (the ``__webpack_require__(id)`` of this container).

        The import system runs it once. A thread that asks while another thread
        is running it waits for that run, and a module that imports itself
        through a cycle gets the partly initialized module, as with any import.
        """
        self._check_live()
        module = self._ready.get(local)
        if module is None:
            module = importlib.import_module(self._inside + local)
            if not is_initializing(module):
                self._ready[local] = module
        return module

    def dispose(self) -> None:
        """Purges this container's ``__mf__`` modules; the prefix is never reused."""
        with federation_lock:
            self._released = True
            self._ready.clear()
            _scopes.pop(self.prefix, None)
            root = sys.modules.get(ROOT)
            name = self.prefix.rpartition(".")[2]
            if root is not None and vars(root).get(name) is self.root:
                delattr(root, name)
            for name in list(sys.modules):
                if name == self.prefix or name.startswith(self._inside):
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

    def _set_import_hook(self, active: bool) -> None:
        self._import = self._import_with_plugins if active else self._import_default
        self.builtins["__import__"] = self._import
        self.importlib.__dict__["__import__"] = self._import

    def _import_with_plugins(self, name: str, globals: Any = None, locals: Any = None, fromlist: Any = (), level: int = 0) -> Any:
        if level == 0:
            self._check_live()
            globals = globals or {}
            top = name.partition(".")[0]
            kind: ImportKind = "external"
            if self._is_remote(top):
                kind = "remote"
            elif top in self.shared_names and not self._inside_provider(globals, top):
                kind = "shared"
            elif top in self.owned:
                kind = "owned"
            payload = ResolveImportPayload(name=name, importer=globals.get("__name__", ""), kind=kind, origin=self.instance)
            name = self._resolve_import.emit(payload)["name"]
        return self._import_default(name, globals, locals, fromlist, level)

    def _import_default(self, name: str, globals: Any = None, locals: Any = None, fromlist: Any = (), level: int = 0) -> Any:
        self._check_live()
        globals = globals or {}
        if level > 0:
            package = globals.get("__package__") or ""
            absolute = importlib.util.resolve_name("." * level + name, package)
            if absolute == self.prefix:
                return self._from_local("", fromlist)
            if absolute.startswith(self._inside):
                local = absolute[len(self._inside) :]
                return self._from_local(local, fromlist) if fromlist else self.require(local)
            return builtins.__import__(name, globals, locals, fromlist, level)

        top, _, rest = name.partition(".")
        if self._is_remote(top):
            return self._import_remote(top, rest, fromlist)
        if top in self.shared_names and not self._inside_provider(globals, top):
            return self._import_shared(top, rest, fromlist)
        if top in self.owned:
            if fromlist:
                return self._from_local(name, fromlist)
            module = self.require(name)
            return self.require(top) if rest else module
        if name in ("importlib.resources", "importlib.metadata") and fromlist:
            return getattr(self.importlib, name.partition(".")[2])
        module = builtins.__import__(name, globals, locals, fromlist, level)
        return self.importlib if module is importlib else module

    def _inside_provider(self, globals: Any, top: str) -> bool:
        """A bundled package importing itself by absolute name stays on its own copy."""
        importer = globals.get("__name__", "")
        if not importer.startswith(self._inside):
            return False
        return importer[len(self._inside) :].partition(".")[0] == top and top in self.owned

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
        for remote in self.instance.options.remotes:
            if top == remote.name or top == remote.alias:
                return True
        return False

    def _import_remote(self, top: str, rest: str, fromlist: Any) -> Any:
        handler = self.instance.remote_handler
        while True:
            registration = handler._get_registration(top)
            module = self.instance.load_remote(f"{top}/{rest.replace('.', '/')}") if rest else None
            with federation_lock:
                # A force registration can finish while the expose is loading.
                if registration is not handler._get_registration(top):
                    continue
                if rest and fromlist:
                    return module
                namespace = self._remote_namespaces.get(top)
                if namespace is None or namespace._mf_registration is not registration:
                    namespace = self._remote_namespaces[top] = RemoteNamespace(
                        self, top, f"{self._inside}__remotes__.{top}", registration,
                    )
                if not rest:
                    return namespace
                parent: ModuleType = namespace
                request = top
                parts = rest.split(".")
                for part in parts[:-1]:
                    request = f"{request}/{part}"
                    child = vars(parent).get(part)
                    if not isinstance(child, ModuleType):
                        child = RemoteNamespace(self, request, f"{parent.__name__}.{part}", registration)
                        vars(parent)[part] = child
                    parent = child
                vars(parent)[parts[-1]] = module
                return namespace

    def _import_shared(self, top: str, rest: str, fromlist: Any) -> Any:
        top_module = self._consume(top)
        module = importlib.import_module(f"{top_module.__name__}.{rest}") if rest else top_module
        if not fromlist:
            return top_module
        return _shared_fromlist(module, fromlist)


def _shared_fromlist(module: ModuleType, fromlist: Iterable[str], *, recursive: bool = False) -> ModuleType:
    """Load package children without hiding an error raised inside a child."""
    for attr in fromlist:
        if not isinstance(attr, str):
            raise TypeError(f"Item in from list must be str, not {type(attr).__name__}")
        if attr == "*":
            if not recursive and hasattr(module, "__all__"):
                _shared_fromlist(module, module.__all__, recursive=True)
        elif not hasattr(module, attr):
            name = f"{module.__name__}.{attr}"
            try:
                importlib.import_module(name)
            except ModuleNotFoundError as exc:
                # Python allows a missing attribute to reach IMPORT_FROM, which
                # reports "cannot import name". A child's missing dependency or
                # a deliberate sys.modules[name] = None must retain its error.
                if exc.name != name or sys.modules.get(name, ...) is None:
                    raise
    return module

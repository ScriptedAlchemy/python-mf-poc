"""Context-scoped import shadowing per container (contextvars + MetaPathFinder)."""

from __future__ import annotations

import contextlib
import contextvars
import sys
from importlib.machinery import ModuleSpec
from types import ModuleType
from typing import Any, Iterator

from .loader import ExistingModuleLoader

_active_container: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "python_federation_active_container", default=None
)

# container_id -> { module_name -> ModuleType }
_container_modules: dict[str, dict[str, ModuleType]] = {}

HOST_ID = "__host__"


def get_active_container() -> str | None:
    return _active_container.get()


def get_namespace(container_id: str) -> dict[str, ModuleType]:
    return _container_modules.setdefault(container_id, {})


@contextlib.contextmanager
def container_context(container_id: str) -> Iterator[None]:
    """Run with imports resolving from *container_id*'s private namespace.

    Names present in the container namespace are temporarily removed from
    ``sys.modules`` so the meta path finder wins over a prior global bind.
    """
    token = _active_container.set(container_id)
    ns = get_namespace(container_id)
    stashed: dict[str, ModuleType] = {}
    for name in list(ns):
        if name in sys.modules:
            stashed[name] = sys.modules.pop(name)
    try:
        yield
    finally:
        for name in list(ns):
            # do not leak container binds into the global module table
            if name in sys.modules and sys.modules[name] is ns.get(name):
                del sys.modules[name]
        sys.modules.update(stashed)
        _active_container.reset(token)


def put_module(container_id: str, name: str, module: ModuleType) -> None:
    get_namespace(container_id)[name] = module


def get_module(container_id: str, name: str) -> ModuleType | None:
    return get_namespace(container_id).get(name)


class ContainerShadowFinder:
    """While a container is active, ``import X`` resolves to that container's X."""

    def find_spec(self, fullname: str, path: Any = None, target: Any = None):  # noqa: ANN401
        cid = _active_container.get()
        if cid is None:
            return None
        mod = (_container_modules.get(cid) or {}).get(fullname)
        if mod is None:
            return None
        return ModuleSpec(
            fullname,
            ExistingModuleLoader(mod),
            is_package=hasattr(mod, "__path__"),
        )


_finder_installed = False


def ensure_shadow_finder() -> None:
    global _finder_installed
    if _finder_installed:
        return
    sys.meta_path.insert(0, ContainerShadowFinder())
    _finder_installed = True

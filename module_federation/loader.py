"""URL / source loaders via importlib (ModuleSpec + module_from_spec)."""

from __future__ import annotations

import importlib.util
import logging
import urllib.error
import urllib.request
from importlib.abc import Loader
from importlib.machinery import ModuleSpec
from types import ModuleType
from typing import Any

log = logging.getLogger("module_federation.loader")


class ExistingModuleLoader(Loader):
    """Loader that returns an already-constructed module object."""

    def __init__(self, module: ModuleType) -> None:
        self._module = module

    def create_module(self, spec: ModuleSpec) -> ModuleType:
        return self._module

    def exec_module(self, module: ModuleType) -> None:
        return


class SourceLoader(Loader):
    """Execute Python source text into a module."""

    def __init__(self, source: str, origin: str) -> None:
        self._source = source
        self._origin = origin

    def create_module(self, spec: ModuleSpec) -> ModuleType | None:
        return None  # default module creation

    def exec_module(self, module: ModuleType) -> None:
        code = compile(self._source, self._origin, "exec", dont_inherit=True)
        exec(code, module.__dict__)  # noqa: S102 — intentional remote source exec for PoC


def fetch_text(url: str, timeout: float = 10.0) -> str:
    req = urllib.request.Request(url, headers={"Accept": "text/plain,*/*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            return resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        raise ImportError(f"failed to fetch {url}: HTTP {e.code}") from e
    except urllib.error.URLError as e:
        raise ImportError(f"failed to fetch {url}: {e.reason}") from e


def load_module_from_source(
    name: str,
    source: str,
    *,
    origin: str,
    package: bool = False,
) -> ModuleType:
    loader = SourceLoader(source, origin)
    spec = ModuleSpec(name, loader, origin=origin, is_package=package)
    if package:
        spec.submodule_search_locations = []
    module = importlib.util.module_from_spec(spec)
    # Do NOT insert into sys.modules globally — containers keep private namespaces.
    # Callers may opt-in to sys.modules for host-side shared singletons.
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def load_module_from_url(
    name: str,
    url: str,
    *,
    package: bool = False,
) -> ModuleType:
    log.info("fetching module %s from %s", name, url)
    source = fetch_text(url)
    return load_module_from_source(name, source, origin=url, package=package)


def load_module_from_path(
    name: str,
    path: str,
    *,
    package: bool = False,
) -> ModuleType:
    with open(path, encoding="utf-8") as f:
        source = f.read()
    return load_module_from_source(name, source, origin=path, package=package)

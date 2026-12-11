"""Module Federation for Python: a port of @module-federation/runtime-core.

The functions here mirror ``@module-federation/runtime``: ``init`` or
``create_instance`` make an instance, and the module-level helpers act on the
instance ``init`` returned. Instances made here load ``type="manifest"``
remotes (mf-manifest.json) as Python containers.
"""

from __future__ import annotations

import time
from importlib import metadata
from typing import Any

from .container import ArtifactCache, Container, ManifestLoader, load_container, manifest_plugin
from .container.container import _manifest_plugins
from .runtime.core import ModuleFederation
from .runtime.errors import RUNTIME_009, FederationError, coded_error
from .runtime.global_state import FEDERATION, register_global_plugins, set_global_federation_instance
from .runtime.plugin import FederationRuntimePlugin, instantiate_plugin
from .runtime.semver import satisfy
from .runtime.types import (
    LoadShareExtraOptions,
    PreloadRemoteArgs,
    Remote,
    ShareArgs,
    Shared,
    ShareConfig,
    UserOptions,
    UserOptionsInput,
    as_user_options,
)

__version__ = "0.3.0"

_instance: ModuleFederation | None = None


def create_instance(options: UserOptionsInput) -> ModuleFederation:
    """Create an independent manifest-capable host; call its instance methods.

    Use ``init`` to initialize the module-level helpers instead. The caller's
    options record is not filled with generated IDs or built-in plugins.
    """
    options = as_user_options(options)
    if options.id is None:
        options.id = f"{options.name}@{options.version or int(time.time() * 1000)}"
    options.plugins = _manifest_plugins(options.plugins)
    instance = ModuleFederation(options)
    set_global_federation_instance(instance)
    return instance


def _find_instance(name: str, version: str | None) -> ModuleFederation | None:
    for instance in FEDERATION.instances:
        if instance.options.name == name and (
            (not instance.options.version and not version) or (version and instance.options.version == version)
        ):
            return instance
    return None


def init(options: UserOptionsInput) -> ModuleFederation:
    """Returns the instance with this name (merging ``options`` into it) or creates one."""
    global _instance
    options = as_user_options(options)
    existing = _find_instance(options.name, options.version)
    if options.id is None:
        options.id = ""
    if existing is None:
        _instance = create_instance(options)
        return _instance
    existing.init_options(options)
    if _instance is None:
        _instance = existing
    return existing


def _current() -> ModuleFederation:
    if _instance is None:
        coded_error(RUNTIME_009)
    return _instance


def get_instance() -> ModuleFederation | None:
    return _instance


def load_remote(id: str, load_factory: bool = True, from_: str = "runtime") -> Any:
    return _current().load_remote(id, load_factory=load_factory, from_=from_)


async def aload_remote(id: str, load_factory: bool = True, from_: str = "runtime") -> Any:
    return await _current().aload_remote(id, load_factory=load_factory, from_=from_)


def load_share(pkg_name: str, extra_options: LoadShareExtraOptions | None = None) -> Any:
    return _current().load_share(pkg_name, extra_options)


async def aload_share(pkg_name: str, extra_options: LoadShareExtraOptions | None = None) -> Any:
    return await _current().aload_share(pkg_name, extra_options)


def preload_remote(preload_options: list[PreloadRemoteArgs | str]) -> None:
    _current().preload_remote(preload_options)


def register_remotes(remotes: list[Remote | dict[str, Any]], force: bool = False) -> None:
    _current().register_remotes([r if isinstance(r, Remote) else Remote(**r) for r in remotes], force=force)


def discover_plugins() -> list[Any]:
    """Load explicitly installed plugin objects or factories."""
    return [instantiate_plugin(entry.load()) for entry in metadata.entry_points(group="module_federation.plugins")]


def register_plugins(plugins: list[Any]) -> None:
    _current().register_plugins(plugins)


def register_shared(shared: dict[str, Any]) -> None:
    _current().register_shared(shared)


__all__ = [
    "ArtifactCache",
    "Container",
    "FederationError",
    "FederationRuntimePlugin",
    "LoadShareExtraOptions",
    "ManifestLoader",
    "ModuleFederation",
    "PreloadRemoteArgs",
    "Remote",
    "ShareArgs",
    "ShareConfig",
    "Shared",
    "UserOptions",
    "aload_remote",
    "aload_share",
    "create_instance",
    "discover_plugins",
    "get_instance",
    "init",
    "load_container",
    "load_remote",
    "load_share",
    "manifest_plugin",
    "preload_remote",
    "register_global_plugins",
    "register_plugins",
    "register_remotes",
    "register_shared",
    "satisfy",
]

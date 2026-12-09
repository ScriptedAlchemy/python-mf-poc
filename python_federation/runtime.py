"""Host API: ``Federation.load()`` then ``get`` / ``shared`` — one call surface."""

from __future__ import annotations

import importlib
import logging
from pathlib import Path
from types import ModuleType
from typing import Any

from . import shadow
from .config import FederationConfig, load_config, resolve_module_file
from .container import RemoteContainer
from .discovery import discover_via_entry_points
from .loader import load_module_from_path
from .share_scope import create_share_scope, register_shared, resolve_shared

log = logging.getLogger("python_federation.runtime")


class Federation:
    """Config-driven host. Remotes stay plain Python; this owns init/get."""

    def __init__(self, config: FederationConfig) -> None:
        self.config = config
        self.scope = create_share_scope()
        self._containers: dict[str, RemoteContainer] = {}
        shadow.ensure_shadow_finder()
        self._register_local_shared()

    @classmethod
    def load(cls, path: str | Path | None = None) -> Federation:
        return cls(load_config(path))

    from_pyproject = load

    def _load_local_module(self, name: str, module_path: str) -> ModuleType:
        try:
            mod = importlib.import_module(module_path)
        except ImportError:
            file_path = resolve_module_file(self.config.root, module_path)
            with shadow.container_context(shadow.HOST_ID):
                mod = load_module_from_path(name, str(file_path))
        shadow.put_module(shadow.HOST_ID, name, mod)
        return mod

    def _register_local_shared(self) -> None:
        for name, spec in self.config.shared.items():
            module_path = spec.module or name

            def make_get(n: str = name, mp: str = module_path) -> Any:
                def _get() -> ModuleType:
                    return self._load_local_module(n, mp)

                return _get

            register_shared(
                self.scope,
                name,
                spec.version,
                get=make_get(),
                from_id=self.config.name,
                singleton=spec.singleton,
                required_version=spec.required_version,
            )
            if spec.eager:
                resolve_shared(
                    self.scope,
                    name,
                    required_version=spec.required_version,
                    singleton=spec.singleton,
                )
                log.info("eager shared %s@%s from %s", name, spec.version, self.config.name)

    def remotes(self) -> dict[str, str]:
        """Remotes from config, overlaid with installed entry points."""
        found = dict(self.config.remotes)
        found.update(discover_via_entry_points())
        return found

    def _ensure_remote(self, remote_name: str) -> RemoteContainer:
        if remote_name in self._containers:
            return self._containers[remote_name]
        remotes = self.remotes()
        if remote_name not in remotes:
            raise KeyError(
                f"unknown remote {remote_name!r}; known={sorted(remotes)} "
                f"(set [tool.federation.remotes] or entry point group "
                f"python_federation.remotes)"
            )
        url = remotes[remote_name]
        log.info("loading remote %s from %s", remote_name, url)
        container = RemoteContainer.from_manifest_url(url)
        container.init(self.scope)
        self._containers[remote_name] = container
        return container

    def get(self, remote_name: str, expose: str) -> ModuleType:
        """init (once) + get(expose)() for a remote module."""
        container = self._ensure_remote(remote_name)
        return container.get(expose)()

    def shared(self, name: str) -> ModuleType:
        spec = self.config.shared.get(name)
        return resolve_shared(
            self.scope,
            name,
            required_version=None if spec is None else spec.required_version,
            singleton=True if spec is None else spec.singleton,
        )

    def container(self, remote_name: str) -> RemoteContainer:
        return self._ensure_remote(remote_name)

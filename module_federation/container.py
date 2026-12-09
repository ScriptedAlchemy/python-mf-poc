"""Remote container: init(share_scope) + get(module_name) -> factory."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import ModuleType
from typing import Any, Callable
from urllib.parse import urljoin

from . import shadow
from .loader import fetch_text, load_module_from_path, load_module_from_url
from .share_scope import ShareScope, create_share_scope, register_shared, resolve_shared

log = logging.getLogger("module_federation.container")

Factory = Callable[[], ModuleType]

__all__ = ["RemoteContainer", "create_share_scope", "ShareScope"]


class RemoteContainer:
    """One federated remote. Mirrors the JS MF container contract."""

    def __init__(self, manifest: dict[str, Any], *, base_url: str | None = None) -> None:
        self.name: str = manifest["name"]
        self.version: str = manifest.get("version", "0.0.0")
        self.manifest = manifest
        self.base_url = base_url or ""
        self._share_scope: ShareScope | None = None
        self._exposes: dict[str, str] = dict(manifest.get("exposes") or {})
        self._shared_meta: dict[str, dict[str, Any]] = dict(manifest.get("shared") or {})
        self._cache: dict[str, ModuleType] = {}
        shadow.ensure_shadow_finder()
        shadow.get_namespace(self.name)

    @classmethod
    def from_manifest_url(cls, url: str) -> RemoteContainer:
        data = json.loads(fetch_text(url))
        base = url.rsplit("/", 1)[0] + "/"
        return cls(data, base_url=base)

    @classmethod
    def from_manifest_path(cls, path: str | Path) -> RemoteContainer:
        p = Path(path)
        data = json.loads(p.read_text(encoding="utf-8"))
        return cls(data, base_url=str(p.parent.resolve()) + "/")

    def _resolve_url(self, ref: str) -> str:
        if ref.startswith(("http://", "https://", "file:")):
            return ref
        if self.base_url.startswith(("http://", "https://")):
            return urljoin(self.base_url, ref)
        return str((Path(self.base_url) / ref).resolve())

    def _load_source(self, module_name: str, ref: str) -> ModuleType:
        url = self._resolve_url(ref)
        is_pkg = ref.rstrip("/").endswith("__init__.py")
        if url.startswith(("http://", "https://")):
            mod = load_module_from_url(module_name, url, package=is_pkg)
        else:
            mod = load_module_from_path(module_name, url, package=is_pkg)
        shadow.put_module(self.name, module_name, mod)
        return mod

    def init(self, share_scope: ShareScope) -> None:
        """Register this remote's shared providers into the host share scope."""
        self._share_scope = share_scope
        for pkg, meta in self._shared_meta.items():
            version = str(meta.get("version", "0.0.0"))
            file_ref = meta.get("file") or meta.get("url")
            if not file_ref:
                raise ValueError(f"shared {pkg!r} missing file/url in manifest")

            def make_get(p: str = pkg, ref: str = file_ref) -> Factory:
                def _get() -> ModuleType:
                    with shadow.container_context(self.name):
                        return self._load_source(p, ref)

                return _get

            register_shared(
                share_scope,
                pkg,
                version,
                get=make_get(),
                from_id=self.name,
                singleton=bool(meta.get("singleton", True)),
                required_version=meta.get("requiredVersion"),
            )
        log.info(
            "init %s@%s into share scope (%d shared)",
            self.name,
            self.version,
            len(self._shared_meta),
        )

    def get(self, module_name: str) -> Factory:
        """Return a factory that loads an exposed module (lazy)."""
        key = module_name
        if key not in self._exposes:
            alt = module_name.lstrip("./")
            if alt not in self._exposes:
                raise KeyError(f"{self.name} does not expose {module_name!r}")
            key = alt
        ref = self._exposes[key]

        def factory() -> ModuleType:
            if key in self._cache:
                return self._cache[key]
            with shadow.container_context(self.name):
                self._install_shared_into_namespace()
                mod = self._load_source(key, ref)
                self._cache[key] = mod
                return mod

        return factory

    def _install_shared_into_namespace(self) -> None:
        if self._share_scope is None:
            return
        for pkg, meta in self._shared_meta.items():
            if shadow.get_module(self.name, pkg) is not None:
                continue
            mod = resolve_shared(
                self._share_scope,
                pkg,
                required_version=meta.get("requiredVersion"),
                singleton=bool(meta.get("singleton", True)),
            )
            shadow.put_module(self.name, pkg, mod)

    def import_local(self, name: str, ref: str) -> ModuleType:
        """Load a non-shared module into this container (per-container shadowing)."""
        with shadow.container_context(self.name):
            return self._load_source(name, ref)

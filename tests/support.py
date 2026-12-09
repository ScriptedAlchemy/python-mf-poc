"""Hand-written containers for runtime tests: what a built remote entry would be."""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from concurrent.futures import Future
from typing import Any

from module_federation.build import _write_archive
from module_federation.container import Manifest, OwnedModule
from module_federation.runtime.core import ModuleFederation


class StaticContainer:
    """A container whose exposes are plain factories and whose init records its calls."""

    def __init__(self, exposes: dict[str, Callable[[], Any]]) -> None:
        self._exposes = exposes
        self.init_calls: list[tuple[Any, Any, Any]] = []

    @property
    def exposes(self) -> list[str]:
        return list(self._exposes)

    def init(self, share_scope, init_scope=None, remote_entry_init_options=None):
        self.init_calls.append((share_scope, init_scope, remote_entry_init_options))

    def get(self, expose: str):
        return self._exposes.get(expose)


class InstanceContainer:
    """A container backed by its own ModuleFederation instance; ``init`` is initContainerEntry."""

    def __init__(self, instance: ModuleFederation, exposes: dict[str, Callable[[], Any]] | None = None) -> None:
        self.instance = instance
        self._exposes = exposes or {}

    def init(self, share_scope, init_scope=None, remote_entry_init_options=None):
        self.instance.init_options({"name": self.instance.options.name, "remotes": []})
        host_map = getattr(remote_entry_init_options, "share_scope_map", None) or {}
        self.instance.init_share_scope_map("default", share_scope, host_map)
        self.instance.initialize_sharing(
            "default", init_scope=init_scope, strategy=self.instance.options.share_strategy, from_="build"
        )

    def get(self, expose: str):
        return self._exposes.get(expose)


class Calls:
    """A recording callable, the stand-in for ``rs.fn``."""

    def __init__(self, fn: Callable[..., Any] | None = None) -> None:
        self.fn = fn
        self.calls: list[tuple[Any, ...]] = []

    def __call__(self, *args: Any) -> Any:
        self.calls.append(args)
        return self.fn(*args) if self.fn else None

    @property
    def count(self) -> int:
        return len(self.calls)


class WarningCount(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def spawn(fn: Callable[[], Any]) -> Future:
    """Runs ``fn`` on a daemon thread, so a deadlock fails ``result(timeout=...)`` and cannot hang the run."""
    future: Future = Future()

    def run() -> None:
        try:
            future.set_result(fn())
        except BaseException as exc:  # noqa: BLE001 - delivered through the future
            future.set_exception(exc)

    threading.Thread(target=run, daemon=True).start()
    return future


def in_threads(*fns: Callable[[], Any], timeout: float = 10) -> list[tuple[str, Any]]:
    """Runs each callable on its own thread and returns ``("ok", value)`` or ``("error", exc)`` for each.

    A callable still running at the timeout fails the test, so a deadlock is a failure and not a hang.
    """
    futures = [spawn(fn) for fn in fns]
    outcomes = []
    for future in futures:
        error = future.exception(timeout)
        outcomes.append(("error", error) if error is not None else ("ok", future.result()))
    return outcomes


def write_import_fixture(root, files, exposes, *, name, remotes=(), shared=()):
    """Writes a built container to ``root`` and returns the path of its manifest."""
    modules = {}
    root.mkdir(parents=True, exist_ok=True)
    for file in files:
        module = file.removesuffix(".py").replace("/", ".")
        package = module.endswith(".__init__")
        module = module.removesuffix(".__init__")
        modules[module] = OwnedModule(module, file, package)
    archive = _write_archive(root, name, {file: source.encode("utf-8") for file, source in files.items()})
    manifest = Manifest(name, name, "1.0.0", "version-first", "default", exposes, list(shared), list(remotes), archive, modules)
    path = root / "mf-manifest.json"
    path.write_text(json.dumps(manifest.to_json()))
    return path


def write_distribution(site, name, version, source):
    """Writes an importable module with distribution metadata, so ``import = "installed"`` finds a version."""
    info = site / f"{name}-{version}.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n")
    (info / "top_level.txt").write_text(f"{name}\n")
    (site / f"{name}.py").write_text(source)

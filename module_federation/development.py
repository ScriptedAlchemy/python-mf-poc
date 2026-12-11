"""Standard-library development watchers with explicit network polling."""

from __future__ import annotations

import fnmatch
import json
import math
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path

from ._build_inputs import _is_generated_facade
from ._build_packages import _constraints
from ._locations import file_path, is_url
from .build import BuildError, build_project
from .config import FederationConfig, load_config
from .container.manifest import Manifest
from .runtime.errors import FederationError
from .server import serve
from .stubs import CONTRACTS_FILE, generate_types

_IGNORED_DIRS = {"dist", "build", "__pycache__", "node_modules", "tests"}
_EXPECTED_ERRORS = (BuildError, FederationError, ValueError, OSError, SyntaxError)


def positive_interval(value: float) -> float:
    if not math.isfinite(value) or value <= 0:
        raise ValueError("watch intervals must be finite positive numbers")
    return value


def _config_path(project: str | Path) -> Path:
    path = Path(project).resolve()
    return path / "pyproject.toml" if path.is_dir() else path


def _digest(path: Path) -> str | None:
    try:
        return sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return None


def input_snapshot(config: FederationConfig, output: Path, *, ignored: tuple[Path, ...] = ()) -> dict[str, tuple[int, int]]:
    """Observe configured inputs, excluding generated output and virtual environments."""
    excluded = (output.resolve(), *(path.resolve() for path in ignored))
    paths = {config.root}
    paths.update((config.root / path).resolve() for path in (getattr(config, "source_roots", None) or []))
    paths.update((config.root / path).resolve() for path in getattr(config, "packages", {}).values())
    paths.update((config.root / path).resolve() for path in config.wheels)
    paths.update(Path(path) for path in _constraints([config.root / path for path in config.constraints]))
    result: dict[str, tuple[int, int]] = {}

    def remember(path: Path) -> None:
        try:
            stat = path.stat()
        except FileNotFoundError:
            return
        result[str(path)] = (stat.st_mtime_ns, stat.st_size)

    def excluded_path(path: Path) -> bool:
        if any(path == target or target in path.parents for target in excluded):
            return True
        try:
            relative = path.relative_to(config.root).as_posix()
        except ValueError:
            relative = path.name
        return any(fnmatch.fnmatch(relative, pattern) for pattern in config.exclude)

    for root in paths:
        if excluded_path(root) or (root.is_dir() and _is_generated_facade(root)):
            continue
        if root.is_file():
            remember(root)
            continue
        for current, directories, files in os.walk(root, followlinks=False):
            directory = Path(current)
            directories[:] = sorted(
                name for name in directories
                if not name.startswith(".") and name not in _IGNORED_DIRS
                and not name.endswith((".egg-info", ".dist-info"))
                and not (directory / name).is_symlink()
                and not (directory / name / "pyvenv.cfg").is_file()
                and not _is_generated_facade(directory / name)
                and not excluded_path(directory / name)
            )
            for name in files:
                path = directory / name
                if not name.startswith(".") and not path.is_symlink() and not excluded_path(path):
                    remember(path)
    return result


class ProviderWatcher:
    """Rebuild changed inputs, reporting only a different published release."""

    def __init__(
        self, project: str | Path, out: str | Path | None = None, overrides: dict[str, str] | None = None,
        *, ignored: tuple[Path, ...] = (),
    ) -> None:
        self.project = _config_path(project)
        self.config = load_config(self.project)
        self.out = out
        self.overrides = dict(overrides or {})
        self.output = Path(out).resolve() if out is not None else self.config.root / "dist"
        self.ignored = ignored
        self._inputs: dict[str, tuple[int, int]] = {}
        self._release: str | None = None

    def _snapshot(self) -> dict[str, tuple[int, int]]:
        inputs = input_snapshot(self.config, self.output, ignored=self.ignored)
        try:
            stat = self.project.stat()
        except FileNotFoundError:
            return inputs
        # Configuration remains an input even if an archive exclusion happens
        # to cover its filename or the project uses a nonstandard TOML name.
        inputs[str(self.project)] = (stat.st_mtime_ns, stat.st_size)
        return inputs

    def start(self) -> Path:
        self.config = load_config(self.project)
        inputs = self._snapshot()
        self.output = build_project(self.project, self.out, self.overrides)
        manifest = self.output / "mf-manifest.json"
        self._release = Manifest.parse(json.loads(manifest.read_text(encoding="utf-8")), str(manifest)).release_id
        # A source can change while the builder reads other files. Retaining
        # the pre-build observation guarantees a later poll notices that edit.
        self._inputs = inputs
        return self.output

    def poll(self) -> Path | None:
        current = self._snapshot()
        if current == self._inputs:
            return None
        # Failed builds should be retried only after another input change.
        self._inputs = current
        previous = self._release
        output = self.start()
        return output if self._release != previous else None


class ConsumerWatcher:
    """Refresh contracts on local changes; HTTP polling is an explicit option."""

    def __init__(
        self, project: str | Path, overrides: dict[str, str] | None = None, *,
        facade: str | Path | None = None, poll_remote: float | None = None,
    ) -> None:
        self.project = _config_path(project)
        self.config = load_config(self.project)
        self.overrides = dict(overrides or {})
        self.facade = facade
        self.poll_remote = positive_interval(poll_remote) if poll_remote is not None else None
        self._local: dict[str, str | None] = {}
        self._releases: dict[str, str] = {}
        self._headers: dict[str, dict[str, str]] = {}
        self._pending: set[str] = set()
        self._next_remote = 0.0

    def _snapshot(self) -> dict[str, str | None]:
        result = {str(self.project): _digest(self.project)}
        for remote in self.config.resolved_remotes(self.overrides):
            if isinstance(remote.entry, str) and not is_url(remote.entry):
                result[remote.entry] = _digest(file_path(remote.entry))
        return result

    def start(self) -> Path:
        self.config = load_config(self.project)
        local = self._snapshot()
        output = generate_types(self.config, self.overrides, facade=self.facade)
        contracts = output / CONTRACTS_FILE
        data = json.loads(contracts.read_text(encoding="utf-8")) if contracts.is_file() else {"remotes": []}
        self._releases = {remote["entry"]: remote["release_id"] for remote in data["remotes"]}
        self._local = local
        self._pending.clear()
        return output

    def _changed_http_manifest(self, entry: str) -> bool:
        request = urllib.request.Request(entry, headers=self._headers.get(entry, {}))
        try:
            with urllib.request.urlopen(request, timeout=10.0) as response:
                document = json.loads(response.read())
                headers = {}
                if response.headers.get("ETag"):
                    headers["If-None-Match"] = response.headers["ETag"]
                if response.headers.get("Last-Modified"):
                    headers["If-Modified-Since"] = response.headers["Last-Modified"]
        except urllib.error.HTTPError as error:
            if error.code != 304:
                error.close()
                raise
            error.close()
            # A prior refresh may have failed after fetching this manifest.
            # Retry at the next explicit network interval even when its ETag
            # has not changed; otherwise a transient archive failure sticks.
            return entry in self._pending
        self._headers[entry] = headers
        changed = Manifest.parse(document, entry).release_id != self._releases.get(entry)
        if changed:
            self._pending.add(entry)
        return changed

    def poll(self, *, now: float | None = None) -> Path | None:
        local = self._snapshot()
        changed = local != self._local
        if changed:
            self.config = load_config(self.project)
        now = time.monotonic() if now is None else now
        if self.poll_remote is not None and now >= self._next_remote:
            self._next_remote = now + self.poll_remote
            for remote in self.config.resolved_remotes(self.overrides):
                if isinstance(remote.entry, str) and is_url(remote.entry):
                    changed = self._changed_http_manifest(remote.entry) or changed
        return self.start() if changed else None


def watch_loop(
    poll: Callable[[], Path | None], interval: float, *, stop: threading.Event | None = None,
    on_change: Callable[[Path], None] | None = None,
) -> None:
    interval = positive_interval(interval)
    stopping = stop if stop is not None else threading.Event()
    while not stopping.wait(interval):
        try:
            output = poll()
            if output is not None and on_change is not None:
                on_change(output)
        except _EXPECTED_ERRORS as error:
            print(f"federation: {error}", file=sys.stderr, flush=True)


def run_dev(
    project: str | Path, out: str | Path | None, overrides: dict[str, str], *, host: str, port: int,
    interval: float = 0.5, consumers: list[str] | None = None, facade: str | Path | None = None,
    stop: threading.Event | None = None,
) -> None:
    positive_interval(interval)
    ignored = tuple(
        (load_config(consumer).root / facade).resolve() for consumer in consumers or [] if facade is not None
    )
    watcher = ProviderWatcher(project, out, overrides, ignored=ignored)
    output = watcher.start()
    server, base = serve(output, host, port)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, name=f"federation-dev-{base}", daemon=True,
    )
    pending: dict[str, None] = {}

    def refresh_consumers() -> None:
        failure: Exception | None = None
        for consumer in list(pending):
            try:
                config = load_config(consumer)
                types = generate_types(config, {watcher.config.name: f"{base}mf-manifest.json"}, facade=facade)
            except _EXPECTED_ERRORS as error:
                failure = error if failure is None else failure
            else:
                pending.pop(consumer)
                print(f"wrote {types}", flush=True)
        if failure is not None:
            raise failure

    def published(directory: Path) -> None:
        print(f"built {directory / 'mf-manifest.json'}", flush=True)
        pending.update(dict.fromkeys(consumers or []))
        refresh_consumers()

    def poll() -> Path | None:
        output = watcher.poll()
        if output is None:
            # A consumer can fail after the provider successfully publishes.
            # Retain that work independently of the provider's input state.
            refresh_consumers()
        return output

    try:
        thread.start()
        print(f"watching {watcher.config.root}; serving {base}mf-manifest.json", flush=True)
        published(output)
        watch_loop(poll, interval, stop=stop, on_change=published)
    except KeyboardInterrupt:
        pass
    finally:
        if thread.is_alive():
            server.shutdown()
        server.server_close()
        if thread.ident is not None:
            thread.join()

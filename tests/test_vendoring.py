import errno
import json
import subprocess
import sys
import threading
from concurrent.futures import TimeoutError
from pathlib import Path
from types import SimpleNamespace

import pytest

from module_federation import Remote, create_instance
from module_federation import build as builder
from module_federation.build import BuildError, build_project

from support import spawn


def _project(root):
    (root / "pyproject.toml").write_text(
        '[tool.federation]\nname="provider"\n'
        '[tool.federation.exposes]\n"./api"="cache_fixture"\n'
        '[tool.federation.shared]\n'
        'cache_fixture={import="bundled",distribution="mf-cache-fixture",version="1.0"}\n'
    )
    return root / ".federation" / "vendor"


def _install(target, version="1.0"):
    info = target / "mf_cache_fixture-1.0.dist-info"
    info.mkdir(parents=True, exist_ok=True)
    (target / "cache_fixture.py").write_text("VALUE = 42\n")
    (info / "METADATA").write_text(f"Name: mf-cache-fixture\nVersion: {version}\n")
    (info / "RECORD").write_text("cache_fixture.py,,\n")


def _target(command):
    return Path(command[command.index("--target") + 1])


def test_concurrent_outputs_share_one_completed_vendor_installation(tmp_path, monkeypatch):
    cache = _project(tmp_path)
    target = cache / "mf-cache-fixture-1.0"
    installing = threading.Event()
    finish = threading.Event()
    second_lookup = threading.Event()
    calls = []
    find = builder._find_distribution

    def lookup(name, version, paths=None):
        if paths is None and installing.is_set():
            second_lookup.set()
        return find(name, version, paths)

    def pip(command, **kwargs):
        stage = _target(command)
        calls.append(stage)
        stage.mkdir(parents=True)
        (stage / "cache_fixture.py").write_text("VALUE = 'unfinished'\n")
        installing.set()
        assert finish.wait(10), "test did not release the first install"
        _install(stage)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(builder, "_find_distribution", lookup)
    monkeypatch.setattr(builder.subprocess, "run", pip)
    first = spawn(lambda: build_project(tmp_path, tmp_path / "output-one"))
    second = None
    try:
        assert installing.wait(5), "the first install did not start"
        second = spawn(lambda: build_project(tmp_path, tmp_path / "output-two"))
        assert second_lookup.wait(5), "the second build did not request the shared dependency"
        with pytest.raises(TimeoutError):
            second.result(timeout=0.2)
        assert not target.exists(), "an unfinished installation became visible in the cache"
    finally:
        finish.set()
        first.result(timeout=10)
    outputs = [first.result(timeout=10), second.result(timeout=10)]
    assert len(calls) == 1
    assert target.is_dir() and not calls[0].exists()
    assert {path.name for path in cache.iterdir()} == {target.name, f".{target.name}.lock"}
    manifests = [json.loads((output / "mf-manifest.json").read_text()) for output in outputs]
    assert manifests[0]["python"]["archive"] == manifests[1]["python"]["archive"]
    host = create_instance({"name": "host", "remotes": [Remote("provider", str(outputs[1] / "mf-manifest.json"))]})
    assert host.load_remote("provider/api").VALUE == 42


@pytest.mark.parametrize("failure", ["pip-error", "interrupted", "missing-metadata", "wrong-version"])
def test_failed_installation_does_not_poison_the_vendor_cache(tmp_path, monkeypatch, failure):
    cache = _project(tmp_path)
    preserved = cache / "existing-dependency" / "operator.txt"
    preserved.parent.mkdir(parents=True)
    preserved.write_text("keep existing cache entries")
    target = cache / "mf-cache-fixture-1.0"
    calls = []

    def pip(command, **kwargs):
        stage = _target(command)
        calls.append(stage)
        stage.mkdir(parents=True)
        (stage / "cache_fixture.py").write_text("VALUE = 'unfinished'\n")
        if failure == "interrupted":
            raise KeyboardInterrupt("installation interrupted")
        if failure == "wrong-version":
            _install(stage, version="2.0")
        return subprocess.CompletedProcess(command, 1 if failure == "pip-error" else 0, "", "installation failed")

    monkeypatch.setattr(builder.subprocess, "run", pip)
    error = KeyboardInterrupt if failure == "interrupted" else BuildError
    with pytest.raises(error):
        build_project(tmp_path)
    assert not target.exists() and not (tmp_path / "dist").exists()
    assert not calls[0].exists()
    assert {path.name for path in cache.iterdir()} == {"existing-dependency", f".{target.name}.lock"}
    assert preserved.read_text() == "keep existing cache entries"

    def success(command, **kwargs):
        _install(_target(command))
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(builder.subprocess, "run", success)
    assert (build_project(tmp_path) / "mf-manifest.json").is_file()
    assert target.is_dir()
    assert preserved.read_text() == "keep existing cache entries"


def test_a_valid_vendor_cache_is_reused_without_pip(tmp_path, monkeypatch):
    cache = _project(tmp_path)
    target = cache / "mf-cache-fixture-1.0"
    _install(target)
    before = {path.relative_to(target): path.read_bytes() for path in target.rglob("*") if path.is_file()}
    monkeypatch.setattr(builder.subprocess, "run", lambda *args, **kwargs: pytest.fail("cache hit ran pip"))
    assert (build_project(tmp_path) / "mf-manifest.json").is_file()
    after = {path.relative_to(target): path.read_bytes() for path in target.rglob("*") if path.is_file()}
    assert after == before


def test_an_unrecognized_cache_entry_is_not_removed(tmp_path, monkeypatch):
    cache = _project(tmp_path)
    target = cache / "mf-cache-fixture-1.0"
    target.mkdir(parents=True)
    operator = target / "notes.txt"
    operator.write_text("keep this file")
    monkeypatch.setattr(builder.subprocess, "run", lambda *args, **kwargs: pytest.fail("unexpected install"))
    with pytest.raises(BuildError, match="Cached installation.*has no metadata"):
        build_project(tmp_path)
    assert operator.read_text() == "keep this file"


def test_windows_publication_waits_past_the_crt_retry_limit(tmp_path, monkeypatch):
    attempts = []
    waits = []

    def locking(fd, mode, count):
        attempts.append((fd, mode, count))
        if len(attempts) <= 12:
            raise OSError(errno.EACCES, "lock held by another publisher")

    msvcrt = SimpleNamespace(LK_NBLCK=2, locking=locking)
    monkeypatch.setitem(sys.modules, "msvcrt", msvcrt)
    monkeypatch.setattr(builder, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(builder, "time", SimpleNamespace(sleep=waits.append))
    with builder._publication_lock(tmp_path / "dist") as lock:
        assert len(attempts) == 13
        assert all(call == (lock.fileno(), msvcrt.LK_NBLCK, 1) for call in attempts)
        lock.write(b"published")
    assert lock.closed
    assert waits == [0.1] * 12
    assert (tmp_path / ".dist.lock").read_bytes() == b"published"


@pytest.mark.parametrize("code", [errno.EBADF, errno.EINVAL, errno.EIO])
def test_windows_publication_propagates_unrelated_io_errors(tmp_path, monkeypatch, code):
    error = OSError(code, "cannot acquire lock")
    attempts = []

    def locking(*args):
        attempts.append(args)
        raise error

    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(LK_NBLCK=2, locking=locking))
    monkeypatch.setattr(builder, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(builder, "time", SimpleNamespace(sleep=lambda _: pytest.fail("retried a fatal I/O error")))
    with pytest.raises(OSError) as info:
        with builder._publication_lock(tmp_path / "dist"):
            pytest.fail("entered publication without the lock")
    assert info.value is error
    assert len(attempts) == 1


def test_windows_publication_wait_remains_interruptible(tmp_path, monkeypatch):
    def locking(*args):
        raise OSError(errno.EACCES, "lock held by another publisher")

    def interrupt(_):
        raise KeyboardInterrupt("interrupted while waiting")

    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(LK_NBLCK=2, locking=locking))
    monkeypatch.setattr(builder, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(builder, "time", SimpleNamespace(sleep=interrupt))
    with pytest.raises(KeyboardInterrupt, match="interrupted while waiting"):
        with builder._publication_lock(tmp_path / "dist"):
            pytest.fail("entered publication without the lock")

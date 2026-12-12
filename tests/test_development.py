import hashlib
import http.client
import http.server
import json
import os
import threading
from contextlib import contextmanager

import pytest

from module_federation import FederationError, development
from module_federation.build import build_project
from module_federation.config import load_config
from module_federation.container.manifest import Manifest
from module_federation.server import serve_in_thread
from module_federation.stubs import CONTRACTS_FILE


def provider(root):
    root.mkdir()
    (root / "pyproject.toml").write_text(
        '[tool.federation]\nname="catalog"\n[tool.federation.exposes]\n"./api"="api"\n'
    )
    (root / "api.py").write_text("def price(sku: str) -> int: return 12\n")
    return root


def consumer(root, entry):
    root.mkdir()
    (root / "pyproject.toml").write_text(
        '[tool.federation]\nname="host"\n[tool.federation.remotes]\n'
        f"catalog={json.dumps(str(entry))}\n"
    )
    return root


def rewrite(path, text):
    previous = path.stat().st_mtime_ns
    path.write_text(text)
    # Ensure deterministic observation even on filesystems with coarse clocks.
    os.utime(path, ns=(previous + 10_000_000, previous + 10_000_000))


@contextmanager
def manifest_server(directory):
    requests = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, self.headers.get("If-None-Match")))
            path = directory / self.path.lstrip("/")
            content = path.read_bytes()
            etag = '"' + hashlib.sha256(content).hexdigest() + '"'
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("ETag", etag)
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/mf-manifest.json", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


def test_provider_ignores_generated_outputs_and_only_reports_a_changed_release(tmp_path, monkeypatch):
    root = provider(tmp_path / "provider")
    output = root / "artifacts"
    generated = root / "host_remotes"
    calls = []
    original = development.build_project

    def build(*args):
        calls.append(args)
        return original(*args)

    monkeypatch.setattr(development, "build_project", build)
    watcher = development.ProviderWatcher(root, output, ignored=(generated,))
    assert watcher.start() == output
    for path in (
        output / "generated.py", root / ".federation" / "types" / "api.pyi",
        root / "build" / "api.py", root / "dist" / "api.py", root / "__pycache__" / "api.pyc",
        generated / "__init__.py", root / "environment" / "pyvenv.cfg",
        root / "environment" / "lib" / "module.py",
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("generated")
    assert watcher.poll() is None and len(calls) == 1
    # Keep a fake generated .py out of the actual archive on subsequent builds.
    (output / "generated.py").unlink()
    rewrite(root / "api.py", "def price(sku: str) -> int: return 2400\n")
    assert watcher.poll() == output and len(calls) == 2
    rewrite(root / "api.py", (root / "api.py").read_text())
    assert watcher.poll() is None and len(calls) == 3


def test_provider_failed_rebuild_preserves_publication_until_an_input_is_fixed(tmp_path):
    root = provider(tmp_path / "provider")
    watcher = development.ProviderWatcher(root)
    output = watcher.start()
    manifest = output / "mf-manifest.json"
    original = manifest.read_bytes()
    config = root / "pyproject.toml"
    valid = config.read_text()
    rewrite(config, '[tool.federation]\nname = ["unfinished"\n')
    with pytest.raises(ValueError):
        watcher.poll()
    assert manifest.read_bytes() == original
    assert watcher.poll() is None
    rewrite(config, valid.replace('name="catalog"', 'name="catalog"\nversion="2.0.0"'))
    assert watcher.poll() == output


def test_provider_notices_an_edit_made_during_build(tmp_path, monkeypatch):
    root = provider(tmp_path / "provider")
    original = development.build_project
    calls = []

    def build(*args):
        output = original(*args)
        calls.append(output)
        if len(calls) == 1:
            rewrite(root / "api.py", "def price(sku: str) -> int: return 99\n")
        return output

    monkeypatch.setattr(development, "build_project", build)
    watcher = development.ProviderWatcher(root)
    output = watcher.start()
    assert watcher.poll() == output and len(calls) == 2
    assert watcher.poll() is None


def test_provider_ignores_owned_facades_and_backend_metadata_without_path_hints(tmp_path):
    root = provider(tmp_path / "provider")
    facade = root / "other_remotes"
    facade.mkdir()
    (facade / ".federation-generated").write_text("module-federation typed facade v1\n")
    (facade / "__init__.py").write_text("VALUE = 1\n")
    watcher = development.ProviderWatcher(root)
    watcher.start()
    rewrite(facade / "__init__.py", "VALUE = 2\n")
    metadata = root / "catalog.egg-info"
    metadata.mkdir()
    (metadata / "PKG-INFO").write_text("generated by wheel backend")
    assert watcher.poll() is None


def test_input_snapshot_observes_nested_constraints_outside_the_project(tmp_path):
    root = provider(tmp_path / "provider")
    config = root / "pyproject.toml"
    config.write_text(config.read_text().replace(
        'name="catalog"', 'name="catalog"\nbundleDependencies=true\nconstraints=["constraints.txt"]',
    ))
    (root / "constraints.txt").write_text("-c ../nested.txt\n")
    nested = tmp_path / "nested.txt"
    nested.write_text("example-package==1.0.0\n")
    settings = load_config(root)
    before = development.input_snapshot(settings, root / "dist")
    assert str(nested) in before
    rewrite(nested, "example-package==2.0.0\n")
    assert development.input_snapshot(settings, root / "dist") != before


def test_consumer_retries_a_local_release_after_its_missing_archive_arrives(tmp_path):
    root = provider(tmp_path / "provider")
    entry = build_project(root) / "mf-manifest.json"
    watcher = development.ConsumerWatcher(consumer(tmp_path / "host", entry))
    output = watcher.start()
    rewrite(root / "api.py", "def price(sku: str) -> int: return 99\n")
    build_project(root)
    data = json.loads(entry.read_text())
    archive = entry.parent / data["python"]["archive"]["file"]
    payload = archive.read_bytes()
    archive.unlink()
    with pytest.raises(FederationError, match="RUNTIME-008"):
        watcher.poll()
    archive.write_bytes(payload)
    assert watcher.poll() == output
    assert watcher.poll() is None


def test_consumer_default_idle_poll_performs_no_network_or_generation(tmp_path, monkeypatch):
    root = provider(tmp_path / "provider")
    with manifest_server(build_project(root)) as (entry, requests):
        project = consumer(tmp_path / "host", entry)
        watcher = development.ConsumerWatcher(project)
        watcher.start()
        initial = len(requests)

        def forbidden(*args, **kwargs):
            pytest.fail("unchanged local-only polling must not fetch or regenerate")

        monkeypatch.setattr(development.urllib.request, "urlopen", forbidden)
        monkeypatch.setattr(development, "generate_types", forbidden)
        assert watcher.poll(now=0) is None
        assert watcher.poll(now=100_000) is None
        assert len(requests) == initial


def test_consumer_refreshes_manifest_only_release_changes(tmp_path):
    root = provider(tmp_path / "provider")
    entry = build_project(root) / "mf-manifest.json"
    project = consumer(tmp_path / "host", entry)
    watcher = development.ConsumerWatcher(project, facade="host_remotes")
    output = watcher.start()
    previous = json.loads((output / CONTRACTS_FILE).read_text())["remotes"][0]["release_id"]
    data = json.loads(entry.read_text())
    data["metaData"]["buildInfo"]["buildName"] = "new-contract"
    data["python"].pop("releaseId", None)
    entry.write_text(json.dumps(data))
    assert watcher.poll() == output
    current = json.loads((output / CONTRACTS_FILE).read_text())["remotes"][0]["release_id"]
    assert current != previous
    assert current in (project / "host_remotes" / "__init__.py").read_text()
    assert watcher.poll() is None


def test_explicit_http_polling_uses_conditional_requests_and_retries_failed_refresh(tmp_path, monkeypatch):
    root = provider(tmp_path / "provider")
    with manifest_server(build_project(root)) as (entry, requests):
        project = consumer(tmp_path / "host", entry)
        watcher = development.ConsumerWatcher(project, poll_remote=1.0)
        output = watcher.start()
        requests.clear()
        assert watcher.poll(now=0) is None
        assert requests == [("/mf-manifest.json", None)]
        requests.clear()
        assert watcher.poll(now=0.5) is None and requests == []
        assert watcher.poll(now=1) is None
        assert len(requests) == 1 and requests[0][0] == "/mf-manifest.json" and requests[0][1]
        requests.clear()
        rewrite(root / "api.py", "def price(sku: str) -> int: return 2400\n")
        build_project(root)
        assert watcher.poll(now=2) == output
        assert len(requests) == 3 and requests[-1][0].endswith(".zip")
        requests.clear()
        assert watcher.poll(now=3) is None
        assert len(requests) == 1 and requests[0][0] == "/mf-manifest.json"

        rewrite(root / "api.py", "def price(sku: str) -> int: return 3600\n")
        build_project(root)
        original = development.generate_types

        def failed_refresh(*args, **kwargs):
            raise OSError("temporary source fetch failure")

        monkeypatch.setattr(development, "generate_types", failed_refresh)
        with pytest.raises(OSError, match="temporary"):
            watcher.poll(now=4)
        monkeypatch.setattr(development, "generate_types", original)
        requests.clear()
        assert watcher.poll(now=4.5) is None and requests == []
        # The 304 from the previous failed update must not suppress its retry.
        assert watcher.poll(now=5) == output
        assert len(requests) == 3 and requests[0][1] and requests[-1][0].endswith(".zip")
        assert watcher.poll(now=6) is None


def test_http_poll_detects_rebuild_with_identical_last_modified(tmp_path):
    root = provider(tmp_path / "provider")
    directory = build_project(root)
    entry = directory / "mf-manifest.json"
    timestamp = 1_700_000_000
    os.utime(entry, (timestamp, timestamp))
    server, base = serve_in_thread(directory)
    try:
        project = consumer(tmp_path / "host", base + entry.name)
        watcher = development.ConsumerWatcher(project, poll_remote=1.0)
        output = watcher.start()
        assert watcher.poll(now=0) is None
        rewrite(root / "api.py", "def discounted_price() -> int: return 8\n")
        build_project(root)
        os.utime(entry, (timestamp, timestamp))
        assert watcher.poll(now=1) == output
        assert "discounted_price" in (output / "catalog" / "_mf_sources" / "api.pyi").read_text()
        assert watcher.poll(now=2) is None
    finally:
        server.shutdown()
        server.server_close()


def test_dev_rebuilds_refreshes_consumer_types_and_closes_server(tmp_path, monkeypatch):
    root = provider(tmp_path / "provider")
    project = consumer(tmp_path / "host", "http://127.0.0.1:1/mf-manifest.json")
    captured = []
    original = development.serve

    def serve(*args):
        server, base = original(*args)
        captured.append((server, base))
        return server, base

    def watch(poll, interval, *, stop, on_change):
        assert poll() is None
        rewrite(root / "api.py", "def price(sku: str) -> int: return 99\n")
        changed = poll()
        assert changed is not None
        on_change(changed)
        assert poll() is None

    monkeypatch.setattr(development, "serve", serve)
    monkeypatch.setattr(development, "watch_loop", watch)
    development.run_dev(root, None, {}, host="127.0.0.1", port=0, consumers=[str(project)], facade="host_remotes")
    server, base = captured[0]
    assert server.socket.fileno() == -1
    assert not any(thread.name == f"federation-dev-{base}" for thread in threading.enumerate())
    records = json.loads((project / ".federation" / "types" / CONTRACTS_FILE).read_text())
    entry = root / "dist" / "mf-manifest.json"
    release = Manifest.parse(json.loads(entry.read_text()), str(entry)).release_id
    assert records["remotes"][0]["release_id"] == release
    assert release in (project / "host_remotes" / "__init__.py").read_text()


def test_dev_closes_server_after_consumer_refresh_failure(tmp_path, monkeypatch):
    root = provider(tmp_path / "provider")
    project = consumer(tmp_path / "host", "http://127.0.0.1:1/mf-manifest.json")
    captured = []
    original = development.serve

    def serve(*args):
        result = original(*args)
        captured.append(result)
        return result

    def failure(*args, **kwargs):
        raise ValueError("invalid generated contract")

    monkeypatch.setattr(development, "serve", serve)
    monkeypatch.setattr(development, "generate_types", failure)
    with pytest.raises(ValueError, match="invalid generated contract"):
        development.run_dev(root, None, {}, host="127.0.0.1", port=0, consumers=[str(project)])
    server, base = captured[0]
    assert server.socket.fileno() == -1
    assert not any(thread.name == f"federation-dev-{base}" for thread in threading.enumerate())


def test_dev_retries_failed_consumer_refresh_without_a_new_provider_edit(tmp_path, monkeypatch):
    root = provider(tmp_path / "provider")
    project = consumer(tmp_path / "host", "http://127.0.0.1:1/mf-manifest.json")
    original = development.generate_types
    calls = []

    def generate(*args, **kwargs):
        calls.append(None)
        if len(calls) == 2:
            raise OSError("temporary consumer refresh failure")
        return original(*args, **kwargs)

    def watch(poll, interval, *, stop, on_change):
        rewrite(root / "api.py", "def price(sku: str) -> int: return 99\n")
        output = poll()
        with pytest.raises(OSError, match="temporary"):
            on_change(output)
        assert poll() is None and len(calls) == 3
        assert poll() is None and len(calls) == 3

    monkeypatch.setattr(development, "generate_types", generate)
    monkeypatch.setattr(development, "watch_loop", watch)
    development.run_dev(root, None, {}, host="127.0.0.1", port=0, consumers=[str(project)])


@pytest.mark.parametrize("error", [ValueError("fix this input"), http.client.IncompleteRead(b"", 12)])
def test_watch_loop_reports_recoverable_error_and_stops_without_sleeping(tmp_path, capsys, error):
    calls = []
    outputs = []

    class Stop:
        def wait(self, interval):
            assert interval == 0.5
            return len(calls) == 2

    def poll():
        calls.append(None)
        if len(calls) == 1:
            raise error
        return tmp_path

    development.watch_loop(poll, 0.5, stop=Stop(), on_change=outputs.append)
    assert outputs == [tmp_path]
    assert f"federation: {error}" in capsys.readouterr().err


@pytest.mark.parametrize("interval", [0, -1, float("nan"), float("inf")])
def test_watch_rejects_invalid_intervals(interval):
    with pytest.raises(ValueError, match="finite positive"):
        development.watch_loop(lambda: None, interval)

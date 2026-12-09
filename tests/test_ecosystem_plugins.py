from collections import Counter
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import urlsplit

import pytest

from module_federation import FederationError, Remote, create_instance
from module_federation.build import build_project


@pytest.fixture
def remote_http(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[tool.federation]\nname = "demo"\n[tool.federation.exposes]\n"./value" = "value"\n'
    )
    (tmp_path / "value.py").write_text("value = 42\n")
    dist = build_project(tmp_path)
    calls, failures = Counter(), {}
    attempted_urls = []

    class Handler(SimpleHTTPRequestHandler):
        def do_GET(self):
            path = urlsplit(self.path).path
            attempted_urls.append(self.path)
            calls[path] += 1
            errors = failures.get(path, [])
            if calls[path] <= len(errors):
                self.send_error(errors[calls[path] - 1])
                return
            super().do_GET()

        def log_message(self, *_):
            pass

    servers = []

    def start():
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=dist))
        Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_port}"

    try:
        yield start, calls, failures, attempted_urls
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()


def _host(entry, *plugins, alias=None):
    return create_instance({
        "name": "consumer",
        "remotes": [Remote("demo", entry, alias=alias)],
        "plugins": list(plugins),
    })


def test_retry_retries_manifest_and_source_fetches(remote_http):
    from module_federation.plugins import retry

    start, calls, failures, urls = remote_http
    failures["/mf-manifest.json"] = [503, 503]
    failures["/value.py"] = [503, 503]
    attempts, recovered = [], []
    plugin = retry({
        "retry_times": 2,
        "retry_delay": lambda _: 0,
        "add_query": True,
        "on_retry": attempts.append,
        "on_success": recovered.append,
    })
    assert _host(start() + "/mf-manifest.json", plugin).load_remote("demo/value").value == 42
    assert calls == {"/mf-manifest.json": 3, "/value.py": 3}
    assert [event["times"] for event in attempts] == [1, 2, 1, 2]
    assert [event["resource_type"] for event in recovered] == ["manifest", "module"]
    assert urls == [
        "/mf-manifest.json", "/mf-manifest.json?retryCount=1", "/mf-manifest.json?retryCount=2",
        "/value.py", "/value.py?retryCount=1", "/value.py?retryCount=2",
    ]


@pytest.mark.parametrize(
    ("path", "code"), [("/mf-manifest.json", "RUNTIME-003"), ("/value.py", "RUNTIME-008")]
)
def test_retry_exhaustion_retains_the_first_federation_error(remote_http, path, code):
    from module_federation.plugins import retry

    start, calls, failures, _ = remote_http
    failures[path] = [503, 404, 403]
    errors = []
    plugin = retry({"retry_times": 2, "retry_delay": 0, "on_error": errors.append})
    with pytest.raises(FederationError) as info:
        _host(start() + "/mf-manifest.json", plugin).load_remote("demo/value")
    assert info.value.code == code
    assert "HTTP Error 503" in str(info.value)
    assert calls[path] == 3
    assert [event["times"] for event in errors] == [2]


def test_retry_switches_manifest_domains(remote_http):
    from module_federation.plugins import retry

    start, calls, failures, _ = remote_http
    primary, alternate = start(), start()
    failures["/mf-manifest.json"] = [503]
    attempts = []
    plugin = retry({"retry_delay": 0, "manifest_domains": [primary, alternate], "on_retry": attempts.append})
    assert _host(primary + "/mf-manifest.json", plugin).load_remote("demo/value").value == 42
    assert calls["/mf-manifest.json"] == 2
    assert [event["url"] for event in attempts] == [alternate + "/mf-manifest.json"]


def test_retry_falls_back_to_an_alternate_entry(remote_http):
    from module_federation.plugins import retry

    start, calls, _, _ = remote_http
    base = start()
    recovered = []
    plugin = retry({
        "retry_times": 1, "retry_delay": 0, "fallback_entry": base + "/mf-manifest.json",
        "on_success": recovered.append,
    })
    assert _host(base + "/gone.json", plugin).load_remote("demo/value").value == 42
    assert calls == {"/gone.json": 2, "/mf-manifest.json": 1, "/value.py": 1}
    assert [event["resource_type"] for event in recovered] == ["remote_entry"]

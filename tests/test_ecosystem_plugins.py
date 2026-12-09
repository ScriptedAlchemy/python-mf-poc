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
    (tmp_path / "value.py").write_text("from answer import value\n")
    (tmp_path / "answer.py").write_text("value = 42\n")
    dist = build_project(tmp_path)
    archive, = dist.glob("*.zip")
    archive = "/" + archive.name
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
        yield start, calls, failures, attempted_urls, archive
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


def test_retry_retries_manifest_and_archive_fetches(remote_http):
    from module_federation.plugins import retry

    start, calls, failures, urls, archive = remote_http
    failures["/mf-manifest.json"] = [503, 503]
    failures[archive] = [503, 503]
    attempts, recovered = [], []
    plugin = retry({
        "retry_times": 2,
        "retry_delay": lambda _: 0,
        "add_query": True,
        "on_retry": attempts.append,
        "on_success": recovered.append,
    })
    assert _host(start() + "/mf-manifest.json", plugin).load_remote("demo/value").value == 42
    assert calls == {"/mf-manifest.json": 3, archive: 3}
    assert [event["times"] for event in attempts] == [1, 2, 1, 2]
    assert [event["resource_type"] for event in recovered] == ["manifest", "archive"]
    assert urls == [
        "/mf-manifest.json", "/mf-manifest.json?retryCount=1", "/mf-manifest.json?retryCount=2",
        archive, f"{archive}?retryCount=1", f"{archive}?retryCount=2",
    ]


@pytest.mark.parametrize(
    ("path", "code"), [("manifest", "RUNTIME-003"), ("archive", "RUNTIME-008")]
)
def test_retry_exhaustion_retains_the_first_federation_error(remote_http, path, code):
    from module_federation.plugins import retry

    start, calls, failures, _, archive = remote_http
    path = archive if path == "archive" else "/mf-manifest.json"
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

    start, calls, failures, _, archive = remote_http
    primary, alternate = start(), start()
    failures["/mf-manifest.json"] = [503]
    attempts = []
    plugin = retry({"retry_delay": 0, "manifest_domains": [primary, alternate], "on_retry": attempts.append})
    assert _host(primary + "/mf-manifest.json", plugin).load_remote("demo/value").value == 42
    assert calls["/mf-manifest.json"] == 2
    assert [event["url"] for event in attempts] == [alternate + "/mf-manifest.json"]


def test_retry_falls_back_to_an_alternate_entry(remote_http):
    from module_federation.plugins import retry

    start, calls, _, _, archive = remote_http
    base = start()
    recovered = []
    plugin = retry({
        "retry_times": 1, "retry_delay": 0, "fallback_entry": base + "/mf-manifest.json",
        "on_success": recovered.append,
    })
    assert _host(base + "/gone.json", plugin).load_remote("demo/value").value == 42
    assert calls == {"/gone.json": 2, "/mf-manifest.json": 1, archive: 1}
    assert [event["resource_type"] for event in recovered] == ["remote_entry"]


def test_observability_correlates_http_load_phases_and_reports_failures(remote_http, caplog):
    from module_federation.plugins import observability

    start, _, _, _, archive = remote_http
    events = []
    caplog.set_level("INFO", logger="module_federation.plugins.observability")
    host = _host(start() + "/mf-manifest.json", observability({"on_event": events.append}), alias="shop")
    assert host.load_remote("shop/value").value == 42
    assert [event["event_name"] for event in events] == [
        "before_request", "after_match_remote", "fetch", "fetch", "load_entry", "after_load_entry",
        "before_init_remote", "after_init_remote", "before_get_expose", "after_get_expose",
        "before_execute_factory", "after_execute_factory", "after_load_remote",
    ]
    assert [(event["resource_type"], urlsplit(event["url"]).path) for event in events if event["event_name"] == "fetch"] == [
        ("manifest", "/mf-manifest.json"), ("archive", archive),
    ]
    assert len({event["trace_id"] for event in events}) == 1
    assert {event["request_id"] for event in events} == {"shop/value"}
    assert all(event["duration"] >= 0 for event in events)
    assert events[-1]["status"] == "complete"
    assert [record.federation_event for record in caplog.records] == events

    events.clear()
    with pytest.raises(FederationError) as info:
        host.load_remote("shop/missing")
    assert info.value.code == "RUNTIME-014"
    failures = [event for event in events if event["status"] == "error"]
    assert [event["event_name"] for event in failures][-1] == "after_load_remote"
    assert {event["error_code"] for event in failures} == {"RUNTIME-014"}
    assert {event["request_id"] for event in failures} == {"shop/missing"}
    assert next(event for event in events if event["event_name"] == "after_load_entry")["cached"] is True


def test_observability_records_share_resolution_and_remote_recovery(remote_http):
    from module_federation import ShareArgs
    from module_federation.plugins import observability

    start, _, _, _, _ = remote_http
    events = []
    host = create_instance({
        "name": "consumer", "share_strategy": "loaded-first",
        "shared": {"sample": ShareArgs(version="1.0.0", get=lambda: lambda: 23)},
        "remotes": [Remote("demo", start() + "/mf-manifest.json")],
        "plugins": [
            observability({"on_event": events.append}),
            {"name": "fallback", "error_load_remote": lambda args: {"fallback": True}},
        ],
    })
    assert host.load_share("sample")() == 23
    assert host.load_remote("demo/absent") == {"fallback": True}
    assert any(event["phase"] == "shared_registration" and event["shared"] == "sample" for event in events)
    loaded = [event for event in events if event["event_name"] in ("before_load_share", "resolve_share", "after_load_share")]
    assert [event["event_name"] for event in loaded] == ["before_load_share", "resolve_share", "after_load_share"]
    assert len({event["trace_id"] for event in loaded}) == 1
    assert all(event["request_id"] == "shared:sample" for event in loaded)
    assert events[-1]["event_name"] == "after_load_remote"
    assert events[-1]["recovered"] is True
    assert events[-1]["error_code"] == "RUNTIME-014"


def test_observability_keeps_request_correlation_when_before_request_recovers(remote_http):
    from module_federation.plugins import observability

    start, _, _, _, _ = remote_http
    events = []

    def request(args):
        if args["id"] == "old/value":
            raise ValueError("route changed")

    def recover(args):
        if args["lifecycle"] == "before_request":
            return {"id": "demo/value", "options": args["options"], "origin": args["origin"]}

    host = _host(
        start() + "/mf-manifest.json",
        observability({"on_event": events.append}),
        {"name": "redirect", "before_request": request, "error_load_remote": recover},
    )
    assert host.load_remote("old/value").value == 42
    assert len({event["trace_id"] for event in events}) == 1
    assert {event["request_id"] for event in events} == {"old/value"}
    match = next(event for event in events if event["event_name"] == "after_match_remote")
    assert match["recovered"] and match["error_type"] == "ValueError"


def test_a_remote_load_makes_two_http_requests(remote_http):
    start, calls, _, _, archive = remote_http
    host = _host(start() + "/mf-manifest.json")
    assert host.load_remote("demo/value").value == 42
    assert calls.pop("/mf-manifest.json") == 1
    assert calls == {archive: 1}

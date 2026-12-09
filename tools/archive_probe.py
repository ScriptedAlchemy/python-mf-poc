"""Check same-address releases and parallel archive loads over loopback HTTP."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Thread
from time import perf_counter, sleep

from module_federation import Remote, create_instance
from module_federation.build import build_project

DELAY = 0.25


def project(root, name, source, *, value=None, catalog=None):
    root.mkdir()
    config = f'[tool.federation]\nname = "{name}"\n[tool.federation.exposes]\n"./entry" = "entry"\n'
    if catalog:
        config += f'[tool.federation.remotes]\ncatalog = "{catalog}"\n'
    (root / "pyproject.toml").write_text(config)
    (root / "entry.py").write_text(source)
    if value is not None:
        (root / "late.py").write_text(f"VALUE = {value!r}\n")
    return build_project(root)


def serving(resources, directory, started=None, release=None):
    class Handler(SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path.endswith(".zip") and started is not None:
                started.set()
                if release is None:
                    sleep(DELAY)
                elif not release.wait(5):
                    self.send_error(504)
                    return
            super().do_GET()

    server = resources.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=directory)))
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.025})
    thread.start()
    resources.callback(thread.join)
    resources.callback(server.shutdown)
    return f"http://127.0.0.1:{server.server_port}/mf-manifest.json"


def load(name, entry):
    host = create_instance({"name": "host", "remotes": [Remote(name, entry)]})
    return host, host.load_remote(f"{name}/entry")


def main():
    with TemporaryDirectory() as directory, ExitStack() as resources:
        root = Path(directory)
        source = "def later():\n    import late\n    return late.VALUE\n"
        for with_peer in (False, True):
            catalog = root / f"catalog-{with_peer}"
            url = serving(resources, project(catalog, "catalog", source, value="build-1"))
            host, old = load("catalog", url)
            if with_peer:
                checkout = serving(resources, project(
                    root / "checkout", "checkout", "from catalog import entry\n", catalog=url,
                ))
                _, peer = load("checkout", checkout)
                assert peer.entry is old

            (catalog / "late.py").write_text("VALUE = 'build-2'\n")
            build_project(catalog)
            host.register_remotes([Remote("catalog", url)], force=True)
            new = host.load_remote("catalog/entry").later()
            assert new == "build-2"
            previous = f", checkout sees {peer.entry.later()}" if with_peer else ""
            if with_peer:
                assert previous.endswith("build-1")
            print(f"same-address reload, peer={with_peer}: host sees {new}{previous}")

        def delayed(name):
            started = Event()
            url = serving(resources, project(root / name, name, "VALUE = 7\n"), started)
            return name, url, started

        name, url, started = delayed("solo")
        start = perf_counter()
        assert load(name, url)[1].VALUE == 7
        solo = perf_counter() - start
        assert started.is_set()
        print(f"one remote, {DELAY:.2f} s archive delay: {solo:.3f} s")

        first, second = delayed("first"), delayed("second")
        ready = Barrier(3)

        def parallel(name, url, started):
            ready.wait(5)
            assert load(name, url)[1].VALUE == 7
            assert started.is_set()

        with ThreadPoolExecutor(max_workers=2) as workers:
            pending = [workers.submit(parallel, *remote) for remote in (first, second)]
            start = perf_counter()
            ready.wait(5)
            for future in pending:
                future.result(5)
            both = perf_counter() - start
        print(f"two unrelated remotes, two threads: {both:.3f} s ({both / solo:.3f}× one remote)")
        assert both <= 1.4 * solo

        _, fast = load("fast", serving(resources, project(root / "fast", "fast", source, value=42)))
        started, release = Event(), Event()
        slow_url = serving(resources, project(root / "slow", "slow", "VALUE = 7\n"), started, release)
        with ThreadPoolExecutor(max_workers=2) as workers:
            slow = workers.submit(load, "slow", slow_url)
            try:
                assert started.wait(5)
                start = perf_counter()
                assert workers.submit(fast.later).result(2) == 42
                print(f"first lazy import while another archive is stalled: {(perf_counter() - start) * 1000:.3f} ms")
                assert not slow.done()
            finally:
                release.set()
            assert slow.result(5)[1].VALUE == 7


if __name__ == "__main__":
    main()

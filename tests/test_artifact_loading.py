"""Observable I/O, identity, and concurrency guarantees of artifact loading."""

import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from hashlib import sha256
from threading import Event, Lock
from urllib.request import Request

import pytest

from module_federation import ArtifactCache, FederationError, Remote, ShareArgs, create_instance, manifest_plugin, register_global_plugins
from module_federation.container import Manifest, ManifestRemote, ManifestShared
from module_federation.container.artifacts import FetchPolicy
from module_federation.container.source import LazyArchivedSources, load_sources
from support import spawn, write_distribution, write_import_fixture


class Fixtures:
    def __init__(self, root):
        self.root = root
        self.calls = Counter()
        self.lock = Lock()

    def remote(self, name, *, version="1.0.0", shared=(), code=None, remotes=()):
        path = write_import_fixture(
            self.root / name,
            {"api.py": code or f"value = {name!r}\n", "dependency.py": f"version = {version!r}\n"},
            {"./api": "api"}, name=name, shared=shared, remotes=remotes,
        )
        return Remote(name, f"https://fixtures.invalid/{name}/{path.name}")

    def fetch(self, url, init, info, context):
        relative = url.removeprefix("https://fixtures.invalid/")
        with self.lock:
            self.calls[relative] += 1
        return (self.root / relative).read_bytes()

    @property
    def archives(self):
        return {name: count for name, count in self.calls.items() if name.endswith(".zip")}

    def host(self, remotes, *, loader=None, shared=None):
        return create_instance({
            "name": "host", "remotes": remotes, "shared": shared,
            "plugins": [loader or manifest_plugin(), {"name": "fixtures", "fetch": self.fetch}],
        })


def test_lazy_version_first_negotiates_without_fetching_unused_archives(tmp_path):
    files = Fixtures(tmp_path)
    remotes = [files.remote(name, version=version, shared=[ManifestShared("dependency", version, "bundled")])
               for name, version in (("old", "1.0.0"), ("new", "2.0.0"))]
    host = files.host(remotes, loader=manifest_plugin(lazy_archives=True), shared={
        "dependency": ShareArgs(version="0.0.0", get=lambda: lambda: None, share_config={"required_version": False}),
    })
    assert not files.calls
    factory = host.load_share("dependency")
    assert files.calls == {"old/mf-manifest.json": 1, "new/mf-manifest.json": 1}
    assert factory().version == "2.0.0"
    assert len(files.archives) == 1
    assert next(iter(files.archives)).startswith("new/")
    assert factory() is factory()


def test_installed_provider_does_not_materialize_its_unused_archive(tmp_path, monkeypatch):
    site = tmp_path / "site"
    site.mkdir()
    write_distribution(site, "installed_fixture", "2.0.0", "value = 'installed'\n")
    monkeypatch.syspath_prepend(str(site))
    files = Fixtures(tmp_path / "remotes")
    remote = files.remote("provider", shared=[ManifestShared("installed_fixture", "2.0.0", "installed")])
    host = files.host([remote], loader=manifest_plugin(lazy_archives=True), shared={
        "installed_fixture": ShareArgs(version="1.0.0", get=lambda: lambda: None, share_config={"required_version": False}),
    })
    assert host.load_share("installed_fixture")().value == "installed"
    assert files.calls == {"provider/mf-manifest.json": 1}
    monkeypatch.delitem(__import__("sys").modules, "installed_fixture")


def test_default_preload_keeps_eager_archive_lifetime(tmp_path):
    files = Fixtures(tmp_path)
    remote = files.remote("app")
    host = files.host([remote])
    host.preload_remote(["app"])
    assert len(files.archives) == 1
    for path in (tmp_path / "app").glob("*.zip"):
        path.unlink()
    assert host.load_remote("app/api").value == "app"


def test_lazy_descriptor_never_substitutes_a_rebuilt_release(tmp_path):
    files = Fixtures(tmp_path)
    remote = files.remote("app", code="value = 'old'\n")
    original, = (tmp_path / "app").glob("*.zip")
    original_bytes = original.read_bytes()
    manifest_path = tmp_path / "app" / "mf-manifest.json"
    release_id = Manifest.parse(json.loads(manifest_path.read_text()), str(manifest_path)).release_id
    host = files.host([remote], loader=manifest_plugin(lazy_archives=True))
    host.preload_remote(["app"])
    assert not files.archives
    files.remote("app", code="value = 'replacement'\n")
    original.unlink()
    with pytest.raises(FileNotFoundError) as raised:
        host.load_remote("app/api")
    assert any(release_id in note for note in raised.value.__notes__)
    assert files.calls["app/mf-manifest.json"] == 1
    original.write_bytes(original_bytes)
    assert host.load_remote("app/api").value == "old"
    host.register_remotes([remote], force=True)
    assert host.load_remote("app/api").value == "replacement"


def test_lazy_sources_coalesce_concurrent_first_reads(tmp_path):
    files = Fixtures(tmp_path)
    remote = files.remote("app")
    host = files.host([])
    manifest, source = load_sources(remote.entry, host, lazy=True)
    assert isinstance(source, LazyArchivedSources)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: source.read("api.py"), range(32)))
    assert len(set(results)) == 1
    assert list(files.archives.values()) == [1]
    assert manifest.archive.file in next(iter(files.archives))


def test_cache_reuses_verified_bytes_without_sharing_private_module_state(tmp_path):
    files = Fixtures(tmp_path)
    remote = files.remote("app", code="values = []\n")
    cache = ArtifactCache()
    host = files.host([Remote("left", remote.entry), Remote("right", remote.entry)],
                      loader=manifest_plugin(lazy_archives=True, artifact_cache=cache))
    left = host.load_remote("left/api")
    right = host.load_remote("right/api")
    assert left is not right and left.__name__ != right.__name__
    left.values.append(1)
    assert right.values == []
    assert list(files.archives.values()) == [1]
    assert cache.snapshot()["hits"] == 1
    cache.clear()
    assert cache.snapshot()["bytes"] == 0
    assert right.values == []  # Clearing bytes cannot invalidate initialized containers.


def test_prefetch_is_bounded_context_aware_and_does_not_initialize_shares(tmp_path):
    files = Fixtures(tmp_path)
    remotes = [files.remote(f"app{index}", code=f"# app{index}\nraise AssertionError('not during prefetch')\n") for index in range(5)]
    loader = manifest_plugin(lazy_archives=True, max_parallel_fetches=2)
    host = files.host(remotes, loader=loader)
    context = ContextVar("request", default=None)
    context.set("prefetch-owner")
    entered, release = Event(), Event()
    active = maximum = 0
    lock = Lock()

    def fetch(url, init, info, resource_context):
        nonlocal active, maximum
        assert context.get() == "prefetch-owner"
        with lock:
            active += 1
            maximum = max(maximum, active)
            if active == 2:
                entered.set()
        try:
            assert release.wait(10)
            return files.fetch(url, init, info, resource_context)
        finally:
            with lock:
                active -= 1

    host.loader_hook.lifecycle.fetch.remove_all()
    host.loader_hook.lifecycle.fetch.on(fetch)
    # The invoking application's context is copied into each prefetch worker.
    from contextvars import copy_context
    task = spawn(lambda ctx=copy_context(): ctx.run(loader.prefetch, host))
    try:
        assert entered.wait(5)
        assert maximum == 2
    finally:
        release.set()
    releases = task.result(10)
    assert set(releases) == {remote.name for remote in remotes}
    assert all(len(identity) == 64 for identity in releases.values())
    assert host.module_cache == {}
    assert all(not scope for scope in host.share_scope_map.values())
    assert len(files.archives) == 5
    host.loader_hook.lifecycle.fetch.remove_all()
    host.loader_hook.lifecycle.fetch.on(files.fetch)
    host.preload_remote(["app0"])
    assert len(files.archives) == 5
    assert loader.policy.cache.snapshot()["entries"] == 5
    with pytest.raises(AssertionError, match="not during prefetch"):
        host.load_remote("app0/api")
    assert sum(files.archives.values()) == 5


def test_cache_evicts_to_its_budget_and_failed_reads_retry(tmp_path):
    files = Fixtures(tmp_path)
    first, second = files.remote("first"), files.remote("second")
    size = max(path.stat().st_size for path in tmp_path.glob("*/*.zip"))
    loader = manifest_plugin(artifact_cache=ArtifactCache(size))
    host = files.host([first, second], loader=loader)
    loader.prefetch(host, ["first"])
    loader.prefetch(host, ["second"])
    assert loader.policy.cache.snapshot()["bytes"] <= size
    loader.prefetch(host, ["first"])
    assert sorted(files.archives.values()) == [1, 2]
    archive, = (tmp_path / "second").glob("*.zip")
    good = archive.read_bytes()
    archive.write_bytes(b"invalid")
    with pytest.raises(FederationError) as error:
        loader.prefetch(host, ["second"])
    assert error.value.code == "RUNTIME-016"
    assert loader.policy.cache.snapshot()["pending"] == 0
    archive.write_bytes(good)
    loader.prefetch(host, ["second"])
    assert sorted(files.archives.values()) == [2, 3]


@pytest.mark.parametrize("contents, expected_size", [(b"wrong", 5), (b"valid", 6)])
def test_cache_itself_verifies_acquisitions_before_retaining_bytes(contents, expected_size):
    cache = ArtifactCache()
    digest = sha256(b"valid").hexdigest()
    with pytest.raises(FederationError) as error:
        cache.get_or_load(digest, expected_size, lambda: contents)
    assert error.value.code == "RUNTIME-016"
    assert cache.snapshot()["entries"] == 0
    assert cache.snapshot()["pending"] == 0
    assert cache.get_or_load(digest, 5, lambda: b"valid") == b"valid"


def test_explicit_manifest_plugin_is_used_and_propagates_to_nested_remotes(tmp_path):
    child = write_import_fixture(tmp_path / "child", {"api.py": "value = 7\n"}, {"./api": "api"}, name="child")
    parent = write_import_fixture(tmp_path / "parent", {"api.py": "from child import api\n"}, {"./api": "api"},
                                  name="parent", remotes=[ManifestRemote("child", str(child))])
    loader = manifest_plugin(lazy_archives=True, artifact_cache=ArtifactCache(), max_parallel_fetches=2)
    host = create_instance({"name": "host", "remotes": [Remote("parent", str(parent))], "plugins": [loader]})
    assert host.options.plugins == [loader]
    assert host.load_remote("parent/api").api.value == 7
    container = host.module_cache["parent"].remote_entry_exports
    assert container.instance.options.plugins[0] is loader
    assert isinstance(container.source, LazyArchivedSources)
    assert loader.policy.cache.snapshot()["entries"] == 2


def test_global_manifest_policy_is_honored_without_a_local_override(tmp_path):
    files = Fixtures(tmp_path)
    remote = files.remote("app")
    loader = manifest_plugin(lazy_archives=True)
    applied = []
    loader["apply"] = lambda instance: applied.append(instance)
    register_global_plugins([loader])
    host = create_instance({
        "name": "host", "remotes": [remote],
        "plugins": [{"name": "fixtures", "fetch": files.fetch}],
    })
    host.preload_remote(["app"])
    assert files.calls == {"app/mf-manifest.json": 1}
    container = host.module_cache["app"].remote_entry_exports
    assert isinstance(container.source, LazyArchivedSources)
    assert loader in host.options.plugins and loader in container.instance.options.plugins
    assert applied == [host, container.instance]


def test_explicit_manifest_policy_wins_global_policy_in_nested_containers(tmp_path):
    child = write_import_fixture(tmp_path / "child", {"api.py": "value = 7\n"}, {"./api": "api"}, name="child")
    parent = write_import_fixture(tmp_path / "parent", {"api.py": "from child import api\n"}, {"./api": "api"},
                                  name="parent", remotes=[ManifestRemote("child", str(child))])
    register_global_plugins([manifest_plugin(lazy_archives=False)])
    local = manifest_plugin(lazy_archives=True)
    host = create_instance({"name": "host", "plugins": [local], "remotes": [Remote("parent", str(parent))]})
    assert host.load_remote("parent/api").api.value == 7
    parent_container = host.module_cache["parent"].remote_entry_exports
    child_container = parent_container.instance.module_cache["child"].remote_entry_exports
    assert isinstance(parent_container.source, LazyArchivedSources)
    assert isinstance(child_container.source, LazyArchivedSources)
    assert parent_container.instance.remote_handler.hooks.registered_plugins["python-manifest-loader"]["load_entry"].__self__ is local


def test_transport_queue_timeout_releases_slots_after_errors(monkeypatch):
    from module_federation.container import artifacts
    entered, release = Event(), Event()
    policy = FetchPolicy(timeout=0.05, max_parallel=1)
    seen = []

    def fail(request, timeout):
        seen.append(timeout)
        entered.set()
        assert release.wait(5)
        raise OSError("connection failed")

    monkeypatch.setattr(artifacts, "urlopen", fail)
    first = spawn(lambda: policy.fetch(Request("https://fixtures.invalid")))
    try:
        assert entered.wait(5)
        with pytest.raises(TimeoutError, match="transport slot"):
            policy.fetch(Request("https://fixtures.invalid"))
    finally:
        release.set()
    with pytest.raises(OSError, match="connection failed"):
        first.result(5)
    with pytest.raises(OSError, match="connection failed"):
        policy.fetch(Request("https://fixtures.invalid"))
    assert len(seen) == 2
    assert all(0 < timeout <= 0.05 for timeout in seen)


@pytest.mark.parametrize("options", [
    {"timeout": 0}, {"timeout": float("inf")}, {"timeout": True},
    {"max_parallel_fetches": 0}, {"max_parallel_fetches": True},
    {"lazy_archives": "yes"}, {"artifact_cache": {}},
])
def test_invalid_loader_settings_fail_before_use(options):
    with pytest.raises((ValueError, TypeError)):
        manifest_plugin(**options)


def test_prefetch_rejects_unknown_and_non_manifest_remotes(tmp_path):
    loader = manifest_plugin()
    host = create_instance({"name": "host", "plugins": [loader]})
    with pytest.raises(FederationError) as error:
        loader.prefetch(host, ["missing"])
    assert error.value.code == "RUNTIME-004"
    host.register_remotes([Remote("custom", "custom://entry", type="custom")])
    with pytest.raises(ValueError, match="manifest remote"):
        loader.prefetch(host)


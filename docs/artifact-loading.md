# Artifact loading and release lifetime

The default loader still downloads and verifies the manifest's complete archive
when initializing a remote entry. Existing eager preload behavior is unchanged.
An explicit loader can defer code acquisition, share verified bytes, and bound
HTTP concurrency:

```python
from module_federation import ArtifactCache, Remote, create_instance, manifest_plugin

cache = ArtifactCache(max_bytes=32 * 1024 * 1024)
loader = manifest_plugin(
    lazy_archives=True,
    artifact_cache=cache,
    timeout=15,
    max_parallel_fetches=4,
)
host = create_instance({
    "name": "shop",
    "remotes": [Remote("catalog", "https://example.com/catalog/mf-manifest.json")],
    "plugins": [loader],
})

# Optional warming: no remote expose, shipped plugin, or shared factory runs.
release_ids = loader.prefetch(host, ["catalog"])
pricing = host.load_remote("catalog/pricing")
print(cache.snapshot())
```

The loader's options also apply to nested manifest remotes. A host's explicit
manifest plugin takes precedence over a globally registered manifest plugin.
The built-in default is added only when neither supplies a manifest policy.

## Discovery, loading, and prefetch

With `lazy_archives=True`, version-first negotiation reads and validates provider
manifests but does not acquire unused archives. A bundled module's first import,
package resource read, or bundled metadata lookup acquires and verifies the
archive. Installed providers can satisfy a share without acquiring their
container's code. Runtime plugins and eager shared imports still execute at
their established lifecycle points and may therefore require code immediately.

`host.preload_remote(...)` initializes the remote entries and their share scopes;
under the lazy loader it can finish without downloading their archives.
`loader.prefetch(...)` downloads and verifies artifacts without initializing
containers or registering shares. It uses a bounded worker pool and carries the
caller's context variables into fetch callbacks. All requested acquisitions
finish before a failure is raised. Its return value maps remote names to the
release identities observed during prefetch.

Prefetch does not promote or pin a deployment: normal loading reads the current
manifest again. If the producer has published a different release, normal loading
validates that descriptor and acquires its corresponding bytes. An explicit
prefetch enables a 64 MiB cache when the loader has no supplied cache.

The global runtime entry cache retains its existing `(remote name, entry)`
identity. Hosts sharing that identity may reuse an already acquired descriptor
and container. Configure loader policy consistently for a shared entry; use
separate registrations or immutable release URLs for independent deployments.

## Keep the code and descriptor from one release

A descriptor has registered providers and may have influenced share selection
before its deferred code is requested. Substituting a newer manifest at that
point would execute code from a different release against the earlier contract.
Deferred acquisition therefore stays pinned to the original manifest's archive
digest and size. A missing archive reports the pinned release identity; a
transient failure can retry the same archive. It never refreshes the descriptor
implicitly. Re-register a replacement explicitly to load a different release.

The builder cleans superseded local output archives. For deferred production
loading, publish each release at an immutable location and keep that location
available for its active consumers, or warm the required archives before the
producer retires them. Cache warming is best effort: eviction can require a
later fetch. The default eager loader continues to support local output
replacement because initialized entries already retain verified bytes.

## Cache and transport boundaries

`ArtifactCache` holds an LRU of bytes keyed by SHA-256 and size. Concurrent
misses join one acquisition. Failed acquisitions are not retained. Separate
containers still have separate private module identities and initialization;
sharing bytes cannot create a new singleton or change a negotiated provider.
`clear()` evicts retained cache bytes without interrupting active acquisitions
or invalidating initialized modules.

The byte budget bounds retained cache entries. Active containers retain their
own archive references, and executing modules and in-flight downloads consume
additional memory. Release leases and retirement govern container lifetimes;
the byte cache is not a bound on all process memory.

`timeout` limits waiting for a built-in HTTP transport slot and gives the
connection/socket operations the remaining timeout. It is not a hard total
response deadline. `max_parallel_fetches` bounds built-in HTTP operations and
prefetch workers. Custom fetch hooks own their own transport and timeouts;
ordinary hook invocations do not hold a built-in transport slot. No runtime
bookkeeping lock is held while fetching, waiting, importing, or executing hooks.

## Measure before changing the archive format

`tools/benchmark_artifacts.py` reports JSON for eager cold loading, lazy cold
loading, bounded prefetch, and a fresh host reusing warm bytes. It measures real
loopback HTTP requests and first use of the highest-version provider, with an
optional, explicitly reported latency per response. Every host performs the
same version-first negotiation. The prefetch result includes its acquisition
cost and the subsequent normal manifest reads.

```sh
python tools/benchmark_artifacts.py --remotes 1 10 50 --repeats 3 --latency-ms 2
```

One measured run on Linux x86-64, CPython 3.12.16, with approximately 64 KiB per
archive, four prefetch workers, and 2 ms simulated response latency produced
these medians across three samples:

| Remotes | Eager cold | Lazy cold | Prefetch plus first use | Warm bytes, new host |
| --- | ---: | ---: | ---: | ---: |
| 1 | 11.26 ms | 9.38 ms | 14.03 ms | 5.36 ms |
| 10 | 87.17 ms | 51.30 ms | 84.54 ms | 41.53 ms |
| 50 | 482.98 ms | 221.37 ms | 392.28 ms | 210.72 ms |

For 50 remotes, lazy cold loading requested 50 manifests and one archive, versus
50 manifests and 50 archives eagerly. Transferred bytes fell from 3,341,952 to
123,886 in this fixture. The warm case still requested 50 manifests but no
archives. These are development measurements for this workload, not a production
latency guarantee. Descriptor discovery remains sequential and can dominate
once unused archive I/O is removed. Prefetch is useful when the application
expects to consume many remote archives; it deliberately downloads more than
the single winning share requires. Run the benchmark against representative
payload sizes and latency before considering chunked archives or a persistent
artifact store.

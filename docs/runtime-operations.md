# Runtime operations and compatibility

The container protocol and dependency negotiation follow Module Federation's
runtime model. Python provides its own artifact loader, module namespaces,
thread coordination, resource readers and application deployment helpers.
Remote functions execute in the host process after their modules load.

## Prepare and promote a release

`ReleaseManager` separates preparing a candidate from directing new work to it.
Each candidate receives a unique internal remote registration. Existing leases
keep the previous registration alive until all their work finishes.

```python
from module_federation import Remote, create_instance
from module_federation.operations import ReleaseManager

host = create_instance({"name": "application"})
manager = ReleaseManager(host)

candidate = manager.prepare(
    Remote("catalog", "https://releases.example/catalog/mf-manifest.json"),
    exposes=["pricing"],
    validate=lambda release: callable(release.exports["pricing"].total_cents),
)
manager.promote(candidate)

with manager.lease("catalog") as release:
    total = release.exports["pricing"].total_cents(3)

manager.close(wait=True)
```

The application must retain a lease for the full operation. For HTTP responses,
that includes streaming and background work that still needs the old code.
`promote()` atomically changes the release returned by new leases and retires
its predecessor. A prepared candidate can instead be discarded with `retire()`.
Validation may raise or return `False`; rejection preserves the active release.
Retirement requested during validation also rejects preparation. Cleanup waits
until the validator finishes, so its private imports remain available meanwhile.

The manager's logical name is used by `lease()`. It does not redirect arbitrary
`host.load_remote("catalog/...")` calls or rewrite another container's declared
remote imports. Applications bind their work through the manager. Its generated
registration names are owned by the manager; do not register or remove those
names independently, and keep plugins from renaming them.

Use `ReleaseManager` as a context manager or call `close()` at shutdown. The
default close requests retirement; `close(wait=True, timeout=...)` additionally
waits for preparations, active leases and cleanup. Repeated calls do not repeat
cleanup. Waiting while holding the lease that the same thread/task must release
cannot make progress. Waiting for a manager or release from its own preparation
or cleanup callback is rejected explicitly; reentrant `close(wait=False)` is
supported.

Run the framework-neutral example from a checkout:

```sh
python examples/rollout/run_demo.py
```

It builds three real artifacts, rejects a bad candidate, promotes a good one
while an old request remains in flight, verifies that both requests finish with
their respective code, and checks cleanup. The storefront retains its
framework-specific route/state adapter and original named-registration API.

### Reference lifetime and cleanup

`Release.exports` is a read-only mapping of requested expose names to their real
Python objects. A lease protects the entire container import scope, including
imports performed later inside functions. After retirement, escaped Python
objects still exist, but further private imports and resource reads can fail.
Keep their lease until the application no longer uses them.

An optional synchronous `cleanup(release)` callback runs once, after the final
lease finishes and before the manager removes the registration. It can therefore
still use private imports. It also runs when a fully loaded candidate fails
validation. A load that fails before the candidate exists still unregisters its
partial container. Application side effects performed during module import or
validation are not a transaction and require application-specific cleanup.

Cleanup errors do not prevent registration removal. A lease's exit preserves
the result or exception of the leased work and records cleanup failure on
`release.cleanup_error`. `release.wait_retired()` and `close()` report these
failures. A promotion remains committed if retiring its predecessor reports a
cleanup error. `manager.snapshot()` exposes active/retiring releases and a bounded
history of scalar metadata. It does not retain retired module objects; the
default history limit is 100 and can be changed with `history_limit=`.

Staging isolates registrations and private import namespaces. Providers still
join the configured share scopes, and already shared modules keep normal
singleton behavior. Validation can observe or mutate shared application state.
Applications requiring independent singleton populations must use distinct
scope bindings or separate hosts/processes as appropriate.

### Async applications

`aprepare`, `apromote`, `aretire`, `aclose`, and `alease` use the same lease
accounting. Blocking loading and cleanup run in worker threads.

```python
candidate = await manager.aprepare(remote, exposes=["api"], validate=validate)
await manager.apromote(candidate)
async with manager.alease("catalog") as release:
    response = await release.exports["api"].handle(request)
```

Callbacks remain synchronous, while exposed modules may export ordinary async
functions such as `handle`. Cancellation of a preparation is deferred until the
worker finishes, then its unclaimed candidate is retired. Cancellation does not
roll back a completed promotion. Cleanup failures are reported while unwinding.
`release.await_retired(timeout=...)` waits without occupying a worker thread and
can be cancelled independently. `aclose(wait=True)` also waits for preparation
and leases without occupying an executor worker; cleanup still runs off the
event-loop thread.

## Inspect state and explain a share choice

```python
from module_federation.inspection import RuntimeTrace, explain_share, snapshot

state = snapshot(host)
preview = explain_share(host, "pydantic", scope="default")
with RuntimeTrace(host, capacity=100) as trace:
    host.load_remote("catalog/pricing")
events = trace.events()
```

`snapshot()` returns JSON-safe registrations, loaded release identities,
available source-load state, declared providers, scope identities and consumers.
`provider_identity` correlates selected providers with `provider_releases`,
including nested loaded containers. IDs for scopes/providers are opaque,
process-local identifiers; release IDs identify artifacts.

`explain_share()` previews the existing default selection policy. Arguments
omitted from the call inherit the host's declaration. `required_version=False`
disables the range restriction. The result includes candidates, the relevant
scope, selected provider/version, warning or strict mismatch, and a reason.
It does not initialize `version-first` remotes. A later load can discover more
providers or invoke plugins that change the result; the preview explicitly
reports whether relevant plugin overrides are installed.

`RuntimeTrace` records actual selected providers and load errors/recovery through
observer hooks. Its bounded events contain scalar metadata, not module objects
or source code. Context exit or `close()` detaches it. Pair the observed selection
with a snapshot to locate its release and share scope. Expose events record the
bound entry's release identity. The later remote-completion event has no bound
entry in its hook payload and labels release provenance unavailable; it never
attributes a completed old request to a newer registration found in the cache.

The inspection helpers do not fetch archives or invoke resolution hooks. Creating
a host from project configuration may already import and apply its explicitly
configured local runtime plugins. CLI inspection with `--load` is an explicit
request to initialize remotes before taking the snapshot.

## Synchronous callback diagnostics

Runtime plugin hooks, container `init/get`, shared getters, factory callbacks
and custom share resolvers are synchronous. Async callback declarations fail
with `SynchronousCallbackError`; a synchronous callback returning an awaitable
also receives a targeted error. Newly returned bare coroutines are closed to
avoid a second unawaited-coroutine warning. Application-owned tasks/futures are
not cancelled by this diagnostic.

`aload_remote` and `aload_share` run this pipeline in a worker thread. They do
not make callbacks asynchronous. A synchronous factory returning an async
function as an exported value is valid; returning the function and invoking it
are separate operations.

Hooks dispatch a snapshot of their listeners. Registering/removing a listener
during dispatch affects the next emission. `hook.on(callback, prepend=True)`
places a guard before ordinary listeners, including a series listener that
returns `False`. Callbacks run outside the hook's mutation lock.

## Resources and distribution metadata

Bundled packages can use standard APIs inside a container:

```python
from importlib import metadata, resources

template = resources.files("my_package").joinpath("templates/page.html").read_text()
version = metadata.version("my-distribution")
```

The loader supplies virtual, read-only archive paths. `files()` accepts imported
package objects and local package strings, including negotiated shared package
providers. `as_file()` can temporarily materialize a resource when a library
requires a real filename. Code that directly expects a real file beside
`__file__` still needs an installed package or adaptation to resource APIs.

The scoped `importlib.metadata` view reads the container's root `.dist-info`
records. Owned distributions take precedence over host installations and retain
their exact PEP 440 versions. `distribution`, `version`, `metadata`, `files`,
`requires`, `entry_points` and `packages_distributions` are supported. Loading a
bundled entry point resolves its module inside its container. Names absent from
the archive fall back to host metadata. Explicit `distributions(path=...)`
requests retain normal Python path behavior.

This view describes the container's bundled distributions. Use runtime inspection
for the provider actually chosen for a consumer's shared import. Neither resource
nor metadata construction adds paths to `sys.path` or changes global distribution
discovery. Source bytes are acquired only when the APIs need them, and retired
scope objects reject later resource/metadata reads.

## JavaScript compatibility contract

The reference is `module-federation/core@2f10c6cfe89354c7d6a093f7b006acd9ef99333d`
(`2.9.7`). The claim is a supported runtime contract, not JavaScript artifact
interchange or every bundler feature.

| Behavior | Python contract | Verification |
| --- | --- | --- |
| Container initialization and exposed factories | Adopts host scopes, initializes nested remotes, separates factory acquisition from execution | Container/import tests and focused nested-init trace |
| Shared dependency selection | Same supported range, singleton, loaded-first, version-first and ordering rules | Both recorded 400-scenario oracles plus focused traces |
| Singleton identity | Scoped provider selection; bundled modules retain Python module identity | Scope matrix and threaded sharing tests |
| Scope isolation | Distinct bound scope objects can have distinct container instances | Nested remote lifetime and named-scope traces |
| Failed shared acquisition | Concurrent consumers join one acquisition; the failure is retained | Threaded tests and repeated-getter-failure trace |
| Forced registration | New resolutions use the replacement; held objects are not rewritten | Replacement/import tests and alias-force trace |
| Lifecycle hooks | Corresponding interception/observer points, synchronous Python callbacks | Hook, trace and async-diagnostic tests |
| Async core | Thread-backed async entry points; Python imports and callbacks remain synchronous | Async loading and release cancellation tests |
| Artifacts and preload | Python manifests and verified source archives; Python loading/preload contract | Artifact, source and manifest tests |
| Shared `eager` | Negotiation metadata; no webpack eager-entry packaging | Negotiation oracle |
| Shared layers/tree shaking | Not implemented | Explicit boundary; `test_layering.py` checks code organization, not share layers |
| Package versions | Semver negotiation plus separately preserved exact distribution metadata | Config/version and scoped metadata tests |
| HMR integration | Explicit replacement and leased release promotion; application owns update detection/state handoff | Rollout demo and lifecycle tests |
| Native extensions | Installed in the process; source namespaces are not separate native-package environments | Packaging constraints and installed-provider tests |

The 800 original scenarios contain 3,584 sequential load operations. Their
semver/name-matching tables are repeated across both recordings. Sixteen rows
per recording for `>=0.0.0` are deliberately excluded because Python follows
npm-semver's result instead of the pinned runtime's known discrepancy.

The additional `oracle-traces.json` records six focused scenarios with 25
operations: multiple packages/named scopes, scoped singletons, alias replacement,
getter failures/recovery, a nested initialization cycle and strict mismatch.
Both result counts and full values/event traces/final scopes are compared.
Python-specific threaded imports, cleanup and resources remain separate tests;
these recordings do not claim to cover every Promise interleaving or JS asset
loader.

### Regenerate the focused traces

Normal tests need only Python and pytest; the fixture is committed. Regeneration
requires Node and an optional esbuild installation outside the repository.

1. Check out the pinned upstream commit, using sparse paths
   `packages/runtime-core`, `packages/sdk`, and `packages/error-codes`.
2. Bundle `packages/runtime-core/src/index.ts` for Node as CommonJS, defining
   `__VERSION__` as the string `2.9.7` and `ENV_TARGET` as the string `node`.
   Alias `@module-federation/sdk` to `packages/sdk/src/index.ts`,
   `@module-federation/error-codes` to `packages/error-codes/src/index.ts`, and
   `@module-federation/error-codes/browser` to its `src/browser.ts`.
3. Run `node tools/oracle/traces.cjs /path/to/runtime-core.cjs > tools/oracle/oracle-traces.json`.
4. Run `python -m pytest tests/test_oracle.py`. Review changes to scenarios and
   recorded outcomes together. Do not regenerate the existing random profiles
   simply to accept a behavioral difference.

Primary upstream implementations:
[container initialization](https://github.com/module-federation/core/blob/2f10c6cfe89354c7d6a093f7b006acd9ef99333d/packages/webpack-bundler-runtime/src/initContainerEntry.ts),
[sharing](https://github.com/module-federation/core/blob/2f10c6cfe89354c7d6a093f7b006acd9ef99333d/packages/runtime-core/src/shared/index.ts),
[selection](https://github.com/module-federation/core/blob/2f10c6cfe89354c7d6a093f7b006acd9ef99333d/packages/runtime-core/src/utils/share.ts),
and [remote lifecycle](https://github.com/module-federation/core/blob/2f10c6cfe89354c7d6a093f7b006acd9ef99333d/packages/runtime-core/src/remote/index.ts).

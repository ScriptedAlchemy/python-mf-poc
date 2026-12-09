# Design and findings

The runtime follows the JS runtime-core layout. The container layer handles
archive loading and Python's import system. The [mapping](mapping.md) lists
the corresponding APIs.

## Runtime behavior and the oracle

The oracle generator runs scenarios against
`@module-federation/runtime-core` v2.9.7. The Python replay compares remote and
share loads, warning and error text, and the final share scopes. The sparse
recording covers empty scopes that the original seed sequence missed.

```bash
python tools/oracle/replay.py . tools/oracle/oracle.json
python tools/oracle/replay.py . tools/oracle/oracle-sparse.json
```

Each recording matches 400 of 400 sharing scenarios, 464 of 464 scored semver
rows, and 11 of 11 remote matches.

Two details affect the result. An empty scope object is truthy in JS. The
port binds an existing empty scope by reference so an earlier remote sees
providers that join later. The runtime also follows the shallow copy in
`setShared`. The `use_in` list remains shared by the declaration and the
scope record.

`ShareArgs` carries caller input. Formatting fills a `Shared` record with a
version, scope list, strategy, and `ShareConfig`. It supplies a getter for
`lib` or a getter whose factory raises when neither was declared. An entry
that provides its own share scope can supply a record with an empty getter
and fill it later. The explicit partial type is `ShareRequest`. The load-time
merge can start without a declared share and receive only a scope or version
constraint. The runtime uses that request for resolution. It publishes
providers as `Shared` records.

## Synchronous core

Python's `import` completes synchronously, including inside an async
application. The port uses one synchronous `load_share` with the JS
`loadShare` rules. A miss returns `False`. `aload_remote` and `aload_share`
run the synchronous operation in `asyncio.to_thread`.

A `Loading` runs an acquisition at most once and stores its result or
exception. A failed shared acquisition keeps its exception. A failed entry
load removes its own entry-cache record so a later request can retry.

## Locks and waiting

Python's per-module import lock serializes execution of a qualified module.
A `Loading` serializes an entry load, container initialization, or shared
getter. The first caller runs the acquisition. Other callers wait on an
event. The reentrant `federation_lock` protects runtime bookkeeping,
including options, scopes, and entry and module caches.

The lock-order rule is that `federation_lock` is always the last lock a
thread takes. A thread that holds it does none of the following.

- Import a module or take an import lock.
- Read a file, fetch a URL, or write a log record.
- Wait for a `Loading`.
- Call a plugin hook, shared getter, factory, or container method.

A thread can acquire `federation_lock` while it holds an import lock or
runs a `Loading`. A caller finds or creates a `Loading` under the lock,
releases the lock, then asks for the result. Remote removal collects entries
under the lock and disposes them after release. The lock scope tests observe
hooks, fetches, getters, factories, and module execution.

Before blocking, `Loading.result` follows the thread-to-acquisition wait
graph. A cycle raises `CircularLoading`. A caller initializing a sharing
cycle can skip the wait, as JS skips a remote whose initialization is in
progress. Entry and init work finish before an exposed module's factory
imports it. A shipped runtime plugin can execute when the entry loads.

Two decisions account for thread interleaving.

- Version selection and registration treat a shared record another thread
  is acquiring as loaded. The acquiring thread still sees its own record as
  unloaded.
- `load_share` selects with the lock released so the resolver hook can run.
  It checks that the choice is still current under the lock before claiming
  the provider.

`init_options` and `register_shared` commit shared additions against the
current options under the lock. Their registration hooks run outside the
lock. The `init` hook sees the published options.

## Source archives and replacement

The builder writes sorted ZIP entries with fixed timestamps and attributes.
ZIP storage uses no compression, so the archive bytes do not depend on a
compressor version. The manifest stores the filename, SHA-256 digest, and
size. The runtime fetches the manifest and the archive. A fresh successful
HTTP load without retries takes two requests. File entries read the same
artifacts from disk.

The loader verifies the digest and size before it creates the container.
The archive's member names tell the import system where to read owned
source. Module origins combine the archive location with the member path.
The loader saves source lines in `linecache` for tracebacks.

An existing container holds its archive in memory. When a host force
registers the same address, its next load can see the new release. Another
container that holds the previous entry can still run old module code and
import its other modules from the old archive.

Run `python tools/archive_probe.py` from the installed environment to check
replacement and parallel loading over HTTP. With a 250 ms archive delay,
one remote took 0.255 s and two unrelated remotes on two threads took
0.264 s. The first lazy import in an already loaded remote took 0.144 ms
while another archive request was held at the server. In both rebuild rows
the host saw build 2. Checkout, when present, still saw build 1.

## Module isolation

The port uses a per-container `__import__` and registers owned modules under
real `__mf__.<container>.<module>` names. The import hook follows the code
into functions, threads, coroutines, and PEP 810 lazy imports. The qualified
names let Python's import system handle module locking, circular imports,
parent-package bindings, and removal after a failed import. They also let
Pydantic, `typing.get_type_hints`, and pickle find a class's module.

An ambient context variable did not follow a function once it returned to
host code or another thread. Qualified packages alone required private
imports to be relative and left shared packages under process-global names.
The per-container import hook and qualified modules address both cases.
`tests/test_scope_matrix.py` exercises these paths against local containers.

For an absolute name, the container checks remote names and aliases first,
declared shares second, and owned modules third. External names go to
Python. A bundled package that imports itself gets its own copy. Relative
imports use the module's `__package__`.

An import of `importlib` gives the container a proxy with scoped
`import_module` and `__import__` functions. Other attributes come from the
real `importlib`. When a `resolve_import` listener is registered, absolute
imports pass through the waterfall before dispatch. With no listener, the
container binds its default import function directly.

## Remote lifecycle

A forced registration removes the calling instance's previous registration
and cache reference. If another instance holds the container, it keeps its
qualified modules and providers. Distinct entries with the same name have
independent provider ownership.

When the final cache holder releases an entry, the runtime removes unused
providers by identity. A loaded provider that another instance uses keeps
the container alive. Without a retained provider, the runtime releases the
container and its outgoing cache references. It purges the qualified module
names and drops traceback lines once no scope uses the same origin. Fresh
imports through a released scope raise `ImportError`. Process-wide scope
serials prevent the loader from reusing a released name.

## Shared packages

The share key is the import name. An installed share registers the version
of the distribution in the consuming process. A container without the
installed package only consumes the share. A bundled share provides its
own copy from the archive. The builder converts PEP 440 versions to semver.
It pads or truncates the release to three components and carries over
prerelease tags. It drops epochs, post releases, and local version tags.

A consuming container first asks the scope with its consume config. If
nothing matches, the container uses its own provider. A consume-only share
with no matching provider raises `RUNTIME-012`.

## Limitations

- Remote code runs with full trust. The digest checks the archive against
  the manifest. Trust in that manifest comes from where you obtained it.
  The import policy is a guardrail. Code can import through other routes.
- A thread waiting for a Python import lock is invisible to the
  `Loading` wait graph. A thread waiting on a `Loading` is invisible to the
  Python import lock detector. A plugin or getter that spans both can
  cause an undetected deadlock.
- With circular imports on two threads, Python can return a module that
  is still executing to one of those threads. This also applies to cycles
  across remote modules.
- A singleton is one object per share scope. Hosts on separate scopes can
  resolve different providers.
- A library outside the container, or code that uses the real process
  `importlib` through `sys.modules`, imports through the process.
- `importlib.metadata` reads host metadata. Bundled packages can use
  `__federation__` to read the version recorded at build time.
- Bundled distributions must be pure Python. Install native extensions in
  the consuming process. The loader reads Python source from the archive.
  Code that opens a file next to its `__file__` needs a real file path.
- A retained share has no explicit release API. Its container can stay live
  for the life of the process. Pickles naming a released scope cannot load.
  An import still executing when its scope is released fails.
- The builder stages a release before renaming it into place. The output
  path can be absent between the two renames. A request during publication
  can fail if the manifest it received refers to an archive that the new
  release replaced.
- Type stubs reflect static declarations and annotations. Dynamic exports
  and unannotated types have limited coverage. Use importable names for
  remote names or aliases and expose paths. Include type information for
  dependencies your annotations refer to.
- Share layers, tree shaking, snapshots, preload assets, and bridge hooks
  are outside this port.

# Design and findings

This page explains how the port is built and why. For names, see [the JS to Python mapping](mapping.md). For use, see the [README](../README.md).

## The runtime is a port, checked against the JS

`module_federation/runtime/` follows `packages/runtime-core/src` file by file: `core.ts`, `shared/index.ts`, `utils/share.ts`, `remote/index.ts`, `module/index.ts`, `utils/load.ts`, `utils/hooks`, `utils/plugin.ts`, `utils/semver`, and the error codes. It uses only the standard library and imports nothing from `container/`, `config`, `build`, `cli` or `server`.

The JS runtime is the authority, and a differential oracle enforces that. `tools/oracle/oracle.cjs` bundles upstream v2.9.7 from source, runs seeded scenarios through it, and records the answers. A scenario wires 2 or 3 instances as raw containers with random `singleton`, `eager`, `strictVersion`, `requiredVersion`, `shareStrategy`, and provide-or-consume choices, then runs `loadShare` and `loadRemote` steps. `tools/oracle/replay.py` runs the same scenarios against this port and compares every step's outcome, warning and error text, and the final share scope (`from`, `loaded`, `useIn`) of every instance.

```bash
python tools/oracle/replay.py . tools/oracle/oracle.json
python tools/oracle/replay.py . tools/oracle/oracle-sparse.json
```

Both recordings match: semver 464/464, remote id matching 11/11, and 400/400 sharing scenarios in each file. `tests/test_oracle.py` runs both under pytest.

Python 3.12 with the example dependencies passed 305 tests and skipped the PEP 810 test. Python 3.15 with pytest passed 298 tests and skipped the storefront suite. Python 3.11 with pytest passed 297 tests and skipped both.

Two kinds of defects showed up only under the oracle:

- **JS truthiness.** An empty object or array is truthy in JS and falsy in Python. The port first replaced an existing but empty host share scope with a new dict, so a remote initialized earlier stopped sharing the host's scope. The fix is `js_falsy` and identity checks wherever upstream tests an object. `oracle-sparse.json` exists because the first recording never produced that shape. Its generator seeds were so correlated that every scenario had three instances.
- **Object identity.** `setShared` creates a scope record as a shallow copy, so `useIn` stays one list shared by the options entry, the merged share info, and the record. The port copies records the same way.

## Synchronous core

An `import` statement is synchronous, and a running asyncio loop cannot be re-entered to await a loader. A remote or shared import inside container code must finish inside `__import__`, so the core is synchronous:

- `loadShare` and `loadShareSync` become one `load_share`, with `loadShare`'s rules. A miss returns `False`.
- A provider's `loading` promise becomes a `Loading` that runs at most once and keeps its outcome. A failed acquisition stays failed and raises the same exception again, as the cached rejected promise does in JS.
- `aload_remote` and `aload_share` run the synchronous call in `asyncio.to_thread`.

## Locks and waiting

A federation call can wait in three places.

- **Python's per-module import locks.** The import system holds a module's lock while the module executes. A second thread that imports the same module waits for it.
- **`Loading`.** The JS `loading` promise. The entry cache, `Module.init`, and a share's getter each run through one. The first thread to ask runs the acquisition. Every other thread waits on an event and holds no lock.
- **`federation_lock`.** One re-entrant lock for the bookkeeping: share scopes, options, module caches, the entry cache, and the scope registry.

The lock-order rule is that `federation_lock` is always the last lock a thread takes. A thread that holds it does none of the following:

- import a module, or do anything else that takes an import lock
- read a file, fetch a URL, or write a log record
- wait for a `Loading`
- call a plugin hook, a shared getter, a factory, or a container's `init`, `get` or `dispose`

A thread can take `federation_lock` while it holds an import lock or runs a `Loading`, because nothing that holds `federation_lock` waits for either. `tests/test_lock_scope.py` records whether the lock is held in every hook, getter, factory, fetch, and module body.

"Load exactly once" comes from `Loading`, not from the lock. Each caller takes `federation_lock` to find the `Loading` or to create it, releases the lock, and then asks the `Loading` for its result. A removal collects the containers that nothing holds any more under the lock and disposes them after it releases the lock.

A thread that would wait for a `Loading` first walks the wait-for graph: the thread that runs the `Loading`, the `Loading` that thread waits on, the thread that runs that one, and so on. If the walk reaches the waiting thread itself, the wait would never end, and `Loading.result` raises `CircularLoading` in that thread. The acquisition that thread was running fails with the error, and so does every thread that waits for that acquisition. `initialize_sharing` is the one caller that expects such a cycle. Two threads can initialize two remotes that list each other, and JS skips a remote whose `init` is in progress. The port skips the wait in that case and continues.

Container code keeps module execution out of every `Loading`. A container's getter returns a factory at once, and the factory imports the module after the `Loading` has settled. So a thread that runs a `Loading` for a container does not wait for an import lock.

JS callers interleave only at an `await`. Threads interleave anywhere, so two decisions needed a guard that JS does not need:

- Version selection and re-registration count a record that another thread is acquiring as loaded. Otherwise a higher version registered during the acquisition would give a second consumer a second copy of a singleton.
- `load_share` selects a record with the lock released, because the `resolve_share` hook takes part. It then claims the record under the lock only if default resolution still selects that record, and selects again if not.

The thread that runs an acquisition still sees its own record as not loaded, as JS does. Every single-threaded sequence is unchanged, and both oracle recordings still match.

A slow server shows what the single lock cost. With each `.py` file delayed by 0.25 s, one remote with five modules loads in 1.28 s. Two unrelated remotes on two threads took 2.57 s under the single lock and take 1.28 s now. An already-loaded remote's first lazy import waited 1.49 s while another remote downloaded, and waits 0.26 s now, which is its own file's delay.

## Module isolation: the Hybrid scope

A JS container keeps its modules in its own `__webpack_require__` cache. Python has one `sys.modules` per process. A design bakeoff (a throwaway prototype, run on Python 3.12.8 and 3.15.2) compared four ways to give each container its own modules:

- **ambient**: a context variable names the active container; a `sys.meta_path` finder and temporary `sys.modules` swaps serve its modules. The PoC did this.
- **hook**: each module executed in a container gets a per-container `__import__` through its `__builtins__`.
- **packages**: no interception. Containers are real packages under `__mf__.<name>`, private imports must be relative, and shared packages are process-global names.
- **hybrid**: the hook's `__import__`, plus every module registered in `sys.modules` under a real name `__mf__.<container>.<module>` with a finder for that namespace.

| Behavior | ambient | hook | packages | hybrid |
| --- | --- | --- | --- | --- |
| private module at import time | pass | pass | pass | pass |
| lazy import in a function called later | fail | pass | pass | pass |
| import in a thread started by the remote | fail | pass | pass | pass |
| import inside a coroutine | fail | pass | pass | pass |
| `importlib.import_module("name")` | fail | fail | fail | fail |
| `importlib.import_module(".name", __package__)` | fail | fail | pass | pass |
| PEP 810 `lazy import` (3.15) | fail | pass | pass | pass |
| shared singleton is one object | pass | pass | pass | pass |
| two versions side by side (non-singleton) | pass | pass | fail | pass |
| two containers loading concurrently | fail | pass | pass | pass |
| pickle a class defined in a remote | fail | fail | pass | pass |
| host's own modules untouched | fail | pass | pass | pass |

The ambient design fails when functions, threads, or coroutines import outside the active container's context. A per-module `__import__` follows the code wherever it runs because a function's globals carry its module's `__builtins__`. A real `sys.modules` name lets pickle, `typing.get_type_hints`, and Pydantic find a class's module. The hybrid combines both.

`tests/test_scope_matrix.py` turns every row into a test against built containers on disk.

### The import system executes container modules

The first hybrid built each module by hand: it created the module, put it in `sys.modules`, and ran `exec` under the federation lock. A second bakeoff replaced that with a loader, and the table's one failing row passed along with three rows the table did not have:

| Behavior | hand-built modules | import system |
| --- | --- | --- |
| `importlib.import_module("name")` | fail | pass |
| a second thread imports a qualified name during the load | fail (half-initialized module) | pass (waits) |
| a failed module leaves no trace and can be retried | fail in the prototype | pass |
| circular import inside a container | pass | pass |

The `__mf__` finder returns a spec for each module the container owns. The spec's loader fetches the source in `exec_module`, puts the container's `__builtins__` in the module, and runs the code. `ContainerScope.require(local)` is `importlib.import_module` of the qualified name. CPython does the rest: it inserts the module in `sys.modules`, holds the per-module lock, makes other threads wait, detects a deadlock between two imports, binds the module on its parent, and removes it if the code raises.

A repeated `import x` inside remote code does not go through `importlib` again. The scope keeps a dict of the owned modules that the import system has finished, and the container keeps the shared modules it has consumed. Neither dict takes a module that is still executing, so a second thread reaches that module through the import system and waits for it there. On Python 3.12 a repeated `import x` of an owned module costs about 410 ns, against about 990 ns when each import took the federation lock. A plain `import json` outside a container costs about 65 ns. The first load costs more than before: 40 chained modules from local disk load in about 3.7 ms, against about 3.2 ms, because the import system does more per module than a bare `exec`.

`import importlib` in remote code returns a per-container module. Its `import_module` and `__import__` resolve a name the way an `import` statement in the calling module does, in the order below. Every other attribute is the real `importlib`, so `importlib.util`, `importlib.metadata`, `importlib.machinery` and `importlib.reload` work as usual. The host's `sys.modules["importlib"]` is untouched.

Inside a container, the top-level name of an absolute import resolves in this order:

1. A remote name or alias on the container's instance. `import catalog.pricing` and `from catalog import pricing` both call `load_remote("catalog/pricing")`.
2. A package in the container's shared config. The container consumes it through `load_share`. A submodule import uses `importlib.import_module(f"{top.__name__}.{rest}")`, which works for an installed provider and for another container's bundled copy.
3. A module the container owns, listed in the manifest's `python.modules`.
4. Otherwise, the real import system.

Relative imports resolve against `__package__` and stay inside the container. A bundled package that imports itself by absolute name gets its own copy, not the share scope's.

## Remote lifecycle

A forced registration removes the previous remote from the calling instance's list and module cache. If another instance caches the same entry, it keeps the old container and its providers, including private modules and qualified imports. Different entries with the same name have independent provider ownership.

When the last cache holder releases an entry, the runtime removes its unused providers by identity. A loaded provider still used by another instance keeps its container, private imports, and qualified names alive. Without a retained provider, the runtime releases the container and its outgoing cache references. It also purges its qualified module names and removes its traceback source from `linecache` once no scope uses that source. Fresh imports through the released scope raise `ImportError`.

Each scope name ends in a process-wide serial. The serial prevents reuse after release and takes the place of a set of previously issued names.

## Shared packages

The share key is the import name. An `import = "installed"` share provides the package installed in the consuming process and registers its real installed version. A container whose package is not installed only consumes it. An `import = "bundled"` share vendors a pure-Python distribution into `dist/`, and the container provides that copy from its own scope. Versions go from PEP 440 to semver before they enter the scope: the release is padded or cut to three parts, `a`, `b`, `rc` and `dev` become prerelease tags, and epoch, post and local parts are dropped.

A container consumes the way `consumes.ts` does. It asks the share scope with its consume config as custom share info. If nothing is registered, it falls back to its own provider. If it has none, it raises RUNTIME-012.

## Limitations

- A thread that waits for a `Loading` is not visible to Python's import-lock deadlock detection, and a thread that waits for an import lock is not visible to the `Loading` wait-for graph. A cycle that mixes the two hangs. It needs a getter, an entry loader, or a hook that imports module M while another thread, in the middle of executing M, waits for that same acquisition. Container getters do not import, so only a user getter or plugin can build the cycle.
- Two threads that import two container modules which import each other get Python's usual answer for that deadlock. One thread receives a module that is still executing. The same applies to two remotes that import each other while their modules execute.
- `init_options` and `register_shared` do not merge atomically. Each bookkeeping step is atomic, but the hooks between the steps run with the lock released. Two threads that add different shared packages to the same instance at the same moment can leave one package out of `options.shared`. Both packages still reach the share scope.
- A singleton is one object per share scope. Two hosts that load the same containers but do not join one share scope can each select a different provider.
- Code that calls `sys.modules["importlib"].import_module("name")`, and a library outside the container that imports on the container's behalf, use the real import system. Only code that runs with the container's `__builtins__` gets the container's `importlib`.
- `importlib.import_module(".name", __package__)` from remote code costs about 870 ns per call on Python 3.12, against about 590 ns before, because the call now goes through the container's `importlib`.
- `importlib.metadata` is process-global. A bundled library that reads its own version from distribution metadata sees the host environment. tabulate 0.10 does, and reports `unknown`. `federation build` writes `__federation__.py` (container name, version, and each share's version and import mode) for code that needs to know what it bundled.
- `federation build` rejects bundled distributions with native extensions. Share these packages as `import = "installed"`, normally as singletons.
- Remote code runs in the host process with full trust, as in JS Module Federation. Nothing sandboxes it.
- A retained share has no explicit release API. Its container can live for the rest of the process. After a final release, pickles referring to the old qualified name cannot be loaded.
- A scope released while one of its modules is executing fails that import with `ImportError`.
- A rebuild is validated in a staging directory and then renamed into place with two renames. The output path is briefly absent between them. If the second rename fails, the previous output is restored.
- Share layers, tree shaking, snapshots, preload assets and bridge hooks are not ported.

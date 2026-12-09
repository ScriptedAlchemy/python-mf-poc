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

Python 3.12 with the example dependencies passed 281 tests and skipped the PEP 810 test. Python 3.15 with pytest passed 274 tests and skipped the storefront suite.

Two kinds of defects showed up only under the oracle:

- **JS truthiness.** An empty object or array is truthy in JS and falsy in Python. The port first replaced an existing but empty host share scope with a new dict, so a remote initialized earlier stopped sharing the host's scope. The fix is `js_falsy` and identity checks wherever upstream tests an object. `oracle-sparse.json` exists because the first recording never produced that shape. Its generator seeds were so correlated that every scenario had three instances.
- **Object identity.** `setShared` creates a scope record as a shallow copy, so `useIn` stays one list shared by the options entry, the merged share info, and the record. The port copies records the same way.

## Synchronous core

An `import` statement is synchronous, and a running asyncio loop cannot be re-entered to await a loader. A remote or shared import inside container code must finish inside `__import__`, so the core is synchronous:

- `loadShare` and `loadShareSync` become one `load_share`, with `loadShare`'s rules. A miss returns `False`.
- A provider's `loading` promise becomes a `Loading` that runs at most once and keeps its outcome. A failed acquisition stays failed and raises the same exception again, as the cached rejected promise does in JS.
- `aload_remote` and `aload_share` run the synchronous call in `asyncio.to_thread`.

One re-entrant lock, `federation_lock`, guards share-scope changes, share resolution, entry loading, container initialization, and immediate and deferred factory execution. Where JS coalesces overlapping federation loads through one pending promise, the second thread waits on the lock and sees the settled result. `tests/test_sharing_concurrency.py` verifies that callers share one getter acquisition and one result or failure.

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

`tests/test_scope_matrix.py` turns every row the hybrid passes into a test against built containers on disk, plus the known gap.

Inside a container, the top-level name of an absolute import resolves in this order:

1. A remote name or alias on the container's instance: `import catalog.pricing` and `from catalog import pricing` both call `load_remote("catalog/pricing")`.
2. A package in the container's shared config: consume-shared through `load_share`. A submodule import uses `importlib.import_module(f"{top.__name__}.{rest}")`, which works for an installed provider and for another container's bundled copy.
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

- `importlib.import_module("name")` with a bare name bypasses `__import__` and resolves through the real import system, so container code gets the host's module or none. A relative `importlib.import_module(".name", __package__)` works.
- A native qualified import of a federated module can return it before execution finishes on another thread. The module is published in `sys.modules` before execution so dataclasses and Pydantic can look up the defining module. A cold native import can hold Python's per-module lock before it needs the federation lock. Federated execution can hold the federation lock before code calls `importlib.import_module`. Acquiring the per-module lock from the federation loader can therefore deadlock.
- `importlib.metadata` is process-global. A bundled library that reads its own version from distribution metadata sees the host environment. tabulate 0.10 does, and reports `unknown`. `federation build` writes `__federation__.py` (container name, version, and each share's version and import mode) for code that needs to know what it bundled.
- `federation build` rejects bundled distributions with native extensions. Share these packages as `import = "installed"`, normally as singletons.
- One global lock serializes federation work, including network fetches during a load. A container's module body that starts a thread and waits for it to import federated code deadlocks, because the waiting thread holds the lock.
- Remote code runs in the host process with full trust, as in JS Module Federation. Nothing sandboxes it.
- A retained share has no explicit release API. Its container can live for the rest of the process. After a final release, pickles referring to the old qualified name cannot be loaded.
- A rebuild is validated in a staging directory and then renamed into place with two renames. The output path is briefly absent between them. If the second rename fails, the previous output is restored.
- Share layers, tree shaking, snapshots, preload assets and bridge hooks are not ported.

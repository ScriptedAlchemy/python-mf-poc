# JS to Python mapping

This page maps `@module-federation/runtime-core` v2.9.7 and `@module-federation/runtime` to the Python port. Python names are snake_case. Wire formats (`[tool.federation]`, `mf-manifest.json`) keep the MF camelCase keys, and request ids keep the MF form `catalog/routes`.

## Public API (`module_federation`, from `@module-federation/runtime`)

| JS | Python |
| --- | --- |
| `createInstance(options)` | `create_instance(options)` |
| `init(options)` | `init(options)` |
| `getInstance()` | `get_instance()` |
| `loadRemote(id, { loadFactory, from })` | `load_remote(id, load_factory=True, from_="runtime")` |
| `loadShare(pkg, extra)` and `loadShareSync(pkg, extra)` | `load_share(pkg, extra_options=None)` |
| none | `aload_remote(...)`, `aload_share(...)` (run the sync call in `asyncio.to_thread`) |
| `preloadRemote([{ nameOrAlias }])` | `preload_remote([name_or_alias, ...])` |
| `registerRemotes(remotes, { force })` | `register_remotes(remotes, force=False)` |
| `registerPlugins(plugins)` | `register_plugins(plugins)` |
| `registerShared(shared)` | `register_shared(shared)` |
| `registerGlobalPlugins(plugins)` | `register_global_plugins(plugins)` |
| `satisfy(version, range)` | `satisfy(version, range)` |

`create_instance` and `init` install the `python-manifest-loader` plugin. It defaults an unspecified remote type to `"manifest"` and loads that type as a Python container. A `ModuleFederation` built directly from `module_federation.runtime.core` leaves an unspecified type to its entry plugins.

## `ModuleFederation` instance (`runtime/core.py`, from `core.ts`)

| JS | Python |
| --- | --- |
| `new ModuleFederation(userOptions)` | `ModuleFederation(user_options)` |
| `initOptions` | `init_options` |
| `loadShare`, `loadShareSync` | `load_share` |
| `initializeSharing(scope, { initScope, from, strategy })` | `initialize_sharing(scope, init_scope=None, from_=None, strategy=None)` |
| `initRawContainer(name, url, container)` | `init_raw_container(name, url, container)` |
| `loadRemote` | `load_remote` |
| `preloadRemote` | `preload_remote` |
| `initShareScopeMap(name, scope, { hostShareScopeMap })` | `init_share_scope_map(name, scope, host_share_scope_map=None)` |
| `formatOptions` | `format_options` |
| `registerPlugins`, `registerRemotes`, `registerShared` | `register_plugins`, `register_remotes`, `register_shared` |
| `shareScopeMap`, `moduleCache`, `options` | `share_scope_map`, `module_cache`, `options` |
| `hooks`, `loaderHook` | `hooks`, `loader_hook` |
| `sharedHandler`, `remoteHandler` | `shared_handler`, `remote_handler` |

## Types (`runtime/types.py`, from `type/config.ts`)

| JS | Python |
| --- | --- |
| `UserOptions`, `Options` | `UserOptions`, `Options` (`share_strategy` for `shareStrategy`) |
| `ShareArgs` and `Shared` | `Shared` (one dataclass for input and for scope records) |
| `SharedConfig` | `ShareConfig(singleton, required_version, eager, strict_version)` |
| `Shared.from`, `useIn`, `shareConfig` | `Shared.from_`, `use_in`, `share_config` |
| `Shared.loading: Promise` | `Shared.loading: Loading`, run at most once, outcome kept |
| `ShareScopeMap` | `dict[scope, dict[pkg, dict[version, Shared]]]`, shared by reference |
| `Remote`, `RemoteInfo` | `Remote`, `RemoteInfo` (`share_scope` for `shareScope`) |
| `RemoteEntryExports` | `RemoteEntryExports` protocol: `init(share_scope, init_scope, remote_entry_init_options)`, `get(expose)` |
| `RemoteEntryInitOptions` | `RemoteEntryInitOptions(version, share_scope_keys, share_scope_map)` |
| `InitScope`, init tokens | `list[InitToken]`, compared by identity |
| `LoadShareExtraOptions` | `LoadShareExtraOptions(from_, custom_share_info, resolver, context)` |
| `Remote.type`: `global`, `esm`, `system`, ... | `"manifest"` (default) or `"module"` |

A `type="module"` remote's `entry` is an object with `init` and `get`, or a `pkg.mod:attr` reference. A Python entry may also define `exposes` for RUNTIME-014 and `dispose()` for final release. A raw entry with its own `ModuleFederation` instance can expose it as `instance` so the runtime can release its providers and cached dependencies.

## Hooks

Plugins are objects or mappings with a `name` and methods named after hooks. `apply(instance)` may return per-instance handlers, as in `utils/plugin.ts`. Hook payloads are dicts with snake_case keys.

| Group | JS hook | Python hook | Kind |
| --- | --- | --- | --- |
| `hooks` | `beforeInit` | `before_init` | waterfall |
| | `init` | `init` | sync |
| | `beforeInitContainer` | `before_init_container` | waterfall |
| | `initContainer` | `init_container` | waterfall |
| `loader_hook` | `fetch` | `fetch(url, init, remote_info, resource_context)`, return text, bytes, or `None` | series |
| | `loadEntryError` | `load_entry_error` | series |
| | `afterLoadEntry` | `after_load_entry` | series |
| | `beforeInitRemote`, `afterInitRemote` | `before_init_remote`, `after_init_remote` | series |
| | `beforeGetExpose`, `afterGetExpose` | `before_get_expose`, `after_get_expose` | series |
| | `beforeExecuteFactory`, `afterExecuteFactory` | `before_execute_factory`, `after_execute_factory` | series |
| | `getModuleFactory` | `get_module_factory` | series |
| `remote_handler.hooks` | `beforeRegisterRemote`, `registerRemote` | `before_register_remote`, `register_remote` | waterfall |
| | `beforeRequest` | `before_request` | waterfall |
| | `afterMatchRemote` | `after_match_remote` | series |
| | `onLoad` | `on_load` | series |
| | `errorLoadRemote` | `error_load_remote` | series |
| | `afterLoadRemote` | `after_load_remote` | series |
| | `beforePreloadRemote`, `afterPreloadRemote` | `before_preload_remote`, `after_preload_remote` | series |
| | `loadEntry` | `load_entry` | series |
| `shared_handler.hooks` | `beforeRegisterShare`, `afterRegisterShare` | `before_register_share`, `after_register_share` | waterfall, sync |
| | `afterResolve` | `after_resolve` | waterfall |
| | `beforeLoadShare` | `before_load_share` | waterfall |
| | `afterLoadShare`, `errorLoadShare` | `after_load_share`, `error_load_share` | sync |
| | `resolveShare` | `resolve_share` | waterfall |
| | `initContainerShareScopeMap` | `init_container_share_scope_map` | waterfall |

Hook classes:

| JS | Python |
| --- | --- |
| `SyncHook` | `SyncHook` |
| `SyncWaterfallHook`, `AsyncWaterfallHook` | `SyncWaterfallHook` (the two have the same rules) |
| `AsyncHook` | `SeriesHook`: synchronous, keeps AsyncHook's abort on `False` and "returning the argument is no result" |
| `PluginSystem` | `PluginSystem` |

A `resolve_share` resolver returns the selected `Shared` record. JS returns `{ shared, useTreesShaking }`.

For HTTP reads, the fetch context identifies `resource_type` as `"manifest"` or `"module"` and includes the resource's URL. A three-argument fetch listener still receives `url`, `init`, and `remote_info`. The execution hooks run for an immediate load. A deferred factory runs under the same federation lock. If an `after_execute_factory` listener raises during the success event, the runtime emits the hook again with that exception.

## Bundler runtime (`container/`, from `webpack-bundler-runtime`)

| JS | Python |
| --- | --- |
| remoteEntry.js and `__webpack_require__.federation.instance` | `Container`, which owns its own `ModuleFederation` |
| `initContainerEntry` | `Container.init` |
| `__webpack_require__.I` init tokens | `Container.init` token guard, then `initialize_sharing(from_="build")` |
| `consumes.ts` | `Container._consume`: `load_share` with custom share info, then the container's own provider, else RUNTIME-012 |
| `remotes.ts` | an import of a remote name inside container code: `load_remote` |
| `__webpack_require__(id)` | `ContainerScope.require(module)` |
| `mf-manifest.json` (`sdk` `Manifest`) | `mf-manifest.json` with the same top-level fields plus `python.modules` |

Webpack infers an omitted `requiredVersion` from the consuming package's dependency metadata. Without an inferred range, it emits a consume without a version check. The Python container reads `requiredVersion` from its federation config. A consume-only share with no range uses `False` in the share resolver and accepts any available version.

A container binds its primary share scope and then initializes additional scopes declared by its providers. When the host supplies an array, the container binds an additional scope only if the host requested it. Additional initialization uses declared-scope dispatch, which can initialize a dependency whose `shareScope` is an array.

## Error codes

Federation diagnostics raise `FederationError`. Coded diagnostics expose `.code` and start with `[ Federation Runtime ]: <description> #RUNTIME-0xx`. The message includes the upstream docs link and any available arguments or original error. Plugin and factory exceptions can propagate with their original Python type. Imports through a released scope raise `ImportError`.

| Code | Raised when |
| --- | --- |
| RUNTIME-001 | no plugin loads the entry, or a `pkg.mod:attr` module entry does not import |
| RUNTIME-002 | the entry has no `init` |
| RUNTIME-003 | an `mf-manifest.json` cannot be fetched or read |
| RUNTIME-004 | no remote matches the request id |
| RUNTIME-008 | a container source file cannot be fetched or read |
| RUNTIME-009 | a module-level helper runs before `init` |
| RUNTIME-010 | `init_options` changes the instance name |
| RUNTIME-012 | container code imports a consume-only share that nobody provides |
| RUNTIME-013 | a manifest has invalid JSON, missing required fields, or invalid owned-module or expose records |
| RUNTIME-014 | the remote does not expose the request; `args` lists `availableExposes` |
| RUNTIME-015 | the container's `init` raised |

RUNTIME-005, -006 (`loadShareSync` with an async getter), -007 and -011 (snapshots) have no Python counterpart.

## Where the port follows upstream over intuition

The differential oracle in `tools/oracle` is the authority, so these upstream behaviors are kept:

- In `initializeSharing`, the replace rule reads the incoming share's eager flag from a legacy top-level `shared.eager` that `formatShare` never sets. An incoming share therefore never counts as eager. Reading `share_config.eager` instead (webpack's original rule) fails 5 of 400 recorded scenarios.
- `register_remotes` without `force` keeps an existing remote of the same name and says nothing. Upstream warns only when `force` replaces it.
- A share declared with neither `get` nor `lib` is registered with a getter whose factory raises `Cannot get shared "<pkg>" from "<name>": neither "get" nor "lib" is provided in the share config.`
- `load_share` sets `from` on the selected record to the loading instance.
- The singleton mismatch message ends with a stray `)`, as upstream does.

One intentional difference: `satisfy(v, ">=0.0.0")` is true for every version, as in npm semver. Upstream answers false.

## Not ported

Tree shaking, share `layer`, the snapshot plugin and global snapshot, preload asset generation, `createScript`, `createLink`, bridge hooks, and browser environment flags. `preload_remote` loads and inits a remote's entry without running a factory.

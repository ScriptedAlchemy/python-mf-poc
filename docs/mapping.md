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
| none | `discover_plugins()` |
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

Subclass `FederationRuntimePlugin` for hook completion and import the corresponding
`TypedDict` from `module_federation.runtime.payloads`. Named objects and mappings
can implement the same contract. `name` identifies the plugin and `version` is
optional. `apply(instance)` can return a complete set of per-instance handlers.
Returning `None` uses the methods on the plugin itself.

Registration logs a warning with the plugin name, unknown public callable, and
nearest hook name. This lets a plugin with an existing public helper keep
working. Prefix helpers with `_` to exclude them from the check.

| Group | JS hook | Python hook | Payload type | Kind |
| --- | --- | --- | --- | --- |
| `hooks` | `beforeInit` | `before_init` | `BeforeInitPayload` | waterfall |
| | `init` | `init` | `InitPayload` | sync |
| | `beforeInitContainer` | `before_init_container` | `BeforeInitContainerPayload` | waterfall |
| | `initContainer` | `init_container` | `InitContainerPayload` | waterfall |
| `loader_hook` | `fetch` | `fetch` | `FetchPayload` | series |
| | `loadEntryError` | `load_entry_error` | `LoadEntryErrorPayload` | series |
| | `afterLoadEntry` | `after_load_entry` | `AfterLoadEntryPayload` | series |
| | `beforeInitRemote` | `before_init_remote` | `BeforeInitRemotePayload` | series |
| | `afterInitRemote` | `after_init_remote` | `AfterInitRemotePayload` | series |
| | `beforeGetExpose` | `before_get_expose` | `BeforeGetExposePayload` | series |
| | `afterGetExpose` | `after_get_expose` | `AfterGetExposePayload` | series |
| | `beforeExecuteFactory` | `before_execute_factory` | `BeforeExecuteFactoryPayload` | series |
| | `afterExecuteFactory` | `after_execute_factory` | `AfterExecuteFactoryPayload` | series |
| | `getModuleFactory` | `get_module_factory` | `GetModuleFactoryPayload` | series |
| `remote_handler.hooks` | `beforeRegisterRemote` | `before_register_remote` | `BeforeRegisterRemotePayload` | waterfall |
| | `registerRemote` | `register_remote` | `RegisterRemotePayload` | waterfall |
| | `beforeRequest` | `before_request` | `BeforeRequestPayload` | waterfall |
| | `afterMatchRemote` | `after_match_remote` | `AfterMatchRemotePayload` | series |
| | `onLoad` | `on_load` | `OnLoadPayload` | series |
| | `errorLoadRemote` | `error_load_remote` | `ErrorLoadRemotePayload` | series |
| | `afterLoadRemote` | `after_load_remote` | `AfterLoadRemotePayload` | series |
| | `beforePreloadRemote` | `before_preload_remote` | `BeforePreloadRemotePayload` | series |
| | `afterPreloadRemote` | `after_preload_remote` | `AfterPreloadRemotePayload` | series |
| | `loadEntry` | `load_entry` | `LoadEntryPayload` | series |
| `shared_handler.hooks` | `beforeRegisterShare` | `before_register_share` | `BeforeRegisterSharePayload` | waterfall |
| | `afterRegisterShare` | `after_register_share` | `AfterRegisterSharePayload` | sync |
| | `afterResolve` | `after_resolve` | `AfterResolvePayload` | waterfall |
| | `beforeLoadShare` | `before_load_share` | `BeforeLoadSharePayload` | waterfall |
| | `loadShare` | `load_share` | `LoadSharePayload` | series |
| | `afterLoadShare` | `after_load_share` | `AfterLoadSharePayload` | sync |
| | `errorLoadShare` | `error_load_share` | `ErrorLoadSharePayload` | sync |
| | `resolveShare` | `resolve_share` | `ResolveSharePayload` | waterfall |
| | `initContainerShareScopeMap` | `init_container_share_scope_map` | `InitContainerShareScopeMapPayload` | waterfall |

A waterfall listener can return an updated payload or return `None` to keep
the current payload. Series hooks preserve the last result other than `None`
or the unmodified payload, and stop when a listener returns `False`. Sync hooks
preserve the last non-`None` result and call every listener.

`fetch` can return text or bytes to supply the resource. A positional fetch
listener can still take `(url, init, remote_info[, resource_context])`. For
HTTP reads, the fetch context identifies the resource as `manifest` or
`module` and includes the resource's URL.

`resolve_share` can replace the resolver, which returns the selected `Shared`.
The `load_share` hook observes the selected share options before the runtime
resolves the provider. Factory execution hooks cover immediate execution.
Deferred calls with `load_factory=False` execute outside those hooks, as in JS.

### Payload values

| Field | JS value | Python value |
| --- | --- | --- |
| `lifecycle` | `onLoad` | `on_load` |
| `lifecycle` | `beforeRequest` | `before_request` |
| `lifecycle` | `beforeLoadShare` | `before_load_share` |
| `lifecycle` | `loadShare` | `load_share` |
| `resource_context.initiator` | `loadRemote` | `load_remote` |
| `resource_context.initiator` | `preloadRemote` | `preload_remote` |
| `resource_context.initiator` | `loadShare` | `load_share` |
| `resource_context.resource_type` | `remoteEntry` | `remote_entry` |

### Plugin scope and configuration

Plugins passed to `create_instance`, `init`, or an instance's
`register_plugins` see that instance's events. Global plugins are candidates
each time a host or container instance binds plugins. An explicit plugin wins
over a same-name global when both are first bound together. Once an instance
binds a name, it keeps those handlers across later `init_options` calls.

```toml
[tool.federation]
name = "catalog"
runtimePlugins = [
    "catalog_plugins:plugin",
    ["catalog_plugins:make", { tag = "catalog" }],
]
```

A reference is a plugin object or a factory with zero or one positional
argument. Supply an options table for a one-argument factory. A factory that
requires one argument receives an empty dict when the reference has no
options. An attribute can also be dotted, such as
`catalog_plugins:plugins.remote`.

`load_config(...).user_options()` resolves refs through Python's normal import
system. The build records the refs and options in `python.runtimePlugins` in
`mf-manifest.json`. The runtime loads each shipped plugin within its
container's module scope, with the same trust as the container's other Python
code. It applies the plugin on the container's own instance before formatting
the manifest options. For example, the plugin can rewrite that container's
declared remotes in `before_register_remote`. The host's fetch hooks still
handle the initial manifest and sources requested by the host. A same-name
global already bound during container instance creation keeps its handlers.

Unknown schema keys raise an error naming the closest valid key. A
`[tool.federation.remotes]` value can be an entry string or a table with
`entry`, `alias`, and `shareScope`. The manifest parser accepts these SDK fields
without using their values.

| Manifest section | Accepted SDK fields the Python runtime ignores |
| --- | --- |
| `metaData` | `name`, `type`, `globalName`, `publicPath`, `getPublicPath`, `ssrPublicPath`, `remoteEntry`, `ssrRemoteEntry`, `types`, `pluginVersion` |
| `metaData.buildInfo` | `buildName`, `hash`, `target`, `plugins`, `excludePlugins` |
| `shared[]` | `id`, `hash`, `assets`, `layer`, `fallback`, `fallbackName`, `fallbackType` |
| `remotes[]` | `moduleName`, `version` |
| `exposes[]` | `id`, `name`, `assets`, `layer`, `requiredShared` |

Installed packages can declare plugin objects or factories under
`[project.entry-points."module_federation.plugins"]`. Call
`discover_plugins()` to load that group and pass its returned list to the
instance or global registration function. Discovery is opt-in.

### Retry

`module_federation.plugins.retry(options)` retries failing HTTP manifest and
Python source reads. Give it to the instance that requests those resources.

| Option | Behavior |
| --- | --- |
| `retry_times` | Additional attempts after the first failure. Defaults to 3. |
| `retry_delay` | Milliseconds or a callable that takes the one-based retry number. Defaults to 1000. |
| `domains` | Rotate through alternate HTTP origins on retries. The path is preserved. |
| `manifest_domains` | Origins to use for manifests. Defaults to `domains`. |
| `add_query` | Append `retryCount`, or pass a callable receiving `times` and `original_query` to compute the replacement query. |
| `fetch_options` | Override the HTTP method, add headers, or set a timeout in seconds. |
| `fallback_entry` | Try this alternate manifest URL or path after the primary entry fails. |
| `on_retry`, `on_success`, `on_error` | Callbacks for retry attempts, recovery, and exhaustion. Each receives `times`, `domains`, `url`, and `resource_type`. |

Exhausted fetches report the first request's federation error. The Python
manifest parser handles invalid JSON after the fetch. Browser `RequestInit`
options beyond method and headers, the browser `tagName` callback field, the
deprecated `fetch` and `script` sections, and JS script or ESM retries have no
Python transport equivalent. The upstream options `successTimes` and
`getRetryPath` have no effect in the upstream request loop and are omitted.

### Observability

`module_federation.plugins.observability(options)` records request matching,
entry loads, container initialization, expose lookup, immediate factory
execution, share registration and resolution, and errors and recoveries. An
event has a hook name, phase, status, request id, trace id, host name, and
duration in milliseconds. Cached stages and recoveries have explicit flags.
Federation errors carry an `error_code`. The logging record includes the
event under `federation_event`.

| Option | Behavior |
| --- | --- |
| `on_event` | Receives each event dict. |
| `enabled` | Defaults to `True`. |
| `level` | `verbose` records all events, `summary` skips start events, and `error` records events with errors. Defaults to `verbose`. |
| `logger` | Defaults to the standard-library logger `module_federation.plugins.observability`. |

The event stream maps upstream phases to Python hooks. The upstream controller
and report history options `maxEvents`, `onReport`, and `collector` are omitted.
Logging replaces `console` and Node's `fileOutput`, `directory`, `latestFile`,
and `eventsFile` sinks. The port emits error codes and types, so the upstream
`onRawError`, `printRawStack`, and `stackTrace` options are omitted.
`level` handles start events in place of `trace.printStart`. The browser,
React, DevTools, and Divebell integrations are JS-specific.

## Bundler runtime (`container/`, from `webpack-bundler-runtime`)

| JS | Python |
| --- | --- |
| remoteEntry.js and `__webpack_require__.federation.instance` | `Container`, which owns its own `ModuleFederation` |
| `initContainerEntry` | `Container.init` |
| `__webpack_require__.I` init tokens | `Container.init` token guard, then `initialize_sharing(from_="build")` |
| `consumes.ts` | `Container._consume`: `load_share` with custom share info, then the container's own provider, else RUNTIME-012 |
| `remotes.ts` | an import of a remote name inside container code: `load_remote` |
| `__webpack_require__(id)` | `ContainerScope.require(module)` |
| `mf-manifest.json` (`sdk` `Manifest`) | `mf-manifest.json` with the same top-level fields plus `python.modules` and `python.runtimePlugins` |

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
| RUNTIME-013 | a manifest has invalid JSON, missing or unknown schema fields, or invalid owned-module, plugin, or expose records |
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

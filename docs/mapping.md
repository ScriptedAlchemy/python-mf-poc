# JS to Python mapping

The Python port follows `@module-federation/runtime-core` v2.9.7. Python
APIs use snake_case. Configuration and manifest keys use camelCase, and
request IDs use forms such as `catalog/routes`.

## Public API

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

`create_instance` and `init` install the `python-manifest-loader` plugin. It defaults an unspecified remote type to `"manifest"` and loads that type as a Python container. An instance created directly with `ModuleFederation` uses the entry plugins you register.

## Instance methods and state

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

## Types

| JS | Python |
| --- | --- |
| `UserOptions`, `Options` | `UserOptions`, `Options` (`share_strategy` for `shareStrategy`) |
| `ShareArgs` | `ShareArgs` for input declarations |
| `Shared` | `Shared` for formatted options and scope records |
| Partial merge in `getTargetSharedOptions` | `ShareRequest` for load-time resolution, with optional provider fields |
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

A `type="module"` entry is an object with `init` and `get` or a
`pkg.mod:attr` reference. An entry can supply `exposes` for `RUNTIME-014`
and `dispose()` for final release. It can supply its `instance` so the
runtime can release the entry's providers and cached dependencies.

## Hooks

Subclass `FederationRuntimePlugin` for hook completion and import the corresponding
`TypedDict` from `module_federation.runtime.payloads`. Named objects and mappings
can implement the same contract. `name` identifies the plugin and `version` is
optional. `apply(instance)` can return a complete set of per-instance handlers.
Returning `None` uses the methods on the plugin itself.

Registration warns about unknown public callables and suggests a matching
hook name. Prefix helpers with `_` to exclude them from the check.

| Group | JS hook | Python hook | Payload type | Kind |
| --- | --- | --- | --- | --- |
| `hooks` | `beforeInit` | `before_init` | `BeforeInitPayload` | waterfall |
| | `init` | `init` | `InitPayload` | sync |
| | `beforeInitContainer` | `before_init_container` | `BeforeInitContainerPayload` | waterfall |
| | `initContainer` | `init_container` | `InitContainerPayload` | waterfall |
| `loader_hook` | `fetch` | `fetch` | `FetchPayload` | series |
| | Python only | `resolve_import` | `ResolveImportPayload` | waterfall |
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

The loading instance emits `fetch` for HTTP reads. A listener can supply
a manifest as text or bytes. It must return bytes to supply an archive.
The context carries the URL and a `resource_type` of `manifest` or
`archive`. The positional form takes `(url, init, remote_info)` and can
take the resource context as a fourth argument.

A container emits `resolve_import` for an absolute name on its own
instance. The payload has `name`, `importer`, `kind`, and `origin`.
The importer is the requesting module's qualified name. The kind is
`remote`, `shared`, `owned`, or `external`, as classified for the
requested name. Return a payload with a different `name` to dispatch
that name. Raise `ImportError` to refuse it. Relative imports bypass
this hook.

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

`load_config(...).user_options()` resolves plugin references through Python's
normal import system. The builder records remote references and options in
`python.runtimePlugins`. The runtime loads those plugins from the verified
archive and applies them to the container instance before formatting its
manifest options. A plugin can change a declared remote in place inside
`before_register_remote`. The loading instance's fetch hooks handle the
manifest and archive. A same-name global already bound on the container
instance keeps its handlers.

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

`module_federation.plugins.retry(options)` retries failed HTTP manifest and
archive reads. Give it to the instance that requests those resources.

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

Exhausted fetches report the first request's federation error. JSON parsing
and archive integrity checks run after the fetch. Python transport omits
browser-only request and callback fields, the deprecated `fetch` and
`script` sections, and script or ESM retries. The upstream request loop
does not use `successTimes` or `getRetryPath`.

### Observability

`module_federation.plugins.observability(options)` records request matching,
entry loads, fetch hook calls, container initialization, expose lookup,
immediate factory execution, share registration, and resolution.
Each event includes a hook name, phase, status, request ID, trace ID, host
name, and duration in milliseconds. Fetch events carry `url` and
`resource_type`. The event flags cached stages and recoveries. For
federation errors, it includes `error_code`. The logger attaches the event
as `federation_event`.

| Option | Behavior |
| --- | --- |
| `on_event` | Receives each event dict. |
| `enabled` | Defaults to `True`. |
| `level` | `verbose` records all events, `summary` skips start events, and `error` records events with errors. Defaults to `verbose`. |
| `logger` | Defaults to the standard-library logger `module_federation.plugins.observability`. |

Logging replaces the browser and Node output sinks. Python uses hook
events and error types in place of upstream raw stack settings. Browser,
React, DevTools, and Divebell integrations are outside this port.

### Import policy

`module_federation.plugins.import_policy(options)` implements
`resolve_import`. It checks `external` imports only. `deny` takes
precedence. If you set `allow`, an external name must match that list.
Each list matches the exact module name and its dotted children. An empty
allow list rejects all external names. Refusal raises `ImportError` with
the plugin and requested module names. A remote can ship the policy as an
owned `runtimePlugins` reference. The policy is a guardrail and is not a
sandbox. Remote code runs with full trust and can use other import routes.

## Bundler runtime

| JS | Python |
| --- | --- |
| remoteEntry.js and `__webpack_require__.federation.instance` | `Container`, which owns its own `ModuleFederation` |
| `initContainerEntry` | `Container.init` |
| `__webpack_require__.I` init tokens | `Container.init` token guard, then `initialize_sharing(from_="build")` |
| `consumes.ts` | `Container._consume`: `load_share` with custom share info, then the container's own provider, else RUNTIME-012 |
| `remotes.ts` | an import of a remote name inside container code: `load_remote` |
| `__webpack_require__(id)` | `ContainerScope.require(module)` |
| `mf-manifest.json` | `mf-manifest.json` with a `python` section |
| DTS plugin | `federation types` generates stubs for configured remotes |

The `python` section has the following fields.

| Field | Contents |
| --- | --- |
| `archive` | `file`, `sha256`, and `size` in bytes. The name is `<name>.<sha256-prefix>.zip`, with a 16-character prefix. The builder encodes characters that cannot appear in a portable filename. |
| `modules` | Entries with `name`, `file`, and `package`. Member paths use forward slashes. Namespace packages have a null `file`. |
| `runtimePlugins` | Optional references to shipped plugins and their options. |

`federation types` verifies the same archive as the runtime. It generates a
stub package under `.federation/types/<remote>`, using the alias when
configured. The public modules re-export declarations under their expose
paths. Private dependency stubs preserve relative imports and common type
identities when multiple exposes refer to the same source module. Python's
AST parser keeps imports, `__all__`, docstrings, decorators, and annotated
declarations. Function bodies become ellipses. Generation does not execute
the remote source.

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
| RUNTIME-008 | the source archive cannot be fetched, opened, or read, or its member table disagrees with the manifest |
| RUNTIME-009 | a module-level helper runs before `init` |
| RUNTIME-010 | `init_options` changes the instance name |
| RUNTIME-012 | container code imports a consume-only share that nobody provides |
| RUNTIME-013 | a manifest has invalid JSON, missing or unknown schema fields, or invalid archive, module, plugin, or expose records |
| RUNTIME-014 | the remote does not expose the request; `args` lists `availableExposes` |
| RUNTIME-015 | the container's `init` raised |
| RUNTIME-016 | the archive digest or byte size differs from the manifest. A digest error includes both digests. |

RUNTIME-005, -006 (`loadShareSync` with an async getter), -007 and -011 (snapshots) have no Python counterpart.

## Sharing parity

- The incoming share's eager flag in `initializeSharing` comes from a
  top-level field that `formatShare` leaves unset. The incoming share
  therefore counts as non-eager. Using `share_config.eager` for the incoming
  share fails five recorded sharing scenarios.
- `register_remotes` keeps an existing remote with the same name unless
  you pass `force`. Only replacement logs a warning.
- A share declared without `get` or `lib` receives an erroring getter.
- Loading a share updates the selected record's `from_` when the
  runtime claims the provider.
- The singleton mismatch message retains the closing `)` from upstream.
- For version ranges, the port follows npm semver for `>=0.0.0`. That
  range matches all versions. Upstream v2.9.7 answers false.

## JS-only features

Tree shaking, share layers, snapshots, preload asset generation,
`createScript`, `createLink`, bridge hooks, and browser flags are outside
this port. `preload_remote` loads and initializes the entry without running
an expose factory.

# Typed contracts and local development

Federation loads a provider's Python objects into the host process. The host can
keep ordinary function calls and class identities while the provider publishes
its own artifact. The generated bindings in this guide make that boundary
visible to an editor and check that the loaded release matches the contract.

## Author the provider's contract

Put public annotations in the provider's Python source. For an explicit contract,
place a `.pyi` file beside its implementation:

```text
catalog/
  pyproject.toml
  api.py
  api.pyi
```

```python
# api.pyi
class Product:
    sku: str
    def __init__(self, sku: str) -> None: ...

def price(sku: str) -> int: ...
```

The builder includes paired `.pyi` files. Type generation prefers them to the
implementation and preserves their explicit import and reexport rules. This is
useful for decorators, dynamically created attributes, overloads, and APIs whose
implementation annotations are incomplete. Contracts can import shipped
`.pyi`-only helper modules; those declarations are available to the checker
without adding executable modules to the runtime manifest. The generator reads the archive and
parses its sources; it does not import or execute provider code.

Without a `.pyi`, generation retains annotations, declarations, type aliases,
and local reexports. It also recognizes a direct constructor assignment such as
`self.sku = sku` when `sku` is an annotated parameter. Inference deliberately
avoids reassigned parameters, transformed expressions, and attributes written
multiple times. An explicit attribute annotation or authored stub handles those
cases. Static generation cannot prove that the implementation satisfies a
handwritten contract; validate that contract in the provider's own checks.

## Generate host bindings

For a consumer that registers `catalog` and uses its `./api` expose:

```toml
[tool.federation]
name = "storefront"

[tool.federation.remotes]
catalog = "http://127.0.0.1:8001/mf-manifest.json"

[tool.mypy]
mypy_path = ".federation/types"
```

Run from the consumer project:

```sh
federation types --facade federation_remotes
```

The command writes three related outputs:

| Output | Purpose |
| --- | --- |
| `.federation/types/catalog/...` | Provider type declarations for the type checker |
| `.federation/types/federation-contracts.json` | Remote registrations, exposed APIs, and full manifest release identities |
| `federation_remotes/` | An importable host package with synchronous and async load methods |

Configure Pyright's `extraPaths` with `.federation/types` if using Pyright. The
generated facade is an ordinary Python package on the consumer's import path;
the remote declaration directory is a type-checker input. Existing
`federation types` usage without `--facade` continues to generate declarations
without adding a runtime package.

```python
from module_federation import create_instance
from module_federation.config import load_config
from federation_remotes import bind

host = create_instance(load_config(".").user_options())
remotes = bind(host)
catalog = remotes.load_catalog_api()

product = catalog.Product("mug")
cents: int = catalog.price(product.sku)
```

The type checker sees the signatures of `Product` and `price` on the returned
API. The runtime returns the actual remote module and its objects. It does not
register a global `catalog` alias in `sys.modules`, and it does not wrap the
provider's classes or functions. This lets independent federation hosts use
their own remote registrations without changing ordinary application imports.

Load methods use the remote's alias when configured. For example, alias `shop`
and expose `./pricing` produce `load_shop_pricing()` and
`aload_shop_pricing()`. The root expose `.` produces `load_shop()`. When two
expose paths would produce the same method name, a stable request hash suffix
disambiguates them; the generated `.pyi` lists the resulting methods.

Known local functions and classes retain their declared types. External
reexports whose kind cannot be established statically are typed as `Any` in
the facade. Wildcard exports, a dynamic `__all__`, and module `__getattr__`
allow dynamic attributes through `Any`. Explicit authored declarations give
editors a more precise API. Ordinary misspelled members on a fully known API
remain type errors.

## Check the release before loading an expose

Each binding records `Manifest.release_id`, which covers the complete canonical
manifest, including archive identity, exposes, remotes, sharing, plugins, and
compatibility metadata. A manifest-only change can therefore require new
bindings even when the archive bytes are unchanged. See
[artifact contracts](artifact-contracts.md) for the identity format.

The default policy requires that exact release. A different release raises
`ContractMismatchError` before that expose's factory executes. The guard checks
the exact container selected for the load, including when another thread
replaces its registration. Error-hook fallbacks cannot satisfy the contract.

Container initialization, its runtime plugins, and normal host hooks may have
already run when the expose check occurs. This is an API consistency check for
trusted providers. It is not code isolation or a guarantee that initialization
has no effects.

Regenerate types when adopting a new release. A deployment that intentionally
accepts another tested release can supply an explicit synchronous validator:

```python
from module_federation.contracts import RemoteContract
from module_federation.container.manifest import Manifest

approved_releases: set[str] = {
    # Release identities verified against this host's contract in CI.
}

def accept_release(contract: RemoteContract, candidate: Manifest) -> bool:
    return (
        candidate.release_id in approved_releases
        and candidate.exposes.get(contract.expose) is not None
    )

remotes = bind(host, accept_release=accept_release)
```

The validator is called only for an identity mismatch, receives metadata, and
must return `True` to accept it. A matching version string alone does not prove
API compatibility. Do not recursively load the contracted expose from its own
validator. Generated bindings use the public `module_federation.contracts`
helper; applications can also use `RemoteContract` and `load_checked()` directly.

### Async callers

```python
catalog = await remotes.aload_catalog_api()
cents = catalog.price("mug")
```

Async load methods run the synchronous loading pipeline through
`asyncio.to_thread`. Hooks and release validators remain synchronous.
Cancellation of the await does not interrupt work already running in that
thread. If an expose exports an `async def` function, invoke and await that
function normally after loading it; its function type is preserved.

## Rebuild a provider and refresh its consumers

From a checkout containing sibling `catalog` and `storefront` projects:

```sh
federation dev --project catalog --port 8001 \
  --consumer storefront --facade federation_remotes
```

`dev` builds the provider, starts the standard-library development HTTP server,
then watches the provider's inputs. After a different release is published,
it regenerates each named consumer's types and facade using that server's
manifest. Repeat `--consumer` for additional projects. Consumers register the
provider under its configured name; existing aliases on that registration are
preserved. The entry override applies to generated contracts, so configure the
consumer's running host to use the same development address.

The watcher observes the project, configured source/package roots, wheel files,
constraints, and configuration. It ignores generated output, federation caches,
build directories, virtual environments, Python caches, and the requested
facade directories. The builder also recognizes its generated facade marker.
A source edit rebuilds; touching an unchanged input can rebuild but does not
refresh consumers when the release identity stays the same. Runtime modules
already loaded by an application keep their existing objects. Restart that
application or use an explicit release-management operation to adopt the new
release; regenerating a type package does not hot-swap live objects.

`--interval 0.5` controls local polling. A failed rebuild reports its diagnostic
and leaves the last published artifact served. Another input change retries
the build. Ctrl-C stops the loop, closes the server, and joins its serving
thread. Once the loop is running, failed consumer refreshes are retried on
later polls without requiring another provider edit. This server is intended
for local development.

## Watch types independently

For local manifest entries, a consumer can watch its configuration and
manifests without running the provider's server:

```sh
federation types --project storefront --facade federation_remotes --watch
```

An unchanged poll performs no network request and does not regenerate output.
The initial generation still reads the configured remotes. HTTP-only updates
cannot be discovered without requests; opt into those explicitly:

```sh
federation types --project storefront --facade federation_remotes \
  --watch --poll-remote 2
```

HTTP polling sends conditional requests when the server supplies an ETag.
Otherwise it reads the manifest at each interval so it can detect releases
published within the same second. An unchanged release identity avoids archive
fetches and regeneration. A changed identity refreshes types.
If the refresh fails after discovering a change, a later polling interval
retries it even when the server responds 304. All polling intervals must be
finite positive numbers.

Both generated outputs are staged before publication. Writers serialize their
publication, and a failure to publish the facade restores the previous types
and bindings. The facade directory has an ownership marker; generation refuses
to replace an existing ordinary package or a generated directory containing
unexpected files. Keep handwritten application code outside that directory.

## Inspect the configured host

```sh
federation inspect --project storefront
federation explain pydantic --project storefront
federation inspect --project storefront --load
```

The default inspection commands report registrations and currently registered
providers as JSON. `explain` previews the default sharing policy without
discovering remote providers or invoking selection hooks; an application plugin
may choose differently during a real load. `--load` explicitly initializes
remote entries first. Constructing a host from configuration may import and
apply its configured local runtime plugins, even without `--load`. Temporary
CLI hosts remove their remote registrations after producing the report.

Use `--scope`, `--required-version` or `--any-version`, `--singleton`, and
`--strategy` to preview a specific sharing request. The Python
`module_federation.inspection.RuntimeTrace` helper records bounded events from
actual loads when the application's observed result is needed.

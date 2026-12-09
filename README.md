# Module Federation for Python

A Python host can load modules from independently built remotes. Remotes can
share one instance of packages such as FastAPI and Pydantic, or bundle private
copies at different versions. The runtime follows
`@module-federation/runtime-core` v2.9.7 and uses the standard library.

## Run the storefront

Use Python 3.12 for the storefront. The runtime supports Python 3.11 and later.

```bash
python3.12 -m venv .venv
.venv/bin/pip install -e '.[example,dev]'
.venv/bin/python examples/storefront/run_demo.py
.venv/bin/python -m pytest -q
```

On Windows, run the environment's executables from `.venv\Scripts`. The demo
builds five releases, runs their HTTP servers, and starts the FastAPI shell.
The first build installs the required tabulate versions into
`.federation/vendor` if they are absent. Later builds reuse that cache.

The following excerpts come from a single Python 3.12 run. The ports and
module serials vary by run.

```text
$ GET /catalog/products/mug -> 200
{"sku":"mug","name":"Federated Mug","price_cents":1200,"tags":["kitchen"]}
```

The shell records one manifest request and one archive request for each
successful first load. The catalog and checkout modules use one
`pydantic.BaseModel` but import different bundled versions of tabulate.

```text
fetched by the shell's fetch hook:
  manifest http://127.0.0.1:49899/mf-manifest.json
  archive  http://127.0.0.1:49899/catalog.36c5ffb76cd4164b.zip
  manifest http://127.0.0.1:49906/mf-manifest.json
  archive  http://127.0.0.1:49906/checkout.26e8d4f0404d8852.zip
```

```text
catalog BaseModel is host BaseModel: True
checkout BaseModel is host BaseModel: True
host isinstance(catalog product, BaseModel): True
host model validates the catalog instance: True
```

### Swap a release

The demo's loopback shell maps release names to entries in its server-side
configuration. Its `POST /admin/remotes` endpoint accepts a release name and
remounts the corresponding router. The catalog v2 release applies a 20% sale.

```text
$ POST /admin/remotes -> 200
{"swapped":"catalog","release":"catalog-v2"}

$ GET /catalog/price-list -> 200
| item          |   cents |
|---------------|---------|
| Federated Mug |     960 |
| Remote Tee    |    2000 |
| Server Rack   |  987600 |
```

Checkout v1 keeps pricing orders through catalog v1. The checkout v2 build uses
`federation build --remote catalog=URL` to point to the catalog v2 manifest.
After the checkout swap, the order of three mugs and 1,200 racks costs
1,185,122,880 cents before tax. Catalog v1 had charged 1,481,403,600 cents.
The runtime clears the old catalog module namespace after its final holder
releases it.

### Inspect failures

The unavailable recommendations entry uses the shell's fallback router.
The reviews remote requires Pydantic 1 and rejects the selected Pydantic 2
singleton.

```text
$ GET /recommendations/for/mug -> 503
{"status":"unavailable","remote":"recommendations/routes","reason":"[ Federation Runtime ]: Failed to get manifest. #RUNTIME-003"}
```

```text
FederationError: [ Federation Runtime ]: Version 2.14.4 from catalog of shared singleton module pydantic does not satisfy the requirement of reviews which needs ^1.10.0)
```

## Build a remote

Put the federation settings in the remote project's `pyproject.toml`.

```toml
[tool.federation]
name = "catalog"
version = "1.0.0"

[tool.federation.exposes]
"./pricing" = "services.pricing"

[tool.federation.shared]
fastapi = { import = false, singleton = true }
pydantic = { import = false, singleton = true, requiredVersion = "^2.0.0" }
tabulate = { import = "bundled", version = "0.8.10", requiredVersion = "^0.8.0" }
```

Set `import = "installed"` to provide a package from the process environment.
That is the default. Set `import = "bundled"` to include a pure-Python
distribution. Set `import = false` to consume a provider from the share scope.
A consume-only share without `requiredVersion` accepts any available version.

```bash
.venv/bin/federation build --project examples/storefront/catalog
.venv/bin/federation serve --project examples/storefront/catalog --port 8001
```

`dist/` contains `mf-manifest.json` and one ZIP archive. The archive contains
the project modules, bundled distributions, and `__federation__.py` build
information. The file name includes the first 16 hex digits of its SHA-256
digest. The manifest records the full digest, the byte size, and the owned
module paths. The loader verifies the archive before running remote code.
Rebuild any remote whose manifest lacks an archive, using a clean output
directory.

Use the manifest's HTTP URL, disk path, or file URI as the entry. A container
keeps the verified archive in memory, so lazy imports use the same build even
after the entry address serves a new release.

## Load the remote

```python
from module_federation import Remote, create_instance
from module_federation.config import share_installed

federation = create_instance(
	{
		"name": "shell",
		"remotes": [Remote("catalog", "http://127.0.0.1:8001/mf-manifest.json")],
		"shared": {"pydantic": share_installed("pydantic", singleton=True)},
	}
)
pricing = federation.load_remote("catalog/pricing")
print(pricing.unit_price_cents("mug"))
```

You can also put the host's remotes in `[tool.federation.remotes]` and call
`load_config(project).user_options()` for the instance options. Use
`ShareArgs` for declarations you build directly in Python. The runtime
formats each declaration into a `Shared` record.

Ordinary imports inside a container resolve through that container. For
example, `import catalog.pricing` loads an expose, `import pydantic` resolves
a shared package, and `import settings` can load its private module.

### Apply an import policy

A container plugin can implement the `resolve_import` waterfall to rewrite
absolute import names or raise `ImportError`. The `import_policy` plugin
checks external names against allow and deny lists. A deny match wins. Each
name matches that module and its dotted submodules.

To ship a policy with a remote, create an owned module called `policy.py`.

```python
from module_federation.plugins import import_policy

plugin = import_policy({"deny": ["subprocess"]})
```

Add `runtimePlugins = ["policy:plugin"]` under `[tool.federation]` and rebuild.
The remote installs the plugin on its own instance. The policy is a
guardrail. Remote code runs with full trust and can reach modules through
other routes. It is not a sandbox.

### Type-check imports from a remote

Run `federation types` for the consumer project while its remotes are
available. The command downloads and verifies each remote's manifest and
archive, parses the sources, and writes `.pyi` files without running remote
code. The catalog example must be serving on port 8001 for the command below.

```bash
.venv/bin/federation types --project examples/storefront/checkout
```

Set your type checker's search path relative to the consumer project.
For mypy, add this to its `pyproject.toml`.

```toml
[tool.mypy]
mypy_path = "$MYPY_CONFIG_FILE_DIR/.federation/types"
```

For Pyright, add this to the same file.

```toml
[tool.pyright]
extraPaths = [".federation/types"]
```

The generated directory maps `import catalog.pricing` to the `./pricing`
expose. Regenerate it when a remote's interface changes. A configured Python
import alias takes precedence over the remote name in the stub layout.

## Read more

- Runtime behavior, locking, and limitations are in [Design and findings](docs/findings.md).
- API names, hook payloads, archive metadata, and diagnostics are in [JS to Python mapping](docs/mapping.md).
- Replay commands are in [Differential oracle](tools/oracle/README.md).

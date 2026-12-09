# module-federation for Python

`module_federation` is a Python port of `@module-federation/runtime-core` v2.9.7. A host process loads Python modules from independently built and served remotes at runtime. Remotes can share packages such as `fastapi` and `pydantic` as singletons or keep private copies of different versions. Private modules use qualified `__mf__` names in `sys.modules` and leave the host's bare import names intact.

The runtime (`module_federation/runtime/`) follows the JS source file by file. It is checked against upstream with a differential oracle that replays 800 recorded JS scenarios. The container layer (`module_federation/container/`) does the job of the bundler output and `webpack-bundler-runtime`. The `federation` CLI builds and serves containers from `[tool.federation]` in `pyproject.toml`.

- [JS to Python mapping](docs/mapping.md): API, hooks, types, error codes, and the places where the port follows upstream behavior.
- [Design and findings](docs/findings.md): the synchronous core, the module isolation design and its bakeoff, and the limitations.

## Quickstart

You need Python 3.11 or later. The storefront example needs FastAPI, so this guide uses Python 3.12.

1. Create a virtual environment and install the package with the example dependencies:

	```bash
	python3.12 -m venv .venv
	.venv/bin/pip install -e '.[example,dev]'
	```

2. Run the storefront demo:

	```bash
	.venv/bin/python examples/storefront/run_demo.py
	```

	The first run downloads tabulate 0.8.10 and 0.10.0 into each remote's `.federation/vendor` with pip. Later runs reuse them.

3. Run the tests:

	```bash
	.venv/bin/pytest
	```

	The runtime uses the standard library. The non-storefront suite runs with pytest and its dependencies. The storefront suite requires the example dependencies.

## A remote and a host

A remote is an ordinary Python project with a `[tool.federation]` table. This is `examples/storefront/catalog/pyproject.toml`:

```toml
[tool.federation]
name = "catalog"
version = "1.0.0"
shareStrategy = "version-first"

[tool.federation.exposes]
"./routes" = "routes"
"./pricing" = "services.pricing"
"./models" = "models"

[tool.federation.shared]
fastapi = { import = false, singleton = true }
pydantic = { import = false, singleton = true, requiredVersion = "^2.0.0" }
tabulate = { import = "bundled", version = "0.8.10", requiredVersion = "^0.8.0" }
```

A `[tool.federation.remotes]` table lists the remotes a project consumes, as in `examples/storefront/checkout/pyproject.toml`.

Each shared package sets `import` to one of these values:

- `"installed"` (the default) provides the package installed in the consuming process, at its real version.
- `"bundled"` vendors a pure-Python distribution into `dist/` and provides the container's own copy.
- `false` consumes a provider from the share scope. With no `requiredVersion`, it accepts any available version.

Build and serve it:

```bash
.venv/bin/federation build --project examples/storefront/catalog
.venv/bin/federation serve --project examples/storefront/catalog --port 8001
```

`dist/` holds `mf-manifest.json` and the module sources. A failed rebuild leaves the previous output in place. The builder accepts an empty directory or a previous build output. An entry in the manifest can be relative to the manifest's URL or file path.

Remote code uses ordinary `import` statements. Inside a container, `import pydantic` resolves through the share scope, `import settings` gets the container's own module, and `from catalog import pricing` loads `catalog/pricing` from a remote.

A host creates an instance and loads remote modules by request id:

```python
from module_federation import Remote, create_instance
from module_federation.config import share_installed

federation = create_instance(
	{
		"name": "shell",
		"remotes": [Remote(name="catalog", entry="http://127.0.0.1:8001/mf-manifest.json")],
		"shared": {"pydantic": share_installed("pydantic", singleton=True)},
	}
)
routes = federation.load_remote("catalog/routes")
```

`module_federation.config.load_config("path/to/project").user_options()` builds the same options from a host's own `[tool.federation]` table.

## The storefront example

`examples/storefront/` is a plugin-style web platform:

- `shell` is a FastAPI host. It mounts the routers it loads from remotes at runtime. Its plugin records each HTTP manifest and module fetch. Its `error_load_remote` hook replaces an unavailable remote with a router that answers 503.
- `catalog` and `checkout` are remotes, built and served separately. Each has `routes.py`, `models.py`, `settings.py`, and a `services/` package with relative imports, so the module names clash on purpose. Both share the host's `fastapi` and `pydantic`. Each bundles its own tabulate: 0.8.10 in `catalog` and 0.10.0 in `checkout`.
- `checkout` imports `catalog/pricing` and `catalog/models` with plain `import` statements. It loads the same `catalog` container object as the shell, because an entry loads once per name and URL in a process.
- `catalog_v2` applies a 20% sale. A second `checkout` build points at the new catalog entry.
- `reviews` is a legacy remote that requires `pydantic ^1.10.0` with `strictVersion`.

`run_demo.py` serves each release on its own port and runs the shell under Uvicorn. The HTTP responses below come from a Python 3.12 run. Ports, scope serials, and object IDs can vary.

The shell serves routes from both remotes:

```text
$ GET /catalog/products/mug -> 200
{"sku":"mug","name":"Federated Mug","price_cents":1200,"tags":["kitchen"]}

$ POST /checkout/orders -> 200
{"lines":[{"product":{"sku":"mug","name":"Federated Mug","price_cents":1200,"tags":["kitchen"]},"qty":3},{"product":{"sku":"rack","name":"Server Rack","price_cents":1234500,"tags":["hardware"]},"qty":1200}],"subtotal_cents":1481403600,"tax_cents":118512288,"total_cents":1599915888,"priced_by_catalog":["1.0.0"],"products_are_base_models":true}
```

There is one `pydantic.BaseModel` in the process. A `Product` that `catalog` creates passes validation in `checkout`'s `OrderLine` and in a model the host defines:

```text
$ GET /catalog/about -> 200
{"remote":"catalog","version":"1.0.0","sale_percent":0,"tabulate":"0.8.10","tabulate_file":"http://127.0.0.1:57404/tabulate.py","models_module":"__mf__.catalog_1.models","pydantic_base_model_id":4346145296}

catalog BaseModel is host BaseModel: True
$ GET /checkout/about -> 200
{"remote":"checkout","version":"1.0.0","tabulate":"0.10.0","tabulate_file":"http://127.0.0.1:57406/tabulate/__init__.py","models_module":"__mf__.checkout_2.models","pydantic_base_model_id":4346145296}

checkout BaseModel is host BaseModel: True
host isinstance(catalog product, BaseModel): True
host model validates the catalog instance: True
```

Both bundled tabulate versions run in the same process. Checkout uses `intfmt` from tabulate 0.10 to print thousands separators. Catalog's tabulate 0.8.10 prints plain numbers.

```text
$ GET /catalog/price-list -> 200
| item          |   cents |
|---------------|---------|
| Federated Mug |    1200 |
| Remote Tee    |    2500 |
| Server Rack   | 1234500 |

$ POST /checkout/receipt -> 200
| sku      |   qty |      unit |         cents |
|----------|-------|-----------|---------------|
| mug      |     3 |     1,200 |         3,600 |
| rack     | 1,200 | 1,234,500 | 1,481,400,000 |
| subtotal |       |           | 1,481,403,600 |
| tax      |       |           |   118,512,288 |
| total    |       |           | 1,599,915,888 |
```

Each remote's `models` is its own module, and none of them is in the host's `sys.modules` under its plain name:

```text
catalog models module: __mf__.catalog_1.models
checkout models module: __mf__.checkout_2.models
distinct objects: True
host sys.modules has models/settings/services: []
```

### Roll out catalog and checkout

The shell maps release names to remote entries in its server-side configuration. The loopback demo exposes `POST /admin/remotes` for those release names. A request with `{"release":"catalog-v2"}` updates the shell's catalog registration and remounts the routers.

```text
$ POST /admin/remotes -> 200
{"swapped":"catalog","release":"catalog-v2"}

$ GET /catalog/about -> 200
{"remote":"catalog","version":"2.0.0","sale_percent":20,"tabulate":"0.8.10","tabulate_file":"http://127.0.0.1:57405/tabulate.py","models_module":"__mf__.catalog_3.models","pydantic_base_model_id":4346145296}

$ GET /catalog/price-list -> 200
| item          |   cents |
|---------------|---------|
| Federated Mug |     960 |
| Remote Tee    |    2000 |
| Server Rack   |  987600 |
```

Checkout still prices orders through catalog v1 because its own manifest points at that entry. The demo builds a second checkout release with the catalog v2 URL.

```bash
.venv/bin/federation build --project examples/storefront/checkout --out ./checkout-v2-dist \
	--remote catalog=http://127.0.0.1:57405/mf-manifest.json
```

A request with `{"release":"checkout-v2"}` swaps checkout to that build. The recorded order contains three mugs and 1,200 racks. The product models carry list prices, and the quote applies the catalog's sale to the charged subtotal.

| Shell state | Catalog used by checkout | Charged subtotal | Catalog v1 namespace loaded |
| --- | --- | ---: | --- |
| After swapping catalog | 1.0.0 | 1,481,403,600 cents | Yes |
| After swapping checkout | 2.0.0 | 1,185,122,880 cents | No |

Checkout v1's module cache held catalog v1 until the checkout swap. Once its final holder released it, the runtime purged catalog v1's qualified module names. A container also stays alive while another instance uses one of its retained shares.

### Fallbacks and version conflicts

The `recommendations` entry points at an HTTP endpoint without a manifest. The shell still serves the other remotes, and the fallback router answers 503.

```text
$ GET /recommendations/for/mug -> 503
{"status":"unavailable","remote":"recommendations/routes","reason":"[ Federation Runtime ]: Failed to get manifest. #RUNTIME-003"}
```

`reviews` requires pydantic 1 with `strictVersion`, so loading it raises the runtime error with the upstream message:

```text
FederationError: [ Federation Runtime ]: Version 2.14.4 from catalog of shared singleton module pydantic does not satisfy the requirement of reviews which needs ^1.10.0)
```

`tests/test_storefront.py` drives the shell and remotes over HTTP. It checks the two rollout steps, the fallback, model identity, bundled versions, and the strict-version conflict.

## Limitations

- Only code that runs inside a container gets the container's import resolution. A library outside it that imports on the container's behalf, or code that reaches `sys.modules["importlib"]` directly, uses the real import system.
- Two threads importing two container modules that import each other get Python's usual answer. One of them sees a module that is still executing.
- `importlib.metadata` is process-global, so a bundled library sees the host's distribution metadata.
- A library with C extensions cannot be bundled. Share it as `import = "installed"`, normally as a singleton.
- A singleton is one object per share scope. Hosts that do not join one share scope can each select a different provider.
- Remote code runs with full trust in the host process, as in JS Module Federation.
- A rebuild is validated in a staging directory and then renamed into place. The output path is briefly absent during the two renames, so a request to `federation serve` in that instant can get a 404.

[Design and findings](docs/findings.md#limitations) explains each one.

## Layout

```text
module_federation/runtime/     port of runtime-core (standard library only)
module_federation/container/   containers, the import scope, manifests, sources
module_federation/config.py    [tool.federation] parsing, installed shares, PEP 440 to semver
module_federation/build.py     federation build
module_federation/cli.py       the federation console script
module_federation/server.py    http.server for dist/
examples/storefront/           the example above
tools/oracle/                  differential oracle against upstream JS
tests/                         ported upstream specs, scope matrix, build, storefront
```

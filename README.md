# Module Federation for Python

Load Python modules from independently deployed remotes. A host and its remotes
can share one installed package, such as Pydantic, while each remote imports its
own private modules. The runtime uses the standard library and supports Python
3.11 and later.

## Install from Git

Run this in your project's virtual environment.

```sh
python -m pip install 'module-federation @ git+https://github.com/module-federation/python.git@main'
```

Pin a full commit SHA in place of `main` for reproducible installs. For the CLI
alone, install it with pip available to fetch exact versions of bundled dependencies.

```sh
uv tool install --with pip git+https://github.com/module-federation/python.git
```

## Serve a remote

Create `pricing.py` with a function to expose.

```python
def total_cents(quantity: int) -> int:
    return 1200 * quantity
```

In the same directory, declare its public name in `pyproject.toml`.

```toml
[tool.federation]
name = "catalog"
version = "1.0.0"

[tool.federation.exposes]
"./pricing" = "pricing"
```

```sh
federation serve --project . --port 8001
```

`serve` builds the remote and starts an HTTP server. For deployment, run
`federation build --project .` and serve its `dist/` directory. The manifest
points to a hash-named source archive. The host verifies its SHA-256 digest
and size before executing code. Only load manifests from sources you trust.
Remote code runs with the host process's permissions.

## Load it from a host

```python
from module_federation import Remote, create_instance

host = create_instance({
    "name": "shop",
    "remotes": [Remote("catalog", "http://127.0.0.1:8001/mf-manifest.json")],
})
pricing = host.load_remote("catalog/pricing")
assert pricing.total_cents(3) == 3600
```

A manifest can also be a local path or file URI.

The HTTP server distributes Python source. Once loaded, `total_cents` executes
inside the host process; function calls do not travel back to the server.
Module Federation does not schedule work on other machines. The Ray example
below combines federation with a separate execution system for that purpose.

For an async application, use `await host.aload_remote("catalog/pricing")`
or `await host.aload_share("pydantic")`. These run the synchronous loading
operation through `asyncio.to_thread`. Plugin hooks remain synchronous and
execute in that worker thread; `async def` hook callbacks are not awaited.
Cancelling the awaiting task does not stop an already running load.

## Hot module replacement (HMR)

A running host can switch to a rebuilt remote without restarting Python. When
your deployment controller signals a release, register the manifest with
`force=True`, load the expose again, and switch the application to the new
object. The manifest URL can stay the same or point to a versioned release.

To try it with the pricing example, leave the server and host interpreter
running. Change the unit price in `pricing.py` from 1200 to 1000, then run
`federation build --project .` from the remote's directory. In the same host
interpreter, run the following.

```python
host.register_remotes([Remote("catalog", "http://127.0.0.1:8001/mf-manifest.json")], force=True)
pricing = host.load_remote("catalog/pricing")
assert pricing.total_cents(3) == 3000
```

Replacement is explicit. Your application owns update detection and state
handoff. Existing Python references still point to the old objects, and a
retired container can lose access to its private imports. For in-flight
requests, the storefront stages the candidate under a separate registration
and drains the previous release before removing it.

Each live container keeps its verified archive in memory for later imports.
If a rebuild removes the archive between the host's two requests, the host
reads the manifest again and tries the replacement archive once if it changed.

## Share a dependency

Add this to the remote's configuration to consume the host's Pydantic package.

```toml
[tool.federation.shared]
pydantic = { import = false, singleton = true, requiredVersion = "^2.0.0" }
```

On the host, pass `"shared": {"pydantic": share_installed("pydantic", singleton=True)}`
to `create_instance`. Import `share_installed` from `module_federation.config`.
Singletons are scoped to a share scope. Native extensions must be installed in
the process. Use `import = "bundled"` with an exact version for a private
pure-Python distribution. The builder puts its files in the remote archive.
Consumers can load it without a local installation. Declare each pure-Python
transitive dependency you want to bundle as well.

Bundled modules read source from the archive, so code
that needs a real file beside `__file__` requires an installed package.

## Configure a consumer and generate types

Put the remote in the host project's `pyproject.toml`. A local path is relative
to this file. In a published remote's manifest, relative entries resolve against
the deployed manifest.

```toml
[tool.federation]
name = "shop"

[tool.federation.remotes]
catalog = "http://127.0.0.1:8001/mf-manifest.json"
```

```python
from module_federation import create_instance
from module_federation.config import load_config

host = create_instance(load_config(".").user_options())
pricing = host.load_remote("catalog/pricing")
```

Run `federation types --project .` from the host project. This reads remote
sources without executing them and writes stubs to `.federation/types`. Add
that directory to mypy's `mypy_path` or Pyright's `extraPaths`. For mypy:

```toml
[tool.mypy]
mypy_path = ".federation/types"
```

The stubs describe import paths such as `catalog.pricing`; they do not install
runtime modules into the host's global import namespace. In ordinary host
code, use a type-checking import alongside the runtime load:

```python
from typing import TYPE_CHECKING
from module_federation import create_instance
from module_federation.config import load_config

host = create_instance(load_config(".").user_options())
if TYPE_CHECKING:
    from catalog import pricing
else:
    pricing = host.load_remote("catalog/pricing")

assert pricing.total_cents(3) == 3600
```

Inside a federated remote that declares `catalog` in its own configuration,
`from catalog import pricing` is resolved by that container's import scope.
Refresh the generated types when the deployed remote API changes. The runtime's
own inline type annotations are included in its installed package.

## Run the storefront

From a checkout of this repository, run the [storefront demo](examples/storefront/run_demo.py).

```sh
python -m pip install -e '.[example,dev]'
python examples/storefront/run_demo.py
```

The demo places an order, rejects an incompatible release, restores recommendations,
then promotes a sale catalog while checkout continues quoting its pinned version.
After checkout promotes, retrying the first purchase returns its stored receipt.
A new purchase gets the sale price.

The shell validates each candidate router before switching traffic and keeps a
retired release available until its last request finishes. The checkout remote
accepts quotes at `POST /checkout/quotes`. To commit an order, send the cart to
`POST /checkout/orders` with an `Idempotency-Key` header. The shell provides
the SQLite order store across releases. Reusing a key with a different cart
returns HTTP 409. The demo runs one shell on loopback with a temporary database.

## Roll out a model across Ray nodes

The [Ray example](examples/ray/run_demo.py) sends MessagePack batches of warehouse
queues to two long-lived CPU actors, one per region. Each actor loads a scoring
remote, which imports `planning` from an independently built `warehouse`
remote. The driver encodes batches with `msgpack`. The warehouse archive
carries its own decoder (`u-msgpack-python==2.8.0`), its private `Queue`
class, and `more-itertools==10.8.0` to split orders into picker waves.
Workers need only Ray and the federation runtime to execute those remotes.

Scoring v1 divides the work evenly among pickers. V2 accounts for the longest
order in each wave and the handoff before the next wave starts. The driver
hot-replaces one actor’s scoring remote and checks that Reno’s estimate moves
from 21 to 36 minutes while Atlanta stays at 13. It then promotes the second
actor and verifies that Atlanta moves to 21 minutes. Both actors keep their
IDs, node placements and batch counters through the rollout.

From the repository root, run the example on two local Ray nodes.

```sh
python -m pip install -e '.[ray]'
python examples/ray/run_demo.py
```

For a multi-machine run, install the runtime and a matching Ray version on
each node. Publish the following three directories under one worker-reachable
HTTP(S) artifact root. The scoring manifests both refer to
`../warehouse/mf-manifest.json`. The build environment needs pip to fetch
the bundled dependencies on its first build. The cluster needs two live nodes
with a CPU available on each.

```sh
federation build --project examples/ray/warehouse --out artifacts/warehouse
federation build --project examples/ray/scoring_v1 --out artifacts/scoring_v1
federation build --project examples/ray/scoring_v2 --out artifacts/scoring_v2
# On the cluster head, set ARTIFACT_ROOT to the URL serving artifacts/.
python examples/ray/run_demo.py --address auto \
  --v1-url "$ARTIFACT_ROOT/scoring_v1/mf-manifest.json" \
  --v2-url "$ARTIFACT_ROOT/scoring_v2/mf-manifest.json"
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for development setup, the architecture
map, artifact checks and release guidance.

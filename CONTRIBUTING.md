# Contributing

Use Python 3.11 or later. From a checkout, create a virtual environment and
install the development and storefront dependencies:

```sh
python -m venv .venv
# macOS / Linux
. .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install -e '.[dev,example]'
python -m pytest -q
python examples/storefront/run_demo.py
```

The base package has no runtime dependencies. To exercise that path in a
separate environment, install only `pytest` and run `python -m pytest -q`
from the checkout. Tests that need the optional storefront packages or mypy
will skip. CI also runs the runtime suite across supported Python minors,
macOS and Windows; run the relevant hosted jobs when changing import locking.

## Where changes belong

| Area | Responsibility |
| --- | --- |
| `module_federation/__init__.py` | Public host API and the default Python manifest plugin. |
| `module_federation/runtime/` | Module Federation lifecycle hooks, remote registration, sharing and semver behavior. This layer imports only itself and the standard library. |
| `module_federation/container/` | Manifest/archive loading, private Python import scopes and container lifetime. |
| `module_federation/config.py` | TOML configuration and installed-package conveniences for Python hosts. |
| `module_federation/build.py` | Reproducible source archives, bundled dependencies and atomic publication. |
| `module_federation/cli.py`, `server.py`, `stubs.py` | Build/serve/type-generation commands and their developer-facing output. |
| `module_federation/plugins/` | Optional retry, observability and import-policy plugins. |
| `tests/` | Behavioral regression tests, including shared-state cleanup in `conftest.py`. |
| `tools/oracle/` | Recorded JavaScript behavior and the Python differential replayer. |
| `examples/storefront/`, `examples/ray/` | End-to-end examples for application and distributed worker rollouts. |

The low-level `ModuleFederation` class accepts custom entry plugins.
`create_instance` installs the Python manifest plugin for application code.
Keep Python source-loading details in the container layer so other entry
plugins can use the runtime independently.

Remotes run in the loading process. Their private module names isolate imports;
they do not isolate process permissions or memory. Sharing a dependency also
shares its Python object identity within the selected share scope. Replacing a
registration changes subsequent loads; applications own traffic switching,
in-flight work and state handoff. The storefront demonstrates that boundary.

Lifecycle hooks are synchronous. The `aload_remote` and `aload_share` adapters
use `asyncio.to_thread` to keep blocking work off the caller's event loop; they
do not await coroutine hooks or interrupt a running load on cancellation.

Read [AGENTS.md](AGENTS.md) before changing sharing, locking, archive publication
or container lifetime. It records the runtime invariants and instructions for
regenerating the upstream oracle fixtures. Keep the MIT notices in `LICENSE`.

## Verify a focused change

Run the behavioral tests for the affected area first, for example:

```sh
python -m pytest -q tests/test_config.py tests/test_build.py tests/test_types.py
python -m pytest -q tests/test_share.py tests/test_sharing_concurrency.py tests/test_oracle.py
```

The full suite replays both recorded JavaScript oracles. These are fixtures;
Node is needed only to regenerate them, not for a normal test run.

The Ray example needs additional packages and two live Ray nodes with CPUs
available. Its script starts the local nodes for the default invocation:

```sh
python -m pip install -e '.[ray]'
python examples/ray/run_demo.py
```

## Verify distribution artifacts

Editable installs can hide missing package files. Build into a fresh output
directory, then check the artifacts that users would install:

```sh
python -m pip install build twine
python -m build --outdir dist/check
python -m twine check --strict dist/check/*
python tools/check_distribution.py dist/check --check-types --check-sdist
```

`build` creates an sdist and builds the wheel from that sdist. The smoke check
installs the wheel into a temporary virtual environment with no dependencies,
builds and loads a remote, generates its types, and checks valid and invalid
consumers with mypy. It also checks the installed version and `py.typed` marker.
The sdist check runs its packaged test suite from an extracted directory, so
missing test helpers, oracle recordings or example fixtures cannot fall back
to the checkout. The script removes only the temporary directories it creates.

CI and the release workflow use this same check. The source distribution
includes contributor documentation, tests, fixtures and examples; the wheel
contains only the runtime package and its distribution metadata.

## Releases

The package version is recorded in `pyproject.toml` and
`module_federation.__version__`; keep them consistent. The distribution check
rejects mismatched installed versions.

Release authorization and the PyPI/TestPyPI trusted-publisher configuration are
documented in [AGENTS.md](AGENTS.md#releases). Releases use the GitHub OIDC
workflow. Building or testing locally does not publish a release.

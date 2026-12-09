# Module Federation for Python

Load Python modules from independently deployed remotes. A host and its remotes
can share one installed package, such as Pydantic, while each remote imports its
own private modules. The runtime uses the standard library and supports Python
3.11 and later.

## Install from Git

Run this in your project's virtual environment.

```sh
python -m pip install 'module-federation @ git+https://github.com/ScriptedAlchemy/python-mf-poc.git@main'
```

Pin a full commit SHA in place of `main` for reproducible installs. For the CLI
alone, use `uv tool install git+https://github.com/ScriptedAlchemy/python-mf-poc.git`.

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

A manifest can also be a local path or file URI. A loaded container keeps its
verified archive in memory, including modules it imports later. To switch a
running host to a new release, register the remote again with `force=True`.
If a rebuild removes the archive between the host's two requests, the host
reads the manifest again. It tries the replacement archive once if it changed.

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
pure-Python distribution. Bundled modules read source from the archive, so code
that needs a real file beside `__file__` requires an installed package.

Consumers can declare remotes in `[tool.federation.remotes]` and run
`federation types --project .` to generate stubs for exposed modules. Add
`.federation/types` to mypy's `mypy_path` or Pyright's `extraPaths`.
The [storefront](examples/storefront) demonstrates shared models, private
dependencies, hot swaps, runtime plugins and fallback routes over HTTP.

```sh
python -m pip install -e '.[example,dev]'
python examples/storefront/run_demo.py
```

See [AGENTS.md](AGENTS.md) for contributor checks and releases.

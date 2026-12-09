# python-mf-poc

## Question

Can the Module Federation **container protocol** (`init(share_scope)` / `get(module) → factory`, shared-scope version negotiation + singletons, runtime remote loading) be recreated in Python with a short, stdlib-first design?

## Design

Potato-mode runtime (Python 3.11+, stdlib only for the path we run):

1. **Remote** serves `mf-manifest.json` + module **source** over `http.server`.
2. **Host** fetches the manifest, builds a `RemoteContainer`, calls `init(share_scope)`, then `get("remote.widget")()`.
3. **Share scope** is `{pkg: {version: {get, loaded, from, module}}}`. Highest compatible version wins; `singleton` keeps one instance.
4. **Loader** uses `importlib` (`ModuleSpec`, custom `Loader`) to `exec` URL source. No wheel installs.
5. **Shadowing** via `contextvars` + a `sys.meta_path` finder so the same import name can resolve differently per container.
6. **Discovery** tries entry-point group `python_mf.remotes`, else `examples/host/remotes.json`. Entry points need an installed distribution — **this repo has no packaging layer yet**; use `--manifest` or the JSON config.

Scenario: one host, one remote, shared `mathutil` (host `1.1.0` vs remote `1.0.0`), exposed `remote.widget`, plus non-shared `theme` for per-container shadowing.

See `docs/findings.md` and `docs/proof/` for runtime evidence.

## How to run

From the repo root (so `python_mf` is importable):

```bash
# terminal 1 — remote
python3 -m python_mf remote --port 8765

# terminal 2 — host
python3 -m python_mf host --manifest http://127.0.0.1:8765/mf-manifest.json
```

Or one-shot test (spawns the server on a free port):

```bash
python3 -m unittest tests.test_e2e -v
```

## Layout

```
python_mf/          # runtime (container, share scope, loader, shadow, host, remote server)
examples/remote/    # manifest + remote modules
examples/host/      # host mathutil/theme + remotes.json
tests/test_e2e.py
docs/findings.md
docs/proof/
```

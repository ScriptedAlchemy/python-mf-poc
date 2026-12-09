# python-mf-poc / module-federation

## Question

Can the Module Federation container protocol ship as a **pip-installable** Python package where remotes are plain modules and hosts are config + one API call?

## Design

Distribution name: **`module-federation`** (verified free on PyPI; `pyfederation` was taken). Import: `module_federation`. CLI: `federation`.

1. Declare federation in `[tool.federation]` (pyproject.toml).
2. `federation build` writes `mf-manifest.json` / `.federation/registry.json`.
3. `federation serve` builds and HTTP-serves a remote project (stdlib `http.server`).
4. Host: `Federation.load()` → `shared()` / `get(remote, expose)`.
5. Remote modules: **zero** federation imports — plain `import mathutil`.

Runtime still mirrors JS MF: `init(share_scope)`, `get → factory`, semver-ish shared negotiation, singleton dedup, contextvar import shadowing.

### Config sketch

```toml
[tool.federation]
name = "remote_app"
version = "1.0.0"

[tool.federation.exposes]
"remote.widget" = "widget"

[tool.federation.shared.mathutil]
version = "1.0.0"
requiredVersion = "^1.0.0"
singleton = true
eager = false
module = "mathutil"

# host also sets:
# [tool.federation.remotes]
# remote_app = "http://127.0.0.1:8765/mf-manifest.json"
```

## Quickstart

```bash
# install the library (editable)
pip install -e .

# remote: build + serve
federation serve --project examples/remote --port 8765

# host (another shell): one-call API
python examples/host/host_app/app.py
# or:
federation run --project examples/host --remote remote_app --expose remote.widget
```

Optional entry-point discovery after installing the example host:

```bash
pip install -e ./examples/host
# declares module_federation.remotes → host_app.remotes:REMOTE_APP
```

Without that install, `[tool.federation.remotes]` in the host pyproject is enough.

## Proof

```bash
python -m unittest tests.test_e2e -v
```

Logs: `docs/proof/`. Notes: `docs/findings.md`.

## Layout

```
module_federation/   # installable runtime + CLI
examples/remote/     # config + plain modules
examples/host/       # config + Federation.load app
tests/
docs/
```

# Findings — Step 2 (packaging)

## What built

Installable distribution **`module-federation`** (PyPI-free; replaces prior `python-federation` / `pyfederation` naming). CLI `federation`. Import `module_federation`.

- `[tool.federation]` config → `federation build` → `mf-manifest.json` / `.federation/registry.json`
- `federation serve` builds + serves a remote tree
- Host API: `Federation.load()` → `shared()` / `get(remote, expose)`
- Step-1 runtime moved under `module_federation/` (container, share scope, loader, shadow)
- Examples rewritten: remotes are plain modules; host is config + a short app

## Did it run?

**Yes.**

```
[host] init ok; shared mathutil INSTANCE_ID=mathutil-host-1.1.0 id=139892415348496
[host] get(remote_app, remote.widget) ok
[host] widget.render() => 'widget(add=5, mul=20, math=mathutil-host-1.1.0)'
[remote via widget] mathutil INSTANCE_ID=mathutil-host-1.1.0 id=139892415348496
[proof] shared mathutil deduped to ONE instance: True
```


`python -m unittest tests.test_e2e -v` → OK (3 tests).  
Entry points after `pip install -e ./examples/host`: `{'remote_app': 'http://127.0.0.1:8765/mf-manifest.json'}`.

## Ergonomics verdict

**Remotes:** hand-coding of the container protocol is gone. `widget.py` is ordinary Python (`import mathutil`). Federation knowledge lives only in `pyproject.toml` + CLI.

**Host:** container `init`/`get` are hidden behind `Federation.load` / `get` / `shared`. That is still a few host lines (or `federation run`), not zero. Config replaces remotes.json and manual manifest wiring.

**Still manual**

- Writing `[tool.federation]` tables
- Choosing shared version / singleton / eager
- Running `build` / `serve` (serve wraps build)
- Host app glue that calls `Federation` (or the CLI `run` helper)
- Aligning host `remotes` URL with the serve port (or installing entry points)

## Friction

1. Dist/CLI renamed to `module-federation` / `federation` (import `module_federation`). Config table stays `[tool.federation]`.
2. Host `module = "mathutil"` resolves from the host project root via file fallback when not on `sys.path` — works, but import-name vs file-name must match the shared key for remote `import mathutil`.
3. Generated `mf-manifest.json` is a build artifact (not source of truth).

## Gaps (unchanged from step 1 where relevant)

Version ranges are still potato semver. No sandbox for remote `exec`. Share scope is not thread-safe. No C-extension story.

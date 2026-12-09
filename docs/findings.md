# Findings — Python Module Federation PoC (step 1)

## What built

A stdlib-only (Python 3.11+) runtime that mirrors the JS Module Federation **container protocol**:

- Remote exposes `init(share_scope)` and `get(module_name) -> factory`.
- Remote served by `http.server` with `mf-manifest.json` (name, version, exposes, shared + file URLs).
- Host fetches the manifest at runtime, builds a `RemoteContainer`, calls `init`, then `get`.
- Shared scope is a nested dict `{pkg: {version: {get, loaded, from, module}}}`.
- Hand-rolled semver-ish negotiation (`^`, `~`, `>=`, exact); singleton reuses one loaded instance.
- `importlib` `ModuleSpec` / custom loader executes remote **source** from HTTP URLs (no wheels).
- Context-scoped `MetaPathFinder` + `contextvars` so `import X` inside container A can differ from container B.
- Discovery: tries `importlib.metadata` entry-point group `python_mf.remotes`; falls back to `examples/host/remotes.json`. **No packaging layer in this step** — entry points stay dormant until a later installable distribution exists.

## Did it run?

**Yes.** Real output (from `docs/proof/host-run.log`):

```
[host] loaded remote manifest from http://127.0.0.1:8765/mf-manifest.json
[host] container.init(share_scope) ok for remote_app@1.0.0
[host] container.get('remote.widget') -> factory
[host] factory() executed exposed module
[host] widget.render() => 'widget(add= 5, mul=20, math=mathutil-host-1.1.0)'
[host] mathutil INSTANCE_ID=mathutil-host-1.1.0 id(module)=140261779415072
[remote via widget] mathutil INSTANCE_ID=mathutil-host-1.1.0 id(module)=140261779415072
[proof] shared mathutil deduped to ONE instance: True
[host] theme.label() => 'theme-from-host'
[remote] theme.label() => 'theme-from-remote'
[proof] per-container shadowing (theme differs): True
```

`python3 -m unittest tests.test_e2e -v` → **OK** (2 tests).

## Dedup proof

Host provides `mathutil@1.1.0`, remote offers `mathutil@1.0.0` (both `^1.0.0`, singleton). Negotiation picks **1.1.0**. Widget's `import mathutil` resolves to the **same module object** as the host (`INSTANCE_ID` and `id()` match). Remote's 1.0.0 factory never runs.

## Friction / where it broke

Nothing blocked the happy path. Notes while building:

1. **`sys.modules` beats `meta_path`.** Per-container shadowing requires *not* leaving federated modules in `sys.modules` (or stashing them while the container context is active). Without that, the second container cannot rebind the same name.
2. **Default bind address.** Binding `127.0.0.1` is enough for the PoC; no dual-stack issues observed.
3. **Entry points without install.** `discover_via_entry_points()` returns `{}` in a raw checkout. Explicit JSON config is the working path. Packaging deferred by design.

## Gaps vs JS Module Federation

| Area | JS MF | This PoC |
|------|-------|----------|
| Version negotiation | Full semver ranges, fallback chains | Caret/tilde/>=/exact only |
| Eager vs lazy | `eager` shared, async `get` | Shared host-eager; exposes always lazy factories |
| C extensions / binary | Possible via bundler assets | Source (and optional `.pyc`) only; no `.so` |
| `sys.modules` leakage | N/A (ESM graph) | Must actively keep container binds out of global `sys.modules` |
| Thread safety | Single-threaded JS | Share-scope dict is not locked; unsafe under concurrent `init`/`get` |
| Security | Still trust remote code | **`exec` of remote source over HTTP** — no signature, sandbox, or allowlist |
| Multiple remotes | Common | One-host/one-remote scenario only |
| Shared memory | N/A | None (in-process singletons only) |

## Design notes (potato)

Non-trivial pieces kept as plain dicts + one finder + one container class. Subtracted packaging, async factories, and bytecode serving from step 1. Verified with a live HTTP server and assertions on object identity, not mocks.

# Working on the Python runtime

Keep the runtime standard-library only. Preserve the MIT notices in LICENSE.
Use the public API in the README and the storefront for end-to-end checks.

## Runtime invariants

- Match sharing and version selection against the recorded JS runtime-core
  v2.9.7 behavior. A singleton belongs to its share scope.
- Hold `federation_lock` only for bookkeeping. Release it before importing,
  fetching, logging, waiting or calling user code. Shared acquisitions use
  CPython's internal module lock so the import machinery can detect mixed wait
  cycles. Exercise this on every supported Python minor when changing it.
- Publish the archive before atomically replacing its manifest. Serialize
  writers to the same output. Remove superseded archives and temporary staging.
  A container must verify the archive against the manifest it actually uses.
- Treat remote code and shipped plugins as trusted in-process code. Import
  policies can steer ordinary imports but offer no sandbox.
- Preserve operator environment files, active credentials and durable data.
  Keep no rollback copies, snapshots or obsolete builds.
- Before removing a script, cache or installation, check its owners and
  references. Preserve intentional duplicate suppression and the active copy.

## Verification

```sh
python -m pip install -e '.[dev,example]'
python -m pytest -q
python examples/storefront/run_demo.py
```

The suite replays the randomized recordings and focused lifecycle traces in
`tools/oracle`. To inspect a mismatch,
run `python tools/oracle/replay.py . tools/oracle/oracle.json --show 4`.
The sparse recording covers share scopes populated after initialization.
Sixteen `>=0.0.0` cases differ from the pinned JS version due to an upstream
semver bug.

To regenerate the fixtures, bundle `packages/runtime-core/src/index.ts` from
`module-federation/core@2f10c6cfe` with esbuild for Node. Use CommonJS, define
`__VERSION__="2.9.7"` and `ENV_TARGET="node"`, and write the bundle to
`tools/oracle/runtime-core.cjs`.
From this repository, run `node tools/oracle/oracle.cjs 400 1000` and
`node tools/oracle/oracle.cjs 400 2000 sparse` for the default and sparse JSON
files respectively. Remove the temporary bundle afterward.
For the focused recording, run
`node tools/oracle/traces.cjs tools/oracle/runtime-core.cjs > tools/oracle/oracle-traces.json`
before removing the bundle. The full result lengths, events and scopes must
match; see `docs/runtime-operations.md` for the compatibility matrix.

## Releases

Publish exclusively through the [release workflow](.github/workflows/release.yml)
with GitHub OIDC. PyPI's trusted publisher must match owner `module-federation`,
repository `python`, workflow `release.yml` and environment `pypi`.
For TestPyPI, configure its publisher separately with environment `testpypi`.

For an authorized release, merge an unused version in `pyproject.toml` to
`main` and dispatch `gh workflow run release.yml --ref main -f repository=pypi`.
Verify the workflow, registry artifacts and GitHub release before updating
installations. Never publish locally or use a saved upload token.
Carry explicitly authorized merges, releases and installs through verification.

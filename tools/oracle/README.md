# Differential oracle

`oracle.json` records what upstream `@module-federation/runtime-core` v2.9.7
(core@2f10c6cfe) does for 400 seeded sharing scenarios, a 480-row semver table
and remote id matching. `oracle-sparse.json` is a second recording, made
with seed 2000 and the `sparse` profile. In it fewer instances declare shared
config and remotes load earlier, so empty share scopes are initialized before
any provider joins. The default profile seeds consecutive scenarios so
similarly that every scenario in `oracle.json` has three instances. The sparse
profile hashes the seed.
`replay.py` replays a recording against this checkout.

```bash
python tools/oracle/replay.py . tools/oracle/oracle.json --show 4
python tools/oracle/replay.py . tools/oracle/oracle-sparse.json --show 4
```

`tests/test_oracle.py` replays both under pytest.

## Regenerating oracle.json

From a checkout of module-federation/core at v2.9.7 (after `pnpm install`):

```bash
node_modules/.bin/esbuild packages/runtime-core/src/index.ts --bundle --platform=node \
  --format=cjs '--define:__VERSION__="2.9.7"' '--define:ENV_TARGET="node"' \
  --outfile=<this dir>/runtime-core.cjs
node tools/oracle/oracle.cjs 400 1000 > tools/oracle/oracle.json
node tools/oracle/oracle.cjs 400 2000 sparse > tools/oracle/oracle-sparse.json
```

The bundle (`runtime-core.cjs`, about 176 KB) is not committed. These commands
reproduce both committed recordings exactly (same JSON content).

`replay.py` excludes the 16 rows for the range `>=0.0.0`. Upstream answers
False for every version there. This port follows npm semver and answers True.
module-federation/core#5375 proposes the same fix upstream.

# Differential oracle

`oracle.json` records what upstream `@module-federation/runtime-core` v2.9.7
(core@2f10c6cfe) does for 400 seeded sharing scenarios, a 480-row semver table
and remote id matching. `replay.py` replays it against this checkout.

```bash
python tools/oracle/replay.py . tools/oracle/oracle.json --show 4
```

`tests/test_oracle.py` runs the same replay under pytest.

## Regenerating oracle.json

From a checkout of module-federation/core at v2.9.7 (after `pnpm install`):

```bash
node_modules/.bin/esbuild packages/runtime-core/src/index.ts --bundle --platform=node \
  --format=cjs '--define:__VERSION__="2.9.7"' '--define:ENV_TARGET="node"' \
  --outfile=<this dir>/runtime-core.cjs
node tools/oracle/oracle.cjs 400 1000 > tools/oracle/oracle.json
```

The bundle (`runtime-core.cjs`, about 176 KB) is not committed. With seed 1000
the command above reproduces the committed `oracle.json` byte for byte in
content.

`replay.py` excludes the 16 rows for the range `>=0.0.0`: upstream answers
False for every version there, and this port follows npm semver (True).

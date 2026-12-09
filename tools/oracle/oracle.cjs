// Differential oracle: runs scenarios through upstream @module-federation/runtime-core
// (bundled from source into runtime-core.cjs) and records what the JS runtime does.
// The Python port replays the same scenarios and must give the same answers.
//
//   node oracle.cjs [count=400] [seed=1000] [profile=default|sparse] > oracle.json
//
// The sparse profile gives fewer instances a shared config and loads remotes
// earlier, so empty share scopes get initialized before any provider joins.
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const BUNDLE = fs.readFileSync(path.join(__dirname, 'runtime-core.cjs'), 'utf8');

function freshRuntime() {
  const warnings = [];
  const sink = (...a) => warnings.push(a.map(String).join(' '));
  const sandbox = {
    module: { exports: {} },
    require,
    console: { log() {}, info() {}, debug() {}, warn: sink, error: sink, trace() {} },
    process,
    setTimeout,
    clearTimeout,
    URL,
    Promise,
  };
  sandbox.exports = sandbox.module.exports;
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(BUNDLE, sandbox, { filename: 'runtime-core.cjs' });
  return { rt: sandbox.module.exports, warnings };
}

// deterministic PRNG so the scenario set is reproducible
function rng(seed) {
  let s = seed >>> 0;
  return () => ((s = (Math.imul(s, 1664525) + 1013904223) >>> 0) / 4294967296);
}
const SEED = Number(process.argv[3] || 1000);
const PROFILE = process.argv[4] || 'default';
const SHARED_P = PROFILE === 'sparse' ? 0.45 : 0.9;
const REMOTE_P = PROFILE === 'sparse' ? 0.5 : 0.35;
const pick = (r, xs) => xs[Math.floor(r() * xs.length)];

const VERSIONS = ['1.0.0', '1.1.0', '1.2.0', '2.0.0', '2.1.0'];
const RANGES = [undefined, '^1.0.0', '^2.0.0', '>=1.1.0', '~1.1.0', '*', false];

// rng(SEED + i) makes the first draws of consecutive seeds nearly equal, so the
// default profile gives every scenario the same instance count. The sparse
// profile hashes the seed and discards a few draws to decorrelate them.
function scenarioRng(i) {
  if (PROFILE === 'default') return rng(SEED + i);
  const r = rng(Math.imul(SEED + i, 2654435761) >>> 0);
  for (let k = 0; k < 4; k++) r();
  return r;
}

function genScenario(i) {
  const r = scenarioRng(i);
  const names = r() < 0.5 ? ['host', 'r1'] : ['host', 'r1', 'r2'];
  if (r() < 0.25) names[0] = 'zhost'; // name ordering feeds the replace rule
  const instances = names.map((name, idx) => {
    const inst = { name, shareStrategy: pick(r, ['version-first', 'loaded-first']), shared: {}, remotes: idx === 0 ? names.slice(1) : [] };
    if (r() < SHARED_P) {
      const cfg = { singleton: r() < 0.6, eager: r() < 0.15, strictVersion: r() < 0.2 };
      const range = pick(r, RANGES);
      if (range !== undefined) cfg.requiredVersion = range;
      inst.shared.lib = [{ version: pick(r, VERSIONS), provide: r() < 0.88, shareConfig: cfg }];
    }
    return inst;
  });
  const steps = [];
  const n = 3 + Math.floor(r() * 4);
  for (let k = 0; k < n; k++) {
    if (r() < REMOTE_P) steps.push({ op: 'loadRemote', instance: names[0], id: `${pick(r, names.slice(1))}/thing` });
    else steps.push({ op: 'loadShare', instance: pick(r, names), pkg: 'lib' });
  }
  return { id: `s${String(i).padStart(3, '0')}`, instances, steps };
}

function dumpScope(inst) {
  const out = {};
  for (const [scope, pkgs] of Object.entries(inst.shareScopeMap)) {
    out[scope] = {};
    for (const [pkg, versions] of Object.entries(pkgs)) {
      out[scope][pkg] = {};
      for (const [version, shared] of Object.entries(versions)) {
        out[scope][pkg][version] = {
          from: shared.from,
          loaded: Boolean(shared.loaded),
          useIn: [...(shared.useIn || [])].sort(),
        };
      }
    }
  }
  return out;
}

const firstLine = (e) => String((e && e.message) || e).split('\n')[0];

async function runScenario(sc) {
  const { rt, warnings } = freshRuntime();
  const insts = {};
  for (const def of sc.instances) {
    const shared = {};
    for (const [pkg, list] of Object.entries(def.shared)) {
      shared[pkg] = list.map((s) => {
        const args = { version: s.version, shareConfig: { ...s.shareConfig } };
        if (s.provide) args.get = () => Promise.resolve(() => `${def.name}/${pkg}@${s.version}`);
        return args;
      });
    }
    insts[def.name] = new rt.ModuleFederation({ name: def.name, shareStrategy: def.shareStrategy, shared, remotes: [] });
  }
  // wire remotes as raw containers whose init does what initContainerEntry does
  for (const def of sc.instances) {
    for (const remoteName of def.remotes) {
      const remote = insts[remoteName];
      const url = `http://oracle/${remoteName}/remoteEntry.js`;
      insts[def.name].registerRemotes([{ name: remoteName, entry: url }]);
      insts[def.name].initRawContainer(remoteName, url, {
        init(shareScope, initScope, opts) {
          remote.initOptions({ name: remote.options.name, remotes: [], ...opts });
          remote.initShareScopeMap('default', shareScope, { hostShareScopeMap: (opts && opts.shareScopeMap) || {} });
          return Promise.all(
            remote.initializeSharing('default', { strategy: remote.options.shareStrategy, initScope }),
          ).then(() => true);
        },
        get(expose) {
          return Promise.resolve(() => ({ marker: `${remoteName}:${expose}` }));
        },
      });
    }
  }
  const results = [];
  for (const step of sc.steps) {
    const before = warnings.length;
    const res = {};
    try {
      if (step.op === 'loadShare') {
        const factory = await insts[step.instance].loadShare(step.pkg);
        if (!factory) res.value = false;
        else {
          try {
            res.value = factory();
          } catch (e) {
            res.factoryError = firstLine(e);
          }
        }
      } else {
        const mod = await insts[step.instance].loadRemote(step.id);
        res.value = mod && mod.marker;
      }
    } catch (e) {
      res.error = firstLine(e);
    }
    res.warned = warnings.length > before;
    results.push(res);
  }
  const scopes = {};
  for (const [name, inst] of Object.entries(insts)) scopes[name] = dumpScope(inst);
  return { results, scopes };
}

function semverTable(rt) {
  const versions = ['0.0.0', '0.0.3', '0.2.3', '0.2.9', '1.0.0', '1.0.1', '1.2.3', '1.2.4', '1.3.0', '1.9.9', '2.0.0', '2.0.0-rc.1', '2.1.0', '3.0.0-beta.2', '3.0.0', '10.4.1'];
  const ranges = ['*', '', '1.2.3', '=1.2.3', '^1.2.3', '^0.2.3', '^0.0.3', '~1.2.3', '~1.2', '^1', '~0', '1.x', '1.2.x', '1.*', '>=1.2.3', '>1.2.3', '<=1.2.3', '<2.0.0', '>=1.0.0 <2.0.0', '1.0.0 - 2.0.0', '1.2 - 2', '^1.0.0 || ^2.0.0', '>=2.0.0-rc.1', '^2.0.0-rc.1', '^3.0.0-beta.1', '<1.0.0 || >=2.1.0', 'x', '>=0.0.0', '^10', '~10.4.0'];
  const rows = [];
  for (const v of versions) {
    for (const range of ranges) {
      let ok;
      try {
        ok = Boolean(rt.satisfy(v, range));
      } catch (e) {
        ok = `throws`;
      }
      rows.push([v, range, ok]);
    }
  }
  return rows;
}

function matchTable(rt) {
  const remotes = [
    { name: '@federation/app1', alias: 'app1', entry: 'http://x/1' },
    { name: 'app2', entry: 'http://x/2' },
    { name: 'shop', alias: 'shop/utils', entry: 'http://x/3' },
  ];
  const ids = ['app1', 'app1/button', '@federation/app1/button', 'app2', 'app2/a/b', 'app22/x', 'shop/utils/lodash/sort', 'shop/cart', 'nope/x', 'app1button', 'app2/'];
  return {
    remotes,
    rows: ids.map((id) => {
      const m = rt.matchRemoteWithNameAndExpose(remotes, id);
      return [id, m ? { pkgNameOrAlias: m.pkgNameOrAlias, expose: m.expose, remote: m.remote.name } : null];
    }),
  };
}

(async () => {
  const count = Number(process.argv[2] || 400);
  const { rt } = freshRuntime();
  const scenarios = [];
  for (let i = 0; i < count; i++) {
    const sc = genScenario(i);
    sc.expected = await runScenario(sc);
    scenarios.push(sc);
  }
  process.stdout.write(JSON.stringify({ upstream: 'module-federation/core@2f10c6cfe (v2.9.7)', seed: SEED, ...(PROFILE === 'default' ? {} : { profile: PROFILE }), semver: semverTable(rt), match: matchTable(rt), scenarios }, null, 1));
})().catch((e) => {
  console.error(e);
  process.exit(1);
});

// Focused differential traces. The bundle is built from the pinned upstream
// source; no Node dependency or network is needed to replay the committed JSON.
// node traces.cjs /path/to/runtime-core.cjs > oracle-traces.json
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const bundle = fs.readFileSync(process.argv[2], 'utf8');
const definitions = JSON.parse(fs.readFileSync(path.join(__dirname, 'trace-scenarios.json'), 'utf8'));
const message = (error) => String(error?.message || error).split('\n')[0].replace(/^\[ [^\]]+ \]:\s*/, '');

function runtime() {
  const warnings = [];
  const sandbox = { module: { exports: {} }, require, process, setTimeout, clearTimeout, URL, Promise,
    console: { log() {}, info() {}, debug() {}, trace() {}, warn: (...args) => warnings.push(args), error: (...args) => warnings.push(args) } };
  sandbox.exports = sandbox.module.exports;
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(bundle, sandbox, { filename: 'runtime-core.cjs' });
  return { rt: sandbox.module.exports, warnings };
}

async function record(scenario) {
  const { rt, warnings } = runtime();
  const instances = {}, events = [];
  const makeShare = (owner, package, value) => ({
    version: value.version, scope: value.scope || ['default'],
    shareConfig: { singleton: !!value.singleton, strictVersion: !!value.strict, requiredVersion: value.required ?? '*' },
    get: () => { if (value.fail) throw new Error(value.fail); return () => `${owner}/${package}@${value.version}`; },
  });
  for (const definition of scenario.instances) {
    const shared = Object.fromEntries(Object.entries(definition.shared || {}).map(([package, values]) => [package, values.map(value => makeShare(definition.name, package, value))]));
    instances[definition.name] = new rt.ModuleFederation({ name: definition.name, shareStrategy: definition.strategy || 'version-first', shared, remotes: [], plugins: [{
      name: 'trace',
      afterLoadShare: args => events.push({kind: 'share', host: definition.name, package: args.pkgName, provider: args.selectedShared?.from || null, version: args.selectedShared?.version || null}),
      errorLoadShare: args => events.push({kind: 'share_error', host: definition.name, package: args.pkgName, error: args.error ? message(args.error) : null, recovered: !!args.recovered}),
      afterLoadRemote: args => events.push({kind: 'remote', host: definition.name, id: args.id, error: args.error ? message(args.error) : null, recovered: !!args.recovered}),
      errorLoadRemote: args => definition.recover ? {marker: definition.recover} : undefined,
    }] });
  }
  function wire(link) {
    const host = instances[link.host], remote = instances[link.remote], name = link.name || link.remote, scope = link.scope || 'default';
    const url = `http://oracle/${link.remote}/remoteEntry.js`;
    host.registerRemotes([{name, alias: link.alias, entry: url, shareScope: scope}], {force: !!link.force});
    host.initRawContainer(name, url, {
      init(shareScope, initScope, options) {
        remote.initOptions({name: remote.name, remotes: [], ...options});
        remote.initShareScopeMap(scope, shareScope, {hostShareScopeMap: options?.shareScopeMap || {}});
        return Promise.all(remote.initializeSharing(scope, {initScope, strategy: remote.options.shareStrategy}));
      },
      get(expose) { if (expose === './broken') throw new Error('expose unavailable'); return () => ({marker: `${link.remote}:${expose}`}); },
    });
  }
  for (const link of scenario.links || []) wire(link);
  const results = [];
  for (const step of scenario.steps) {
    const before = warnings.length, start = events.length, instance = instances[step.instance];
    const result = {};
    try {
      if (step.op === 'initialize') {
        await Promise.all(instance.initializeSharing(step.scope || 'default'));
        result.value = null;
      } else if (step.op === 'loadShare') {
        const customShareInfo = {};
        if (step.scope) customShareInfo.scope = [step.scope];
        if ('required' in step || 'singleton' in step) customShareInfo.shareConfig = { ...('required' in step ? {requiredVersion: step.required} : {}), ...('singleton' in step ? {singleton: step.singleton} : {}) };
        const factory = await instance.loadShare(step.package, Object.keys(customShareInfo).length ? {customShareInfo} : undefined);
        result.value = factory ? factory() : false;
      } else if (step.op === 'loadRemote') {
        result.value = (await instance.loadRemote(step.id)).marker;
      } else if (step.op === 'registerShare') {
        instance.registerShared({[step.package]: makeShare(step.instance, step.package, step.record)});
        result.value = null;
      } else if (step.op === 'wire') {
        wire(step);
        result.value = null;
      } else throw new Error(`Unknown operation ${step.op}`);
    } catch (error) { result.error = message(error); }
    result.warned = warnings.length > before;
    result.events = events.slice(start);
    results.push(result);
  }
  const scopes = Object.fromEntries(Object.entries(instances).map(([name, instance]) => [name,
    Object.fromEntries(Object.entries(instance.shareScopeMap).map(([scope, packages]) => [scope,
      Object.fromEntries(Object.entries(packages).map(([package, versions]) => [package,
        Object.fromEntries(Object.entries(versions).map(([version, value]) => [version, {provider: value.from, loaded: !!value.loaded, consumers: [...value.useIn].sort()}]))
      ]))
    ]))
  ]));
  return { id: scenario.id, results, scopes };
}

(async () => {
  const scenarios = [];
  for (const definition of definitions) scenarios.push(await record(definition));
  process.stdout.write(JSON.stringify({upstream: 'module-federation/core@2f10c6cfe89354c7d6a093f7b006acd9ef99333d (v2.9.7)', scenarios}, null, 2) + '\n');
})().catch(error => { console.error(error); process.exitCode = 1; });

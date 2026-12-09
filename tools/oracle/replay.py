"""Replay oracle.json (recorded from upstream JS runtime-core) against a Python port.

    python replay.py <candidate-checkout> [oracle.json] [--show N]

The candidate checkout is put on sys.path and never written to.
An adapter maps the scenario vocabulary onto the candidate's API. Adapters are
selected by probing, so one harness judges every candidate.
"""

from __future__ import annotations

import io
import json
import logging
import re
import sys
import warnings
from collections import Counter
from pathlib import Path

sys.dont_write_bytecode = True

# runtime-core 2.9.7 answers False for satisfy(<any version>, ">=0.0.0"). npm semver answers True.
# The port follows npm semver here, so these rows are not scored.
UPSTREAM_BUG_RANGES = {">=0.0.0"}

PREFIX = re.compile(r"^\[ [^\]]+ \]:\s*")


def first_line(error: BaseException) -> str:
    return str(error).split("\n")[0]


def strip_prefix(text: str) -> str:
    return PREFIX.sub("", text)


class Adapter:
    """snake_case runtime API: UserOptions / Shared / ShareConfig / Remote dataclasses."""

    def __init__(self) -> None:
        import module_federation as mf
        from module_federation.runtime import semver

        self.mf = mf
        self.satisfy = semver.satisfy
        self.types = __import__("module_federation.runtime.types", fromlist=["x"])
        remote = __import__("module_federation.runtime.remote", fromlist=["x"])
        self.match = getattr(remote, "match_remote_with_name_and_expose", None)
        if self.match is None:
            for mod_name in ("manifest", "remote_utils", "utils"):
                try:
                    mod = __import__(f"module_federation.runtime.{mod_name}", fromlist=["x"])
                except ImportError:
                    continue
                self.match = getattr(mod, "match_remote_with_name_and_expose", None)
                if self.match:
                    break

    def reset(self) -> None:
        gs = __import__("module_federation.runtime.global_state", fromlist=["x"])
        for name in dir(gs):
            value = getattr(gs, name)
            if name.isupper() and hasattr(value, "clear"):
                value.clear()

    def instance(self, definition: dict):
        t = self.types
        shared = {}
        for pkg, entries in definition["shared"].items():
            built = []
            for entry in entries:
                cfg = entry["shareConfig"]
                kwargs = {
                    "singleton": cfg["singleton"],
                    "eager": cfg["eager"],
                    "strict_version": cfg["strictVersion"],
                }
                if "requiredVersion" in cfg:
                    kwargs["required_version"] = cfg["requiredVersion"]
                share_kwargs = {"version": entry["version"], "share_config": t.ShareConfig(**kwargs)}
                if entry["provide"]:
                    value = f"{definition['name']}/{pkg}@{entry['version']}"
                    share_kwargs["get"] = lambda value=value: (lambda: value)
                built.append(getattr(t, "ShareArgs", t.Shared)(**share_kwargs))
            shared[pkg] = built
        return self.mf.ModuleFederation(
            t.UserOptions(name=definition["name"], share_strategy=definition["shareStrategy"], shared=shared, remotes=[])
        )

    def wire(self, host, remote, remote_name: str) -> None:
        t = self.types
        url = f"http://oracle/{remote_name}/remoteEntry.js"

        class Container:
            def init(self, share_scope, init_scope=None, opts=None):
                remote.init_options(t.UserOptions(name=remote.options.name, remotes=[]))
                remote.init_share_scope_map(
                    "default", share_scope, host_share_scope_map=getattr(opts, "share_scope_map", None) or {}
                )
                remote.initialize_sharing("default", init_scope=init_scope, strategy=remote.options.share_strategy)

            def get(self, expose):
                return lambda: {"marker": f"{remote_name}:{expose}"}

        host.register_remotes([t.Remote(name=remote_name, entry=url)])
        host.init_raw_container(remote_name, url, Container())

    def load_share(self, inst, pkg):
        return inst.load_share(pkg)

    def load_remote(self, inst, request_id):
        return inst.load_remote(request_id)

    def dump(self, inst) -> dict:
        out = {}
        for scope, pkgs in inst.share_scope_map.items():
            out[scope] = {}
            for pkg, versions in pkgs.items():
                out[scope][pkg] = {
                    version: {
                        "from": getattr(shared, "from_", None),
                        "loaded": bool(shared.loaded),
                        "useIn": sorted(shared.use_in or []),
                    }
                    for version, shared in versions.items()
                }
        return out

    def match_row(self, remotes: list[dict], request_id: str):
        t = self.types
        objs = [t.Remote(name=r["name"], entry=r["entry"], alias=r.get("alias")) for r in remotes]
        m = self.match(objs, request_id)
        if not m:
            return None
        get = (lambda k: m[k]) if isinstance(m, dict) else (lambda k: getattr(m, k))
        if isinstance(m, tuple) and not hasattr(m, "_fields"):
            remote = next(x for x in m if not isinstance(x, str))
            strings = [x for x in m if isinstance(x, str)]
            expose = next(x for x in strings if x.startswith("."))
            alias = next(x for x in strings if x is not expose)
            return {"pkgNameOrAlias": alias, "expose": expose, "remote": remote.name}
        return {"pkgNameOrAlias": get("pkg_name_or_alias"), "expose": get("expose"), "remote": get("remote").name}


class WarnCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.count = 0

    def emit(self, record) -> None:
        self.count += 1


def run_scenario(adapter: Adapter, scenario: dict) -> dict:
    adapter.reset()
    handler = WarnCapture()
    root = logging.getLogger()
    root.addHandler(handler)
    stderr, sys.stderr = sys.stderr, io.StringIO()
    try:
        instances = {d["name"]: adapter.instance(d) for d in scenario["instances"]}
        for d in scenario["instances"]:
            for remote_name in d["remotes"]:
                adapter.wire(instances[d["name"]], instances[remote_name], remote_name)
        results = []
        for step in scenario["steps"]:
            res: dict = {}
            before = handler.count
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                try:
                    if step["op"] == "loadShare":
                        factory = adapter.load_share(instances[step["instance"]], step["pkg"])
                        if factory is False or factory is None:
                            res["value"] = False
                        else:
                            try:
                                res["value"] = factory()
                            except Exception as error:  # noqa: BLE001
                                res["factoryError"] = first_line(error)
                    else:
                        mod = adapter.load_remote(instances[step["instance"]], step["id"])
                        res["value"] = mod and mod["marker"]
                except Exception as error:  # noqa: BLE001
                    res["error"] = first_line(error)
                res["warned"] = bool(caught) or handler.count > before or bool(sys.stderr.getvalue())
                sys.stderr.seek(0)
                sys.stderr.truncate()
            results.append(res)
        return {"results": results, "scopes": {name: adapter.dump(inst) for name, inst in instances.items()}}
    finally:
        sys.stderr = stderr
        root.removeHandler(handler)


def kind(res: dict) -> str:
    if "error" in res:
        return "error"
    if "factoryError" in res:
        return "factoryError"
    return "false" if res.get("value") is False else "value"


def main() -> int:
    argv = sys.argv[1:]
    show = 4
    if "--show" in argv:
        at = argv.index("--show")
        show = int(argv[at + 1])
        del argv[at : at + 2]
    args = argv
    checkout = Path(args[0]).resolve()
    oracle = json.loads(Path(args[1] if len(args) > 1 else Path(__file__).with_name("oracle.json")).read_text())
    sys.path.insert(0, str(checkout))
    adapter = Adapter()

    print(f"candidate: {checkout}")
    print(f"oracle:    {oracle['upstream']}\n")

    rows = [row for row in oracle["semver"] if row[1] not in UPSTREAM_BUG_RANGES]
    skipped = len(oracle["semver"]) - len(rows)
    bad = [(v, r, want, got) for v, r, want in rows if (got := _safe(lambda: bool(adapter.satisfy(v, r)))) != want]
    print(f"semver satisfy         {len(rows) - len(bad)}/{len(rows)}  ({skipped} rows excluded: upstream bug, see UPSTREAM_BUG_RANGES)")
    for row in bad[:show]:
        print(f"    satisfy({row[0]!r}, {row[1]!r}) upstream={row[2]} port={row[3]}")

    if adapter.match is None:
        print("remote id matching     adapter could not find match_remote_with_name_and_expose")
    else:
        rows = oracle["match"]["rows"]
        bad = [(i, want, got) for i, want in rows if (got := _safe(lambda: adapter.match_row(oracle["match"]["remotes"], i))) != want]
        print(f"remote id matching     {len(rows) - len(bad)}/{len(rows)}")
        for row in bad[:show]:
            print(f"    {row[0]!r} upstream={row[1]} port={row[2]}")

    tally: Counter = Counter()
    examples: dict[str, list[str]] = {}
    crashed = 0
    clean = 0
    steps = 0
    for scenario in oracle["scenarios"]:
        want = scenario["expected"]
        try:
            got = run_scenario(adapter, scenario)
        except Exception as error:  # noqa: BLE001
            crashed += 1
            examples.setdefault("scenario setup crashed", []).append(f"{scenario['id']}: {type(error).__name__}: {first_line(error)[:110]}")
            continue
        problems = []
        for i, (w, g) in enumerate(zip(want["results"], got["results"])):
            steps += 1
            step = scenario["steps"][i]
            label = f"{scenario['id']} step {i} {step['op']} on {step['instance']}"
            if kind(w) != kind(g):
                problems.append(("outcome kind", f"{label}: upstream {kind(w)} {_short(w)} | port {kind(g)} {_short(g)}"))
            elif kind(w) == "value" and w["value"] != g["value"]:
                problems.append(("resolved provider", f"{label}: upstream {w['value']} | port {g['value']}"))
            elif kind(w) in ("error", "factoryError"):
                key = "error" if "error" in w else "factoryError"
                if strip_prefix(w[key]) != strip_prefix(g[key]):
                    problems.append(("error message text", f"{label}: upstream {strip_prefix(w[key])[:90]!r} | port {strip_prefix(g[key])[:90]!r}"))
                elif w[key] != g[key]:
                    problems.append(("error message prefix", f"{label}: upstream {w[key][:40]!r} | port {g[key][:40]!r}"))
            if w["warned"] != g["warned"]:
                problems.append(("warning emitted", f"{label}: upstream warned={w['warned']} | port warned={g['warned']}"))
        if want["scopes"] != got["scopes"]:
            problems.append(("final share scope state", f"{scenario['id']}: {_scope_diff(want['scopes'], got['scopes'])}"))
        if not problems:
            clean += 1
        for category in {c for c, _ in problems}:
            tally[category] += 1
        for category, text in problems:
            examples.setdefault(category, []).append(text)

    total = len(oracle["scenarios"])
    print(f"sharing scenarios      {clean}/{total} identical to upstream ({steps} steps replayed, {crashed} crashed)")
    for category, count in tally.most_common():
        print(f"  {count:4d} scenarios differ in: {category}")
    for category, items in examples.items():
        print(f"\n  [{category}] {len(items)} occurrences, first {min(show, len(items))}:")
        for item in items[:show]:
            print(f"    {item}")
    return 0 if clean == total and not crashed else 1


def _safe(fn):
    try:
        return fn()
    except Exception as error:  # noqa: BLE001
        return f"raises {type(error).__name__}"


def _short(res: dict) -> str:
    for key in ("error", "factoryError", "value"):
        if key in res:
            return repr(strip_prefix(str(res[key])))[:70]
    return ""


def _scope_diff(want: dict, got: dict) -> str:
    for inst in want:
        if want[inst] != got.get(inst):
            for scope in want[inst]:
                for pkg in want[inst][scope]:
                    w, g = want[inst][scope][pkg], got.get(inst, {}).get(scope, {}).get(pkg)
                    if w != g:
                        return f"{inst}.{scope}.{pkg}: upstream {json.dumps(w, sort_keys=True)} | port {json.dumps(g, sort_keys=True)}"
            return f"{inst}: upstream {json.dumps(want[inst], sort_keys=True)[:160]} | port {json.dumps(got.get(inst), sort_keys=True)[:160]}"
    return "extra instances in port"


if __name__ == "__main__":
    raise SystemExit(main())

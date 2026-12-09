"""The differential gate: replay tools/oracle/oracle.json (recorded from upstream
JS runtime-core v2.9.7) and require every row and scenario to match."""

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ORACLE = ROOT / "tools" / "oracle"


def load_replay():
    spec = importlib.util.spec_from_file_location("oracle_replay", ORACLE / "replay.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("recording", ["oracle.json", "oracle-sparse.json"])
def test_oracle_replay_matches_upstream(recording):
    replay = load_replay()
    oracle = json.loads((ORACLE / recording).read_text())
    adapter = replay.Adapter()

    semver_rows = [r for r in oracle["semver"] if r[1] not in replay.UPSTREAM_BUG_RANGES]
    assert [r for r in semver_rows if adapter.satisfy(r[0], r[1]) != r[2]] == []

    match = oracle["match"]
    assert [i for i, want in match["rows"] if adapter.match_row(match["remotes"], i) != want] == []

    mismatched = []
    for scenario in oracle["scenarios"]:
        got = replay.run_scenario(adapter, scenario)
        want = scenario["expected"]
        if got["scopes"] != want["scopes"]:
            mismatched.append((scenario["id"], "scopes"))
        for i, (w, g) in enumerate(zip(want["results"], got["results"])):
            same_kind = replay.kind(w) == replay.kind(g)
            same_value = w.get("value") == g.get("value")
            same_error = w.get("error", w.get("factoryError")) == g.get("error", g.get("factoryError"))
            if not (same_kind and same_value and same_error and w["warned"] == g["warned"]):
                mismatched.append((scenario["id"], i))
    assert mismatched == [], f"{len(mismatched)} mismatches, first: {mismatched[:5]}"
    assert len(oracle["scenarios"]) == 400

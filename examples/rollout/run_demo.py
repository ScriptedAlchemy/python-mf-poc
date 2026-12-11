"""Prepare, validate, promote and drain real remote releases without a framework.

Run from a checkout: python examples/rollout/run_demo.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from threading import Event
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from module_federation import Remote, create_instance  # noqa: E402
from module_federation.build import build_project  # noqa: E402
from module_federation.inspection import snapshot  # noqa: E402
from module_federation.operations import ReleaseManager, ReleaseValidationError  # noqa: E402


def build(root: Path, label: str, price: int) -> Remote:
    project = root / label
    project.mkdir()
    (project / "pyproject.toml").write_text(
        '[tool.federation]\nname = "pricing"\n[tool.federation.exposes]\n"./quote" = "pricing"\n', encoding="utf-8",
    )
    (project / "pricing.py").write_text(
        "def quote():\n    from private import PRICE\n    return PRICE\n", encoding="utf-8",
    )
    (project / "private.py").write_text(f"PRICE = {price}\n", encoding="utf-8")
    manifest = build_project(project)
    return Remote("pricing", str(manifest / "mf-manifest.json"))


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="federation-rollout-") as directory:
        root = Path(directory)
        first, second, invalid = build(root, "first", 1200), build(root, "second", 1000), build(root, "invalid", -1)
        host = create_instance({"name": "rollout-host"})
        cleaned = []

        def validate(release):
            return release.exports["quote"].quote() >= 0

        def cleanup(release):
            # Cleanup can still use the retiring release's private imports.
            cleaned.append(release.exports["quote"].quote())

        with ReleaseManager(host) as manager:
            old = manager.prepare(first, exposes=["quote"], validate=validate, cleanup=cleanup)
            manager.promote(old)
            started, finish = Event(), Event()

            def in_flight_request():
                with manager.lease("pricing") as release:
                    started.set()
                    if not finish.wait(10):
                        raise TimeoutError("The rollout did not finish")
                    return release.exports["quote"].quote()

            with ThreadPoolExecutor(max_workers=1) as executor:
                request = executor.submit(in_flight_request)
                try:
                    if not started.wait(10):
                        raise TimeoutError("The old request did not start")
                    try:
                        manager.prepare(invalid, exposes=["quote"], validate=validate, cleanup=cleanup)
                    except ReleaseValidationError:
                        pass
                    else:
                        raise AssertionError("The invalid release was accepted")
                    assert manager.active("pricing") is old
                    candidate = manager.prepare(second, exposes=["quote"], validate=validate, cleanup=cleanup)
                    manager.promote(candidate)
                    with manager.lease("pricing") as release:
                        new_price = release.exports["quote"].quote()
                    assert old.status == "retiring"
                finally:
                    finish.set()
                old_price = request.result(timeout=10)
            old.wait_retired(timeout=1)
            assert (old_price, new_price) == (1200, 1000)
            assert cleaned == [-1, 1200]
            print(json.dumps({
                "old_request": old_price, "new_request": new_price,
                "rejected_candidate_preserved_active": True,
                "old_release_drained": old.status == "retired",
                "active_release_id": candidate.release_id,
                "registered_releases": len(snapshot(host)["remotes"]),
            }, indent=2))
        assert cleaned == [-1, 1200, 1000]
        assert not host.options.remotes


if __name__ == "__main__":
    main()

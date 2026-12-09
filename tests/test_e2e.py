"""End-to-end: spawn remote HTTP server, run host, assert dedup + shadowing."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from python_mf.host import run_host_demo
from python_mf.remote_server import serve_in_thread
from python_mf.semver import Version, pick_highest_compatible, satisfies


class SemverTests(unittest.TestCase):
    def test_caret_and_pick(self):
        self.assertTrue(satisfies("1.1.0", "^1.0.0"))
        self.assertFalse(satisfies("2.0.0", "^1.0.0"))
        self.assertEqual(pick_highest_compatible(["1.0.0", "1.1.0", "1.0.5"], "^1.0.0"), "1.1.0")
        self.assertGreater(Version.parse("1.1.0"), Version.parse("1.0.0"))


class E2EFederationTests(unittest.TestCase):
    def test_host_loads_remote_over_http_with_shared_dedup_and_shadow(self):
        remote_root = ROOT / "examples" / "remote"
        server, base, _thread = serve_in_thread(remote_root, port=0)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        manifest_url = base + "mf-manifest.json"
        proof = run_host_demo(manifest_url)

        self.assertTrue(proof["dedup_ok"])
        self.assertEqual(proof["host_math_id"], proof["remote_math_id"])
        self.assertEqual(proof["host_math_oid"], proof["remote_math_oid"])
        self.assertEqual(proof["host_math_id"], "mathutil-host-1.1.0")
        self.assertIn("widget(", proof["rendered"])
        self.assertTrue(proof["shadow_ok"])
        self.assertEqual(proof["host_theme"], "theme-from-host")
        self.assertEqual(proof["remote_theme"], "theme-from-remote")
        self.assertEqual(proof["remote"], "remote_app")


if __name__ == "__main__":
    unittest.main()

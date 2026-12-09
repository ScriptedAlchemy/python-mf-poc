"""E2E: build + serve remote, Federation.load host, assert dedup."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from module_federation.build import build_project
from module_federation.remote_server import serve_in_thread
from module_federation.runtime import Federation
from module_federation.semver import Version, pick_highest_compatible, satisfies


class SemverTests(unittest.TestCase):
    def test_caret_and_pick(self):
        self.assertTrue(satisfies("1.1.0", "^1.0.0"))
        self.assertFalse(satisfies("2.0.0", "^1.0.0"))
        self.assertEqual(
            pick_highest_compatible(["1.0.0", "1.1.0", "1.0.5"], "^1.0.0"),
            "1.1.0",
        )
        self.assertGreater(Version.parse("1.1.0"), Version.parse("1.0.0"))


class BuildTests(unittest.TestCase):
    def test_remote_build_writes_manifest(self):
        remote = ROOT / "examples" / "remote"
        written = build_project(remote / "pyproject.toml")
        self.assertIn("manifest", written)
        text = written["manifest"].read_text(encoding="utf-8")
        self.assertIn("remote.widget", text)
        self.assertIn("mathutil", text)


class E2EFederationTests(unittest.TestCase):
    def test_config_cli_path_dedups_shared(self):
        remote_root = ROOT / "examples" / "remote"
        host_cfg = ROOT / "examples" / "host" / "pyproject.toml"

        build_project(remote_root / "pyproject.toml")
        server, base, _thread = serve_in_thread(remote_root, port=0)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        # Point host at the ephemeral server without editing committed config.
        fed = Federation.load(host_cfg)
        fed.config.remotes["remote_app"] = base + "mf-manifest.json"

        host_math = fed.shared("mathutil")
        widget = fed.get("remote_app", "remote.widget")
        rendered = widget.render()

        self.assertIn("widget(", rendered)
        self.assertEqual(host_math.INSTANCE_ID, widget.mathutil_instance_id())
        self.assertEqual(id(host_math), widget.mathutil_object_id())
        self.assertEqual(host_math.INSTANCE_ID, "mathutil-host-1.1.0")


if __name__ == "__main__":
    unittest.main()

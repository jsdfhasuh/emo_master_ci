"""Exercise the private/public boundary without private code or credentials."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from direct_event import preflight, resolve
from source_reports import LAYOUTS, checked, checked_timing, matrix, select
from source_scope import capabilities


class SourceLayouts(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.sha = "a" * 40

    def test_only_manual_source_accepts_quick(self):
        inputs = dict(product_sha=self.sha, suite="quick", base_sha="b" * 40)
        event = {"inputs": inputs}
        values = resolve("source", "workflow_dispatch", event)
        self.assertEqual(values["base"], inputs["base_sha"])
        self.assertEqual(values["formal"], "false")
        self.assertEqual(values["force_full"], "false")
        for route in ("web", "package"):
            with self.assertRaises(ValueError):
                resolve(route, "workflow_dispatch", event)
        with self.assertRaises(ValueError):
            resolve("source", "repository_dispatch", dict(action="emo-source", client_payload=dict(
                target=self.sha, event="workflow_dispatch", suite="quick", ref="refs/heads/main")))
        inputs["base_sha"] = "main"
        with self.assertRaises(ValueError):
            resolve("source", "workflow_dispatch", event)
        inputs["base_sha"] = ""
        self.assertEqual(resolve("source", "workflow_dispatch", event)["force_full"], "true")

    def test_pinned_matrix_and_legacy_fallback(self):
        file = self.root / "scripts/ci_source_layout.json"
        file.parent.mkdir()
        self.assertEqual(capabilities(self.root, "auto", True), ("legacy6", False))
        with self.assertRaises(ValueError):
            capabilities(self.root, "weighted11", True)
        declaration = dict(version=1, layouts=list(LAYOUTS), quick=True)
        file.write_text(json.dumps(declaration))
        self.assertEqual(capabilities(self.root, "auto", True), ("balanced7", True))
        self.assertEqual(capabilities(self.root, "legacy6", True), ("legacy6", True))
        self.assertEqual(capabilities(self.root, "auto", False), ("legacy6", False))
        for name, size in (("legacy6", 6), ("balanced7", 7), ("focused8", 8), ("weighted11", 11)):
            rows = matrix(name)["include"]
            self.assertEqual(len({(r["platform"], r["shard"]) for r in rows}), size)
            self.assertEqual({r["os"] for r in rows}, {"ubuntu-latest", "windows-latest"})
            self.assertEqual(len(matrix(name, True)["include"]), 2)
        for suite in ("daily", "quick"):
            self.assertEqual(capabilities(self.root, "auto", True, suite), ("balanced7", True))
        for mode in ("balanced7", "weighted11"):
            self.assertEqual(capabilities(self.root, mode, True, "full"), (mode, True))
            for manual, suite in ((False, "full"), (True, "quick"), (True, "daily")):
                with self.assertRaises(ValueError):
                    capabilities(self.root, mode, manual, suite)
        declaration["layouts"].remove("weighted11")
        file.write_text(json.dumps(declaration))
        self.assertEqual(capabilities(self.root, "auto", True), ("balanced7", True))
        with self.assertRaises(ValueError):
            capabilities(self.root, "weighted11", True)
        declaration["layouts"].append("private-runner")
        file.write_text(json.dumps(declaration))
        with self.assertRaises(ValueError):
            capabilities(self.root, "auto", True)

    def test_timing_is_never_coverage_and_missing_or_wrong_group_fails(self):
        key = "b" * 64
        identity = dict(platform="linux", suite="full", product_sha=self.sha, layout="balanced7", shard="other-1")
        report = dict(identity, schema=3, exitstatus=0, collected=[key], eligible=[key],
                      selected=[key], outcomes={key: "passed"})
        timing = dict(identity, files={key: [1, 42]}, private="excluded")
        self.assertNotIn("private", checked_timing(timing, report))
        self.assertEqual(checked(report, "linux", "other-1", self.sha, "full", "balanced7"), report)
        for data in (timing, dict(report, layout="focused8"), dict(report, outcomes={})):
            with self.assertRaises(ValueError):
                checked(data, "linux", "other-1", self.sha, "full", "balanced7")
        with self.assertRaises(ValueError):
            checked_timing(dict(timing, files={"src/private.py": [1, 42]}), report)
        with self.assertRaisesRegex(ValueError, "Unexpected"):
            select(self.root, self.root, [{"name": "shard/linux/other"}], 1, self.sha, "full", layout="balanced7")
        with self.assertRaisesRegex(ValueError, "metadata"):
            select(self.root, self.root, [], 2, self.sha, "full", run_id=10)

    def test_web_preflight_checks_identity_without_replacing_actual_jobs(self):
        web = "b" * 40
        sdk = dict(tag="sdk-ci-v1.0.0", source="c" * 40, digest="d" * 64)
        with patch("direct_event.subprocess.check_output", return_value=web), patch("direct_event.sdk_identity", return_value=sdk):
            self.assertIn("windows-owning-runtime", preflight(self.sha, "", web))
            self.assertIn(sdk["digest"], preflight(self.sha, web, web))
            self.assertNotIn("windows-owning-runtime", preflight("", web, web))
            with self.assertRaises(ValueError):
                preflight(self.sha, "", "e" * 40)
            with self.assertRaises(ValueError):
                preflight(self.sha, "e" * 40, web)

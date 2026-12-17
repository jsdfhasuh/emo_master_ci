"""Public, credential-free contracts for Source retries and anonymous manifests."""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from source_reports import SHARDS, checked, save, select


class SourceReportsTest(unittest.TestCase):
    sha = "a" * 40

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.downloads, self.selected = root / "artifacts", root / "selected"
        self.jobs = []
        for p, shards in SHARDS.items():
            for s in shards:
                self.add_job(p, s, 1, "success", True)

    def add_job(self, p, s, n, conclusion, artifact):
        self.jobs.append(dict(name=f"shard/{p}/{s}", run_attempt=n, conclusion=conclusion))
        key = hashlib.sha256(f"{p}-{s}-{n}".encode()).hexdigest()
        data = dict(schema=2, product_sha=self.sha, platform=p, suite="daily", shard=s, exitstatus=0,
                    collected=[key], eligible=[key], selected=[key], outcomes={key: "passed"})
        if artifact:
            save(self.downloads / f"source-shard-{p}-{s}-{n}" / "ci-shard.json", data)
        return data

    def select(self, attempt):
        with contextlib.redirect_stdout(io.StringIO()), patch.dict("os.environ", {"GITHUB_STEP_SUMMARY": ""}):
            select(self.downloads, self.selected, self.jobs, attempt, self.sha, "daily")

    def test_native_retry_replaces_one_manifest_and_retains_siblings(self):
        self.jobs[0]["conclusion"] = "failure"
        new = self.add_job("linux", "runtime", 2, "success", True)
        self.select(2)
        self.assertEqual(json.loads((self.selected / "linux" / "runtime.json").read_text()), new)
        self.assertEqual(len(list(self.selected.glob("*/*.json"))), 6)

    def test_missing_failed_or_expired_latest_job_never_falls_back(self):
        self.add_job("windows", "designer-2", 2, "failure", False)
        with self.assertRaisesRegex(ValueError, "unsuccessful"):
            self.select(3)
        self.jobs[-1]["conclusion"] = "success"
        with self.assertRaisesRegex(ValueError, "Missing report"):
            self.select(3)
        self.jobs.pop(0)
        with self.assertRaisesRegex(ValueError, "Missing or unsuccessful"):
            self.select(3)

    def testFailureSummaryIsActionableWithoutPrivateLogs(self):
        self.add_job("windows", "designer-2", 2, "failure", False)
        root = self.downloads.parent
        summary, output = root / "summary", root / "output"
        with patch.dict("os.environ", {"GITHUB_STEP_SUMMARY": str(summary), "GITHUB_OUTPUT": str(output)}):
            with self.assertRaisesRegex(ValueError, "windows/designer-2"):
                select(self.downloads, self.selected, self.jobs, 2, self.sha, "daily")
        self.assertIn("windows/designer-2", summary.read_text(encoding="utf8"))
        self.assertEqual(output.read_text(encoding="utf8").splitlines(),
                         ["problems=Missing or unsuccessful latest job(s): windows/designer-2"])

    def test_export_drops_private_fields_and_rejects_raw_ids_or_identity_mismatch(self):
        data = self.add_job("linux", "other", 2, "success", False)
        data["diagnostic"] = "not public"
        self.assertNotIn("diagnostic", checked(data, "linux", "other", self.sha, "daily"))
        with self.assertRaisesRegex(ValueError, "candidate"):
            checked(data, "linux", "other", "b" * 40, "daily")
        data["selected"] = ["raw-private-case-name"]
        with self.assertRaisesRegex(ValueError, "anonymous"):
            checked(data, "linux", "other", self.sha, "daily")

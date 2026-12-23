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
from diagnostics import diagnose, progress
from source_reports import SHARDS, checked, save, select


class DiagnosticTests(unittest.TestCase):
    def test_case_and_junit_are_readable_without_credentials(self):
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            node = "tests/test_a.py::test_value[one two]"
            (directory / "pytest.log").write_text("[ci-check] running pytest\n[ci-check] failed pytest with code 1")
            (directory / "ci-failures.log").write_text(
                f"[ci-check] {node} (call) 0.500s\nassert 1 == 2\ntoken=do-not-print\n::warning::untrusted")
            (directory / "ci-results.xml").write_text(
                '<testsuite><testcase name="test_value"><failure message="password=do-not-print">'
                'assert 1 == 2</failure></testcase></testsuite>')
            summary = directory / "summary"
            console = io.StringIO()
            dest = directory / "safe"
            with patch.dict("os.environ", dict(GITHUB_STEP_SUMMARY=str(summary), PLATFORM="linux",
                                               SHARD="other", SUITE="full", QT_QPA_PLATFORM="offscreen",
                                               EMO_PRODUCT_SHA="a"*40)), contextlib.redirect_stdout(console):
                diagnose("pytest", directory, directory, dest)
            self.assertNotIn("\n::warning::", console.getvalue())
            for path in (summary, dest / "diagnostic.txt", dest / "failures.xml"):
                content = path.read_text(encoding="utf-8")
                self.assertNotIn("do-not-print", content)
                self.assertIn("assert 1 == 2", content)
            self.assertIn("-- '" + node + "'", summary.read_text(encoding="utf-8"))
            self.assertNotIn("do-not-print", console.getvalue())

    def test_progress_survives_a_truncated_final_write(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "ci-shard.progress"
            path.write_text('[1,1,2,"finished","previous"]\n[2,1,2,"call","test_active"]\n[3,')
            message, active = progress(path)
            self.assertEqual(active, "test_active")
            self.assertIn("1/2", message)
            self.assertIn("last finished: previous", message)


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

    def add_job(self, p, s, n, conclusion, artifact, layout="legacy6"):
        self.jobs.append(dict(name=f"shard/{p}/{s}", run_attempt=n, conclusion=conclusion,
                              runner_id=100+n, run_id=123, started_at=f"2026-12-22T0{n}:01:00Z",
                              completed_at=f"2026-12-22T0{n}:15:00Z"))
        key = hashlib.sha256(f"{p}-{s}-{n}".encode()).hexdigest()
        data = dict(schema=2, product_sha=self.sha, platform=p, suite="daily", shard=s, exitstatus=0,
                    collected=[key], eligible=[key], selected=[key], outcomes={key: "passed"})
        if layout != "legacy6":
            data.update(schema=3, layout=layout, suite="full")
        if artifact:
            save(self.downloads / f"source-shard-{p}-{s}-{n}" / "ci-shard.json", data)
        return data

    def select(self, attempt, layout="legacy6"):
        with contextlib.redirect_stdout(io.StringIO()), patch.dict("os.environ", {"GITHUB_STEP_SUMMARY": ""}):
            attempts = [dict(id=123, run_attempt=n, head_sha="a"*40, run_started_at=f"2026-12-22T0{n}:00:00Z")
                        for n in range(2, attempt+1)]
            suite = "daily" if layout == "legacy6" else "full"
            select(self.downloads, self.selected, self.jobs, attempt, self.sha, suite, attempts, 123, layout)

    def test_full_layout_replaces_only_the_actual_retry(self):
        from source_reports import LAYOUTS
        for layout in ("balanced7", "weighted11"):
            with self.subTest(layout=layout):
                self.jobs = []
                self.downloads = self.downloads.parent / layout
                self.selected = self.selected.parent / (layout + "-selected")
                for p, shards in LAYOUTS[layout].items():
                    for s in shards:
                        status = "failure" if (p, s) == ("windows", "runtime-1") else "success"
                        self.add_job(p, s, 1, status, True, layout)
                carried = [dict(row, run_attempt=2) for row in self.jobs if row["conclusion"] == "success"]
                self.jobs.extend(carried)
                new = self.add_job("windows", "runtime-1", 2, "success", True, layout)
                self.select(2, layout)
                self.assertEqual(json.loads((self.selected / "windows/runtime-1.json").read_text()), new)
                self.assertEqual(len(list(self.selected.glob("*/*.json"))), len(carried) + 1)
                self.add_job("windows", "runtime-1", 3, "failure", False, layout)
                with self.assertRaisesRegex(ValueError, "unsuccessful"):
                    self.select(3, layout)
                self.jobs[-1]["conclusion"] = "success"
                with self.assertRaisesRegex(ValueError, "Missing report"):
                    self.select(3, layout)

    def test_carried_jobs_have_new_ids_and_attempts_but_old_execution_times(self):
        self.jobs[0]["conclusion"] = "failure"
        new = self.add_job("linux", "runtime", 2, "success", True)
        self.jobs.extend(dict(row, run_attempt=2, id=i+1000) for i, row in enumerate(self.jobs[1:6]))
        self.select(2)
        self.jobs.extend(dict(row, run_attempt=3, id=i+2000) for i, row in enumerate(self.jobs[6:12]))
        self.jobs.reverse()
        self.select(3)
        self.assertEqual(json.loads((self.selected / "linux/runtime.json").read_text()), new)
        self.assertEqual(len(list(self.selected.glob("*/*.json"))), 6)
        self.jobs[0]["runner_id"] += 1
        with self.assertRaisesRegex(ValueError, "Cannot verify"):
            self.select(3)

    def test_failed_intermediate_attempt_cannot_be_skipped(self):
        self.add_job("linux", "runtime", 2, "failure", False)
        self.jobs.append(dict(self.jobs[0], run_attempt=3))
        with self.assertRaisesRegex(ValueError, "Cannot verify"):
            self.select(3)

    def test_other_run_is_rejected(self):
        self.jobs[0]["run_id"] = 124
        with self.assertRaisesRegex(ValueError, "Wrong workflow run"):
            self.select(1)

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

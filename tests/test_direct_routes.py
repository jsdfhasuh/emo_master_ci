"""Boundaries of the actual public entries; these checks do not substitute for a Windows build."""
from pathlib import Path
import unittest
import sys

import yaml

ROOT = Path(__file__).resolve().parents[1]
FLOWS = ROOT / ".github" / "workflows"
sys.path.insert(0, str(ROOT / "scripts"))

from direct_event import web_matrix  # noqa: E402  (workflow scripts are standalone)


def read(path):
    return yaml.safe_load(path.read_text(encoding="utf8"))


class DirectRouteContracts(unittest.TestCase):
    def testRetriesCannotPreemptANewerFirstAttemptForTheSameProductRef(self):
        for route in ("source", "web", "package"):
            concurrency = read(FLOWS / f"ci-{route}.yml")["concurrency"]
            self.assertTrue(concurrency["cancel-in-progress"])
            guard = route + "-${{ github.run_attempt != '1' && format('retry-{0}', github.run_id) || "
            self.assertTrue(concurrency["group"].startswith(guard), route)
            key = ("format('{0}-{1}', github.event.client_payload.pr || github.event.client_payload.ref, "
                   "github.event.client_payload.target) }}")
            self.assertTrue(concurrency["group"].endswith(key), route)

    def testWebAndPackageWriteOnlyFromSeparateAutomaticSummaries(self):
        for route in ("source", "web", "package"):
            jobs = read(FLOWS / f"ci-{route}.yml")["jobs"]
            self.assertEqual([name for name, job in jobs.items() if "secrets.EMO_CI_TOKEN" in str(job)], ["summary"])
            self.assertEqual(jobs["summary"]["environment"], "emo-ci-control")
        for filename, context in (("ci-web.yml", "emo-ci/web"), ("ci-package.yml", "emo-ci/designer-validation")):
            flow = read(FLOWS / filename)
            jobs = flow["jobs"]
            self.assertEqual(flow["permissions"], {"contents": "read"})
            self.assertIn("github.ref_protected", jobs["admit"]["if"])
            self.assertIn("github.actor_id", jobs["admit"]["if"])
            self.assertEqual(jobs["summary"]["environment"], "emo-ci-control")
            self.assertIn("!cancelled()", jobs["summary"]["if"])
            self.assertIn("needs.admit.outputs.formal == 'true'", jobs["summary"]["if"])
            self.assertEqual(jobs["summary"]["steps"][0]["with"]["ref"], "${{ github.workflow_sha }}")
            status = jobs["summary"]["steps"][-1]
            self.assertEqual(status["uses"], "./.github/actions/status")
            self.assertEqual(status["with"]["context"], context)
            self.assertEqual(status["with"]["sha"], "${{ needs.admit.outputs.target }}")
            self.assertIn("&& 'success' || 'failure'", status["with"]["state"])
            for name, job in jobs.items():
                if name != "summary":
                    self.assertNotIn("secrets.EMO_CI_TOKEN", str(job))
                    self.assertNotIn("emo-ci-control", str(job))

    def testWebPreservesLinuxWindowsAndOwningRuntime(self):
        job = read(FLOWS / "ci-web.yml")["jobs"]["web"]
        self.assertIn("needs.admit.outputs.matrix", job["strategy"]["matrix"])
        rows = web_matrix("a"*40, "b"*40)["include"]
        profiles = {(row["profile"], row["os"]) for row in rows}
        self.assertEqual(profiles, {("linux-web", "ubuntu-latest"), ("windows-web", "windows-latest"),
                                    ("windows-owning-runtime", "windows-latest")})
        self.assertEqual(job["environment"], "${{ matrix.environment }}")
        self.assertEqual(web_matrix("", "b"*40)["include"], rows[:2])
        self.assertTrue(all(row["environment"] == "emo-web-source-direct-readonly" for row in rows[:2]))
        self.assertEqual(rows[2]["environment"], "emo-product-source-direct-readonly")
        self.assertTrue(all(row["environment"] == "emo-product-source-direct-readonly"
                            for row in web_matrix("a"*40, "")["include"]))
        product = job["steps"][1]
        self.assertIn("needs.admit.outputs.web == '' || matrix.profile == 'windows-owning-runtime'", product["if"])
        for step in job["steps"]:
            if step.get("uses", "").startswith("actions/checkout@"):
                self.assertFalse(step["with"]["persist-credentials"])
        sdk = next(step["with"] for step in job["steps"] if step.get("with", {}).get("path") == "sdk")
        self.assertIn("refs/tags/", sdk["ref"])
        checks = next(step["run"] for step in job["steps"] if step.get("id") == "checks")
        self.assertIn("sha256sum -c", checks)
        self.assertIn("sync_sdk.py --archive", checks)
        self.assertIn("diagnostics.py", job["steps"][-1]["run"])
        self.assertFalse(job["strategy"]["fail-fast"])
        self.assertFalse(job["steps"][0]["with"]["persist-credentials"])
        self.assertIn("ci_owning_runtime.sh", checks)
        self.assertIn("ci_web_checks.sh", checks)
        self.assertNotIn("upload-artifact", str(job))

    def testPackageIsPinnedReadOnlyAndSkippedBuildCannotPassVerification(self):
        jobs = read(FLOWS / "ci-package.yml")["jobs"]
        call = jobs["package"]
        self.assertRegex(call["uses"], r"^jsdfhasuh/python_build_scripts/\.github/workflows/windows-package-mainline-v2\.yml@[0-9a-f]{40}$")
        self.assertEqual(set(call["with"]), {"product_sha", "designer_only", "runtime_only"})
        self.assertEqual(set(call["secrets"]), {"EMO_PRODUCT_SOURCE_DEPLOY_KEY"})
        self.assertEqual(call["with"]["product_sha"], "${{ needs.admit.outputs.execution }}")
        step = jobs["verify"]["steps"][0]
        self.assertEqual(step["env"]["RESULT"], "${{ needs.package.result }}")
        self.assertIn('test "$RESULT" = success', step["run"])
        self.assertIn('test "$VERIFIED_SHA" = "$SOURCE"', step["run"])
        self.assertIn('test "$VERIFIED_TARGET" = "$TARGET"', step["run"])
        self.assertIn("needs.verify.result == 'success'", jobs["summary"]["steps"][-1]["with"]["state"])
        self.assertNotIn("upload-artifact", str(jobs))

"""Native Web fails closed when GitHub's requested profile loses coverage."""
import os
from pathlib import Path
import io
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from run_product_web_recipe import execute, select, verify_native_coverage
from web_workflow_identity import LEGACY_WEB_BLOBS, WEB_SDK114_BLOB, WEB_SDK114_TAG, allowed_web_blobs


class NativeWebCoverageTests(unittest.TestCase):
    @staticmethod
    def recipe():
        unconditional = [{"full_only": False, "subset_only": False}] * 18
        return {"jobs": {
            "web-panel": {
                "platforms": ["ubuntu-latest", "windows-latest"], "env": {}, "cwd": ".",
                "steps": unconditional + [{"full_only": True, "subset_only": False}] * 4 +
                [{"full_only": False, "subset_only": True}],
            },
            "product-runtime": {
                "platforms": ["windows-latest"], "env": {}, "cwd": ".",
                "steps": unconditional[:7],
            },
        }}

    def test_web_sdk114_recipe_is_bound_to_the_exact_new_tag(self):
        self.assertEqual(allowed_web_blobs("refs/tags/" + WEB_SDK114_TAG), {WEB_SDK114_BLOB})
        for ref in (None, "refs/tags/ci-worker-public-core-v2", "refs/heads/" + WEB_SDK114_TAG,
                    "refs/tags/" + WEB_SDK114_TAG + "-other"):
            with self.subTest(ref=ref):
                self.assertEqual(allowed_web_blobs(ref), LEGACY_WEB_BLOBS)
                self.assertNotIn(WEB_SDK114_BLOB, allowed_web_blobs(ref))

    def test_profiles_for_all_original_events(self):
        for event in ("push", "pull_request", "workflow_dispatch"):
            for job, platform, expected in (
                ("web-panel", "ubuntu-latest", 22),
                ("web-panel", "windows-latest", 22 if event == "workflow_dispatch" else 19),
                ("product-runtime", "windows-latest", 7),
            ):
                with self.subTest(event=event, job=job, platform=platform):
                    _, steps = select(self.recipe(), job, platform, event)
                    self.assertEqual(len(steps), expected)
                    verify_native_coverage(job, platform, event, steps)
                    with self.assertRaisesRegex(ValueError, "coverage"):
                        verify_native_coverage(job, platform, event, steps[:-1])

    def test_native_workload_nonzero_is_not_success(self):
        recipe = self.recipe()
        recipe["jobs"]["product-runtime"]["steps"] = [
            dict(full_only=False, subset_only=False, id=i, name="fixture", run="exit 7")
            for i in range(1, 8)
        ]
        with patch.dict(os.environ, RUNNER_OS="Windows"), \
                patch("run_product_web_recipe.tempfile.TemporaryDirectory") as temp, \
                patch.object(Path, "write_text"), \
                patch("run_product_web_recipe.shell_command", return_value=(["bash"], ".sh", "exit 7")), \
                patch("run_product_web_recipe.subprocess.Popen") as run, \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            temp.return_value.__enter__.return_value = str(Path.cwd())
            child = run.return_value.__enter__.return_value
            child.stdout = io.BytesIO(b"old:" + b"x"*33000 + b"\n::error::important failure")
            child.wait.return_value = 7
            self.assertEqual(execute(recipe, "product-runtime", "windows-latest", "push",
                                     Path.cwd(), None, native=True), 1)
            run.assert_called_once()
            self.assertIn("  | ::error::important failure", output.getvalue())
            self.assertNotIn("old:", output.getvalue())

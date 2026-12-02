"""Keep approved reusable BuildOnly callers pinned and credential-free."""
from pathlib import Path
import unittest


WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
CALL = (
    "uses: jsdfhasuh/python_build_scripts/.github/workflows/"
    "windows-package-mainline-v2.yml"
    "@a167ebbfafbf804b77a98c868610483de3428b4e"
)


class ControlledPackagerCall(unittest.TestCase):
    def test_both_buildonly_routes_use_reviewed_exact_workflow(self):
        for route, target in (("windows-package", "designer"), ("runtime-windows", "runtime")):
            with self.subTest(route=route):
                workflow = (WORKFLOWS / f"dispatch-{route}-candidate.yml").read_text(encoding="utf-8")
                _, found, caller = workflow.partition("\n  windows:\n")
                self.assertTrue(found, "missing reusable caller")
                self.assertEqual(caller.strip().splitlines(), [
                    "needs: admit",
                    "    " + CALL,
                    "    permissions:",
                    "      contents: read",
                    "      issues: read",
                    "    with:",
                    "      controlled_delivery: ${{ inputs.source_delivery }}",
                    "      product_sha: ${{ needs.admit.outputs.execution_sha }}",
                    f"      {target}_only: true",
                    "      recipient: ${{ vars.CI_EVIDENCE_RECIPIENT_V2 }}",
                ])

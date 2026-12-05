"""Keep approved reusable BuildOnly callers pinned; pass only the named read-only key to the called protected Environment."""
from pathlib import Path
import unittest


WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
CALL = (
    "uses: jsdfhasuh/python_build_scripts/.github/workflows/"
    "windows-package-mainline-v2.yml"
    "@83a92c270d7c613809097d354f37feba2a57ae4b"
)


class ControlledPackagerCall(unittest.TestCase):
    def test_both_buildonly_routes_use_reviewed_exact_workflow(self):
        for route, target in (("windows-package", "designer"), ("runtime-windows", "runtime")):
            with self.subTest(route=route):
                workflow = (WORKFLOWS / f"dispatch-{route}-candidate.yml").read_text(encoding="utf-8")
                _, found, caller = workflow.partition("\n  windows:\n")
                self.assertTrue(found, "missing reusable caller")
                self.assertEqual(caller.strip().splitlines(), [
                    "needs: ingress",
                    "    " + CALL,
                    "    permissions:",
                    "      contents: read",
                    "    secrets:",
                    "      EMO_PRODUCT_SOURCE_DEPLOY_KEY: ${{ secrets.EMO_PRODUCT_SOURCE_DEPLOY_KEY }}",
                    "    with:",
                    "      product_sha: ${{ needs.ingress.outputs.execution_sha }}",
                    f"      {target}_only: true",
                    "      recipient: ${{ vars.CI_EVIDENCE_RECIPIENT_V2 }}",
                ])

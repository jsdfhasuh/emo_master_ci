"""Keep approved reusable BuildOnly callers pinned and credential-free; the called job selects the protected environment."""
from pathlib import Path
import unittest


WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
CALL = (
    "uses: jsdfhasuh/python_build_scripts/.github/workflows/"
    "windows-package-mainline-v2.yml"
    "@fa4d9a282ee6170ee7c60579c6777cdb4f51a9b8"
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
                    "    with:",
                    "      product_sha: ${{ needs.ingress.outputs.execution_sha }}",
                    f"      {target}_only: true",
                    "      recipient: ${{ vars.CI_EVIDENCE_RECIPIENT_V2 }}",
                ])

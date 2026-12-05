from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import unittest
from native_source_scope import push_before, scope_event

A, B, C = [x * 40 for x in 'abc']


class Ranges(unittest.TestCase):
    def test_bound_push_range(self):
        run = dict(event="push", head_branch="main", head_sha=C, display_title=f"source-range-v1 refs/heads/main {A} {C}")
        self.assertEqual(push_before(run, reviewed_title_contract=True), A)
        self.assertIsNone(push_before(run, reviewed_title_contract=False))
        self.assertIsNone(push_before({**run, 'head_sha':B}, reviewed_title_contract=True))
        self.assertEqual(scope_event("push", ref="refs/heads/main", before=A, base=None, head=C, execution=C), {"before":A,"ref":"refs/heads/main"})
    def test_explicit_pr_base_and_merge_parents(self):
        fields=dict(ref=None,before=None,base=A,head=B,execution=C)
        self.assertEqual(scope_event("pull_request",**fields,parents=(A,B)),{"pull_request":{"base":{"sha":A}}})
        self.assertEqual(scope_event("pull_request",**fields,parents=(B,A)),{})
    def test_unknown_or_initial_push_remains_full(self):
        for before in (None, "0"*40, "bad"):
            self.assertEqual(scope_event("push",ref=None,before=before,base=None,head=B,execution=B), {})

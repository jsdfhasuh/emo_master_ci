"""Offline with the pinned helper checkout, as for test_retry_control.py."""
from contextlib import redirect_stdout
import io
import json
import unittest
from unittest.mock import patch

import controller as c
from github_broker_transport import UnknownWrite
from source_dispatch import SourceReservation, resumable
import settlement_guard as sg
import test_retry_control as f


class API(f.API):
    outcome = "ok"
    blob = c.SOURCE_TITLE_BLOB

    def get(self, path):
        if path == c.P + f"/actions/runs/{f.ORIGIN}/attempts/1":
            return self.origin
        if path.startswith(c.P + "/contents/"):
            return dict(sha=self.blob)
        if path.endswith("/deployment-branch-policies"):
            return dict(branch_policies=[dict(type="tag", name=c.SOURCE_TAG)])
        if path == c.C + "/actions/runs/123/attempts/1":
            return self.old.run
        if path == c.C + "/actions/runs/123" and self.outcome == "get-error":
            raise c.Rejected("read HTTP 403")
        return super().get(path)

    def _request(self, method, path, payload=None, expected=200):
        if method != "POST" or not path.endswith("/dispatches"):
            return super()._request(method, path, payload, expected)
        assert path == c.C + "/actions/workflows/432245931/dispatches"
        assert expected == 200 and payload["return_run_details"] is True and payload["ref"] == c.SOURCE_TAG
        self.posts.append("dispatch")
        if self.outcome == "rejected":
            raise c.Rejected("write rejected HTTP 422")
        if self.outcome == "unknown":
            raise UnknownWrite("private-response-MUST-NOT-LOG")
        self.new = self.old
        assert payload["inputs"]["receipt_key"] == self.old.claim["dispatch_key"]
        return {} if self.outcome == "missing-id" else dict(workflow_run_id=123)


class Tests(unittest.TestCase):
    def setUp(self):
        self.logs = self.enterContext(redirect_stdout(io.StringIO()))
        self.reset()

    def reset(self):
        previous = f.RetryTests()
        previous.reset()
        self.entry = previous.journal.read(f.ORIGINAL)[1]
        self.store, self.journal = f.Store(), f.Store(True)
        self.gh = API(self.entry)
        self.key = self.entry.request.identifier()
        self.slot = c.DispatchClaims(self.store, f.TARGET, f.TARGET).slot(self.key)
        self.item = dict(route="source", event="push", ref="refs/heads/main", target_sha=f.TARGET,
                         head_sha=f.TARGET, product_origin_id=f.ORIGIN, product_origin_attempt=1,
                         base_sha=None, pr_number=None, packager_sha=None)
        self.args = self.gh, self.gh.get, self.store, self.journal

    def dispatch(self):
        c.dispatch_direct(*self.args, self.item, public=True)

    def current(self):
        return self.store.read(self.slot)[1]

    def test_normal_push_dispatches_once_and_product_failure_is_not_infra(self):
        self.dispatch()
        self.dispatch()
        self.assertEqual(self.gh.posts, ["dispatch"])
        self.assertEqual(self.current().generation.worker_run, 123)
        c.settle_existing(*self.args, wanted=123)
        self.assertEqual(self.gh.posts, ["dispatch", "failure"])
        self.assertEqual(self.gh.status[0]["context"], "emo-ci/source")

    def test_successful_worker_and_exact_formal_readback(self):
        worker = self.gh.old = f.Evidence(failed=(), pin=c.SOURCE_REVISION, key=self.key)
        worker.run["conclusion"] = "success"
        summary = worker.jobs["Source shard coverage"]
        summary["conclusion"] = "success"
        for step in summary["steps"]:
            step["conclusion"] = "success"
        self.dispatch()
        c.settle_existing(*self.args, wanted=123)
        c.settle_existing(*self.args, wanted=123)
        self.dispatch()
        self.assertEqual(self.gh.posts, ["dispatch", "success"])
        self.assertFalse(self.gh.variables)
        self.assertEqual(self.store.read((f.TARGET, "emo-ci/source"))[1].phase, "sealed")

    def test_unknown_and_legacy_never_resend_on_absence(self):
        self.gh.outcome = "unknown"
        with self.assertRaises(UnknownWrite):
            self.dispatch()
        self.dispatch()
        self.assertFalse(resumable(self.current()))
        # Original version's unannotated dispatch claim; still no Worker.
        self.store = f.Store()
        self.args = self.gh, self.gh.get, self.store, self.journal
        c.DispatchClaims(self.store, f.TARGET, f.TARGET).reserve(self.key)
        self.dispatch()
        c.settle_existing(*self.args)
        self.assertEqual(self.gh.posts, ["dispatch"])
        self.assertIn("reason=write-unknown", self.logs.getvalue())
        self.assertNotIn("MUST-NOT-LOG", self.logs.getvalue())

    def test_accepted_unknown_id_reconciles_late_never_resends(self):
        for outcome in ("missing-id", "get-error"):
            with self.subTest(outcome=outcome):
                self.reset()
                self.gh.outcome = outcome
                with self.assertRaises(c.Refused):
                    self.dispatch()
                self.assertIsNone(self.current().generation.worker_run)
                self.assertFalse(resumable(self.current()))
                self.gh.outcome = "ok"
                self.dispatch()
                c.settle_existing(*self.args, wanted=123)
                self.assertEqual(self.current().generation.worker_run, 123)
                self.assertEqual(self.gh.posts.count("dispatch"), 1)
                self.assertIn("worker=123 stage=dispatch-receipt" if outcome == "get-error"
                              else "reason=missing-run-id", self.logs.getvalue())

    def test_interrupted_after_reservation_only_one_sender_can_enter(self):
        with patch.object(SourceReservation, "begin", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.dispatch()
        state = self.current()
        self.assertTrue(resumable(state))
        other = SourceReservation(self.store, self.entry.bound, state)
        self.assertTrue(other.reserve(self.key))
        self.dispatch()
        with self.assertRaises(c.Refused):
            other.begin()
        self.assertEqual(self.gh.posts, ["dispatch"])

    def test_proven_unsent_allows_exact_null_scope_only_not_shard_retry(self):
        self.gh.blob = "a"*40
        with patch.object(SourceReservation, "begin", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.dispatch()
        req = self.journal.read(f.ORIGINAL)[1].request
        self.assertIsNone(json.loads(req.wire)["scope_before"])
        self.gh.old = f.Evidence(pin=c.SOURCE_REVISION, key=req.identifier())
        with patch.object(self.gh, "blob", c.SOURCE_TITLE_BLOB), self.assertRaisesRegex(
                c.RetryRefused, "original before"):
            self.dispatch()
        self.assertFalse(self.gh.posts)
        self.dispatch()
        self.assertEqual(self.gh.posts, ["dispatch"])
        with self.assertRaisesRegex(c.RetryRefused, "original before"):
            c.original_source(*self.args, f.ORIGIN)

    def test_known_rejection_one_resumption_only(self):
        self.gh.outcome = "rejected"
        for count in (1, 2):
            with self.assertRaises(c.Rejected):
                self.dispatch()
            self.assertEqual(self.current().tries, count)
            self.assertEqual(resumable(self.current()), count == 1)
        self.dispatch()
        self.assertEqual(self.gh.posts, ["dispatch", "dispatch"])
        self.assertIn("reason=api-rejected http=422", self.logs.getvalue())

    def test_no_resume_when_main_changes_or_status_exists(self):
        self.gh.outcome = "rejected"
        with self.assertRaises(c.Rejected):
            self.dispatch()
        self.gh.outcome = "ok"
        with patch.object(self.gh, "main", "7"*40), self.assertRaises(c.RetryRefused):
            self.dispatch()
        with patch.object(self.gh, "status", [dict(context="EMO-CI/Source")]), self.assertRaises(c.Refused):
            self.dispatch()
        self.assertEqual(self.gh.posts, ["dispatch"])

    def test_stale_dispatch_parent_rereads_same_candidate_only(self):
        parent, candidate = "d"*40, "e"*40
        store = c.StatusStore(None, parent)
        state = c.State(c.Generation(self.key, f.TARGET, f.TARGET, self.slot[1], 1, None, None),
                        owner=self.key[:48])
        writes = []

        def data(method, path, payload=None, expected=200):
            if method == "GET":
                self.assertEqual(path, "/git/commits/" + parent)
                return dict(sha=parent, tree=dict(sha="a"*40))
            writes.append((method, path))
            if path == "/git/trees":
                return dict(sha="b"*40)
            if path == "/git/commits":
                return dict(sha=candidate, tree=dict(sha="b"*40), parents=[dict(sha=parent)])
            self.assertEqual(payload, {"sha": candidate, "force": False})

        with patch.object(store, "_data", data), patch.object(store, "tip", return_value=parent), \
                patch.object(store, "read", side_effect=[(parent, None), (candidate, state)]) as read, \
                patch.object(sg, "sleep"):
            self.assertTrue(store.cas(self.slot, parent, state, "f"*48))
        self.assertEqual(read.call_count, 2)
        self.assertEqual(writes, [("POST", "/git/trees"), ("POST", "/git/commits"),
                                  ("PATCH", "/git/refs/heads/private-ci-ledger")])

    def test_own_send_claim_confirmation_lost_before_post(self):
        cas = self.store.cas

        def lost(key, rev, state, nonce):
            applied = cas(key, rev, state, nonce)
            if state.phase == "idle" and state.tries == 1:
                raise c.Refused("read not confirmed")
            return applied

        with patch.object(self.store, "cas", lost), self.assertRaises(c.Refused):
            self.dispatch()
        self.assertEqual(self.current().decision, ("error", "dispatch_unsent"))
        self.assertFalse(self.gh.posts)
        self.dispatch()
        self.assertEqual(self.gh.posts, ["dispatch"])


if __name__ == "__main__":
    unittest.main()

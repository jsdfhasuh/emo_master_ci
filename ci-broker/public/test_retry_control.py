"""Offline with the reviewed broker-helpers checkout; never put those helpers on a PR runner."""
from dataclasses import replace
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import controller as c
import prepare_worker as p
from github_broker_transport import UnknownWrite
from github_state_store import canonical, decode
from product_queue import PATH
from settlement import RetryRefused

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/ci_cutover"))
from test_source_retry_evidence import Evidence, TARGET

PIN, BASE = "d"*40, "f"*40
CONTROL, ORIGIN = 77, 31
ORIGINAL = c.IDS[c.PRODUCT], ORIGIN, 1, "source"
RETRY = (*ORIGINAL[:3], c.RETRY_SLOT)


class Store:
    def __init__(self, journal=False):
        self.items, self.revision = {}, 0
        self.encode, self.decode = (c.Admissions._encode, c.Admissions._decode) if journal else (canonical, decode)

    def read(self, key):
        return self.revision, self.decode(key, self.items[key]) if key in self.items else None

    def cas(self, key, rev, item, nonce=None):
        if rev != self.revision:
            return False
        self.items[key] = self.encode(key, item)
        self.revision += 1
        return True


class API(c.GitHub):
    def __init__(self, first):
        self._authorized = True
        self._writer_id, self._contexts = c.OWNER, {"emo-ci/source"}
        self.posts, self.variables, self.status = [], {}, []
        self.main, self.paused, self.unknown = TARGET, False, None
        actor = dict(id=c.OWNER)
        self.manual = dict(id=CONTROL, path=c.WORKFLOW, head_branch="main", event="workflow_dispatch",
                           display_title=c.RETRY_TITLE + str(ORIGIN), actor=actor, triggering_actor=actor,
                           repository=dict(id=c.IDS[c.PUBLIC]), run_attempt=1)
        self.origin = dict(self.manual, id=ORIGIN, event="push", head_sha=TARGET, path=c.ROUTES["source"][0],
            workflow_id=15, display_title=f"source-range-v1 refs/heads/main {BASE} {TARGET}", status="completed",
            repository=dict(id=c.IDS[c.PRODUCT]), head_repository=dict(id=c.IDS[c.PRODUCT]),
            conclusion="skipped", created_at="2026-01-02T00:00:00Z")
        self.new = None
        self.old = Evidence(key=first.request.identifier(), pin=c.SOURCE_REVISION)

    def worker_tag(self, tag):
        return {c.SOURCE_TAG: c.SOURCE_REVISION, c.RETRY_TAG: PIN}[tag]

    def read_workflow(self, wid, path):
        assert (wid, path) == (432245931, ".github/workflows/dispatch-source-candidate.yml")

    def _request(self, method, path, payload=None, expected=200):
        if method == "GET":
            return self.get(path)
        if path.startswith(PATH):
            if method == "POST":
                self.variables[payload["name"]] = payload
            else:
                self.variables.pop(path.split("/")[-1])
            return
        assert method == "POST"
        if path == c.C + "/actions/workflows/432245931/dispatches":
            self.posts.append("dispatch")
            data = payload["inputs"]
            self.new = Evidence(retry=json.loads(data["request"])["retry"], pin=PIN, key=data["receipt_key"])
            result = dict(workflow_run_id=456)
        else:
            assert path == c.P + "/statuses/" + TARGET and payload["context"] == "emo-ci/source"
            self.posts.append(payload["state"])
            result = dict(payload, creator=dict(id=c.OWNER), id=len(self.status)+1)
            self.status.insert(0, result)
        if self.unknown == self.posts[-1]:
            raise UnknownWrite("lost response")
        return result

    def get(self, path):
        if path.startswith(PATH + "?"):
            return dict(variables=list(self.variables.values()), total_count=len(self.variables))
        if path.startswith(PATH + "/"):
            if path.split("/")[-1] not in self.variables:
                raise c.Rejected("read HTTP 404")
            return self.variables[path.split("/")[-1]]
        if path.startswith(c.P + "/commits/"):
            return self.status
        if path.endswith("/branches/main"):
            return dict(commit=dict(sha=self.main if path.startswith(c.P+"/") else PIN), protected=True)
        if path == c.P + "/actions/variables/EMO_CI_EXECUTOR_SOURCE":
            return dict(name="EMO_CI_EXECUTOR_SOURCE", value="public", updated_at="2026-01-01T00:00:00Z")
        if path == c.P + "/actions/workflows/ci.yml":
            return dict(path=c.ROUTES["source"][0], id=15)
        if path.startswith(c.P + "/contents/"):
            return dict(sha=c.SOURCE_TITLE_BLOB)
        if path == c.P + "/actions/runs/31":
            return self.origin
        if path == c.P + "/actions/runs/77/attempts/1":
            raise c.Rejected("read HTTP 404")
        if path in (c.C + "/actions/runs/77", c.C + "/actions/runs/77/attempts/1"):
            return self.manual
        if path.startswith(c.C + "/actions/workflows/432245931/runs?"):
            return dict(workflow_runs=[self.new.run] if self.new else [])
        if path.startswith(c.C + "/actions/runs/"):
            return (self.old if "/123" in path else self.new).api(path)
        if path == c.C + "/actions/variables/" + p.RETRY_PAUSED:
            if self.paused:
                return dict(value="true")
            raise c.Rejected("read HTTP 404")
        if path.startswith(c.C + "/actions/variables/"):
            return dict(value={p.SOURCE_VARIABLE:c.SOURCE_REVISION, p.RETRY_VARIABLE:PIN}[path.split("/")[-1]])
        if path.startswith(c.C + "/rulesets?"):
            return [dict(id=i, target="tag", enforcement="active", name=r)
                    for i, r in enumerate((p.SOURCE_RULE, p.RETRY_RULE), 1)]
        if path.startswith(c.C + "/rulesets/"):
            tag = p.SOURCE_TAG if path.endswith("/1") else p.RETRY_TAG
            return dict(enforcement="active", target="tag", bypass_actors=[],
                        conditions=dict(ref_name=dict(include=["refs/tags/"+tag], exclude=[])),
                        rules=[dict(type=t) for t in ("update", "deletion")])
        if "/deployment-branch-policies?" in path:
            return dict(total_count=2, branch_policies=[dict(type="tag", name=t) for t in (p.SOURCE_TAG,p.RETRY_TAG)])
        if path.startswith(c.C + "/contents/"):
            return dict(sha=p.RETRY_BLOBS[path.split("/contents/")[1].split("?")[0]])
        raise AssertionError(path)


class RetryTests(unittest.TestCase):
    def setUp(self):
        self.reset()
        self.enterContext(patch.dict(os.environ, GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_RUN_ATTEMPT="1",
            GITHUB_ACTOR="owner", GITHUB_TRIGGERING_ACTOR="owner", GITHUB_ACTOR_ID=str(c.OWNER),
            GITHUB_SHA=PIN, GITHUB_RUN_ID=str(CONTROL)))
        self.enterContext(patch.object(c, "job_log", side_effect=lambda job:
            self.gh.old.logs[job] if job in self.gh.old.logs else self.gh.new.logs[job]))

    def reset(self):
        wire = c.canonical(dict(schema=2, source_run=ORIGIN, source_repository=c.IDS[c.PRODUCT], source_attempt=1,
            source_event="push", scope_before=BASE, scope_ref="refs/heads/main",
            head=TARGET, execution=TARGET, base=None, pr=None, route="source"))
        req = c.DirectRequest(432245931, ".github/workflows/dispatch-source-candidate.yml",
                              c.SOURCE_TAG, c.SOURCE_REVISION, c.OWNER, wire)
        b = c.Bound("source", ORIGIN, 1, "push", "refs/heads/main", TARGET, None, None, None, TARGET, TARGET,
                    c.IDS[c.PUBLIC], req.workflow, req.worker_sha, "refs/tags/"+req.tag, ("emo-ci/source",), (), None)
        first = c.Admission(b, req, 1, 2)
        self.gh = API(first)
        self.store, self.journal = Store(), Store(True)
        self.journal.cas(ORIGINAL, 0, first)
        digest = req.identifier()
        claims = c.DispatchClaims(self.store, TARGET, TARGET)
        self.assertTrue(claims.reserve(digest))
        claims.record(digest, 123)
        self.prev = c.Generation(digest, TARGET, TARGET, "emo-ci/source", 1, 123, 1)
        self.key = c.bind_key(self.prev)
        self.first = c.State(self.prev, "sealed", ("failure", "verified_failure"), 1)
        self.store.cas(self.key, self.store.revision, self.first)
        c.StatusWriter(self.gh, ORIGIN).post(self.prev, self.first.decision)
        self.gh.posts.clear()
        self.args = self.gh, self.gh.get, self.store, self.journal

    def click(self, **overrides):
        return c.retry_source(*self.args, dict(dict(origin_run_id=str(ORIGIN)), **overrides))

    def test_one_frozen_retry_after_repeated_click_and_late_old_callback(self):
        old = self.journal.items[ORIGINAL]
        self.click()
        self.click()
        self.assertEqual(self.journal.items[ORIGINAL], old)
        self.assertEqual(set(self.gh.variables), {c.marker(CONTROL, 1)})
        c.settle_existing(*self.args, wanted=123)
        self.assertEqual(self.store.read(self.key)[1], self.first)
        self.gh.paused = True
        c.settle_existing(*self.args, wanted=456, retry_only=True)
        c.settle_existing(*self.args)
        self.click()
        self.assertEqual(self.gh.posts, ["dispatch", "pending", "success"])
        self.assertEqual([s["state"] for s in self.gh.status], ["success","pending","failure"])
        self.assertEqual(self.store.read(self.key)[1].phase, "sealed")
        self.assertFalse(self.gh.variables)

    def test_existing_post_with_unknown_response_is_never_resent(self):
        for stage in ("dispatch", "pending", "success"):
            with self.subTest(stage=stage):
                self.gh.unknown = stage
                if stage == "dispatch":
                    with self.assertRaises(UnknownWrite):
                        self.click()
                    self.click()
                else:
                    self.click()
                c.settle_existing(*self.args)
                c.settle_existing(*self.args)
                self.assertEqual(self.gh.posts, ["dispatch", "pending", "success"])
                self.assertFalse(self.gh.variables)
                self.reset()

    def test_pending_read_interrupted_is_not_another_send(self):
        self.click()
        with patch.object(c, "tick", side_effect=RuntimeError("disconnected")):
            c.settle_existing(*self.args)
        self.assertEqual(self.gh.posts, ["dispatch", "pending"])
        c.settle_existing(*self.args)
        self.assertEqual(self.gh.posts, ["dispatch", "pending", "success"])
        self.assertFalse(self.gh.variables)

    def test_lost_dispatch_no_matching_worker_stays_held(self):
        self.gh.unknown = "dispatch"
        with self.assertRaises(UnknownWrite):
            self.click()
        self.gh.new = None
        self.click()
        c.settle_existing(*self.args)
        self.assertEqual(self.gh.posts, ["dispatch"])
        self.assertEqual(self.store.read(self.key)[1], self.first)
        self.assertTrue(self.gh.variables)

    def test_normal_selection_and_pr_upgrade_stay_independent(self):
        self.assertEqual(c.fresh_worker(self.gh.get, "source"), c.SOURCE_TAG)
        _, previous = self.journal.read(ORIGINAL)
        self.assertIsNone(c.prior_source(self.journal, previous.bound, previous.request))
        self.assertIsNotNone(c.prior_source(self.journal, replace(previous.bound, attempt=2, event="pull_request"),
                                           previous.request))

    def test_actual_success_after_interruption_can_be_sealed_after_main_moves(self):
        self.click()
        with patch.object(c, "tick", side_effect=self.interrupt_after_post):
            c.settle_existing(*self.args)
        self.assertEqual(self.gh.posts[-1], "success")
        self.gh.main = "8"*40
        c.settle_existing(*self.args)
        self.assertEqual(self.gh.posts, ["dispatch", "pending", "success"])
        self.assertFalse(self.gh.variables)
        self.assertEqual(self.store.read(self.key)[1].phase, "sealed")

    @staticmethod
    def interrupt_after_post(ledger, writer, key, generation, *a, **kw):
        guard = ledger.acquire(key)
        guard.claim()
        writer.post(generation, ("success", "verified"))
        raise RuntimeError("interrupted")

    def test_closed_new_entry_origin_or_ownership_conflict(self):
        self.gh.paused = True
        with self.assertRaises(RetryRefused):
            self.click()
        self.gh.paused = False
        for args in [dict(route="source"), dict(product_ref=TARGET), dict(origin_run_id="31/2"), dict(failed=[])]:
            with self.assertRaises(RetryRefused):
                self.click(**args)
        with patch.dict(os.environ, GITHUB_TRIGGERING_ACTOR="other"):
            with self.assertRaises(RetryRefused):
                self.click()
        self.gh.origin["event"] = "pull_request"
        with self.assertRaises(RetryRefused):
            self.click()
        self.assertFalse(self.gh.posts)

    def test_repeated_failure_or_stale_evidence_leaves_failure_intact(self):
        for change in (lambda g:g.new.run.update(conclusion="failure"), lambda g:g.new.run.update(conclusion="cancelled"),
                       lambda g:g.status[0].update(id=87), lambda g:g.status[0].update(state="success"),
                       lambda g:setattr(g,"main","9"*40), lambda g:g.old.artifacts[0].update(expired=True),
                       lambda g:g.new.jobs.pop("Source shard coverage")):
            self.click()
            change(self.gh)
            c.settle_existing(*self.args)
            self.assertEqual(self.gh.posts, ["dispatch"])
            self.assertEqual(self.store.read(self.key)[1], self.first)
            self.reset()


if __name__ == "__main__":
    unittest.main()

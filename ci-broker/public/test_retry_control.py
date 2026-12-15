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
import settlement_guard as sg
from durable_claims import Conflict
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
        self.rows, self.states = {}, {}
        self.encode, self.decode = (c.Admissions._encode, c.Admissions._decode) if journal else (canonical, decode)

    def read(self, key):
        return f"{self.revision:040x}", self.decode(key, self.items[key]) if key in self.items else None

    def cas(self, key, rev, item, nonce=None):
        if rev not in (self.revision, f"{self.revision:040x}"):
            return False
        self.items[key] = self.encode(key, item)
        parent = f"{self.revision:040x}"
        self.revision += 1
        tip = f"{self.revision:040x}"
        self.states[tip] = self.items.copy()
        actor = dict(id=c.OWNER)
        row = dict(sha=tip, parents=[dict(sha=parent)], author=actor, committer=actor,
                   commit=dict(committer=dict(date=f"2026-01-01T00:00:{self.revision:02}Z")),
                   message="emo-ci protected state " + str(nonce))
        self.rows.setdefault(key, []).insert(0, row)
        return True

    pending_history = c.StatusStore.pending_history
    own_unposted = c.StatusStore.own_unposted

    def _data(self, method, path):
        assert method == "GET"
        return next(row for rows in self.rows.values() for row in rows if path == "/git/commits/" + row["sha"])

    def changes(self, key, tip, count):
        assert tip == self.read(key)[0]
        return self.rows[key][:count]

    def _read_at(self, key, tip):
        raw = self.states.get(tip, {}).get(key)
        return tip, self.decode(key, raw) if raw else None


class API(c.GitHub):
    def __init__(self, first):
        self._authorized = True
        self._writer_id, self._contexts = c.OWNER, {"emo-ci/source"}
        self.posts, self.variables, self.status = [], {}, []
        self.main, self.paused, self.unknown = TARGET, False, None
        actor = dict(id=c.OWNER)
        self.manual = dict(id=CONTROL, path=c.WORKFLOW, head_branch="main", event="workflow_dispatch",
                           display_title=c.RETRY_TITLE + str(ORIGIN), actor=actor, triggering_actor=actor,
                           repository=dict(id=c.IDS[c.PUBLIC]), run_attempt=1, workflow_id=c.CONTROL_ID,
                           status="completed")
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

    def recover(self):
        original = self.gh.get

        def get(path):
            if path == c.C + "/actions/runs/81":
                return dict(self.gh.manual, id=81, display_title=c.RECOVER_TITLE + str(ORIGIN))
            if path.startswith(c.C + "/actions/workflows/441751728/runs?"):
                return dict(total_count=1, workflow_runs=[dict(id=81)])
            return original(path)

        with patch.dict(os.environ, GITHUB_RUN_ID="81"), patch.object(self.gh, "get", side_effect=get):
            c.recover_source(self.gh, get, self.store, self.journal, dict(origin_run_id=str(ORIGIN)))

    def test_retained_failure_after_unknown_delivery_never_reposts(self):
        self.click()
        with patch.object(self.gh, "post_status", side_effect=UnknownWrite("lost")) as send:
            c.settle_existing(*self.args)
            send.assert_called_once()
        state = self.store.read(self.key)[1]
        self.assertEqual((state.phase, state.tries, state.owner, state.decision),
                         ("uncertain", 1, None, ("success", "verified")))
        with self.assertRaises(RetryRefused):
            self.recover()
        c.settle_existing(*self.args)
        self.assertEqual(self.store.read(self.key)[1], state)
        self.assertEqual(self.gh.posts, ["dispatch"])
        # Simulate late arrival of the first POST. A changed receipt is not our pending.
        c.StatusWriter(self.gh, ORIGIN).post(state.generation, ("pending",))
        exact = self.gh.status[0]
        for change in (dict(creator=dict(id=4)), dict(target_url="foreign"), dict(description="other")):
            self.gh.status[0] = dict(exact, **change)
            c.settle_existing(*self.args)
            self.assertEqual(self.store.read(self.key)[1], state)
        self.gh.status[0] = exact
        self.recover()
        self.assertEqual(self.gh.posts, ["dispatch", "pending", "success"])
        self.assertFalse(self.gh.variables)

    def reject_pending(self):
        self.click()
        with patch.object(self.gh, "post_status", side_effect=c.Rejected("write rejected HTTP 422")) as send:
            c.settle_existing(*self.args)
            send.assert_called_once()
        c.settle_existing(*self.args)
        self.assertEqual(self.store.read(self.key)[1].phase, "blocked")
        self.assertEqual(self.gh.posts, ["dispatch"])

    def test_one_manual_recovery_after_explicit_rejection(self):
        self.reject_pending()
        with patch.object(c, "tick", side_effect=RuntimeError("interrupted")), self.assertRaises(RuntimeError):
            self.recover()
        self.assertEqual(self.gh.posts, ["dispatch", "pending"])
        c.settle_existing(*self.args)
        self.assertEqual(self.gh.posts, ["dispatch", "pending", "success"])
        state = self.store.read(self.key)[1]
        self.assertEqual((state.tries, state.phase, state.owner), (3, "sealed", None))
        self.assertFalse(self.gh.variables)

    def test_no_third_attempt_or_unverified_pending_rearm(self):
        self.reject_pending()
        for change in (dict(id=9), dict(description="foreign"), dict(creator=dict(id=5)),
                       dict(target_url="foreign"), dict(context="other")):
            with patch.dict(self.gh.status[0], change), self.assertRaises(RetryRefused):
                self.recover()
        with patch.object(self.store, "changes", return_value=[]), self.assertRaises(RetryRefused):
            self.recover()
        with patch.object(self.gh, "main", "1"*40), self.assertRaises(RetryRefused):
            self.recover()
        with patch.object(self.gh, "post_status", side_effect=c.Rejected("write rejected HTTP 403")) as send:
            for _ in range(2):
                with self.assertRaises(RetryRefused):
                    self.recover()
            send.assert_called_once()
        self.assertEqual(self.store.read(self.key)[1].tries, 2)
        self.assertEqual(self.gh.posts, ["dispatch"])
        self.assertTrue(self.gh.variables)

    def test_before_post_failure_and_lost_cas_confirmation_are_not_unknown_posts(self):
        for where in ("preflight", "cas-confirmation"):
            self.reset()
            self.click()
            if where == "preflight":
                with patch.object(c, "exact_retry_failure", side_effect=[1, c.Refused("read not confirmed")]):
                    c.settle_existing(*self.args)
            else:
                cas = self.store.cas

                def lost(key, rev, item, nonce):
                    adopted = cas(key, rev, item, nonce)
                    if key == self.key and item.phase == "uncertain":
                        self.assertTrue(adopted)
                        raise c.Refused("read not confirmed")
                    return adopted

                with patch.object(self.store, "cas", side_effect=lost):
                    c.settle_existing(*self.args)
            self.assertEqual(self.store.read(self.key)[1].phase, "blocked")
            self.assertEqual(self.gh.posts, ["dispatch"])
            self.recover()
            self.assertEqual(self.gh.posts, ["dispatch", "pending", "success"])

    def test_readback_failure_after_pending_is_not_a_new_claim(self):
        self.click()
        statuses = self.gh.statuses

        def after_pending(*args):
            if self.gh.posts[-1] == "pending":
                raise c.Refused("read not confirmed")
            return statuses(*args)

        with patch.object(self.gh, "statuses", side_effect=after_pending):
            c.settle_existing(*self.args)
        self.assertEqual(self.gh.posts, ["dispatch", "pending"])
        self.assertEqual(self.store.read(self.key)[1].phase, "uncertain")
        c.settle_existing(*self.args)
        self.assertEqual(self.gh.posts, ["dispatch", "pending", "success"])

    def test_acquire_confirmation_interruption_is_busy_not_a_send(self):
        self.gh.status.clear()
        self.store.cas(self.key, self.store.revision, c.State(self.prev))
        cas = self.store.cas

        def lost(*args):
            self.assertTrue(cas(*args))
            raise c.Refused("read not confirmed")

        with patch.object(self.store, "cas", side_effect=lost), self.assertRaises(c.Refused):
            c.Ledger(self.store).acquire(self.key)
        state = self.store.read(self.key)[1]
        self.assertEqual(state, c.State(self.prev, owner=state.owner))
        self.assertTrue(state.owner)
        self.assertIsNone(c.Ledger(self.store).acquire(self.key))
        self.assertFalse(self.gh.posts)

    def test_one_extra_confirmation_only_for_same_candidate_stale_parent(self):
        store = c.StatusStore(self.gh, PIN)
        message = f"unconfirmed ledger CAS parent={PIN} candidate={BASE} observed="
        with patch.object(sg, "sleep") as sleep, patch.object(
                sg.StateStore, "_confirmed", side_effect=[c.Refused(message + PIN), True]) as read:
            self.assertTrue(store._confirmed(self.key, PIN, self.first, BASE))
            self.assertEqual(read.call_count, 2)
            self.assertEqual(read.call_args_list[0], read.call_args_list[1])
            sleep.assert_called_once()
        with patch.object(sg.StateStore, "_confirmed", side_effect=c.Refused(message + TARGET)) as read:
            with self.assertRaises(c.Refused):
                store._confirmed(self.key, PIN, self.first, BASE)
            read.assert_called_once()

    def test_exit_conflict_keeps_body_diagnostic_without_exposing_data(self):
        from contextlib import redirect_stdout
        from io import StringIO

        log = StringIO()
        guard = c.Ledger(self.store).acquire(self.key)
        with redirect_stdout(log), patch.object(self.store, "cas", return_value=False):
            try:
                with guard:
                    raise c.Refused("read response not confirmed: secret-content")
            except Conflict as exc:
                c.notice("settlement", origin=ORIGIN, exc=exc)
        self.assertIn("stage=__exit__ reason=cas-conflict prior: stage=body reason=read-failed", log.getvalue())
        self.assertNotIn("secret-content", log.getvalue())
        self.assertIsNone(c.Ledger(self.store).acquire(self.key))
        self.assertFalse(self.gh.posts)

    def archived(self):
        self.gh.status.clear()
        self.gh.main = "8" * 40
        self.gh.old = Evidence(failed=(), key=self.prev.binding, pin=c.SOURCE_REVISION)
        old = self.gh.old
        old.run["conclusion"] = "success"
        summary = old.jobs["Source shard coverage"]
        summary["conclusion"] = "success"
        for step in summary["steps"]:
            step["conclusion"] = "success"
        self.store.rows[self.key] = []
        self.store.cas(self.key, self.store.revision, c.State(self.prev))
        self.store.cas(self.key, self.store.revision, c.State(self.prev, owner="b"*48))
        c.signal(self.gh, c.marker(ORIGIN, 1))
        changes = self.store.rows[self.key]
        self.store.states[changes[1]["parents"][0]["sha"]].pop(self.key, None)
        fingerprint = f"{ORIGIN}:{TARGET}:123:{changes[0]['sha']}:{changes[1]['sha']}"
        self.enterContext(patch.object(sg, "LEGACY_PROOF", c.sha256(fingerprint.encode()).hexdigest()))
        self.enterContext(patch.multiple(sg, LEGACY_TARGET_HASH=c.sha256(TARGET.encode()).hexdigest(),
                                        LEGACY_ORIGIN=ORIGIN, LEGACY_WORKER=123))
        base = c.C + "/actions/runs/" + str(sg.LEGACY_RUN)
        run = dict(self.gh.manual, id=sg.LEGACY_RUN, head_repository=self.gh.manual["repository"],
                   conclusion="success", head_sha=sg.LEGACY_REV)
        step = dict(number=4, name="Discover and settle without running product or upstream code",
                    status="completed", conclusion="success",
                    started_at="2026-01-01T00:00:00Z", completed_at="2026-01-01T00:10:00Z")
        job = dict(id=sg.LEGACY_JOB, steps=[step], name="broker", status="completed", conclusion="success",
                   run_id=sg.LEGACY_RUN, head_sha=sg.LEGACY_REV, run_attempt=1, labels=["ubuntu-24.04"],
                   completed_at=step["completed_at"])
        old.logs[sg.LEGACY_JOB] = f"2026-01-01T00:08:02.123Z existing origin={ORIGIN}/1: kept (Refused)"
        comparison = dict(status="ahead", behind_by=0, base_commit=dict(sha=TARGET), merge_base_commit=dict(sha=TARGET))
        urls = {base: run, base + "/attempts/1/jobs?per_page=100": dict(total_count=1, jobs=[job]),
                c.C + "/actions/runs/123/attempts/1": old.run,
                f"{c.P}/compare/{TARGET}...{self.gh.main}?per_page=1&page=2": comparison}
        get = self.gh.get
        self.enterContext(patch.object(self.gh, "get", side_effect=lambda p: urls[p] if p in urls else get(p)))
        return run, job, comparison

    def test_archived_push_handoff_has_no_unowned_gap_and_fences_stale_guard(self):
        self.archived()
        stale = sg.Guard(self.store, self.key, "b"*48)
        rev, old = self.store.read(self.key)
        self.recover()
        states = [self.store._read_at(self.key, r["sha"])[1] for r in reversed(self.store.rows[self.key])]
        self.assertEqual(states[1], old)
        self.assertTrue(all(x.owner and x.owner == states[2].owner != old.owner for x in states[2:-1]))
        self.assertEqual(states[-1], c.State(self.prev, "sealed", ("success", "verified"), 1))
        self.assertFalse(self.store.cas(self.key, rev, old))
        with self.assertRaises(Conflict):
            stale.freeze(("failure", "verified_failure"))
        self.assertFalse(self.gh.variables)
        self.assertEqual(self.gh.posts, ["success"])
        self.assertTrue(self.gh.status[0]["target_url"].endswith("/123"))
        self.assertNotEqual(self.gh.main, self.prev.check_sha)

    def test_archive_cannot_take_live_changed_foreign_or_unverified_work(self):
        run, job, comparison = self.archived()
        rev, state = self.store.read(self.key)
        for record, mutation in [(run, dict(status="in_progress")), (run, dict(run_attempt=2)),
                (run, dict(triggering_actor=dict(id=7))), (run, dict(head_sha="2"*40)),
                (job, dict(id=5)), (job, dict(status="in_progress")), (comparison, dict(status="diverged")),
                (self.gh.origin, dict(event="pull_request")), (self.gh.old.run, dict(run_attempt=2)),
                (self.gh.old.artifacts[0], dict(expired=True)), (self.store.rows[self.key][0], dict(sha="3"*40))]:
            with patch.dict(record, mutation), self.assertRaises(RetryRefused):
                self.recover()
        with patch.object(self.store, "cas", return_value=False), self.assertRaises(RetryRefused):
            self.recover()
        with patch.object(self.gh, "status", [dict(id=5, context=self.prev.context, creator=dict(id=7))]), \
                self.assertRaises(RetryRefused):
            self.recover()
        self.assertEqual(self.store.read(self.key), (rev, state))
        for changed in (replace(state, owner=None), replace(state, tries=1), replace(state, owner="1"*48),
                        replace(state, decision=("success", "verified")), state):
            self.store.cas(self.key, self.store.revision, changed)
            with self.assertRaises(RetryRefused):
                self.recover()
        self.assertFalse(self.gh.posts)
        self.assertTrue(self.gh.variables)

    def sweep(self):
        # The synthetic API serves an attempt endpoint only in these targeted tests.
        get = self.gh.get
        path = f"{c.P}/actions/runs/{ORIGIN}/attempts/1"
        with patch.object(self.gh, "get", side_effect=lambda p: self.gh.origin if p == path else get(p)):
            c.settle_existing(self.gh, self.gh.get, self.store, self.journal)

    @staticmethod
    def case_alias():
        return dict(id=909, creator=dict(id=5), context="EMO-CI/SOURCE", state="failure")

    def test_archived_queue_never_reposts_after_interrupted_or_rejected_handoff(self):
        for reject in (False, True):
            with self.subTest(reject=reject):
                self.reset()
                _, _, compare = self.archived()
                statuses = self.gh.statuses
                send = self.gh.post_status

                def fail_read(*args):
                    if not reject and self.store.read(self.key)[1].decision is not None:
                        raise c.Refused("read HTTP 503")
                    return statuses(*args)

                def fail_post(*args, **kwargs):
                    if reject:
                        raise c.Rejected("write rejected HTTP 403")
                    return send(*args, **kwargs)

                with (patch.object(self.gh, "statuses", side_effect=fail_read),
                      patch.object(self.gh, "post_status", side_effect=fail_post),
                      self.assertRaises((RetryRefused, c.Refused))):
                    self.recover()
                start = self.store.read(self.key)
                self.assertEqual((start[1].phase, start[1].tries, start[1].owner), ("idle", int(reject), None))
                compare["status"] = "diverged"
                self.gh.status.append(self.case_alias())
                self.sweep()
                self.assertEqual(self.gh.posts, [])
                self.assertEqual(self.store.read(self.key), start)
                self.assertTrue(self.gh.variables)

    def test_equal_case_alias_does_not_seal_or_clear_after_status_post(self):
        for archive in (True, False):
            with self.subTest(archive=archive):
                self.reset()
                if archive:
                    self.archived()
                else:
                    self.click()
                send = self.gh.post_status

                def alias(*args, **kwargs):
                    reply = send(*args, **kwargs)
                    if reply["state"] == "success":
                        self.gh.status.insert(0, self.case_alias())
                    return reply

                with patch.object(self.gh, "post_status", side_effect=alias):
                    if archive:
                        with self.assertRaises(RetryRefused):
                            self.recover()
                    else:
                        self.sweep()
                self.sweep()
                self.assertEqual(self.gh.status[0], self.case_alias())
                self.assertEqual(self.store.read(self.key)[1].phase, "uncertain")
                self.assertTrue(self.gh.variables)
                self.assertEqual(self.gh.posts, ["success"] if archive else ["dispatch", "pending", "success"])

    def test_archived_actual_terminal_with_lost_read_can_only_seal_once(self):
        self.archived()
        statuses = self.gh.statuses

        def lost_after_write(*args):
            if self.gh.posts == ["success"]:
                raise c.Refused("read HTTP 503")
            return statuses(*args)

        with patch.object(self.gh, "statuses", side_effect=lost_after_write), self.assertRaises(c.Refused):
            self.recover()
        self.assertEqual(self.store.read(self.key)[1].phase, "uncertain")
        self.gh.status.insert(0, self.case_alias())
        self.sweep()
        self.assertEqual(self.store.read(self.key)[1].phase, "uncertain")
        self.assertTrue(self.gh.variables)
        self.gh.status.pop(0)  # Fixture: exact terminal is now once again the latest.
        self.sweep()
        self.assertEqual(self.store.read(self.key)[1].phase, "sealed")
        self.assertFalse(self.gh.variables)
        self.assertEqual(self.gh.posts, ["success"])

    def test_archive_fence_also_binds_commit_not_just_queue_origin(self):
        self.archived()
        other = ORIGIN + 9
        self.assertTrue(sg.archive_fenced(other, TARGET))
        with patch.object(self.journal, "read", side_effect=AssertionError("unexpected admission")):
            c.dispatch_direct(self.gh, self.gh.get, self.store, self.journal,
                              dict(route="source", product_origin_id=other, product_origin_attempt=1,
                                   target_sha=TARGET), public=True)
        self.assertFalse(self.gh.posts)

    def test_entry_never_runs_global_settle_or_discovery(self):
        inputs = dict(operation="recover-source", origin_run_id=str(ORIGIN))
        with (patch.dict(os.environ, GITHUB_EVENT_PATH="event", EMO_CI_TOKEN="fixture"),
              patch.object(c.Path, "read_text", return_value=json.dumps(dict(inputs=inputs))),
              patch.object(c, "preflight"), patch.object(c, "anchor", return_value=PIN),
              patch.object(c, "recover_source") as once, patch.object(c, "settle_existing") as sweep,
              patch.object(c, "discover") as discover):
            c.main()
        once.assert_called_once()
        sweep.assert_not_called()
        discover.assert_not_called()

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

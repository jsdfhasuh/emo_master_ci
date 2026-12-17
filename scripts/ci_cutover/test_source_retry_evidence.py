"""Public, credential-free Source retry evidence tests; no private helpers."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ci-broker/public"))
import settlement as s

TARGET = "c"*40
ORIGINAL = "ci-worker-public-source-v3"
RETRY = "ci-worker-public-source-retry-v1"
EPOCH = "2026-01-01T00:00:00Z"


class Evidence:
    def __init__(self, failed=("windows-runtime",), *, retry=None, pin="a"*40, key="b"*64):
        original = retry is None
        rid, tag = (123, ORIGINAL) if original else (456, RETRY)
        path = ".github/workflows/dispatch-source-candidate.yml"
        self.claim = dict(worker_id=rid, worker_attempt=1, workflow_id=432245931, worker_tag=tag, worker_sha=pin,
                          dispatch_key=key, workflow_path=path, actor_id=49879362, target_sha=TARGET)
        self.run = dict(id=rid, repository=dict(id=s.REPO_ID), head_repository=dict(id=s.REPO_ID),
                        actor=dict(id=49879362), triggering_actor=dict(id=49879362), run_attempt=1,
                        head_sha=pin, head_branch=tag, event="workflow_dispatch", workflow_id=432245931,
                        path=path, display_title="emo-ci-candidate-"+key, status="completed",
                        conclusion="failure" if original else "success")
        self.jobs, self.logs, self.artifacts = {}, {}, []

        def job(name, status, steps, lines=(), runner="ubuntu-latest"):
            num = rid*10 + len(self.jobs)
            self.jobs[name] = dict(id=num, run_id=rid, run_attempt=1, name=name, head_sha=pin,
                                   labels=[runner], status="completed", conclusion=status,
                                   steps=[dict(name=k, status="completed", conclusion=v, started_at=EPOCH,
                                               completed_at=EPOCH) for k, v in steps.items()])
            self.logs[num] = "\n".join("2026-01-01T00:00:00.100Z " + line for line in lines)

        job("ingress", "success", {s.INGRESS[0]: "success"})
        if original:
            selection = {name: "success" for name in ("Check out product selector and original tests",
                         "Fetch native push base for multi-commit comparison", "Run original source selection tests",
                         "Run original source selector")}
            job(s.SCOPE, "success", {**selection, "Confirm scope-only result": "skipped"})
            job(s.SUMMARY, "failure", {s.OUTCOMES: "failure", s.COVERAGE: "skipped"},
                ["  SCOPE: success", "  FULL: true", "  SHARDS: failure"])
        else:
            job(s.SCOPE, "skipped", {})
            job(s.SUMMARY, "success", {k: "success" for k in (s.OUTCOMES, s.CONTROL, s.PROVENANCE, s.COVERAGE)})
        for lane in sorted(s.LANES if original else retry["failed"]):
            bad = original and lane in failed
            platform = lane.split("-")[0]
            steps = {k: "success" for k in (s.CONTROL, s.CHECKOUT[0], s.PYTHON, s.TEST, s.UPLOAD)}
            lines = ["checked_product_sha="+TARGET, "source_stage=dependencies"]
            if platform == "windows":
                lines += ["source_stage=display", "source_stage=verify-display"]
            lines += ["source_stage=source", "collected 5 items / 4 deselected / 1 selected"]
            if bad:
                steps.update({s.TEST: "failure", s.UPLOAD: "skipped"})
                lines.append("===== 1 failed, 4 deselected in 4s =====")
            else:
                name, num = "source-shard-1-"+lane, rid*100 + len(self.artifacts)
                digest = f"{num:064x}"
                lines += ["SHA256 digest of uploaded artifact is "+digest,
                          f"Artifact {name} successfully finalized. Artifact ID {num}"]
                self.artifacts.append(dict(id=num, name=name, size_in_bytes=64, digest="sha256:"+digest,
                    expired=False, created_at=EPOCH, expires_at="2100-01-01T00:00:00Z",
                    workflow_run=dict(id=rid, head_sha=pin, head_branch=tag,
                                      repository_id=s.REPO_ID, head_repository_id=s.REPO_ID)))
            job(s.LANES[lane], "failure" if bad else "success", steps, lines,
                "windows-latest" if platform == "windows" else "ubuntu-latest")

    def api(self, path):
        root = f"{s.ACTIONS}/runs/{self.run['id']}"
        return {root: self.run, root + "/attempts/1": self.run,
                root + "/attempts/1/jobs?per_page=100": dict(total_count=len(self.jobs), jobs=list(self.jobs.values())),
                root + "/artifacts?per_page=100": dict(total_count=len(self.artifacts), artifacts=self.artifacts)}[path]

    def verify(self, retry=None):
        return s.source_evidence(self.api, self.claim, self.logs.__getitem__, retry=retry)


class ScopeSettlementTests(unittest.TestCase):
    # This is the name returned by the attempt Jobs API when the pinned v3
    # workflow skips matrix expansion, not the identifier of a rendered shard.
    placeholder = "${{ matrix.platform }} source (${{ matrix.shard }}) / Python 3.10"

    def evidence(self, *skips):
        e = Evidence(failed=())
        e.run["conclusion"] = "success"
        e.jobs[s.SCOPE]["steps"][-1]["conclusion"] = "success"
        e.jobs[s.SUMMARY]["conclusion"] = "success"
        e.jobs[s.SUMMARY]["steps"][0]["conclusion"] = "success"
        for name in s.LANES.values():
            e.jobs.pop(name)
        for i, name in enumerate(skips, 1):
            e.jobs[name] = dict(e.jobs[s.SCOPE], id=2340+i, name=name, conclusion="skipped", labels=[], steps=[])
        e.artifacts.clear()
        return e

    def decide(self, e):
        return s.assess(e.api, dict(e.claim, route="source", event="push"))

    def test_scope_only_accepts_exact_skipped_shapes(self):
        for names in ((self.placeholder,), ("source",), tuple(s.LANES.values())):
            with self.subTest(names=names):
                result = self.decide(self.evidence(*names))
                self.assertEqual((result["state"], result["reason"]),
                                 ("success", "required_jobs_and_steps_verified"))

    def test_scope_only_keeps_evidence_and_matrix_guards(self):
        details = (
            (("source-matrix",), lambda e: None, "failure", "worker_scope_shards_mismatch"),
            ((self.placeholder, "source"), lambda e: None, "failure", "worker_scope_shards_mismatch"),
            ((self.placeholder,), lambda e: e.jobs[self.placeholder].update(conclusion="success"),
             "failure", "worker_scope_shards_mismatch"),
            ((self.placeholder,), lambda e: e.jobs[self.placeholder]["steps"].extend(e.jobs["ingress"]["steps"]),
             "failure", "worker_scope_shards_mismatch"),
            ((self.placeholder,), lambda e: e.jobs[self.placeholder].update(status="in_progress"),
             "pending", "worker_jobs_unconfirmed"),
            ((self.placeholder,), lambda e: e.jobs[s.SCOPE]["steps"][-1].update(conclusion="skipped"),
             "failure", "worker_job_set_mismatch"),
            ((self.placeholder,), lambda e: e.jobs[s.SUMMARY]["steps"][0].update(conclusion="skipped"),
             "failure", "required_step_not_successful"),
            ((self.placeholder,), lambda e: e.jobs["ingress"]["steps"][0].update(conclusion="skipped"),
             "failure", "required_step_not_successful"),
        )
        for names, alter, state, reason in details:
            with self.subTest(names=names, reason=reason):
                e = self.evidence(*names)
                alter(e)
                result = self.decide(e)
                self.assertEqual((result["state"], result["reason"]), (state, reason))

    def test_unexpanded_job_does_not_change_the_previous_core_worker_contract(self):
        e = self.evidence(self.placeholder)
        e.claim["worker_tag"] = e.run["head_branch"] = "ci-worker-public-core-v2"
        self.assertEqual(self.decide(e)["reason"], "worker_scope_shards_mismatch")


class EvidenceTests(unittest.TestCase):
    def test_one_two_three_complete_shards_and_coverage(self):
        for n in (1, 2, 3):
            failed = sorted(s.LANES)[-n:]
            proof = Evidence(failed).verify()
            self.assertEqual(proof["failed"], failed)
            new = Evidence(retry=proof)
            self.assertEqual(set(new.verify(proof)), set(s.LANES))
            new.jobs[s.SUMMARY]["steps"][-1]["conclusion"] = "skipped"
            with self.assertRaises(s.RetryRefused):
                new.verify(proof)

    def test_only_verified_test_failures_or_test_stage_timeouts(self):
        e = Evidence()
        bad = e.jobs[s.LANES["windows-runtime"]]
        bad["conclusion"] = "timed_out"
        bad["steps"][-2]["conclusion"] = "cancelled"
        e.logs[bad["id"]] = e.logs[bad["id"]].rsplit("\n", 1)[0]
        self.assertEqual(e.verify()["failed"], ["windows-runtime"])
        for stage in ("source", "dependencies", "display", "verify-display"):
            with self.subTest(stage=stage), self.assertRaises(s.RetryRefused):
                x = Evidence()
                num = x.jobs[s.LANES["windows-runtime"]]["id"]
                x.logs[num] = x.logs[num].replace("source_stage="+stage, "other")
                x.verify()
        bad["conclusion"] = "cancelled"
        with self.assertRaises(s.RetryRefused):
            e.verify()

    def test_incomplete_or_foreign_evidence(self):
        for change in (lambda e: e.run.update(run_attempt=2), lambda e: e.jobs.pop("ingress"),
                       lambda e: e.jobs[s.SCOPE].update(conclusion="skipped"),
                       lambda e: e.logs.update({e.jobs[s.SUMMARY]["id"]: ""}),
                       lambda e: e.artifacts.pop(), lambda e: e.artifacts.append(e.artifacts[0]),
                       lambda e: e.artifacts[0].update(digest="sha256:"+"9"*64),
                       lambda e: e.artifacts[0].update(expires_at="2000-01-01T00:00:00Z"),
                       lambda e: e.artifacts[0]["workflow_run"].update(id=8),
                       lambda e: e.artifacts[0]["workflow_run"].update(head_sha="8"*40)):
            e = Evidence()
            change(e)
            with self.assertRaises(s.RetryRefused):
                e.verify()
        for failed in ([], list(s.LANES)):
            with self.assertRaises(s.RetryRefused):
                Evidence(failed).verify()

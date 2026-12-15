"""Offline worker replay. No product checkout, credentials, network or status writes."""
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from zipfile import ZipFile

import controlled_worker as worker
import source_retry as retry
import test_controlled_worker as fixture

ROOT = Path(__file__).resolve().parents[2]
PATH = ".github/workflows/dispatch-source-candidate.yml"
TIME = "2026-01-01T00:00:00Z"


def make_zip(shard, *, executed=True, extra=False):
    buf = BytesIO()
    with ZipFile(buf, "w") as bundle:
        bundle.writestr("ci-shard.json", json.dumps(dict(shard=shard, exitstatus=0,
                        collected=["runtime", "other"], selected=[shard], executed=[shard] if executed else [])))
        if extra:
            bundle.writestr("unrelated", "")
    return buf.getvalue()


def step(name, conclusion="success"):
    return dict(name=name, status="completed", conclusion=conclusion, started_at=TIME, completed_at=TIME)


class SourceRetry(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(root.name)
        self.env, _ = fixture.Binding().sample()
        self.env.update(GITHUB_REF_NAME=worker.RETRY_TAG, GITHUB_REF="refs/tags/" + worker.RETRY_TAG,
                        GITHUB_WORKFLOW_REF=f"{worker.PUBLIC}/{PATH}@refs/tags/{worker.RETRY_TAG}",
                        SOURCE_DELIVERY="", PREVIOUS_SOURCE_SHA="3"*40, PUB_RUN_READ_TOKEN="test",
                        GITHUB_OUTPUT="out", GITHUB_STEP_SUMMARY="summary")
        self.api, self.archives = {}, {}
        self.read = patch.object(retry, "read", side_effect=lambda e, path: self.api[path])
        self.read.start()
        self.addCleanup(self.read.stop)
        self.fixture(["windows-runtime"])

    def fixture(self, failed):
        self.obj = dict(schema=2, route="source", source_repository=worker.PRODUCT_ID, source_run=31,
                        source_attempt=1, source_event="push", head="2"*40, execution="2"*40, base=None,
                        pr=None, scope_before="4"*40, scope_ref="refs/heads/main")
        self.info = dict(worker_id=101, worker_sha="3"*40, worker_attempt=1, failed=failed, reuse={},
                         dispatch_key=self.key(worker.SOURCE_TAG, "3"*40))
        self.make_run(101, worker.SOURCE_TAG, "3"*40, failed, True)
        self.obj["retry"] = self.info
        self.make_run(311, worker.RETRY_TAG, "1"*40, failed, False)
        self.sign()

    def key(self, tag, sha):
        wire = worker.canonical(self.obj)
        return sha256(worker.canonical([432245931, PATH, tag, sha, 271, wire]).encode()).hexdigest()

    def sign(self):
        key = self.key(worker.RETRY_TAG, "1"*40)
        self.env.update(WORKER_REQUEST=worker.canonical(self.obj), RECEIPT_KEY=key)
        self.api["runs/311"]["display_title"] = "emo-ci-candidate-" + key

    def make_run(self, rid, tag, sha, failed, original):
        prefix = f"runs/{rid}"
        repo = dict(id=worker.REPO_ID)
        self.api[prefix] = dict(id=rid, workflow_id=432245931, run_attempt=1, path=PATH,
                                repository=repo, head_repository=repo, actor=dict(id=271), triggering_actor=dict(id=271),
                                event="workflow_dispatch", head_sha=sha, head_branch=tag,
                                display_title="emo-ci-candidate-" + self.key(tag, sha),
                                status="completed" if original else "in_progress", conclusion="failure" if original else None)
        rows, artifacts = [], []

        def job(name, result, steps):
            row = dict(id=rid*100+len(rows), name=name, run_id=rid, run_attempt=1,
                       head_sha=sha, status="completed", conclusion=result, steps=steps)
            rows.append(row)
            return row

        job("ingress", "success", [step("Verify broker request and exact product event")])
        job(retry.SCOPE, "success" if original else "skipped",
            [step("Run original source selector"), step("Confirm scope-only result", "skipped")] if original else [])
        job(retry.SUMMARY, "failure" if original else None, [step("Verify source selection and shard outcomes", "failure"),
            step("Verify original partition and test coverage on both platforms", "skipped")])
        for lane in sorted(retry.JOBS if original else failed):
            platform, shard = lane.split("-")
            bad = original and lane in failed
            result = "failure" if bad else "success"
            row = job(retry.JOBS[lane], result, [step(retry.CHECKOUT), step(retry.SETUP), step(retry.TEST, result),
                                                step(retry.UPLOAD, "skipped" if bad else "success")])
            row["labels"] = [worker.SOURCE_RUNNERS[platform][0]]
            if bad:
                continue
            aid = row["id"] + 90000
            payload = self.archives[aid] = make_zip(shard)
            digest = "sha256:" + sha256(payload).hexdigest()
            artifacts.append(dict(id=aid, name="source-shard-1-"+lane, size_in_bytes=len(payload), digest=digest,
                                  created_at=TIME, expires_at="2099-01-01T00:00:00Z", expired=False,
                                  workflow_run=dict(id=rid, head_branch=tag, head_sha=sha,
                                                    repository_id=worker.REPO_ID, head_repository_id=worker.REPO_ID)))
            if original:
                self.info["reuse"][lane] = dict(job_id=row["id"], artifact_id=aid, digest=digest)
        self.api[prefix + "/attempts/1/jobs?per_page=100"] = dict(total_count=len(rows), jobs=rows)
        self.api[prefix + "/artifacts?per_page=100"] = dict(total_count=len(artifacts), artifacts=artifacts)

    def admit(self):
        with patch.object(worker, "read_run", return_value=self.api["runs/311"]):
            worker.main("admit-ssh", self.env)
        output = dict(line.split("=", 1) for line in Path("out").read_text().splitlines())
        self.assertEqual(output["execution_sha"], self.obj["head"])
        return json.loads(output["source_matrix"])["include"]

    def restore(self):
        def api(req):
            self.assertEqual(req.get_header("Authorization"), "Bearer test")
            aid = int(req.full_url.split("/")[-2])
            self.assertEqual(req.full_url, f"{retry.ACTIONS}/artifacts/{aid}/zip")
            raise HTTPError(req.full_url, 302, "", {"Location": f"https://example.org/{aid}?signed"}, None)

        def no_auth(url):
            stream = BytesIO(self.archives[int(url.split("/")[-1].split("?")[0])])
            stream.status = 200
            return stream

        with patch.object(retry, "_open", side_effect=api), patch("source_receive._open", side_effect=no_auth):
            retry.restore(self.env)

    def coverage(self, platform):
        args = [f"shards/source-shard-1-{platform}-{shard}/ci-shard.json" for shard in ("runtime", "other")]
        return subprocess.run([sys.executable, str(ROOT / "scripts/ci_shard_summary.py"), *args], capture_output=True)

    def test_one_and_two_and_three_shard_retry(self):
        for failed in (["windows-runtime"], ["linux-other", "windows-runtime"],
                       ["linux-other", "linux-runtime", "windows-runtime"]):
            with self.subTest(failed=failed), TemporaryDirectory() as work:
                self.fixture(failed)
                matrix = self.admit()
                self.assertEqual(sorted(f"{m['platform']}-{m['shard']}" for m in matrix), failed)
                self.assertIn(dict(platform="windows", os="windows-latest", shard="runtime", job_timeout=95), matrix)
                cwd = Path.cwd()
                try:
                    os.chdir(work)
                    self.restore()
                    for platform in ("linux", "windows"):
                        self.assertEqual(self.coverage(platform).returncode, 0)
                    summary = Path("summary").read_text()
                    self.assertEqual(summary.count("original failure"), len(failed))
                    self.assertEqual(summary.count("reused"), 4 - len(failed))
                    self.assertEqual(summary.count("rerun"), len(failed))
                finally:
                    os.chdir(cwd)

    def test_wrong_main_or_binding_or_lanes(self):
        for change in ({"scope_ref": "refs/heads/next"}, {"source_attempt": 2}, {"source_run": 32},
                       {"head": "5"*40, "execution": "5"*40},
                       {"retry": dict(self.info, worker_attempt=2)}, {"retry": dict(self.info, worker_sha="6"*40)},
                       {"retry": dict(self.info, failed=[])}, {"retry": dict(self.info, failed=["linux-other"])},
                       {"retry": dict(self.info, failed=sorted(retry.JOBS), reuse={})}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.fixture(["windows-runtime"])
                self.obj.update(change)
                self.sign()
                self.admit()

    def test_stale_wrong_or_incomplete_evidence(self):
        for target, change in (
                ("run", {"run_attempt": 2}), ("run", {"display_title": "not-bound"}),
                ("job", {"id": 501}), ("job", {"head_sha": "4"*40}), ("job", {"steps": []}),
                ("upload", {"conclusion": "skipped"}), ("artifact", {"expired": True}),
                ("artifact", {"expires_at": TIME}), ("artifact", {"id": 202}), ("artifact", {"name": "other"}),
                ("artifact", {"digest": "sha256:" + "9"*64}), ("origin", {"id": 901}), ("origin", {"repository_id": 33}),
                ("origin", {"head_sha": "5"*40}), ("list", {"artifacts": []}), ("duplicate", {}),
                ("new", {"conclusion": "failure"}), ("extra", {})):
            with self.subTest(target=target, change=change), self.assertRaises(retry.EvidenceError):
                self.fixture(["windows-runtime"])
                listing = self.api["runs/101/artifacts?per_page=100"]
                item = listing["artifacts"][0]
                job = self.api["runs/101/attempts/1/jobs?per_page=100"]["jobs"][3]
                new = self.api["runs/311/attempts/1/jobs?per_page=100"]
                if target == "duplicate":
                    listing["artifacts"].append(dict(item, id=11))
                    listing["total_count"] += 1
                elif target == "extra":
                    new["jobs"].append(dict(job, id=42))
                    new["total_count"] += 1
                else:
                    {"run": self.api["runs/101"], "job": job, "upload": job["steps"][-1], "artifact": item,
                     "origin": item["workflow_run"], "list": listing, "new": new["jobs"][-1]}[target].update(change)
                self.restore()

    def test_corrupt_archive_not_just_metadata(self):
        item = self.api["runs/101/artifacts?per_page=100"]["artifacts"][0]
        self.archives[item["id"]] = b"x" * item["size_in_bytes"]
        with self.assertRaisesRegex(ValueError, "SHA256"):
            self.restore()

    def test_reject_unexpected_archive_member(self):
        self.replace_new(make_zip("runtime", extra=True))
        with self.assertRaisesRegex(retry.EvidenceError, "archive"):
            self.restore()

    def replace_new(self, payload):
        item = self.api["runs/311/artifacts?per_page=100"]["artifacts"][0]
        self.archives[item["id"]] = payload
        item.update(size_in_bytes=len(payload), digest="sha256:" + sha256(payload).hexdigest())

    def test_real_summary_rejects_unexecuted_selection(self):
        self.replace_new(make_zip("runtime", executed=False))
        self.restore()
        self.assertEqual(self.coverage("linux").returncode, 0)
        result = self.coverage("windows")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"not all executed", result.stderr)

    def test_reviewed_v3_recipe_unchanged(self):
        # The protected v3 execution and coverage recipe, not a specific product or run ID.
        source = (ROOT / PATH).read_text().split("  source:\n")[1].split("  summary:\n")[0]
        self.assertEqual(sha256(source.split("    env:\n", 1)[1].encode()).hexdigest(),
                         "72cb5b981fde1eb96446230e3420a31be8954ab2a1bd6441beb2fb120bf04d69")
        for script, digest in (("run_product_source_v2.py", "0641525d0de70a0e6d2f8d8f5e1735fa851c91b7553ad33197f3586967d6a42d"),
                               ("ci_shard_summary.py", "3ba57031562d3aec833b4171e0c8c1172524e8e501d312514a5ef6d2273fdeda")):
            self.assertEqual(sha256((ROOT / "scripts" / script).read_text().encode()).hexdigest(), digest)
        self.assertEqual(worker.source_matrix({})["include"], [
            dict(platform=platform, shard=shard, os=runner, job_timeout=minutes)
            for shard in ("runtime", "other")
            for platform, runner, minutes in (("linux", "ubuntu-latest", 65), ("windows", "windows-latest", 95))
        ])

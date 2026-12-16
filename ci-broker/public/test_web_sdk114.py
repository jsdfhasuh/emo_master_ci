"""Offline controller checks with the same pinned helpers as test_retry_control."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import controller as c
import prepare_worker as p
from test_retry_control import Store, TARGET

CORE_PIN, WEB_PIN = "e"*40, "a"*40
CORE_BLOB = "39191cb5ac7095a4fb97b77692152866606bbc55"
ORIGIN = 31
ENTRY = c.IDS[c.PRODUCT], ORIGIN, 1, "web"
WEB_WORKFLOW = (432298181, ".github/workflows/dispatch-web-candidate.yml")
RECIPE = f"{c.P}/contents/.github/workflows/web-panel-ci.yml?ref={TARGET}"
POLICIES = f"{c.C}/environments/{p.ENV}/deployment-branch-policies"


class Tests(unittest.TestCase):
    def reset(self, blob):
        self.blob, self.paused = blob, False
        self.tags = {c.CORE_TAG: CORE_PIN, c.WEB_SDK114_TAG: WEB_PIN}
        self.pins = {c.CORE_VARIABLE: CORE_PIN, c.WEB_SDK114_VARIABLE: WEB_PIN,
                     c.SOURCE_VARIABLE: c.SOURCE_REVISION}
        self.admitted = list(self.tags)
        self.journal, self.store = Store(True), Store()
        self.item = dict(route="web", event="push", ref="refs/heads/main", target_sha=TARGET,
                         head_sha=TARGET, product_origin_id=ORIGIN, product_origin_attempt=1,
                         base_sha=None, pr_number=None, packager_sha=None)
        self.gh = Mock(_authorized=True, _writer_id=c.OWNER)
        self.gh.worker_tag.side_effect = self.tags.__getitem__
        self.gh._request.side_effect = self.send
        self.api = Mock(side_effect=self.get)

    def get(self, path):
        if path == RECIPE:
            return dict(sha=self.blob)
        if path.startswith(c.C + "/actions/variables/"):
            name = path.rsplit("/", 1)[1]
            if name == p.WEB_SDK114_PAUSED and self.paused:
                return dict(value="true")
            if name in self.pins:
                return dict(value=self.pins[name])
            raise c.Rejected("read HTTP 404")
        if path.startswith(c.C + "/rulesets?"):
            return [dict(id=i, target="tag", enforcement="active") for i in (1, 2)]
        if path.startswith(c.C + "/rulesets/"):
            tag = list(self.tags)[int(path.rsplit("/", 1)[1])-1]
            return dict(enforcement="active", target="tag", bypass_actors=[],
                        conditions=dict(ref_name=dict(include=["refs/tags/"+tag], exclude=[])),
                        rules=[dict(type=t) for t in ("update", "deletion")])
        if path == POLICIES:
            return dict(branch_policies=[dict(type="tag", name=tag) for tag in self.admitted])
        raise AssertionError(path)

    def send(self, method, path, payload, expected):
        self.assertEqual((method, path, expected),
                         ("POST", c.C + f"/actions/workflows/{WEB_WORKFLOW[0]}/dispatches", 200))
        tag, title = payload["ref"], "emo-ci-candidate-" + payload["inputs"]["receipt_key"]
        self.gh.read_run.return_value = dict(id=123, repository=dict(id=c.IDS[c.PUBLIC]),
            actor=dict(id=c.OWNER), head_sha=self.tags[tag], head_branch=tag, event="workflow_dispatch",
            workflow_id=WEB_WORKFLOW[0], run_attempt=1, display_title=title)
        return dict(workflow_run_id=123)

    def dispatch(self):
        c.dispatch_direct(self.gh, self.api, self.store, self.journal, self.item, public=True)

    def test_existing_approved_blobs_and_source_keep_their_routes(self):
        for blob in c.LEGACY_WEB_BLOBS:
            self.reset(blob)
            self.assertEqual(c.fresh_worker(self.api, "web", TARGET), c.CORE_TAG)
        self.reset(c.WEB_SDK114_BLOB)
        self.assertEqual(c.fresh_worker(self.api, "source", TARGET), c.SOURCE_TAG)
        self.assertFalse(any(call.args == (RECIPE,) for call in self.api.call_args_list))

    @patch.object(c, "signal")
    def test_exact_new_web_is_bound_once(self, signal):
        self.reset(c.WEB_SDK114_BLOB)
        self.dispatch()
        self.dispatch()
        entry = self.journal.read(ENTRY)[1]
        r, b = entry.request, entry.bound
        self.assertEqual((r.tag, b.worker_ref, b.worker_sha, b.check, b.contexts),
                         (c.WEB_SDK114_TAG, "refs/tags/"+c.WEB_SDK114_TAG, WEB_PIN, TARGET, ("emo-ci/web",)))
        slot = c.DispatchClaims(self.store, TARGET, TARGET).slot(r.identifier())
        self.assertEqual(self.store.read(slot)[1].generation.worker_run, 123)
        self.assertEqual(self.gh.read_workflow.call_args.args, WEB_WORKFLOW)
        self.gh._request.assert_called_once()
        signal.assert_called_once()

    @patch.object(c, "signal")
    def test_unknown_unusable_or_paused_version_stops_before_admission(self, signal):
        for condition in ("unknown", "paused", "missing-pin", "wrong-tag", "no-ssh"):
            with self.subTest(condition=condition):
                self.reset(c.WEB_SDK114_BLOB)
                if condition == "unknown":
                    self.blob = "b"*40
                elif condition == "paused":
                    self.paused = True
                elif condition == "missing-pin":
                    del self.pins[c.WEB_SDK114_VARIABLE]
                elif condition == "wrong-tag":
                    self.tags[c.WEB_SDK114_TAG] = CORE_PIN
                elif condition == "no-ssh":
                    self.admitted.remove(c.WEB_SDK114_TAG)
                with self.assertRaises((c.Refused, c.Rejected)):
                    self.dispatch()
                self.assertEqual((self.journal.items, self.store.items), ({}, {}))
                self.gh._request.assert_not_called()
                signal.assert_not_called()

    @patch.object(c, "signal")
    def test_previous_admission_resumes_its_exact_bytes_even_during_pause(self, _signal):
        for blob, tag in ((CORE_BLOB, c.CORE_TAG), (c.WEB_SDK114_BLOB, c.WEB_SDK114_TAG)):
            with self.subTest(tag=tag):
                self.reset(blob)
                with patch.object(c, "send_once", side_effect=RuntimeError), self.assertRaises(RuntimeError):
                    self.dispatch()
                original = self.journal.items[ENTRY]
                with patch.object(c, "fresh_worker", side_effect=AssertionError("existing choice must stay fixed")):
                    self.paused = True
                    self.blob = "b"*40
                    self.dispatch()
                    self.dispatch()
                self.assertEqual(self.journal.items[ENTRY], original)
                self.assertEqual(self.gh._request.call_args.args[2]["ref"], tag)
                self.gh._request.assert_called_once()

    def test_web_prepare_requires_the_reviewed_public_ci_sha(self):
        choices = dict(operation="prepare", route="web-sdk114-v1")
        with TemporaryDirectory() as tmp:
            event = Path(tmp) / "event.json"
            with patch.dict(os.environ, GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_EVENT_PATH=str(event),
                            GITHUB_SHA=WEB_PIN, EMO_CI_TOKEN="offline fixture"), patch.object(c, "GitHub") as gh, \
                    patch.object(c, "preflight") as preflight, patch.object(c, "prepare") as prepare:
                for approved in ("main", CORE_PIN):
                    event.write_text(json.dumps({"inputs": dict(choices, product_ref=approved)}))
                    with self.assertRaises(c.Refused):
                        c.main()
                prepare.assert_not_called()
                event.write_text(json.dumps({"inputs": dict(choices, product_ref=WEB_PIN)}))
                c.main()
                prepare.assert_called_once_with(gh.return_value, preflight.return_value, web_sdk114=True)


if __name__ == "__main__":
    unittest.main()

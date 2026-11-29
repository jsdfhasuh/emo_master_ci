import unittest
from io import BytesIO
from unittest.mock import patch

from broker_delivery import PUBLIC, deliver, github


class DeliveryTests(unittest.TestCase):
    def test_github_accepts_204_without_json(self):
        with patch("broker_delivery.urllib.request.build_opener") as opener:
            opener.return_value.open.return_value = BytesIO()
            self.assertIsNone(github("POST", PUBLIC+"/actions/workflows/1/dispatches",
                                     "fixture-token", {"ref": "pinned"}))

    def test_uncertain_patch_only_read_back(self):
        request = "a" * 64
        identity = dict(id=3, user={"id": 49879362}, issue_url=PUBLIC+"/issues/4")
        waiting = dict(identity, body="emo-source-waiting-v1 " + request)
        actual = dict(identity, body="sealed")
        evidence = dict(id=2, expired=False, digest="sha256:"+"b"*64,
                        name="source-bundle-"+request, workflow_run={"id": 5, "repository_id": 1235125559})
        expected = dict(origin_repository=1235125559, origin_run=5, origin_attempt=1,
                        worker_repository=1468905732)
        with patch("broker_delivery.github", side_effect=[
            waiting, evidence, "https://test.example/zip?signature=1",
            ValueError("lost response"), actual,
        ]) as api, patch("broker_delivery.seal_mailbox", return_value="sealed"):
            deliver(token="test", artifact_id=2, comment_id=3, issue=4, request=request,
                    expected=expected, staged={}, certificate=None, allowed_hosts={"test.example"})
        self.assertEqual([c.args[0] for c in api.call_args_list], ["GET", "GET", "GET", "PATCH", "GET"])

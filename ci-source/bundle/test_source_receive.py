import base64
from io import BytesIO
import json
import unittest
from unittest.mock import patch

from source_receive import read_comment


class MailboxTests(unittest.TestCase):
    def read_slot(self, **changes):
        request = 'a' * 64
        body = dict(id=9, user=dict(id=42),
                    issue_url="https://api.github.com/repos/example/worker/issues/7",
                    body=f"emo-source-capability-v1 {request}\n" + base64.b64encode(b"sealed").decode())
        body.update(changes)
        with patch("source_receive._open", return_value=BytesIO(json.dumps(body).encode())):
            return read_comment("example", "worker", 9, issue=7, author=42, request=request)

    def test_exact_slot(self):
        self.assertEqual(self.read_slot(), b"sealed")

    def test_wrong_provenance(self):
        for bad in (dict(id=8), dict(user=dict(id=10)), dict(issue_url="invalid"),
                    dict(body="unexpected")):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "untrusted"):
                self.read_slot(**bad)


if __name__ == "__main__":
    unittest.main()


import hashlib
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from source_capability import IDS, parse_capability, receipt_mac, request_commitment
import source_receive as receiver


BINDING = dict.fromkeys(IDS, 1) | {"source_sha": "a"*40, "worker_sha": "b"*40}
URL = "https://new-storage.example.net/object?sig=placeholder"
KEY = b"x" * 32
REQUEST = request_commitment(KEY)
PAYLOAD = BINDING | dict(artifact_id=123, archive_size=4, archive_sha256="c"*64,
                         issued_at=100, expires_at=160, url=URL)


class DownloadResponse(io.BytesIO):
    status = 200


class DynamicRedirectTests(unittest.TestCase):
    def test_rotated_exact_targets(self):
        for host in ("s1.new-storage.example.net", "s28.other-storage.example.net"):
            u = f"https://{host}/archive?sig=example"
            data, actual = parse_capability(json.dumps(PAYLOAD | {"url": u}).encode(),
                                            BINDING, 105, broker_redirect=True)
            self.assertEqual(actual, u)
            self.assertNotIn("url", data)

    def test_reject_binding_target_or_expiry(self):
        for delta in ({"worker_run": 2}, {"origin_attempt": 2}, {"source_sha": "d"*40},
                      {"archive_size": 0}, {"artifact_id": True}, {"expires_at": 161},
                      {"url": "https://user@host.test/obj?sig=x"},
                      {"url": "https://host.test:443/obj?sig=x"},
                      {"url": "https://host.test/obj?sig=x#"},
                      {"url": "https://127.0.0.1/obj?sig=x"},
                      {"url": "http://host.test/obj?sig=x"}):
            with self.subTest(delta=delta), self.assertRaisesRegex(ValueError, "^invalid source capability$"):
                parse_capability(json.dumps(PAYLOAD | delta).encode(), BINDING, 105, broker_redirect=True)
        with self.assertRaises(ValueError):
            parse_capability(json.dumps(PAYLOAD).encode(), BINDING, 160, broker_redirect=True)

    def test_authenticated_receipt_rejects_changed_url_or_different_key(self):
        receipt = dict(request=REQUEST, capability=PAYLOAD, tree="d"*40, bundle_sha256="e"*64)
        encoded = dict(receipt, key=KEY.hex(), mac=receipt_mac(receipt, KEY))
        for changes, succeeds in (({}, True),
                                   ({"capability": PAYLOAD | {"url": "https://other.test/obj?sig=x"}}, False),
                                   ({"key": (b"y"*32).hex()}, False)):
            def decrypt(_key, src, dst, certificate=None):
                self.assertIsNone(certificate)
                dst.write_text(json.dumps(encoded | changes))
            with TemporaryDirectory() as tmp, patch.object(receiver, "read_comment", return_value=b"cms"), \
                    patch.object(receiver, "_decrypt", side_effect=decrypt), \
                    patch.object(receiver, "receive_snapshot", return_value="verified") as restore:
                params = dict(owner="owner", repo="repo", comment_id=9, issue=10, author=8, request=REQUEST,
                              private_key=Path(tmp)/"key", expected=BINDING, allowed_hosts=None,
                              destination=Path(tmp)/"out", broker_redirect=True)
                if succeeds:
                    self.assertEqual(receiver.receive_from_mailbox(**params), "verified")
                    restore.assert_called_once()
                else:
                    with self.assertRaisesRegex(ValueError, "^invalid source receipt$"):
                        receiver.receive_from_mailbox(**params)
                    restore.assert_not_called()

    def test_no_second_redirect_or_reuse_of_expired_url(self):
        with TemporaryDirectory() as tmp, patch.object(receiver, "_open") as op:
            op.side_effect = HTTPError(URL, 302, "redirect", {"Location": "https://other.test/x"}, None)
            with self.assertRaisesRegex(ValueError, "^source archive download refused$"):
                receiver._download(URL, Path(tmp)/"part", "c"*64)
            op.assert_called_once_with(URL)
            op.reset_mock()
            with self.assertRaises(ValueError):
                receiver._download(URL, Path(tmp)/"part", "c"*64, 4, expires_at=0)
            op.assert_not_called()
        self.assertIsNone(receiver._NoRedirect().redirect_request(None, None, 302, "", {}, "https://other.test/x"))

    def test_size_and_sha_match_are_required(self):
        digest = hashlib.sha256(b"data").hexdigest()
        for size, sha, ok in ((4, digest, True), (5, digest, False), (4, "c"*64, False), (3, digest, False)):
            with TemporaryDirectory() as tmp, patch.object(receiver, "_open", return_value=DownloadResponse(b"data")) as op:
                target = Path(tmp)/"part"
                if ok:
                    receiver._download(URL, target, sha, size)
                    self.assertEqual(target.read_bytes(), b"data")
                else:
                    with self.assertRaises(ValueError):
                        receiver._download(URL, target, sha, size)
                op.assert_called_once_with(URL)


if __name__ == "__main__":
    unittest.main()


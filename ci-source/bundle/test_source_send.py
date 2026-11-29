import hashlib
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import zipfile

from source_receive import receive_from_mailbox
from source_send import seal_mailbox, stage_snapshot


@unittest.skipUnless(shutil.which("openssl") and shutil.which("git"), "OpenSSL and Git required")
class TransportTest(unittest.TestCase):
    def test_cms_to_exact_git_checkout(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            src = root / "src"
            src.mkdir()

            def git(*args):
                return subprocess.check_output(["git", *args], cwd=src).strip().decode()

            git("init", "-q")
            (src / "example.txt").write_text("safe fixture\n")
            git("add", "example.txt")
            git("-c", "user.email=example@example.org", "-c", "user.name=Fixture",
                "commit", "-qm", "fixture")
            sha = git("rev-parse", "HEAD")
            key, cert = root / "ephemeral.pem", root / "certificate.pem"
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                            "-keyout", str(key), "-out", str(cert), "-subj", "/CN=fixture"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
            staged = stage_snapshot(src, sha, cert, root / "snapshot.cms")
            archive = root / "artifact.zip"
            with zipfile.ZipFile(archive, "w") as z:
                z.write(root / "snapshot.cms", "snapshot.cms")
            expected = dict(origin_repository=1, origin_run=2, origin_attempt=1,
                            worker_repository=3, worker_run=4, worker_attempt=1,
                            source_sha=sha, worker_sha="a"*40)
            hosts = {"fixture.example.org"}
            now = int(__import__("time").time())
            capability = dict(expected, archive_sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),
                              issued_at=now, expires_at=now+59, url="https://fixture.example.org/box?proof=fake")
            request = "b"*64
            comment = seal_mailbox(capability, expected, hosts, now, request, staged, cert)
            self.assertNotIn(capability["url"], comment)

            class Response:
                def __init__(self, data):
                    import io
                    self.stream = io.BytesIO(data)
                def read(self, size):
                    return self.stream.read(size)
                def __enter__(self):
                    return self
                def __exit__(self, *args):
                    self.stream.close()

            def local_http(url):
                if url == capability["url"]:
                    return Response(archive.read_bytes())
                self.assertEqual(url.full_url, "https://api.github.com/repos/example/worker/issues/comments/9")
                self.assertEqual(url.get_header("Authorization"), "Bearer example-scoped-token")
                return Response(json.dumps({"id": 9, "user": {"id": 42}, "body": comment,
                   "issue_url": "https://api.github.com/repos/example/worker/issues/7"}).encode())

            with patch("source_receive._open", side_effect=local_http):
                restored = receive_from_mailbox(owner="example", repo="worker", comment_id=9,
                  issue=7, author=42, request=request, private_key=key, expected=expected,
                  allowed_hosts=hosts, destination=root/"restored", read_token="example-scoped-token")
            self.assertEqual((restored/"example.txt").read_text(), "safe fixture\n")

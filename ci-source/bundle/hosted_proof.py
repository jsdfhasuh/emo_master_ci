"""Opt-in proof receiver; does not execute arbitrary product files."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from source_receive import MailboxUnavailable, receive_from_mailbox


def positive(name):
    value = os.environ[name]
    if not re.fullmatch(r"[1-9][0-9]{0,19}", value):
        raise ValueError("invalid hosted proof identifier")
    return int(value)


def run():
    root = Path(os.environ["RUNNER_TEMP"]) / "source-bundle-proof"
    if sys.argv[1:] == ["key"]:
        root.mkdir(mode=0o700)
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:3072",
                        "-nodes", "-days", "1", "-subj", "/CN=source-bundle-proof",
                        "-keyout", str(root / "recipient.key"), "-out", str(root / "recipient.pem")],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=60, check=True)
        return
    if sys.argv[1:] != ["receive"]:
        raise ValueError("unrecognized mode")
    approved = json.loads(os.environ["APPROVED_ARTIFACT_HOSTS"])
    if not isinstance(approved, list) or not approved:
        raise ValueError("missing approved artifact hosts")
    request = os.environ["PROOF_NONCE"]
    mailbox = dict(owner="jsdfhasuh", repo="emo_master_ci",
                   comment_id=positive("PROOF_COMMENT"), issue=positive("PROOF_ISSUE"),
                   author=49879362, request=request)
    expected = dict(origin_repository=1235125559, origin_run=positive("PROOF_BROKER_RUN"),
                    origin_attempt=positive("PROOF_BROKER_ATTEMPT"),
                    worker_repository=1468905732, worker_run=positive("GITHUB_RUN_ID"),
                    worker_attempt=positive("GITHUB_RUN_ATTEMPT"),
                    source_sha=os.environ["PROOF_SOURCE_SHA"], worker_sha=os.environ["GITHUB_SHA"])
    deadline = time.monotonic() + 600
    read_token = os.environ.pop("MAILBOX_READ_TOKEN", None)
    while time.monotonic() < deadline:
        try:
            receive_from_mailbox(**mailbox, private_key=root/"recipient.key", expected=expected,
                                 allowed_hosts=set(approved), destination=root/"checkout",
                                 read_token=read_token)
        except MailboxUnavailable:
            time.sleep(5)
            continue
        # Evidence is intentionally limited to trusted metadata; never publish source.
        report = {"verified_source_sha": expected["source_sha"], "worker_sha": expected["worker_sha"],
                  "run": expected["worker_run"], "attempt": expected["worker_attempt"],
                  "platform": os.environ["RUNNER_OS"], "request": request}
        (root / "proof.json").write_text(json.dumps(report), encoding="utf-8")
        return
    raise ValueError("source mailbox was not ready before timeout")


if __name__ == "__main__":
    try:
        run()
    except Exception:
        print("source_bundle_hosted_proof_refused", file=sys.stderr)
        sys.exit(1)

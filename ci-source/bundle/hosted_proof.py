"""Opt-in proof receiver; does not execute arbitrary product files."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from git_snapshot import _git, cleanup_source_stage
from source_receive import MailboxUnavailable, receive_from_mailbox


def positive(name):
    value = os.environ[name]
    if not re.fullmatch(r"[1-9][0-9]{0,19}", value):
        raise ValueError("invalid hosted proof identifier")
    return int(value)


FIXTURE_SHA = '6b84d5931a1a7f02c06393ee309d028b32cd3d83'
FIXTURE_TREE = 'ae5c855627aa85d485c36a050d721f0543dc5a36'
FIXTURE_DIGEST = '7efe19dfcb2a9cd00ce7fbbb18ced7217c3ac638e4a41667c9f38a161ca83f88'


def run():
    root = Path(os.environ["RUNNER_TEMP"]) / "source-bundle-proof"
    if sys.argv[1:] == ["cleanup"]:
        cleanup_source_stage(root)
        print("source_bundle_cleanup_verified", flush=True)
        return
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
    request = os.environ["PROOF_NONCE"]
    mailbox = dict(owner="jsdfhasuh", repo="emo_master_ci",
                   comment_id=positive("PROOF_COMMENT"), issue=positive("PROOF_ISSUE"),
                   author=49879362, request=request)
    expected = dict(origin_repository=1235125559, origin_run=positive("PROOF_BROKER_RUN"),
                    origin_attempt=positive("PROOF_BROKER_ATTEMPT"),
                    worker_repository=1468905732, worker_run=positive("GITHUB_RUN_ID"),
                    worker_attempt=positive("GITHUB_RUN_ATTEMPT"),
                    source_sha=os.environ["PROOF_SOURCE_SHA"], worker_sha=os.environ["GITHUB_SHA"])
    if expected["source_sha"] != FIXTURE_SHA:
        raise ValueError("not the approved private synthetic fixture")
    print("source_bundle_stage=authenticated_retrieval", flush=True)
    deadline = time.monotonic() + 600
    read_token = os.environ.pop("MAILBOX_READ_TOKEN", None)
    while time.monotonic() < deadline:
        try:
            receive_from_mailbox(**mailbox, private_key=root/"recipient.key", expected=expected,
                                 allowed_hosts=None, broker_redirect=True, destination=root/"checkout",
                                 read_token=read_token)
        except MailboxUnavailable:
            time.sleep(5)
            continue
        print("source_bundle_stage=checkout_verified", flush=True)
        del read_token
        (root/"recipient.key").unlink()
        checkout = (root/"checkout").resolve()
        child_env = {k: v for k, v in os.environ.items()
                     if k.upper() in {"SYSTEMROOT", "WINDIR", "TEMP", "TMP"}}
        if (_git(checkout, "ls-files", "-z", read=True) != b"source_probe.py\0"
                or _git(checkout, "rev-parse", "HEAD^{tree}", read=True).decode().strip() != FIXTURE_TREE
                or sys.version_info[:2] != (3, 10)):
            raise ValueError("unapproved private fixture tree or runtime")
        probe = checkout / "source_probe.py"
        if hashlib.sha256(probe.read_bytes()).hexdigest() != FIXTURE_DIGEST:
            raise ValueError("unapproved private fixture bytes")
        subprocess.run([sys.executable, "-I", "-B", str(probe)], cwd=checkout,
                       env=child_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=True, timeout=20)
        # Evidence is intentionally limited to trusted metadata; never publish source.
        report = {"verified_source_sha": expected["source_sha"], "worker_sha": expected["worker_sha"],
                  "run": expected["worker_run"], "attempt": expected["worker_attempt"],
                  "platform": os.environ["RUNNER_OS"], "request": request, "execution": "private-fixture-v1"}
        report["tracked_entries"] = _git(checkout, "ls-files", "-z", read=True).count(b"\0")
        report["tree"] = _git(checkout, "rev-parse", "HEAD^{tree}", read=True).decode().strip()
        (root / "proof.json").write_text(json.dumps(report), encoding="utf-8")
        return
    raise ValueError("source mailbox was not ready before timeout")


if __name__ == "__main__":
    try:
        run()
    except Exception:
        print("source_bundle_hosted_proof_refused", file=sys.stderr)
        sys.exit(1)



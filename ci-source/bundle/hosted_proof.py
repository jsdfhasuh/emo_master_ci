"""Opt-in proof receiver; does not execute arbitrary product files."""
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time

from git_snapshot import _git
from source_receive import MailboxUnavailable, receive_from_mailbox


def positive(name):
    value = os.environ[name]
    if not re.fullmatch(r"[1-9][0-9]{0,19}", value):
        raise ValueError("invalid hosted proof identifier")
    return int(value)


PROBE = """
import runpy
import sys
if sys.version_info[:2] != (3, 10):
    raise SystemExit(1)
needs = runpy.run_path(sys.argv[1])["needsFullChecks"]
checks = (
    (["README.md"], True, False),
    (["web_panel/package.json"], True, False),
    (["web_panel/package.json"], False, True),
    (["docs/development/panel-contract-v1.md"], True, True),
)
if any(needs(paths, webCovered=covered) is not expected
       for paths, covered, expected in checks):
    raise SystemExit(1)
"""


def cleanup(root):
    def remove_readonly_pack(remove, path, error):
        file = Path(path)
        # Git for Windows marks generated pack/index files readonly. Never
        # change permissions on links, product paths, or unrelated failures.
        try:
            file.relative_to(root / "checkout" / ".git" / "objects" / "pack")
        except ValueError:
            raise error[1] from None
        mode = file.lstat().st_mode
        if not isinstance(error[1], PermissionError) or not stat.S_ISREG(mode) or mode & stat.S_IWRITE:
            raise error[1]
        file.chmod(mode | stat.S_IWRITE)
        remove(path)

    if root.exists():
        shutil.rmtree(root, onerror=remove_readonly_pack)
    if os.path.lexists(root):
        raise ValueError("source proof working directory remains")


def run():
    root = Path(os.environ["RUNNER_TEMP"]) / "source-bundle-proof"
    if sys.argv[1:] == ["cleanup"]:
        cleanup(root)
        print("source_bundle_cleanup_verified", flush=True)
        return
    if sys.argv[1:] == ["cleanup-smoke"]:
        pack = root / "checkout" / ".git" / "objects" / "pack" / "pack-smoke.idx"
        pack.parent.mkdir(parents=True)
        pack.write_bytes(b"synthetic read-only Git pack index")
        pack.chmod(stat.S_IREAD)
        if pack.stat().st_mode & stat.S_IWRITE:
            raise ValueError("cleanup smoke did not create a read-only file")
        cleanup(root)
        print("source_bundle_readonly_pack_cleanup_verified", flush=True)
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
    if expected["source_sha"] != "d72b313ac803bfd3824e5fdc83128ffbe73a08b6":
        raise ValueError("product probe source is not the reviewed public commit")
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
        subprocess.run([sys.executable, "-I", "-B", "-c", PROBE,
                        str(checkout/"scripts"/"ci_scope.py")],
                       cwd=checkout, env=child_env, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       check=True, timeout=20)
        # Evidence is intentionally limited to trusted metadata; never publish source.
        report = {"verified_source_sha": expected["source_sha"], "worker_sha": expected["worker_sha"],
                  "run": expected["worker_run"], "attempt": expected["worker_attempt"],
                  "platform": os.environ["RUNNER_OS"], "request": request, "execution": "ci-scope-v1"}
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


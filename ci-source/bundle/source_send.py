"""Private-only source staging. Envelopes are never written to logs.

The caller must verify the hosted run and ownership of its certificate before
calling these helpers. Upload snapshot.cms in a private run, verify its digest
and metadata using the private API, then mint the redirect and seal the receipt.
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from git_snapshot import MAX_BUNDLE, _git
from source_capability import parse_capability


def _seal(source, certificate, destination):
    try:
        subprocess.run([
            "openssl", "cms", "-encrypt", "-aes-256-cbc", "-stream", "-binary",
            "-outform", "DER", "-in", str(source), "-out", str(destination),
            str(certificate),
        ], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, check=True, timeout=300)
    except (OSError, subprocess.SubprocessError):
        raise ValueError("source envelope encryption failed") from None


def stage_snapshot(repository, commit, certificate, output):
    """Stage a snapshot from a disposable exact one-commit shallow fetch."""
    if not re.fullmatch(r"[a-f0-9]{40}", commit):
        raise ValueError("invalid source commit")
    output = Path(output).absolute()
    if output.name != "snapshot.cms" or output.exists():
        raise ValueError("unexpected staging output")
    if (_git(repository, "rev-parse", "HEAD", read=True).strip() != commit.encode()
            or _git(repository, "rev-list", "--count", "HEAD", read=True).strip() != b"1"):
        raise ValueError("source is not a one-commit pin")
    tree = _git(repository, "rev-parse", "HEAD^{tree}", read=True).decode().strip()
    if any(row.startswith(b"160000 ") for row in
           _git(repository, "ls-tree", "-r", "-z", "HEAD", read=True).split(b"\0")):
        raise ValueError("source contains unverified submodules")
    with tempfile.TemporaryDirectory(prefix=".snapshot-stage-", dir=output.parent) as tmp:
        bundle = Path(tmp) / "source.bundle"
        wrapped = Path(tmp) / "snapshot.cms"
        _git(repository, "bundle", "create", str(bundle), "HEAD")
        if not 0 < bundle.stat().st_size <= MAX_BUNDLE:
            raise ValueError("source bundle size exceeded")
        with bundle.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest() if hasattr(hashlib, "file_digest") else _digest(stream)
        _seal(bundle, certificate, wrapped)
        wrapped.rename(output)
    return {"tree": tree, "bundle_sha256": digest}


def _digest(stream):
    digest = hashlib.sha256()
    while block := stream.read(1024**2):
        digest.update(block)
    return digest.hexdigest()


def seal_mailbox(capability, expected, allowed_hosts, now, request, staged, certificate):
    """Return an encrypted comment body, never a bare URL or token."""
    if not re.fullmatch(r"[a-f0-9]{64}", request):
        raise ValueError("invalid source request")
    raw = json.dumps(capability, separators=(",", ":")).encode()
    parse_capability(raw, expected, now, allowed_hosts)
    if capability["expires_at"] > now + 60:
        raise ValueError("artifact capability TTL exceeds provider expiry")
    data = json.dumps({"request": request, "capability": capability, **staged},
                      separators=(",", ":")).encode()
    if len(data) > 8192 or set(staged) != {"tree", "bundle_sha256"}:
        raise ValueError("invalid source receipt")
    with tempfile.TemporaryDirectory(prefix=".source-sender-") as tmp:
        message = Path(tmp) / "message.json"
        envelope = Path(tmp) / "message.cms"
        with open(message, "wb", opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
            stream.write(data)
        _seal(message, certificate, envelope)
        return f"emo-source-capability-v1 {request}\n" + base64.b64encode(envelope.read_bytes()).decode()

"""Worker-side retrieval using the private Broker's one-way public mailbox.

The public comment carries only an encrypted capability, not the archive.
No GitHub authorization is sent to the artifact redirect destination.
"""
import base64
import hashlib
import hmac
import json
from pathlib import Path
import re
import time
import urllib.error
import urllib.request
from tempfile import TemporaryDirectory
import zipfile

from git_snapshot import MAX_BUNDLE, restore_checkout
from source_capability import parse_capability, receipt_mac, request_commitment

MAX_ZIP = MAX_BUNDLE + 2 * 1024**2
MAX_DER = 16 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args):
        return None


class MailboxUnavailable(ValueError):
    """No trusted receipt obtained from the mailbox yet."""


def _open(url):
    return urllib.request.build_opener(_NoRedirect()).open(url, timeout=12)


def read_comment(owner, repo, comment_id, *, issue, author, request, read_token=None, broker_redirect=False):
    """Accept only the configured owner and one exact repository/issue/slot."""
    if (not all(re.fullmatch(r"[A-Za-z0-9_.-]+", x) for x in (owner, repo))
            or not re.fullmatch(r"[a-f0-9]{64}", request)
            or not all(type(x) is int and x > 0 for x in (comment_id, issue, author))):
        raise ValueError("invalid source mailbox configuration")
    root = f"https://api.github.com/repos/{owner}/{repo}"
    endpoint = f"{root}/issues/comments/{comment_id}"
    # A scoped token is accepted only for this fixed GitHub API request,
    # never for the subsequent artifact download; redirects are disabled.
    if read_token:
        endpoint = urllib.request.Request(endpoint, headers={
            "Authorization": "Bearer " + read_token,
            "Accept": "application/vnd.github+json",
        })
    try:
        with _open(endpoint) as response:
            data = json.loads(response.read(64 * 1024))
        if (data["id"] != comment_id or data["user"]["id"] != author
                or data["issue_url"] != f"{root}/issues/{issue}"):
            raise ValueError("unexpected comment identity")
        version = 2 if broker_redirect else 1
        prefix = f"emo-source-capability-v{version} {request}\n"
        if not data["body"].startswith(prefix):
            raise ValueError("unexpected comment request")
        sealed = base64.b64decode(data["body"][len(prefix):], validate=True)
        if not 0 < len(sealed) <= MAX_DER:
            raise ValueError("invalid sealed envelope size")
        return sealed
    except (OSError, ValueError, KeyError, TypeError):
        raise MailboxUnavailable("source mailbox unavailable or untrusted") from None


def _download(url, target, digest, size=None, expires_at=None):
    result = hashlib.sha256()
    deadline = time.monotonic() + 600
    count = 0
    try:
        if expires_at is not None and time.time() >= expires_at:
            raise ValueError("source link expired before download")
        with _open(url) as response, target.open("xb") as output:
            if response.status != 200:
                raise ValueError("unexpected download status")
            while chunk := response.read(1024**2):
                count += len(chunk)
                if count > (size if size is not None else MAX_ZIP) or time.monotonic() >= deadline:
                    raise ValueError("archive download bound")
                output.write(chunk)
                result.update(chunk)
    except (OSError, ValueError):
        # A signed redirect is a credential; never print the URL or wire errors.
        raise ValueError("source archive download refused") from None
    if not count or (size is not None and count != size) or not hmac.compare_digest(result.hexdigest(), digest):
        raise ValueError("source archive SHA256 mismatch")


def receive_snapshot(payload, expected, allowed_hosts, destination, *,
                     decrypt_bundle, bundle_sha256, tree, now=None, broker_redirect=False):
    """Restore an exact snapshot only after authenticated mailbox/CMS validation.

    decrypt_bundle takes the encrypted member path and a fresh output path.
    The authenticated sender supplies bundle_sha256, tree and payload together.
    """
    manifest, url = parse_capability(
        payload, expected, int(time.time()) if now is None else now, allowed_hosts, broker_redirect=broker_redirect)
    destination = Path(destination).absolute()
    with TemporaryDirectory(prefix=".source-delivery-", dir=destination.parent) as tmp:
        stage = Path(tmp)
        archive = stage / "artifact.zip"
        encrypted = stage / "snapshot.cms"
        bundle = stage / "source.bundle"
        if broker_redirect:
            _download(url, archive, manifest["archive_sha256"], manifest["archive_size"], manifest["expires_at"])
        else:
            _download(url, archive, manifest["archive_sha256"])
        try:
            with zipfile.ZipFile(archive) as zipped:
                members = zipped.infolist()
                if (len(members) != 1 or members[0].filename != "snapshot.cms"
                        or not 0 < members[0].file_size <= MAX_BUNDLE + 1024**2):
                    raise ValueError("unexpected source archive member")
                with zipped.open(members[0]) as member, encrypted.open("xb") as copy:
                    count = 0
                    while chunk := member.read(1024**2):
                        count += len(chunk)
                        if count > members[0].file_size:
                            raise ValueError("source archive member is oversized")
                        copy.write(chunk)
        except (OSError, zipfile.BadZipFile, RuntimeError, NotImplementedError):
            raise ValueError("invalid source artifact archive") from None
        decrypt_bundle(encrypted, bundle)
        return restore_checkout(bundle, destination, commit=expected["source_sha"],
                                tree=tree, digest=bundle_sha256)


def _decrypt(private_key, source, destination, recipient_certificate=None):
    import subprocess

    recipient = [] if recipient_certificate is None else ["-recip", str(recipient_certificate)]
    try:
        subprocess.run(["openssl", "cms", "-decrypt", "-binary", "-inform", "DER",
                        *recipient, "-inkey", str(private_key), "-in", str(source), "-out", str(destination)],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=True, timeout=300)
    except (OSError, subprocess.SubprocessError):
        raise ValueError("source envelope decryption failed") from None


def receive_from_mailbox(*, owner, repo, comment_id, issue, author, request,
                         private_key, expected, allowed_hosts, destination,
                         read_token=None, broker_redirect=False, recipient_certificate=None):
    """Read the Broker-authenticated slot, bind the request, and restore Git."""
    sealed = read_comment(owner, repo, comment_id, issue=issue, author=author,
                          request=request, read_token=read_token, broker_redirect=broker_redirect)
    destination = Path(destination).absolute()
    with TemporaryDirectory(prefix=".source-receipt-", dir=destination.parent) as tmp:
        stage = Path(tmp)
        envelope = stage / "receipt.cms"
        envelope.write_bytes(sealed)
        receipt = stage / "receipt.json"
        _decrypt(private_key, envelope, receipt, recipient_certificate)

        def unique(pairs):
            result = dict(pairs)
            if len(result) != len(pairs):
                raise ValueError("duplicate receipt field")
            return result

        try:
            with receipt.open("rb") as stream:
                raw = stream.read(8193)
            if len(raw) > 8192:
                raise ValueError("oversized receipt")
            data = json.loads(raw, object_pairs_hook=unique)
            if broker_redirect:
                key_text, mac = data.pop("key"), data.pop("mac")
                if not re.fullmatch(r"[a-f0-9]{64}", key_text) or not re.fullmatch(r"[a-f0-9]{64}", mac):
                    raise ValueError("invalid receipt authentication")
                key = bytes.fromhex(key_text)
                if not (hmac.compare_digest(request, request_commitment(key))
                        and hmac.compare_digest(mac, receipt_mac(data, key))):
                    raise ValueError("invalid receipt authentication")
            if (set(data) != {"request", "capability", "tree", "bundle_sha256"}
                    or data["request"] != request
                    or not re.fullmatch(r"[a-f0-9]{40}", data["tree"])
                    or not re.fullmatch(r"[a-f0-9]{64}", data["bundle_sha256"])):
                raise ValueError("invalid receipt")
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            raise ValueError("invalid source receipt") from None
        payload = json.dumps(data["capability"], separators=(",", ":")).encode()
        return receive_snapshot(payload, expected, allowed_hosts, destination,
                                decrypt_bundle=lambda src, dst: _decrypt(private_key, src, dst, recipient_certificate),
                                bundle_sha256=data["bundle_sha256"], tree=data["tree"],
                                broker_redirect=broker_redirect)

"""Parse a short-lived download capability AFTER authenticating the sealed envelope."""
import hashlib
import hmac
import json
import re
from urllib.parse import urlsplit

IDS = ("origin_repository", "origin_run", "origin_attempt",
       "worker_repository", "worker_run", "worker_attempt")
DNS = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+"
MAX_ARTIFACT = 642 * 1024**2
KEYS = {*IDS, "source_sha", "worker_sha", "archive_sha256",
        "issued_at", "expires_at", "url"}


def parse_capability(payload, expected, now, allowed_hosts=None, *, broker_redirect=False):
    """Dynamic mode is only for a trusted Broker-authenticated mailbox."""
    if broker_redirect and allowed_hosts is not None:
        raise ValueError("conflicting source capability mode")
    def invalid():
        # Deliberately never embed a bearer URL or attacker-controlled value.
        return ValueError("invalid source capability")

    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise invalid()
        return result

    try:
        if type(payload) is not bytes or not 0 < len(payload) <= 8192 or type(now) is not int:
            raise invalid()
        if not broker_redirect and (type(allowed_hosts) not in (set, frozenset, tuple) or not 0 < len(allowed_hosts) <= 12 or
                any(type(host) is not str or not re.fullmatch(
                    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+",
                    host) for host in allowed_hosts)):
            raise invalid()
        manifest = json.loads(payload.decode("utf-8"), object_pairs_hook=unique)
        if not isinstance(manifest, dict) or manifest.keys() != (KEYS | {"artifact_id", "archive_size"} if broker_redirect else KEYS):
            raise invalid()
        if broker_redirect and (type(manifest["artifact_id"]) is not int or manifest["artifact_id"] <= 0
                                or type(manifest["archive_size"]) is not int
                                or not 0 < manifest["archive_size"] <= MAX_ARTIFACT):
            raise invalid()
        for key in IDS:
            if type(manifest[key]) is not int or manifest[key] <= 0 or manifest[key] != expected[key]:
                raise invalid()
        for key, length in (("source_sha", 40), ("worker_sha", 40), ("archive_sha256", 64)):
            if not re.fullmatch("[a-f0-9]{%d}" % length, manifest[key]):
                raise invalid()
            if key != "archive_sha256" and manifest[key] != expected[key]:
                raise invalid()
        start, end = manifest["issued_at"], manifest["expires_at"]
        if type(start) is not int or type(end) is not int or not (start <= now < end <= start + (60 if broker_redirect else 300)):
            raise invalid()
        url = manifest.pop("url")
        if type(url) is not str or not url.isascii() or any(ord(c) <= 32 or c == chr(127) or c == chr(92) for c in url):
            raise invalid()
        u = urlsplit(url)
        if (u.scheme != "https" or u.netloc != u.hostname or
                u.fragment or not u.query or not u.path.startswith("/") or u.path == "/"):
            raise invalid()
        if broker_redirect:
            # Canonical DNS authority only; trust is from the Broker's fixed GitHub API
            # request and the exact authenticated mailbox, not from a DNS suffix.
            host = u.hostname or ""
            if len(host) > 253 or not re.fullmatch(DNS, host) or not re.search(r"\.[a-z][a-z0-9-]*$", host):
                raise invalid()
            if "#" in url:
                raise invalid()
        elif u.hostname not in allowed_hosts:
            raise invalid()
        # Return URL separately to keep identity manifest safe for display; never log the tuple.
        return manifest, url
    except (ValueError, KeyError, TypeError, UnicodeError, RecursionError):
        raise invalid() from None


def request_commitment(key):
    if type(key) is not bytes or len(key) != 32:
        raise ValueError("invalid source receipt key")
    return hashlib.sha256(b"emo-source-receipt-v2\0" + key).hexdigest()


def receipt_mac(data, key):
    message = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    return hmac.new(key, b"emo-source-envelope-v2\0" + message, hashlib.sha256).hexdigest()


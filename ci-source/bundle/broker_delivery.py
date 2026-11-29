"""Private Broker finalization, after run/certificate verification and upload."""
import json
import re
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from source_send import seal_mailbox

ROOT = "https://api.github.com/repos/jsdfhasuh"
PUBLIC = ROOT + "/emo_master_ci"
PRIVATE = ROOT + "/test"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


def github(method, url, token, body=None, *, redirect=False):
    if not (url.startswith(PUBLIC + "/") or url.startswith(PRIVATE + "/")):
        raise ValueError("unexpected Broker API destination")
    request = urllib.request.Request(
        url, method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json", "X-GitHub-Api-Version": "2022-11-28"})
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=10) as response:
            if redirect:
                raise ValueError("private Artifact did not redirect")
            raw = response.read(1024**2 + 1)
            if len(raw) > 1024**2:
                raise ValueError("Broker API response exceeded bound")
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        if redirect and exc.code == 302 and exc.headers.get("Location"):
            return exc.headers["Location"]
        raise ValueError(f"Broker GitHub API HTTP {exc.code}") from None
    except (OSError, ValueError):
        raise ValueError("Broker GitHub API result unconfirmed") from None


def _comment_identity(comment, issue, slot):
    if (comment.get("id") != slot or comment.get("user", {}).get("id") != 49879362
            or comment.get("issue_url") != f"{PUBLIC}/issues/{issue}"):
        raise ValueError("mailbox slot provenance mismatch")


def deliver(*, token, artifact_id, comment_id, issue, request, expected,
            staged, certificate, allowed_hosts):
    """Publish only a sealed capability. No unattended retries on uncertain PATCH."""
    if not all(type(n) is int and n > 0 for n in (artifact_id, comment_id, issue)):
        raise ValueError("invalid Broker API resource")
    if not re.fullmatch(r"[a-f0-9]{64}", request):
        raise ValueError("invalid Broker request")
    slot_url = f"{PUBLIC}/issues/comments/{comment_id}"
    slot = github("GET", slot_url, token)
    _comment_identity(slot, issue, comment_id)
    if slot.get("body") != "emo-source-waiting-v1 " + request:
        raise ValueError("mailbox already used or wrong request")
    artifact_url = f"{PRIVATE}/actions/artifacts/{artifact_id}"
    metadata = github("GET", artifact_url, token)
    run = metadata.get("workflow_run") or {}
    digest = metadata.get("digest") or ""
    if (metadata.get("id") != artifact_id or metadata.get("expired") is not False
            or metadata.get("name") != f"source-bundle-{request}"
            or not re.fullmatch(r"sha256:[a-f0-9]{64}", digest)
            or run.get("id") != expected["origin_run"]
            or run.get("repository_id") != 1235125559
            or expected["origin_repository"] != 1235125559
            or expected["origin_attempt"] != 1
            or expected["worker_repository"] != 1468905732):
        raise ValueError("invalid private source Artifact provenance")
    now = int(time.time())
    download = github("GET", artifact_url + "/zip", token, redirect=True)
    if urlsplit(download).hostname not in allowed_hosts:
        raise ValueError("unknown signed Artifact host")
    capability = dict(expected, archive_sha256=digest[7:], issued_at=now,
                      expires_at=now + 60, url=download)
    body = seal_mailbox(capability, expected, allowed_hosts, now, request, staged, certificate)
    try:
        github("PATCH", slot_url, token, {"body": body})
    except ValueError:
        # Never repeat a reached or possibly reached write. Read it back.
        pass
    verified = github("GET", slot_url, token)
    _comment_identity(verified, issue, comment_id)
    if verified.get("body") != body:
        raise ValueError("sealed mailbox write unconfirmed")


def verify_worker_run(*, token, run_id, workflow_id, worker_sha, tag, request, platform):
    """Call before using the same run's one-time certificate Artifact."""
    if not all(type(n) is int and n > 0 for n in (run_id, workflow_id)):
        raise ValueError("invalid public proof identity")
    if (not re.fullmatch(r"[a-f0-9]{40}", worker_sha)
            or not re.fullmatch(r"[a-f0-9]{64}", request)
            or not re.fullmatch(r"[a-zA-Z0-9._-]{1,128}", tag)
            or platform not in ("linux", "windows")):
        raise ValueError("invalid public proof pin")
    r = github("GET", f"{PUBLIC}/actions/runs/{run_id}/attempts/1", token)
    if (r.get("id"), r.get("run_attempt"), r.get("workflow_id"), r.get("event"),
        r.get("path"), r.get("head_sha"), r.get("head_branch"), r.get("status"),
        r.get("display_title"), r.get("repository", {}).get("id"),
        r.get("head_repository", {}).get("id"), r.get("actor", {}).get("id"),
        r.get("triggering_actor", {}).get("id")) != (
            run_id, 1, workflow_id, "workflow_dispatch",
            ".github/workflows/source-transport-fixture.yml", worker_sha, tag, "in_progress",
            f"source-fixture {platform} bundle-proof {request}", 1468905732,
            1468905732, 49879362, 49879362):
        raise ValueError("public Worker did not match reviewed request")
    return r

"""Read trusted GitHub event metadata without allocating product runners."""

from collections.abc import Callable, Iterable, Mapping
import re
from typing import Any
from urllib.parse import quote, urlencode

PRODUCT = "jsdfhasuh/emo_master"
REPO = f"/repos/{PRODUCT}"
Api = Callable[[str], Any]
SHA = re.compile(r"[0-9a-f]{40}\Z")
RELEASE = re.compile(r"v[0-9]+(?:\.[0-9]+){1,3}(?:[-.][A-Za-z0-9._-]+)?\Z")
PR_ROUTES = {"source", "web", "windows-package"}
NO_PUSH_ROUTES = {"stop", "runtime-windows", "windows-package"}
REF = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,249}\Z")
DEFAULT_PACKAGER = "91766f6d18ca9a333f64cf1c6030202457ec4a8a"


def _sha(value):
    return isinstance(value, str) and bool(SHA.fullmatch(value))


def _int(value):
    return type(value) is int and value > 0


def _ref(value):
    return (
        isinstance(value, str)
        and bool(REF.fullmatch(value))
        and ".." not in value
        and "//" not in value
        and not any(
            not part or part.startswith(".") or part.endswith((".", ".lock"))
            for part in value.split("/")
        )
    )


def _repo(obj, repository_id):
    return isinstance(obj, dict) and obj.get("id") == repository_id


def _request(route, event, ref, target, head, base, pr, run_id, attempt, packager=None):
    return {
        "route": route,
        "event": event,
        "ref": ref,
        "target_sha": target,
        "head_sha": head,
        "base_sha": base,
        "pr_number": pr,
        "product_origin_id": run_id,
        "product_origin_attempt": attempt,
        "packager_sha": packager,
    }


def _resolve_tag(api, ref):
    obj = api(f"{REPO}/git/ref/tags/{quote(ref, safe='')}").get("object", {})
    for _ in range(5):
        sha = obj.get("sha")
        if not _sha(sha):
            return None
        if obj.get("type") == "commit":
            return sha
        if obj.get("type") != "tag":
            return None
        obj = api(f"{REPO}/git/tags/{sha}").get("object", {})
    return None


def _merge(api, run, repository_id):
    """Recover one same-repo PR and pin immutable GitHub merge parent identities."""
    run_sha = run["head_sha"]
    attached = run.get("pull_requests") or []
    if len(attached) > 1:
        return None
    snapshot = attached[0] if attached else None
    if snapshot:
        number = snapshot.get("number")
        if not _int(number):
            return None
        head = snapshot.get("head", {}).get("sha")
        base = snapshot.get("base", {}).get("sha")
        if not _sha(head) or not _sha(base):
            return None
        pr = api(f"{REPO}/pulls/{number}")
    else:
        # Some runs don't expose pull_requests. This fallback is safe only when
        # the run itself identifies the merge SHA, not merely the branch head.
        related = api(f"{REPO}/commits/{run_sha}/pulls?per_page=100")
        if not isinstance(related, list):
            return None
        linked = [
            item for item in related
            if item.get("merge_commit_sha") == run_sha and _int(item.get("number"))
        ]
        if len(linked) != 1:
            return None
        number = linked[0]["number"]
        pr = api(f"{REPO}/pulls/{number}")
        head = pr.get("head", {}).get("sha")
        base = pr.get("base", {}).get("sha")

    head_side, base_side = pr.get("head", {}), pr.get("base", {})
    if (
        pr.get("number") != number
        or pr.get("state") != "open"
        or not _repo(head_side.get("repo"), repository_id)
        or not _repo(base_side.get("repo"), repository_id)
        or not _sha(head)
        or not _sha(base)
        or head != head_side.get("sha")
        or base != base_side.get("sha")
        or head_side.get("ref") != run.get("head_branch")
    ):
        return None

    merge = pr.get("merge_commit_sha")
    if not _sha(merge) or run_sha not in (head, merge):
        return None
    commit = api(f"{REPO}/git/commits/{merge}")
    if commit.get("sha") != merge or [
        p.get("sha") for p in commit.get("parents", [])
    ] != [base, head]:
        return None
    return number, head, base, merge


def discover(
    api: Api,
    workflows: Mapping[str, tuple[int, str]],
    *,
    created_since: str,
    actors: Iterable[str],
    page_limit: int = 10,
    scan=None,
) -> list[dict]:
    """Discover native trigger-filtered requests beginning at an explicit cutover.

    workflows maps route to reviewed immutable workflow ID and expected path.
    Private workflow_dispatch inputs aren't available from the runs API. Use
    manual() on the protected public entry instead of manufacturing defaults.
    The caller persists the returned work and the originating identity.
    """
    if not created_since or page_limit < 1:
        raise ValueError("discovery requires explicit scan window")
    allowed = {actor.casefold() for actor in actors}
    if not allowed:
        raise ValueError("discovery requires a trusted actor allowlist")
    repo = api(REPO)
    repo_id = repo.get("id")
    if repo.get("full_name", "").casefold() != PRODUCT or not _int(repo_id):
        raise ValueError("unexpected product repository identity")

    requests = {}
    for route, (workflow_id, workflow_path) in workflows.items():
        if not _int(workflow_id) or not workflow_path.startswith(".github/workflows/"):
            raise ValueError("invalid registered product workflow")
        # The protected transport caps responses at 1 MiB. Keep the
        # original scan window but use smaller metadata pages in production.
        size = 50 if scan else 100
        candidates = {}
        for page in range(1, page_limit * (100 // size) + 1):
            if scan and scan.expired("native-page"):
                return []
            query = urlencode({
                "created": f">={created_since}", "per_page": size, "page": page,
            })
            response = api(f"{REPO}/actions/workflows/{workflow_id}/runs?{query}")
            runs = response["workflow_runs"]
            for run in runs:
                event = run.get("event")
                ident = run.get("id")
                attempt = run.get("run_attempt")
                head = run.get("head_sha")
                ref = run.get("head_branch")
                if (
                    run.get("workflow_id") != workflow_id
                    or str(run.get("path", "")).split("@", 1)[0] != workflow_path
                    or not _repo(run.get("repository"), repo_id)
                    or not _repo(run.get("head_repository"), repo_id)
                    or not _int(ident)
                    or not _int(attempt)
                    or not _sha(head)
                    or not _ref(ref)
                    or run.get("actor", {}).get("login", "").casefold() not in allowed
                    or run.get("triggering_actor", {}).get("login", "").casefold() not in allowed
                ):
                    continue
                if ((event == "push" and route not in NO_PUSH_ROUTES)
                        or (event == "pull_request" and route in PR_ROUTES)):
                    candidates.setdefault((ident, attempt), run)
            if len(runs) < size or response.get("total_count", 0) == page * size:
                break
        else:
            raise RuntimeError("product discovery window exceeds page limit")
        # Filter prior admissions before opening historical PRs. The selected
        # requests still pass the same live merge-parent and tag checks.
        selected = scan.select(repo_id, route, candidates) if scan else candidates.values()
        for run in selected:
            if scan and scan.expired("native-binding"):
                break
            event, ident, attempt = run["event"], run["id"], run["run_attempt"]
            head, ref = run["head_sha"], run["head_branch"]
            if route == "release-source":
                if event != "push" or not RELEASE.fullmatch(ref) or _resolve_tag(api, ref) != head:
                    continue
                record = _request(route, event, f"refs/tags/{ref}", head, head, None, None, ident, attempt)
            elif event == "push" and route not in NO_PUSH_ROUTES:
                record = _request(route, event, f"refs/heads/{ref}", head, head, None, None, ident, attempt)
            elif event == "pull_request" and route in PR_ROUTES:
                binding = _merge(api, run, repo_id)
                if binding is None:
                    continue
                number, pr_head, base, merge = binding
                record = _request(
                    route, event, f"refs/pull/{number}/merge",
                    merge, pr_head, base, number, ident, attempt,
                )
            else:
                continue
            requests[ident, attempt, route] = record
    return list(requests.values())


def manual(
    api: Api,
    workflows: Mapping[str, tuple[int, str]],
    *,
    route: str,
    ref: str,
    run_id: int,
    attempt: int,
    requested_sha: str | None = None,
    packager_sha: str | None = None,
) -> dict:
    """Pin a protected product branch selected by the trusted public entry.

    Caller verifies current controller workflow identity and actor before use.
    Release Source is intentionally restricted to a real product v* tag push.
    """
    if (
        route not in workflows
        or route == "release-source"
        or not _ref(ref)
        or not _int(run_id)
        or not _int(attempt)
    ):
        raise ValueError("unsupported manual request")
    branch = api(f"{REPO}/branches/{quote(ref, safe='')}")
    head = branch.get("commit", {}).get("sha")
    if (
        branch.get("name") != ref
        or branch.get("protected") is not True
        or not _sha(head)
        or (requested_sha is not None and head != requested_sha)
    ):
        raise ValueError("manual request does not select protected branch tip")
    if route == "runtime-windows":
        packager_sha = DEFAULT_PACKAGER if packager_sha is None else packager_sha
        if packager_sha != DEFAULT_PACKAGER:
            raise ValueError("manual request requires approved packager SHA")
    elif packager_sha is not None:
        raise ValueError("unexpected packager SHA")
    return _request(
        route, "workflow_dispatch", f"refs/heads/{ref}", head, head, None, None,
        run_id, attempt, packager_sha,
    )

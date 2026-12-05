"""Read an existing product tag-push identity for Source validation only; never publish."""
import re

from discovery import RELEASE, REPO, _request, _resolve_tag


def release_validation(api, workflow, origin, *, owner_id, product_id):
    """origin is the exact original product Actions run/attempt, not today's controller run."""
    if not isinstance(origin, str) or not re.fullmatch(r"[1-9][0-9]{0,18}/[1-9][0-9]{0,8}", origin):
        raise ValueError("expected original release run/attempt")
    run_id, attempt = map(int, origin.split("/"))
    row = api(f"{REPO}/actions/runs/{run_id}/attempts/{attempt}")
    workflow_id, path = workflow
    tag = row.get("head_branch") or ""
    if not (
        path == ".github/workflows/release-windows.yml" and row.get("path") == path
        and row.get("workflow_id") == workflow_id and row.get("id") == run_id
        and row.get("run_attempt") == attempt and row.get("event") == "push"
        and row.get("status") == "completed" and RELEASE.fullmatch(tag)
        and (row.get("repository") or {}).get("id") == product_id
        and (row.get("head_repository") or {}).get("id") == product_id
        and (row.get("actor") or {}).get("id") == owner_id
        and (row.get("triggering_actor") or {}).get("id") == owner_id
    ):
        raise ValueError("not a trusted historical release push")
    commit = _resolve_tag(api, tag)
    if commit is None or row.get("head_sha") != commit:
        raise ValueError("release tag no longer matches the original commit")
    return _request("release-source", "push", f"refs/tags/{tag}", commit, commit,
                    None, None, run_id, attempt)

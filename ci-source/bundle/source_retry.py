"""Read-only evidence for the protected Source retry; never execute downloaded files."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from controlled_worker import PUBLIC, REPO_ID, RETRY_TAG, ROUTES, SOURCE_RUNNERS, SOURCE_TAG, load, number
from source_receive import _download, _open

ACTIONS = f"https://api.github.com/repos/{PUBLIC}/actions"
RUNS = f"https://github.com/{PUBLIC}/actions/runs"
CHECKOUT = "Check out exact product commit with read-only SSH"
SETUP = "Run actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0"
TEST = "Run exact original Source shard"
UPLOAD = "Upload required shard manifest only"
JOBS = {f"{platform}-{shard}": f"{platform} source ({shard}) / Python 3.10"
        for platform in SOURCE_RUNNERS for shard in ("runtime", "other")}
SUMMARY = "Source shard coverage"
SCOPE = "Select source checks"


class EvidenceError(ValueError):
    """Only these fixed reasons, not bearer URLs or untrusted data, may be printed."""


def check(ok, reason):
    if not ok:
        raise EvidenceError(reason)


def request(e, path):
    return Request(f"{ACTIONS}/{path}", headers={"Authorization": "Bearer " + e["PUB_RUN_READ_TOKEN"],
                                               "Accept": "application/vnd.github+json"})


def read(e, path):
    with _open(request(e, path)) as response:
        return json.load(response)


def by_name(data, field):
    rows = data[field]
    result = {row["name"]: row for row in rows}
    check(data["total_count"] == len(rows) == len(result) == len({number(r["id"]) for r in rows}),
          f"incomplete or duplicate {field}")
    return result


def step(job, name, *expected):
    matches = [s for s in job["steps"] if s["name"] == name]
    check(len(matches) == 1 and matches[0]["status"] == "completed"
          and matches[0]["conclusion"] in (expected or ("success",)), f"unconfirmed step: {name}")
    return matches[0]


def instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def records(e, retry, *, original):
    run_id, tag, sha, key = (
        (retry["worker_id"], SOURCE_TAG, retry["worker_sha"], retry["dispatch_key"]) if original else
        (int(e["GITHUB_RUN_ID"]), RETRY_TAG, e["GITHUB_SHA"], e["RECEIPT_KEY"]))
    path = f"runs/{run_id}"
    # Also check the latest attempt: listing attempt 1 alone would miss a subsequent rerun.
    run = read(e, path)
    workflow = ".github/workflows/" + ROUTES["source"][0]
    check(run["id"] == run_id and run["run_attempt"] == 1 and run["head_branch"] == tag
          and run["head_sha"] == sha and run["repository"]["id"] == run["head_repository"]["id"] == REPO_ID
          and run["event"] == "workflow_dispatch" and run["workflow_id"] == 432245931
          and run["path"] in (workflow, f"{workflow}@refs/tags/{tag}")
          and run["actor"]["id"] == run["triggering_actor"]["id"] == int(e["GITHUB_ACTOR_ID"])
          and run["display_title"] == "emo-ci-candidate-" + key, "Worker identity changed")
    jobs = by_name(read(e, f"{path}/attempts/1/jobs?per_page=100"), "jobs")
    selected = set(retry["reuse"] if original else retry["failed"])
    lanes = set(JOBS) if original else selected
    check(set(jobs) == {"ingress", SCOPE, SUMMARY} | {JOBS[lane] for lane in lanes}
          and all(j["run_id"] == run_id and j["run_attempt"] == 1 and j["head_sha"] == sha
                  for j in jobs.values()), "unexpected Worker Jobs")
    check(jobs["ingress"]["conclusion"] == "success", "ingress not successful")
    step(jobs["ingress"], "Verify broker request and exact product event")
    if original:
        timed_out = any(jobs[JOBS[lane]]["conclusion"] == "timed_out" for lane in retry["failed"])
        check(run["status"] == "completed" and (run["conclusion"] == "failure"
              or timed_out and run["conclusion"] == "timed_out")
              and jobs[SCOPE]["conclusion"] == "success" and jobs[SUMMARY]["conclusion"] == "failure",
              "not a full failed Source run")
        step(jobs[SCOPE], "Run original source selector")
        step(jobs[SCOPE], "Confirm scope-only result", "skipped")
        step(jobs[SUMMARY], "Verify source selection and shard outcomes", "failure")
        step(jobs[SUMMARY], "Verify original partition and test coverage on both platforms", "skipped")
    else:
        check(jobs[SCOPE]["conclusion"] == "skipped", "retry selected a new check scope")

    artifacts = by_name(read(e, f"{path}/artifacts?per_page=100"), "artifacts")
    check(set(artifacts) == {"source-shard-1-" + lane for lane in selected}, "unexpected shard artifacts")
    result = {}
    for lane in lanes:
        job = jobs[JOBS[lane]]
        check(job["status"] == "completed" and job["labels"] == [SOURCE_RUNNERS[lane.split("-")[0]][0]],
              "wrong shard platform or incomplete job")
        step(job, CHECKOUT)
        step(job, SETUP)
        if lane not in selected:
            # The controller checks that the failing step actually reached the test stage.
            check(job["conclusion"] in ("failure", "timed_out"), "retry set differs from failed Jobs")
            if job["conclusion"] == "timed_out":
                step(job, TEST, "failure", "timed_out", "cancelled")
            else:
                step(job, TEST, "failure")
            continue
        check(job["conclusion"] == "success", "shard was not successful")
        step(job, TEST)
        upload = step(job, UPLOAD)
        item = artifacts["source-shard-1-" + lane]
        source = item["workflow_run"]
        check(source["repository_id"] == source["head_repository_id"] == REPO_ID
              and source["id"] == run_id and source["head_sha"] == sha and source["head_branch"] == tag
              and instant(upload["started_at"]) <= instant(item["created_at"]) <= instant(upload["completed_at"]),
              "artifact origin differs from upload")
        check(item["expired"] is False and instant(item["expires_at"]) > datetime.now(timezone.utc)
              and 0 < number(item["size_in_bytes"]) <= 32 * 1024**2
              and re.fullmatch(r"sha256:[a-f0-9]{64}", item["digest"]), "expired or invalid artifact")
        if original:
            check(retry["reuse"][lane] == dict(job_id=job["id"], artifact_id=item["id"], digest=item["digest"]),
                  "original shard receipt changed")
        result[lane] = job, item
    return result, jobs


def verify_original(e, retry):
    _, jobs = records(e, retry, original=True)
    with open(e["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
        out.write("### Retrying failed Source shards only\n")
        for lane in retry["failed"]:
            job = jobs[JOBS[lane]]
            out.write(f"- [{lane} original failure]({RUNS}/{job['run_id']}/job/{job['id']})\n")


def fetch(e, item, archive):
    # The REST call has a public-repository read token. The signed download never does.
    try:
        with _open(request(e, f"artifacts/{item['id']}/zip")):
            raise EvidenceError("missing archive redirect")
    except HTTPError as response:
        check(response.code == 302, "archive unavailable")
        url = response.headers["Location"]
    parts = urlsplit(url)
    check(parts.scheme == "https" and parts.netloc == parts.hostname and parts.query, "invalid archive redirect")
    _download(url, archive, item["digest"].removeprefix("sha256:"), item["size_in_bytes"],
              instant(item["expires_at"]).timestamp())


def restore(e):
    retry = load(e["WORKER_REQUEST"])["retry"]
    old, jobs = records(e, retry, original=True)
    new, _ = records(e, retry, original=False)
    sources = {**old, **new}
    check(set(sources) == set(JOBS) and not old.keys() & new.keys()
          and len({item["id"] for job, item in sources.values()}) == 4, "incomplete or overlapping sources")
    with TemporaryDirectory() as tmp, open(e["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
        out.write("### Source manifest provenance\n\n")
        for lane in sorted(sources):
            job, item = sources[lane]
            print(f"Verifying {lane} archive {item['id']}", flush=True)
            archive = Path(tmp) / f"{lane}.zip"
            fetch(e, item, archive)
            with ZipFile(archive) as bundle:
                check(bundle.namelist() == ["ci-shard.json"]
                      and 0 < bundle.infolist()[0].file_size <= 64 * 1024**2, "unexpected manifest archive")
                # Read only this one member as data, never extract a path from a ZIP.
                payload = bundle.read("ci-shard.json")
                report = json.loads(payload.decode("utf-8"))
                check(type(report["exitstatus"]) is int and report["exitstatus"] == 0
                      and report["shard"] == lane.split("-")[1], "wrong shard result")
                destination = Path("shards") / item["name"]
                destination.mkdir(parents=True)
                (destination / "ci-shard.json").write_bytes(payload)
            rid, jid = job["run_id"], job["id"]
            out.write(f"- {lane}: {'reused' if lane in old else 'rerun'} "
                      f"[run {rid}/1, job {jid}]({RUNS}/{rid}/job/{jid}), "
                      f"artifact {item['id']}, `{item['digest']}`")
            if lane in new:
                original = jobs[JOBS[lane]]
                out.write(f" ([original failure]({RUNS}/{original['run_id']}/job/{original['id']}))")
            out.write("\n")


if __name__ == "__main__":
    try:
        restore(os.environ)
    except EvidenceError as error:
        raise SystemExit(f"Source retry refused: {error}") from None
    except Exception:
        raise SystemExit("Source retry refused: evidence unavailable or archive verification failed") from None

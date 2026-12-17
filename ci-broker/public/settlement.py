"""Read only GitHub evidence for the trusted public CI settlement controller."""

from datetime import datetime
import re
from time import time

REPO = "jsdfhasuh/emo_master_ci"
REPO_ID = 1468905732
ACTIONS = f"/repos/{REPO}/actions"
INGRESS = ("Verify broker request and exact product event",)
CHECKOUT = ("Check out exact product commit with read-only SSH", "Verify exact product checkout")
DIAGNOSTICS = {"a18", "capture", "credit", "sqlite-append", "sqlite-failure", "stop"}
TARGETS = {"windows-package": "emo-master", "runtime-windows": "emo-master-runtime"}
EVENTS = {"push", "pull_request", "workflow_dispatch"}
SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
KEY = re.compile(r"[0-9a-f]{64}")
WORKFLOW = re.compile(r"\.github/workflows/dispatch-[a-z0-9-]+\.yml")
TAG = re.compile(r"ci-worker-[A-Za-z0-9._-]{1,96}")
UNSUCCESSFUL = {"failure", "cancelled", "timed_out", "action_required", "startup_failure",
                "neutral", "skipped", "stale"}


def _id(value):
    return type(value) is int and value > 0


def expected_jobs(route, event):
    """A successful run must actually execute every required job and step."""
    jobs = {"ingress": INGRESS}
    if route == "source":
        jobs["Source shard coverage"] = ("Verify original partition and test coverage on both platforms",)
        for platform in ("linux", "windows"):
            for shard in ("runtime", "other"):
                jobs[f"{platform} source ({shard}) / Python 3.10"] = (
                    CHECKOUT[0], "Run exact original Source shard",
                )
    elif route == "web":
        windows = "windows-web-full" if event == "workflow_dispatch" else "windows-web-auto"
        for job in ("linux-web", windows, "windows-owning-runtime"):
            jobs[job] = CHECKOUT + ("Install reviewed Web recipe loader dependencies",
                                    "Run exact original Web or owning Runtime recipe")
    elif route in DIAGNOSTICS:
        jobs["native"] = CHECKOUT + ("Verify original diagnostic outcome",)
    elif route == "display":
        jobs["native"] = CHECKOUT + ("Install original Display dependencies",
                                     "Run exact original native display contract", "Validate original Display coverage")
    elif route == "release-source":
        jobs["validate"] = (CHECKOUT[0], "Original release validation without publication")
    elif route in TARGETS:
        target = TARGETS[route]
        checks = (("Verify Designer icons", "Validate original frozen startup and workflow contracts")
                  if route == "windows-package" else ("Runtime source regression", "Verify Runtime archive and native cycles"))
        jobs["windows / validate_selection"] = ("Verify exactly one BuildOnly target",)
        jobs[f"windows / windows ({target})"] = (CHECKOUT[0], "Record Runtime build identity",
                                              "Build Windows artifacts", *checks,
                                              "Seal exact target files with reviewed age",
                                              "Upload private package ciphertext")
    else:
        raise ValueError("unsupported settlement route")
    return jobs


def _matches(run, claim):
    path = claim["workflow_path"]
    tag = claim["worker_tag"]
    # GitHub can append the workflow ref to the path.
    return (run.get("id") == claim["worker_id"]
            and run.get("repository", {}).get("id") == REPO_ID
            and run.get("head_repository", {}).get("id") == REPO_ID
            and run.get("workflow_id") == claim["workflow_id"]
            and run.get("path") in (path, f"{path}@refs/tags/{tag}")
            and run.get("event") == "workflow_dispatch"
            and run.get("actor", {}).get("id") == claim["actor_id"]
            and run.get("run_attempt") == claim["worker_attempt"]
            and run.get("head_sha") == claim["worker_sha"]
            and run.get("head_branch") == tag
            and run.get("display_title") == "emo-ci-candidate-" + claim["dispatch_key"])


def _package(api, claim):
    """Check expected ciphertext only, without loading any public artifact bytes."""
    rid, attempt = claim["worker_id"], claim["worker_attempt"]
    name = f"windows-v2-{TARGETS[claim['route']]}-{rid}-{attempt}"
    listing = api(f"{ACTIONS}/runs/{rid}/artifacts?name={name}&per_page=2")
    artifacts = listing["artifacts"]
    if listing["total_count"] != 1 or len(artifacts) != 1 or not _id(artifacts[0].get("id")):
        return False
    aid = artifacts[0]["id"]
    item = artifacts[0]
    origin = item.get("workflow_run", {})
    return (item.get("id") == aid and item.get("name") == name and item.get("expired") is False
            and _id(item.get("size_in_bytes")) and DIGEST.fullmatch(item.get("digest") or "") is not None
            and origin.get("id") == rid and origin.get("head_sha") == claim["worker_sha"]
            and origin.get("repository_id") == origin.get("head_repository_id") == REPO_ID)


def assess(api, claim):
    """Return pending, failure, or success for one trusted immutable dispatch claim.

    The controller persists the exact Worker ID before calling this function. Its
    canonical dispatch key binds the target SHA; GitHub's run head SHA is the
    Worker revision, not the product. This helper performs no writes.
    """
    rid, attempt = claim["worker_id"], claim["worker_attempt"]
    route, event = claim["route"], claim["event"]
    package = route in TARGETS
    if (not all(_id(claim[key]) for key in ("worker_id", "worker_attempt", "workflow_id", "actor_id"))
            or event not in EVENTS
            or not SHA.fullmatch(claim["target_sha"])
            or not SHA.fullmatch(claim["worker_sha"])
            or not KEY.fullmatch(claim["dispatch_key"])
            or not TAG.fullmatch(claim["worker_tag"])
            or not WORKFLOW.fullmatch(claim["workflow_path"])
            or (package and not SHA.fullmatch(claim["packager_sha"]))):
        raise ValueError("invalid settlement claim")
    expected = expected_jobs(route, event)
    scoped = route == "source" and claim["worker_tag"] in (
        "ci-worker-public-core-v2", "ci-worker-public-source-v3")
    if scoped:
        expected["Select source checks"] = ("Run original source selector",)
        expected["Source shard coverage"] += ("Verify source selection and shard outcomes",)

    def result(state, reason):
        return {"state": state, "reason": reason, "run_id": rid, "attempt": attempt}

    run = api(f"{ACTIONS}/runs/{rid}/attempts/{attempt}")
    if not _matches(run, claim):
        return result("pending", "worker_identity_unconfirmed")
    if run.get("status") != "completed":
        return result("pending", "worker_not_completed")
    conclusion = run.get("conclusion")
    if conclusion in UNSUCCESSFUL:
        return result("failure", f"worker_{conclusion}")
    if conclusion != "success":
        return result("pending", "worker_result_unconfirmed")

    response = api(f"{ACTIONS}/runs/{rid}/attempts/{attempt}/jobs?per_page=100")
    rows = response["jobs"]
    if response["total_count"] != len(rows) or (not scoped and len(rows) != len(expected)):
        return result("pending", "worker_jobs_unconfirmed")
    if any(not _id(job.get("id")) or job.get("run_id") != rid or job.get("run_attempt") != attempt
           or job.get("head_sha") != claim["worker_sha"] or job.get("status") != "completed" for job in rows):
        return result("pending", "worker_jobs_unconfirmed")
    jobs = {job["name"]: job for job in rows}
    if len({job["id"] for job in rows}) != len(rows) or len(jobs) != len(rows):
        return result("failure", "worker_job_set_mismatch")
    if scoped:
        selector = jobs.get("Select source checks", {})
        scope_only = [step for step in selector.get("steps", [])
                      if step.get("name") == "Confirm scope-only result"]
        if len(scope_only) != 1:
            return result("failure", "worker_scope_step_mismatch")
        if scope_only[0].get("conclusion") == "success":
            base_jobs = {"ingress", "Select source checks", "Source shard coverage"}
            skipped = set(jobs) - base_jobs
            # The pinned v3 matrix may be skipped before its job name is expanded.
            unexpanded = "${{ matrix.platform }} source (${{ matrix.shard }}) / Python 3.10"
            single_skip = skipped == {"source"} or (
                claim["worker_tag"] == "ci-worker-public-source-v3"
                and skipped == {unexpanded} and jobs[unexpanded].get("steps") == [])
            if not (single_skip or skipped == set(expected) - base_jobs) or any(
                    jobs[name].get("conclusion") != "skipped" for name in skipped):
                return result("failure", "worker_scope_shards_mismatch")
            expected = {name: expected[name] for name in base_jobs}
            expected["Select source checks"] += ("Confirm scope-only result",)
            expected["Source shard coverage"] = ("Verify source selection and shard outcomes",)
            jobs = {name: job for name, job in jobs.items() if name in base_jobs}
        elif scope_only[0].get("conclusion") != "skipped":
            return result("failure", "worker_scope_step_not_successful")
    if set(jobs) != set(expected):
        return result("failure", "worker_job_set_mismatch")
    for name, steps in expected.items():
        job = jobs[name]
        if job.get("conclusion") != "success":
            return result("failure", "required_job_not_successful")
        for step_name in steps:
            matches = [step for step in job.get("steps", []) if step.get("name") == step_name]
            if len(matches) != 1 or matches[0].get("conclusion") != "success":
                return result("failure", "required_step_not_successful")

    if package:
        pinned = claim["packager_sha"]
        path = f"jsdfhasuh/python_build_scripts/.github/workflows/windows-package-mainline-v2.yml@{pinned}"
        refs = run.get("referenced_workflows") or []
        if len(refs) != 1 or refs[0].get("sha") != pinned or refs[0].get("path") != path:
            return result("failure", "packager_pin_mismatch")
        if not _package(api, claim):
            return result("pending", "package_ciphertext_unconfirmed")
        return result("success", "build_and_ciphertext_metadata_verified")
    if scoped and claim["worker_tag"] == "ci-worker-public-source-v3" and scope_only[0].get("conclusion") == "skipped":
        return result("success", "full_source_verified")
    return result("success", "required_jobs_and_steps_verified")


# A retry has its own evidence contract. A failed v3 run is not a successful
# assess(), even if one of its sibling jobs produced a reusable manifest.
LANES = {f"{platform}-{shard}": f"{platform} source ({shard}) / Python 3.10"
         for platform in ("linux", "windows") for shard in ("runtime", "other")}
SUMMARY = "Source shard coverage"
SCOPE = "Select source checks"
OUTCOMES = "Verify source selection and shard outcomes"
COVERAGE = "Verify original partition and test coverage on both platforms"
PROVENANCE = "Verify retry shard manifest provenance and archive digests"
PYTHON = "Run actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0"
CONTROL = "Run actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
TEST = "Run exact original Source shard"
UPLOAD = "Upload required shard manifest only"


class RetryRefused(ValueError):
    """Fixed reasons only. Never render remote logs, wire data or URLs."""


def require(ok, reason):
    if not ok:
        raise RetryRefused(reason)


def _step(job, name, *allowed):
    steps = [s for s in job["steps"] if s["name"] == name]
    require(len(steps) == 1 and steps[0]["status"] == "completed"
            and steps[0]["conclusion"] in (allowed or ("success",)), "unverified step: " + name)
    return steps[0]


def _index(page, field):
    rows = page[field]
    by_name = {row["name"]: row for row in rows}
    require(page["total_count"] == len(rows) == len(by_name) == len({r["id"] for r in rows})
            and all(_id(r["id"]) for r in rows), "incomplete or duplicate " + field)
    return by_name


def _instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _lines(log, step):
    # GitHub records step boundaries with second resolution; do not accept
    # markers from another step, script echoes, or a caller-supplied excerpt.
    start, end = _instant(step["started_at"]), _instant(step["completed_at"]) + 1
    for row in log.splitlines():
        stamp, _, line = row.partition("Z ")
        if re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d+", stamp) and start <= _instant(stamp+"Z") < end:
            yield line


def _shard(job, lane, claim, item, log):
    windows = lane.startswith("windows-")
    require(job["labels"] == ["windows-latest" if windows else "ubuntu-latest"], "unexpected Source runner")
    for name in (CONTROL, CHECKOUT[0], PYTHON):
        _step(job, name)
    timed = job["conclusion"] == "timed_out"
    failed = job["conclusion"] != "success"
    require(not failed or job["conclusion"] in ("failure", "timed_out"), "not a test failure")
    status = ("failure", "cancelled", "timed_out") if timed else ("failure",) if failed else ("success",)
    step = _step(job, TEST, *status)
    test = list(_lines(log, step))
    markers = [line for line in test if line.startswith(("checked_product_sha=", "source_stage="))]
    stages = ["dependencies"] + (["display", "verify-display"] if windows else []) + ["source"]
    require(markers == ["checked_product_sha=" + claim["target_sha"]] + ["source_stage=" + s for s in stages],
            "checkout, install, display or Source stage unconfirmed")
    if failed:
        tail = test[test.index("source_stage=source")+1:]
        selected = any(re.search(r"collected \d+ items?.* / [1-9]\d* selected", line) for line in tail)
        failure = any(re.match(r"^=+ [1-9]\d* failed(?:,| in )", line) for line in tail)
        require(selected and (timed or failure), "no selected test failure or test-stage timeout")
        if not timed or any(s["name"] == UPLOAD for s in job["steps"]):
            _step(job, UPLOAD, "skipped")
        return None
    upload = _step(job, UPLOAD)
    require(item is not None and item["expired"] is False
            and _instant(item["expires_at"]) > time() and _id(item["size_in_bytes"])
            and DIGEST.fullmatch(item["digest"]), "missing, expired or invalid manifest")
    origin = item["workflow_run"]
    require(origin["id"] == claim["worker_id"] and origin["head_sha"] == claim["worker_sha"]
            and origin["head_branch"] == claim["worker_tag"]
            and origin["repository_id"] == origin["head_repository_id"] == REPO_ID
            and _instant(upload["started_at"]) <= _instant(item["created_at"]) <= _instant(upload["completed_at"]),
            "manifest origin mismatch")
    # Actions artifact metadata has no job_id. Require the exact upload's
    # finalized ID and digest as well as the authenticated run-scoped listing.
    report = [line for line in _lines(log, upload)
              if line.startswith("SHA256 digest of uploaded artifact is ")
              or line.startswith("Artifact source-shard-") and " successfully finalized. Artifact ID " in line]
    require(report == ["SHA256 digest of uploaded artifact is " + item["digest"][7:],
                       f"Artifact {item['name']} successfully finalized. Artifact ID {item['id']}"],
            "manifest upload receipt mismatch")
    return dict(job_id=job["id"], artifact_id=item["id"], digest=item["digest"])


def source_evidence(api, claim, read_log, *, retry=None, full_success=False):
    """Read both latest identity and attempt-specific Jobs. No product or artifact bytes."""
    rid = claim["worker_id"]
    root = f"{ACTIONS}/runs/{rid}"
    run = api(root)
    require(_matches(run, claim) and run["triggering_actor"]["id"] == claim["actor_id"]
            and run["status"] == "completed" and run["run_attempt"] == 1, "Worker identity or attempt changed")
    jobs = _index(api(root + "/attempts/1/jobs?per_page=100"), "jobs")
    lanes = sorted(LANES) if retry is None else retry["failed"]
    require(set(jobs) == {"ingress", SCOPE, SUMMARY} | {LANES[k] for k in lanes}
            and all(j["run_id"] == rid and j["run_attempt"] == 1 and j["status"] == "completed"
                    and j["head_sha"] == claim["worker_sha"] for j in jobs.values()), "unexpected Worker Jobs")
    ingress, scope, summary = jobs["ingress"], jobs[SCOPE], jobs[SUMMARY]
    require(ingress["conclusion"] == "success", "ingress failed")
    _step(ingress, INGRESS[0])
    if full_success:
        require(retry is None and run["conclusion"] == scope["conclusion"] == summary["conclusion"] == "success",
                "not an original full success")
        _step(scope, "Confirm scope-only result", "skipped")
        _step(summary, OUTCOMES)
        _step(summary, COVERAGE)
    elif retry is None:
        timed = any(jobs[LANES[k]]["conclusion"] == "timed_out" for k in lanes)
        require((run["conclusion"] == "failure" or timed and run["conclusion"] == "timed_out")
                and scope["conclusion"] == "success" and summary["conclusion"] == "failure",
                "not a failed full Source run")
        for name in ("Check out product selector and original tests", "Fetch native push base for multi-commit comparison",
                     "Run original source selection tests", "Run original source selector"):
            _step(scope, name)
        _step(scope, "Confirm scope-only result", "skipped")
        _step(summary, COVERAGE, "skipped")
        gate = _step(summary, OUTCOMES, "failure")
        reasons = [line for line in _lines(read_log(summary["id"]), gate)
                   if line.startswith(("  SCOPE:", "  FULL:", "  SHARDS:"))]
        require(reasons == ["  SCOPE: success", "  FULL: true", "  SHARDS: failure"],
                "coverage not blocked solely by shard failure")
    else:
        require(run["conclusion"] == summary["conclusion"] == "success" and scope["conclusion"] == "skipped",
                "retry or coverage failed")
        for key in (OUTCOMES, CONTROL, PROVENANCE, COVERAGE):
            _step(summary, key)
    inventory = _index(api(root + "/artifacts?per_page=100"), "artifacts")
    sources = {}
    for lane in lanes:
        job = jobs[LANES[lane]]
        record = _shard(job, lane, claim, inventory.get("source-shard-1-" + lane), read_log(job["id"]))
        if record is not None:
            sources[lane] = record
    require(set(inventory) == {"source-shard-1-" + k for k in sources}, "unexpected manifest set")
    if full_success:
        require(set(sources) == set(LANES), "original four shards not verified")
        return sources
    if retry is None:
        require(0 < len(sources) < 4, "need one to three failed test shards")
        return dict(worker_id=rid, worker_attempt=1, worker_sha=claim["worker_sha"],
                    dispatch_key=claim["dispatch_key"], failed=sorted(set(LANES)-sources.keys()), reuse=sources)
    combined = {**retry["reuse"], **sources}
    require(set(sources) == set(lanes) and set(combined) == set(LANES)
            and all(len({v[key] for v in combined.values()}) == 4 for key in ("job_id", "artifact_id")),
            "missing or repeated coverage input")
    return combined

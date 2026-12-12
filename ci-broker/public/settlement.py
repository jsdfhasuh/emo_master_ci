"""Read only GitHub evidence for the trusted public CI settlement controller."""

import re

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
            if not (skipped == {"source"} or skipped == set(expected) - base_jobs) or any(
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


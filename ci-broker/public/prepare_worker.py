"""Provision the shared Worker ref on the protected public controller, not on a product runner."""
import os

from github_broker_transport import PUBLIC, Rejected, need, sha
from owner_preflight import exact_rules
from web_workflow_identity import WEB_SDK114_TAG

TAG = "ci-worker-public-control-v1"
RULE = "emo-ci-public-control-worker-v1"
VARIABLE = "EMO_CI_PUBLIC_CONTROL_WORKER_SHA"
CORE_TAG = "ci-worker-public-core-v2"
CORE_RULE = "emo-ci-public-core-worker-v2"
CORE_VARIABLE = "EMO_CI_PUBLIC_CORE_WORKER_SHA"
SOURCE_TAG = "ci-worker-public-source-v3"
SOURCE_RULE = "emo-ci-public-source-worker-v3"
SOURCE_VARIABLE = "EMO_CI_PUBLIC_SOURCE_WORKER_SHA"
WEB_SDK114_RULE = "emo-ci-public-web-sdk114-worker-v1"
WEB_SDK114_VARIABLE = "EMO_CI_PUBLIC_WEB_SDK114_WORKER_SHA"
WEB_SDK114_PAUSED = "EMO_CI_PUBLIC_WEB_SDK114_PAUSED"
ENV = "emo-product-source-readonly"
C = "/repos/" + PUBLIC

RETRY_TAG = "ci-worker-public-source-retry-v1"
RETRY_RULE = "emo-ci-public-source-retry-worker-v1"
RETRY_VARIABLE = "EMO_CI_PUBLIC_SOURCE_RETRY_WORKER_SHA"
RETRY_PAUSED = "EMO_CI_SOURCE_RETRY_PAUSED"
SOURCE_REVISION = "aa8b91626d50ffe0ed8bfad8d8eab60c9d67d2d8"

# Reviewed v3 -> retry-v1 pair. No version inference from tag prefixes.
# The execution and coverage scripts are byte-identical; changes to ingress,
# dispatch matrix and archive handling require a new explicit review.
RETRY_BLOBS = {
    "scripts/run_product_source_v2.py": "e0efb58422d680464ad3a8851a071f8dec7b5ed2",
    "scripts/ci_shard_summary.py": "90a300b327dc536ed7d319a1c951346e9cc48fa4",
    ".github/workflows/dispatch-source-candidate.yml": "72e0a6ffc5855c30a098468c922aa6b543269e17",
    "ci-source/bundle/controlled_worker.py": "824b0bc54348991eb8a2c49cf7167e4ddd582530",
    "ci-source/bundle/source_retry.py": "b90253e4549f80d497006498c0d985ba691a7d70",
}


def reviewed_retry(get, pin):
    for path, blob in RETRY_BLOBS.items():
        need(get(f"{C}/contents/{path}?ref={sha(pin)}")["sha"] == blob, "unreviewed retry Worker bytes")


def retry_pin(gh, get, *, admitting):
    """Disable new admissions independently of the immutable reconciliation path."""
    if admitting:
        need(_optional(get, C + "/actions/variables/" + RETRY_PAUSED) is None, "Source retry paused")
    rows = get(C + "/rulesets?includes_parents=true&per_page=100")
    need(0 < len(rows) < 100, "incomplete retry rule inventory")
    policies = get(f"{C}/environments/{ENV}/deployment-branch-policies?per_page=100")
    need(policies["total_count"] == len(policies["branch_policies"]), "incomplete SSH policy inventory")
    for tag, rule, variable in ((SOURCE_TAG, SOURCE_RULE, SOURCE_VARIABLE), (RETRY_TAG, RETRY_RULE, RETRY_VARIABLE)):
        # exact_rules verifies full rule details; only fetch details for the two named policies.
        candidates = [row for row in rows if row["name"] == rule]
        need(len(candidates) == 1, "missing or ambiguous retry policy")
        exact_rules(lambda path: candidates if "rulesets?" in path else get(path),
                    PUBLIC, "tag", "refs/tags/" + tag, {"update", "deletion"})
        pin = sha(get(C + "/actions/variables/" + variable)["value"])
        need(gh.worker_tag(tag) == pin and any(p["type"] == "tag" and p["name"] == tag
                                                for p in policies["branch_policies"]), "Worker not admitted")
        if tag == SOURCE_TAG:
            need(pin == SOURCE_REVISION, "unreviewed original Worker")
    reviewed_retry(get, pin)
    return pin


def _optional(get, path):
    try:
        return get(path)
    except Rejected as exc:
        if str(exc) != "read HTTP 404":
            raise
        return None


def need_web_sdk114_admission(get):
    # Never disable the pin or SSH permissions of previously admitted work.
    need(_optional(get, C + "/actions/variables/" + WEB_SDK114_PAUSED) is None,
         "Web SDK 1.14 admissions paused")


def prepare(gh, get, *, focus=False, core=False, source=False, retry=False, web_sdk114=False):
    """Called only after controller.preflight, for owner workflow_dispatch on protected main."""
    need(os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch", "manual prepare only")
    need(os.environ["GITHUB_ACTOR_ID"] == "49879362"
         and os.environ["GITHUB_TRIGGERING_ACTOR"] == os.environ["GITHUB_ACTOR"],
         "prepare needs the original owner")
    pin = sha(os.environ["GITHUB_SHA"])
    main = get(C + "/branches/main")
    need(main["protected"] is True and main["commit"]["sha"] == pin, "prepare only current protected main")
    tag_name = "ci-worker-qt-focus-v3" if focus else CORE_TAG if core else TAG
    rule_name = "emo-ci-windows-qt-focus-v3" if focus else CORE_RULE if core else RULE
    variable = CORE_VARIABLE if core else VARIABLE
    if source:
        need(not focus and not core, "ambiguous Worker version")
        tag_name, rule_name, variable = SOURCE_TAG, SOURCE_RULE, SOURCE_VARIABLE
    if retry:
        need(not focus and not core and not source and os.environ["GITHUB_RUN_ATTEMPT"] == "1",
             "invalid retry deployment")
        need(gh.worker_tag(SOURCE_TAG) == SOURCE_REVISION, "unreviewed Source predecessor")
        reviewed_retry(get, pin)
        tag_name, rule_name, variable = RETRY_TAG, RETRY_RULE, RETRY_VARIABLE
    if web_sdk114:
        need(not any((focus, core, source, retry)) and os.environ["GITHUB_RUN_ATTEMPT"] == "1",
             "invalid Web SDK 1.14 deployment")
        tag_name, rule_name, variable = WEB_SDK114_TAG, WEB_SDK114_RULE, WEB_SDK114_VARIABLE
    ref = "refs/tags/" + tag_name
    ref_url = C + "/git/ref/tags/" + tag_name
    variable_url = C + "/actions/variables/" + variable
    env_url = C + "/environments/" + ENV
    policy_url = env_url + "/deployment-branch-policies"
    need(get(env_url)["deployment_branch_policy"] == {
        "protected_branches": False, "custom_branch_policies": True}, "SSH Environment must already exist and restrict refs")
    tag = _optional(get, ref_url)
    var = None if focus else _optional(get, variable_url)
    need(tag is None or (tag["object"]["sha"] == pin and tag["object"]["type"] == "commit"), "existing tag differs")
    need(var is None or (var["name"] == variable and var["value"] == pin), "existing Worker SHA differs")
    rules = get(C + "/rulesets?includes_parents=true&per_page=100")
    need(isinstance(rules, list) and len(rules) < 100, "incomplete ruleset inventory")
    existing = [r for r in rules if r["name"] == rule_name]
    need(len(existing) <= 1, "ambiguous tag ruleset")
    if not existing:
        print("prepare: create exact tag ruleset", flush=True)
        gh._request("POST", C + "/rulesets", {
            "name": rule_name, "target": "tag", "enforcement": "active", "bypass_actors": [],
            "conditions": {"ref_name": {"include": [ref], "exclude": []}},
            "rules": [{"type": "update"}, {"type": "deletion"}]}, expected=201)
    exact_rules(get, PUBLIC, "tag", ref, {"update", "deletion"})
    if tag is None:
        print("prepare: create fixed tag", flush=True)
        gh._request("POST", C + "/git/refs", {"ref": ref, "sha": pin}, expected=201)
    need(gh.worker_tag(tag_name) == pin, "fixed Worker tag readback differs")

    def admitted():
        data = get(policy_url + "?per_page=100")
        policies = data["branch_policies"]
        need(data["total_count"] == len(policies), "incomplete SSH Environment policy list")
        return any(p["name"] == tag_name and p["type"] == "tag" for p in policies)

    was_admitted = admitted()
    if not was_admitted:
        print("prepare: admit exact tag to SSH Environment", flush=True)
        gh._request("POST", policy_url, {"name": tag_name, "type": "tag"}, expected=200)
    need(admitted(), "SSH Environment tag policy readback differs")
    if focus:
        print(f"protected Windows focus tag ready: {tag_name} {pin}", flush=True)
        return not was_admitted
    if var is None:
        print("prepare: set Worker SHA", flush=True)
        gh._request("POST", C + "/actions/variables", {"name": variable, "value": pin}, expected=201)
    need(get(variable_url)["value"] == pin, "Worker SHA readback differs")
    print(f"public Worker prepared: {tag_name} {pin}; no product changes")
    return var is None

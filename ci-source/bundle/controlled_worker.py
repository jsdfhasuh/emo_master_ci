"""Source acquisition for trusted dispatch only. No product code or private GitHub token."""
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import sys
import time
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent))
from git_snapshot import cleanup_source_stage
from source_receive import MailboxUnavailable, receive_from_mailbox, _NoRedirect

PUBLIC = "jsdfhasuh/emo_master_ci"
REPO_ID = 1468905732
BROKER_ID = 1235125559
PRODUCT_ID = 1343796337
SOURCE_TAG = "ci-worker-public-source-v3"
WEB_SDK114_TAG = "ci-worker-public-web-sdk114-v1"
RETRY_TAG = "ci-worker-public-source-retry-v1"
SOURCE_RUNNERS = {"linux": ("ubuntu-latest", 65), "windows": ("windows-latest", 95)}
ROUTES = {"source": ("dispatch-source-candidate.yml", frozenset(
    f"{osname}-{shard}" for osname in ("linux", "windows") for shard in ("runtime", "other"))),
    "windows-package": ("dispatch-windows-package-candidate.yml", {"designer-validation"}),
    "runtime-windows": ("dispatch-runtime-windows-candidate.yml", {"runtime-buildonly"})}


LEGACY_PACKAGER = "e0204fe6fe83b0f31818d88e4f296c70e230d172"
NATIVE_PACKAGER = "91766f6d18ca9a333f64cf1c6030202457ec4a8a"
NATIVE_BUILD_ROUTES = {"windows-package", "runtime-windows", "release-source"}
DIAGNOSTIC_ROUTES = ("capture", "a18", "stop", "sqlite-failure", "sqlite-append", "credit")

ROUTES.update({
    "web": ("dispatch-web-candidate.yml", {"linux-web", "windows-web", "windows-owning-runtime"}),
    "display": ("dispatch-display-candidate.yml", {"display"}),
    "release-source": ("dispatch-release-source-candidate.yml", {"release-source"}),
    **{r: (f"dispatch-{r}.yml", {r}) for r in
       DIAGNOSTIC_ROUTES},
})


def require(ok):
    if not ok:
        raise ValueError("invalid controlled source binding")


def digest(s, n):
    require(type(s) is str and re.fullmatch(r"[0-9a-f]{%d}" % n, s) and s != "0"*n)
    return s


def number(x):
    require(type(x) is int and 0 < x < 2**63)
    return x


def load(raw):
    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs))
        return result
    require(type(raw) is str and raw.isascii() and 0 < len(raw) <= 4096)
    return json.loads(raw, object_pairs_hook=unique)


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"))


def source_matrix(obj):
    lanes = obj["retry"]["failed"] if "retry" in obj else ROUTES["source"][1]
    return {"include": [
        dict(platform=platform, shard=shard, os=runner, job_timeout=minutes)
        for shard in ("runtime", "other")
        for platform, (runner, minutes) in SOURCE_RUNNERS.items()
        if f"{platform}-{shard}" in lanes
    ]}


def check_retry(obj, e, workflow, path, actor):
    original = dict(obj)
    retry = original.pop("retry")
    require(obj["source_event"] == "push" and obj["source_attempt"] == 1
            and obj["scope_ref"] == "refs/heads/main" and digest(obj["scope_before"], 40) != obj["head"])
    require(set(retry) == {"worker_id", "worker_attempt", "worker_sha", "dispatch_key", "failed", "reuse"}
            and number(retry["worker_attempt"]) == 1 and number(retry["worker_id"]) != int(e["GITHUB_RUN_ID"])
            and digest(retry["worker_sha"], 40) == e["PREVIOUS_SOURCE_SHA"])
    # The v3 title binds the precise original product request, not just a Worker revision.
    prior = [workflow, path, SOURCE_TAG, retry["worker_sha"], actor, canonical(original)]
    require(digest(retry["dispatch_key"], 64) == hashlib.sha256(canonical(prior).encode("ascii")).hexdigest())
    failed, reuse = retry["failed"], retry["reuse"]
    lanes = ROUTES["source"][1]
    require(isinstance(reuse, dict) and 0 < len(reuse) < len(lanes)
            and set(reuse) < lanes and failed == sorted(lanes - set(reuse)))
    for item in reuse.values():
        require(set(item) == {"job_id", "artifact_id", "digest"}
                and re.fullmatch(r"sha256:[a-f0-9]{64}", item["digest"]))
    for field in ("job_id", "artifact_id"):
        require(len({number(row[field]) for row in reuse.values()}) == len(reuse))


def delivery(raw, lanes):
    data = load(raw)
    require(isinstance(data, dict) and set(data) == {"broker_run", "broker_attempt", "slots"})
    number(data["broker_run"])
    number(data["broker_attempt"])
    slots = data["slots"]
    require(isinstance(slots, dict) and set(slots) == set(lanes))
    for slot in slots.values():
        require(isinstance(slot, dict) and set(slot) == {"comment", "commitment"})
        number(slot["comment"])
        digest(slot["commitment"], 64)
    for field in ("comment", "commitment"):
        require(len({s[field] for s in slots.values()}) == len(slots))
    return data


def admit(e, run, *, ssh=False):
    route = e["WORKER_ROUTE"]
    path = ".github/workflows/" + ROUTES[route][0]
    if ssh:
        require(route in {"source", "display", "web", *DIAGNOSTIC_ROUTES, *NATIVE_BUILD_ROUTES} and e["SOURCE_DELIVERY"] == "")
    else:
        delivery(e["SOURCE_DELIVERY"], ROUTES[route][1])
    tag, sha = e["GITHUB_REF_NAME"], digest(e["ACTUAL_WORKFLOW_SHA"], 40)
    actor = number(int(e["BROKER_ACTOR_ID"]))
    require(e["GITHUB_REPOSITORY_ID"] == str(REPO_ID) and e["GITHUB_ACTOR_ID"] == str(actor)
            and e["GITHUB_EVENT_NAME"] == "workflow_dispatch" and e["GITHUB_RUN_ATTEMPT"] == "1"
            and re.fullmatch(r"ci-worker-[A-Za-z0-9._-]{1,96}", tag)
            and e["GITHUB_REF"] == f"refs/tags/{tag}" and sha == e["PINNED_WORKER_SHA"] == e["GITHUB_SHA"]
            and e["GITHUB_WORKFLOW_REF"] == f"{PUBLIC}/{path}@refs/tags/{tag}")
    workflow = number(run["workflow_id"])
    require(run["id"] == number(int(e["GITHUB_RUN_ID"])) and run["run_attempt"] == 1 and run["head_sha"] == sha
            and run["head_branch"] == tag and run["path"] == path and run["actor"]["id"] == actor
            and run["repository"]["id"] == REPO_ID and run["event"] == "workflow_dispatch"
            and run["display_title"] == "emo-ci-candidate-" + e["RECEIPT_KEY"])
    wire = e["WORKER_REQUEST"]
    obj = load(wire)
    fields = {"schema","source_run","source_attempt","artifact_id","artifact_digest","head","base","execution","pr","route"}
    extras = {"runtime-windows": {"source_ref", "packager_ref"}, "web": {"source_event"},
              "release-source": {"release_ref"}}
    require(isinstance(obj, dict) and type(obj.get("schema")) is int and obj.get("route") == route)
    schema = obj["schema"]
    if tag in (SOURCE_TAG, RETRY_TAG):
        require(ssh and schema == 2 and route == "source")
    if tag == WEB_SDK114_TAG:
        require(ssh and schema == 2 and route == "web")
    if schema == 1:
        require(set(obj) == fields | extras.get(route, set()))
        number(obj["artifact_id"])
        require(re.fullmatch(r"sha256:[a-f0-9]{64}", obj["artifact_digest"]))
    else:
        # A public control job authorizes the real GitHub event directly;
        # there is no product-side Action runner or synthetic receipt artifact.
        require(ssh and schema == 2)
        direct = fields - {"artifact_id", "artifact_digest"} | {"source_repository", "source_event"}
        scope = {"scope_ref", "scope_before"} if route == "source" and tag in (
            "ci-worker-public-core-v2", SOURCE_TAG, RETRY_TAG) else set()
        if tag == RETRY_TAG:
            scope.add("retry")
        require(set(obj) == direct | extras.get(route, set()) | scope)
        if scope:
            require(isinstance(obj["scope_ref"], str) and len(obj["scope_ref"]) <= 260)
            require(obj["scope_before"] is None or
                    (obj["source_event"] == "push" and re.fullmatch(r"[a-f0-9]{40}", obj["scope_before"])))
        require(type(obj["source_repository"]) is int and
                obj["source_repository"] == (REPO_ID if obj["source_event"] == "workflow_dispatch" else PRODUCT_ID))
        require((obj["source_event"] == "push" and obj["pr"] is None) if route == "release-source"
                else (obj["source_event"] == "workflow_dispatch") if route == "runtime-windows"
                else True)
    if route == "web" or schema == 2:
        require(obj["source_event"] in ("push", "pull_request", "workflow_dispatch")
                and (obj["source_event"] == "pull_request") == (obj["pr"] is not None))
    if route == "release-source":
        require(obj["pr"] is None and type(obj["release_ref"]) is str
                and len(obj["release_ref"]) <= 200 and re.fullmatch(
                    r"refs/tags/v[0-9]+(?:\.[0-9]+){1,3}(?:[-.][A-Za-z0-9._-]+)?", obj["release_ref"]))
    for field in ("source_run", "source_attempt"):
        number(obj[field])
    digest(obj["head"],40)
    execution = digest(obj["execution"],40)
    if obj["pr"] is not None:
        require(route != "runtime-windows" and not (ssh and route in {"display", *DIAGNOSTIC_ROUTES}))
        number(obj["pr"]); digest(obj["base"],40)
    else:
        require(obj["base"] is None and (route == "runtime-windows" or obj["head"] == execution))
    if route == "runtime-windows":
        ref = obj["source_ref"]
        require(obj["packager_ref"] == (NATIVE_PACKAGER if ssh else LEGACY_PACKAGER))
        require(type(ref) is str and 0 < len(ref) <= 200)
        if re.fullmatch(r"[0-9a-f]{40}", ref):
            require(ref == execution)
        elif ref != "main":
            # The private broker independently resolves an allowed ref to execution.
            require(re.fullmatch(r"refs/(?:heads|tags)/[A-Za-z0-9][A-Za-z0-9_./-]*", ref)
                    and ".." not in ref and "//" not in ref and not ref.endswith((".", "/", ".lock")))
    require(wire == canonical(obj))
    expected_key = hashlib.sha256(canonical([workflow,path,tag,sha,actor,wire]).encode("ascii")).hexdigest()
    require(hmac.compare_digest(digest(e["RECEIPT_KEY"],64),expected_key))
    if tag == RETRY_TAG:
        check_retry(obj, e, workflow, path, actor)
    return execution


def read_run(e):
    run_id = number(int(e["GITHUB_RUN_ID"]))
    request = urllib.request.Request(f"https://api.github.com/repos/{PUBLIC}/actions/runs/{run_id}",
               headers={"Authorization": "Bearer "+e["PUB_RUN_READ_TOKEN"], "Accept":"application/vnd.github+json"})
    with urllib.request.build_opener(_NoRedirect()).open(request,timeout=20) as response:
        raw=response.read(2**20+1)
    require(len(raw)<=2**20)
    return json.loads(raw)


def main(cmd, e):
    if cmd in ("admit", "admit-ssh"):
        sha = admit(e, read_run(e), ssh=cmd == "admit-ssh")
        obj = load(e["WORKER_REQUEST"])
        if e["GITHUB_REF_NAME"] == RETRY_TAG:
            from source_retry import verify_original
            verify_original(e, obj["retry"])
        with open(e["GITHUB_OUTPUT"], "a", encoding="ascii") as out:
            tag = obj.get("release_ref", "").removeprefix("refs/tags/")
            event = obj.get("source_event", "")
            out.write(f"execution_sha={sha}\nrelease_tag={tag}\nsource_event={event}\n")
            if obj["route"] == "source":
                out.write(f"source_matrix={canonical(source_matrix(obj))}\n")
        return
    if cmd == "cleanup-product":
        workspace = Path(e["GITHUB_WORKSPACE"]).resolve()
        checkout = workspace/"product"
        if os.path.lexists(checkout):
            require(checkout.is_dir() and not checkout.is_symlink() and checkout.resolve() == checkout)
            stage = Path(tempfile.mkdtemp(prefix=".controlled-cleanup-", dir=workspace))
            checkout.rename(stage/"checkout")
            cleanup_source_stage(stage)
        return
    lane = e["SOURCE_LANE"]
    lanes = next(lanes for _,lanes in ROUTES.values() if lane in lanes)
    data = delivery(e["SOURCE_DELIVERY"], lanes)
    slot = data["slots"][lane]
    root = Path(e["RUNNER_TEMP"]).resolve()/"controlled-source-recipient"
    key = root/"recipient.key"
    if cmd == "cleanup":
        if root.exists():
            cleanup_source_stage(root)
        return
    if cmd == "key":
        root.mkdir(mode=0o700)
        subprocess.run(["openssl","req","-x509","-newkey","rsa:3072","-nodes","-days","1",
            "-subj","/CN=controlled-source","-keyout",str(key),"-out",str(root/"recipient.pem")],
            stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=60,check=True)
        with open(e["GITHUB_OUTPUT"],"a",encoding="ascii") as out:
            out.write(f"artifact=source-recipient-{lane}-{slot['commitment']}\n")
        return
    require(cmd == "receive")
    expected = {"origin_repository": BROKER_ID, "origin_run": data["broker_run"],
        "origin_attempt":data["broker_attempt"],"worker_repository":REPO_ID,
        "worker_run":number(int(e["GITHUB_RUN_ID"])),"worker_attempt":number(int(e["GITHUB_RUN_ATTEMPT"])),
        "source_sha":digest(e["EXECUTION_SHA"],40),"worker_sha":digest(e["GITHUB_SHA"],40)}
    until = time.monotonic()+600
    while True:
        try:
            receive_from_mailbox(owner="jsdfhasuh",repo="emo_master_ci",comment_id=slot["comment"],
                issue=number(int(e["SOURCE_MAILBOX_ISSUE"])),author=number(int(e["BROKER_ACTOR_ID"])),
                request=slot["commitment"], private_key=key, expected=expected, allowed_hosts=None,
                destination=Path(e["GITHUB_WORKSPACE"]).resolve()/"product", read_token=e["MAILBOX_TOKEN"],
                broker_redirect=True, recipient_certificate=root/"recipient.pem")
            break
        except MailboxUnavailable:
            if time.monotonic() >= until: raise
            time.sleep(5)
    key.unlink()


if __name__ == "__main__":
    try:
        main(sys.argv[1], os.environ)
    except Exception:
        raise SystemExit("controlled_source=refused") from None


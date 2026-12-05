"""Control-only GitHub Actions job. Never check out or invoke the product."""
import ast
from dataclasses import asdict, replace
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
from secrets import token_hex
import sys
from time import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
HELPERS = HERE.parents[1] / "broker-helpers" / "ci-broker" / "native"
sys.path.insert(0, str(HELPERS))
sys.path.insert(0, str(HELPERS / "core"))

from broker_tick import tick
from discovery import discover, manual
from dispatch_once import ApprovedRequest, DispatchClaims, match_run, reconcile_run, send_once
from durable_claims import Ledger, bind_key
from github_broker_transport import (
    GitHub, IDS, LEDGER, PRIVATE, PRODUCT, PUBLIC, Rejected, Refused,
    StatusWriter, ident, need, sha,
)
from github_state_store import StateStore
from native_journal import Admission, JournalStore, path as journal_path
from owner_preflight import exact_rules
from prepare_worker import prepare
from release_event import release_validation
from product_queue import clear, locators, marker, signal
from route_contexts import SUFFIX, context_for, matches
from settlement import assess
from terminal_policy import Generation, Observation
from trusted_route import Bound

OWNER = 49879362
PACKAGE_WORKFLOW_REVISIONS = {
    True: "fa4d9a282ee6170ee7c60579c6777cdb4f51a9b8",
    False: "9b936f8f6cc3b25e2fce69fd4c56da8ff7142b20",
}
WORKFLOW = ".github/workflows/public-ci-control.yml"
WEB_RETRY_CONTEXT = "emo-ci-shadow/web-ssh-retry"
UNFINISHED = ("web", "capture", "a18", "stop", "sqlite-failure")
P = f"/repos/{PRODUCT}"
C = f"/repos/{PUBLIC}"
S = f"/repos/{PRIVATE}"
# Reviewed existing GitHub workflow identities. Product Actions supply
# trigger-filtered metadata only and do not supply code or receipts here.
ROUTES = {
    "source": (".github/workflows/ci.yml", "dispatch-source-candidate.yml", 432245931),
    "web": (".github/workflows/web-panel-ci.yml", "dispatch-web-candidate.yml", 432298181),
    "display": (".github/workflows/display-session-contract.yml", "dispatch-display-candidate.yml", 432298180),
    "windows-package": (".github/workflows/validate-windows-package.yml", "dispatch-windows-package-candidate.yml", 432967877),
    "runtime-windows": (".github/workflows/runtime-windows.yml", "dispatch-runtime-windows-candidate.yml", 432967876),
    "release-source": (".github/workflows/release-windows.yml", "dispatch-release-source-candidate.yml", 432967875),
    "a18": (".github/workflows/runtime-a18-diagnostics.yml", "dispatch-a18.yml", 432306530),
    "capture": (".github/workflows/runtime-capture-diagnostics.yml", "dispatch-capture.yml", 432306531),
    "stop": (".github/workflows/runtime-stop-diagnostics.yml", "dispatch-stop.yml", 432306546),
    "sqlite-failure": (".github/workflows/runtime-sqlite-failure-diagnostics.yml", "dispatch-sqlite-failure.yml", 432306541),
    "sqlite-append": (".github/workflows/runtime-sqlite-append-controls.yml", "dispatch-sqlite-append.yml", 432306540),
    "credit": (".github/workflows/runtime-credit-diagnostics.yml", "dispatch-credit.yml", 432306535),
}
PATHS = {item[0]: route for route, item in ROUTES.items()}


def public_since(api, route):
    name = "EMO_CI_EXECUTOR_" + SUFFIX[route].upper().replace("-", "_")
    try:
        row = api(P + "/actions/variables/" + name)
    except Rejected as exc:
        if str(exc) == "read HTTP 404":
            return None
        raise
    need(row["name"] == name, "executor variable mismatch")
    if row["value"] != "public":
        return None
    return datetime.fromisoformat(row["updated_at"].replace("Z", "+00:00")).astimezone(timezone.utc)


def canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def anchor():
    # Read only the literal existing anchor from the separately pinned helpers.
    tree = ast.parse((HELPERS / "product_entry.py").read_text())
    vals = [ast.literal_eval(node.value) for node in tree.body
            if isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "ANCHOR" for t in node.targets)]
    need(len(vals) == 1, "existing ledger anchor unavailable")
    return sha(vals[0])


class DirectRequest(ApprovedRequest):
    def identifier(self):
        obj = json.loads(self.wire)
        need(obj.get("schema") == 2 and self.wire == canonical(obj) and len(self.wire) <= 4096,
             "direct request differs")
        need(obj["route"] in ROUTES and obj["source_repository"] in (IDS[PUBLIC], IDS[PRODUCT]),
             "unapproved route or repository")
        pathinfo = ROUTES[obj["route"]]
        need(self.workflow == pathinfo[2] and self.path == ".github/workflows/" + pathinfo[1]
             and self.actor == OWNER and self.tag == "ci-worker-public-control-v1", "unapproved runner")
        sha(self.worker_sha)
        sha(obj["head"])
        sha(obj["execution"])
        ident(obj["source_run"])
        ident(obj["source_attempt"])
        return sha256(json.dumps([self.workflow, self.path, self.tag, self.worker_sha,
                       self.actor, self.wire], ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()


class Admissions(JournalStore):
    """Read old receipts unchanged; event-native admissions use the same CAS."""
    @staticmethod
    def _encode(key, entry):
        if not isinstance(entry.request, DirectRequest):
            return JournalStore._encode(key, entry)
        b, r = entry.bound, entry.request
        obj = json.loads(r.wire)
        need(journal_path(key) == journal_path((IDS[PRODUCT], b.run, b.attempt, b.route))
             and (b.run, b.attempt, b.route, b.head, b.base, b.execute, b.pr, b.event) ==
             tuple(obj[k] for k in ("source_run", "source_attempt", "route", "head", "base",
                                    "execution", "pr", "source_event"))
             and b.check == b.execute and b.worker_sha == r.worker_sha
             and b.worker_ref == "refs/tags/" + r.tag and b.worker_workflow == r.workflow
             and len(b.contexts) == 1 and matches(b.route, b.contexts[0]), "unbound admission")
        data = {"version": 1, "digest": r.identifier(), "value": asdict(entry)}
        return (canonical(data) + "\n").encode("ascii")

    @staticmethod
    def _decode(key, raw):
        data = json.loads(raw)
        v = data["value"]
        if json.loads(v["request"]["wire"]).get("schema") != 2:
            return JournalStore._decode(key, raw)
        fields = dict(v["bound"])
        fields["contexts"] = tuple(fields["contexts"])
        fields["inputs"] = tuple(map(tuple, fields["inputs"]))
        entry = Admission(Bound(**fields), DirectRequest(**v["request"]), v["admitted_at"], v["deadline"])
        need(Admissions._encode(key, entry) == raw, "unreadable direct admission")
        return entry


def preflight(gh):
    api = lambda path: gh._request("GET", path)
    event = os.environ["GITHUB_EVENT_NAME"]
    ref = os.environ["GITHUB_REF"]
    rev = sha(os.environ["GITHUB_SHA"])
    run_id = ident(int(os.environ["GITHUB_RUN_ID"]))
    run_attempt = ident(int(os.environ["GITHUB_RUN_ATTEMPT"]))
    need(event in {"schedule", "workflow_run", "workflow_dispatch"} and ref == "refs/heads/main"
         and os.environ["GITHUB_REF_PROTECTED"] == "true", "control job is not protected main")
    run = api(f"{C}/actions/runs/{run_id}/attempts/{run_attempt}")
    need(run["repository"]["id"] == IDS[PUBLIC] and run["head_sha"] == rev
         and run["event"] == event and run["path"] == WORKFLOW
         and run["head_branch"] == "main" and run["run_attempt"] == run_attempt,
         "unexpected control job identity")
    need(event != "workflow_dispatch" or run["actor"]["id"] == OWNER, "manual entry not owner")
    need(api("/user")["id"] == OWNER, "wrong existing control token")
    for repo, private in ((P, True), (C, False), (S, True)):
        row = api(repo)
        need(row["private"] is private and row["owner"]["id"] == OWNER and not row["archived"],
             "repository boundary changed")
    env = api(C + "/environments/emo-ci-control")
    rules = api(C + "/environments/emo-ci-control/deployment-branch-policies")
    need(env["deployment_branch_policy"] == {"custom_branch_policies": True, "protected_branches": False}
         and [(item["name"], item["type"]) for item in rules["branch_policies"]] == [("main", "branch")],
         "control secret must be main-only")
    need(api(C + "/branches/main")["protected"] is True, "public main not protected")
    ledger = api(S + "/branches/" + LEDGER)
    need(ledger["protected"] is True, "existing ledger not protected")
    gh._contexts = frozenset(context_for(route, public=public) for route in ROUTES for public in (False, True)) | {WEB_RETRY_CONTEXT}
    gh._writer_id = OWNER
    gh._authorized = True
    return api


def public_claim(entry, worker_id):
    b, r = entry.bound, entry.request
    return dict(route=b.route, target_sha=b.execute, worker_id=worker_id, worker_attempt=1,
                worker_sha=r.worker_sha, worker_tag=r.tag, workflow_id=r.workflow,
                workflow_path=r.path, dispatch_key=r.identifier(), actor_id=r.actor,
                event=b.event, packager_sha=("83a92c270d7c613809097d354f37feba2a57ae4b" if r.tag == "ci-worker-public-control-v1"
                    else PACKAGE_WORKFLOW_REVISIONS[r.tag.endswith("-ssh-v1")]))


def live_origin(api, run, attempt):
    for repo in (P, C):
        try:
            row = api(f"{repo}/actions/runs/{run}/attempts/{attempt}")
        except Rejected as exc:
            if str(exc) == "read HTTP 404":
                continue
            raise
        if repo == C and row["path"] != WORKFLOW:
            return None
        return row
    return None


def web_retry_context(writer, previous, current, origin, request, report):
    """Record one reviewed native Web rerun without replacing the prior failure."""
    if (origin == 47506843601 and current.worker_run == 47506932470
            and current.check_sha == current.execution_sha == "42dfd497cd38049fc2bbdfcffad87c47f05473db"
            and current.context == context_for("web", public=False)
            and isinstance(request, DirectRequest)
            and request.worker_sha == "3d05fe0ab658a9bf20a4d3602619281c31acc661"
            and report["state"] == "success"
            and previous.phase == "sealed" and previous.owner is None
            and previous.generation.worker_run == 47482619898
            and previous.decision and previous.decision[0] == "failure"
            and writer.read(previous.generation, previous.decision) == "exact"):
        return WEB_RETRY_CONTEXT
    return None


def settle_existing(gh, api, store, journal, *, wanted=None):
    for origin, attempt in locators(gh):
        try:
            native = live_origin(api, origin, attempt)
            if native is None:
                continue
            routes = ((PATHS.get(native["path"]),) if native["repository"]["id"] == IDS[PRODUCT]
                      else ROUTES)
            for route in routes:
                if route is None:
                    continue
                _, entry = journal.read((IDS[PRODUCT], origin, attempt, route))
                if not entry:
                    continue
                b, request = entry.bound, entry.request
                claims = DispatchClaims(store, b.check, b.execute)
                key = request.identifier()
                _, dispatch = store.read(claims.slot(key))
                if not dispatch or not claims.held(key):
                    continue
                worker = dispatch.generation.worker_run
                if not worker:
                    # Read-only recovery of an already-held dispatch, never a new POST.
                    worker = reconcile_run(gh, claims, request)
                if not worker or wanted is not None and worker != wanted:
                    continue
                report = assess(api, public_claim(entry, worker))
                if report["state"] not in ("success", "failure"):
                    print(f"existing origin={origin}/{attempt}: waiting or unverifiable")
                    continue
                if not (len(b.contexts) == 1 and matches(route, b.contexts[0]) and
                        (isinstance(request, DirectRequest) or b.contexts == (context_for(route, public=False),))):
                    continue  # Historical schema-1 admissions never gain formal write permission.
                generation = Generation(key, b.check, b.execute, b.contexts[0], 1, worker, 1)
                gkey = bind_key(generation)
                ledger = Ledger(store)
                _, old = store.read(gkey)
                if old is None:
                    ledger.install(generation)
                elif old.generation != generation:
                    context = web_retry_context(StatusWriter(gh, origin), old, generation, origin, request, report)
                    if context is None:
                        continue  # Never replace another generation in a migration sweep.
                    generation = replace(generation, context=context)
                    gkey = bind_key(generation)
                    _, recovered = store.read(gkey)
                    if recovered is None:
                        ledger.install(generation)
                    elif recovered.generation != generation:
                        continue
                result = tick(ledger, StatusWriter(gh, origin), gkey, generation,
                              Observation(generation, report["state"], report["state"], native_jobs=True),
                              now=int(time()), deadline=entry.deadline)
                _, final = store.read(gkey)
                if (result == "sealed" and final.generation == generation
                    and StatusWriter(gh, origin).read(generation, final.decision) == "exact"):
                    print(f"existing origin={origin}/{attempt} worker={worker}: {final.decision[0]} read back")
                    clear(gh, marker(origin, attempt))
        except (Refused, KeyError, ValueError, RuntimeError) as exc:
            print(f"existing origin={origin}/{attempt}: kept ({type(exc).__name__})")


def dispatch_direct(gh, api, store, journal, item, *, public):
    route = item["route"]
    tag = "ci-worker-public-control-v1"
    # Deployment supplies one reviewed immutable ref. Missing admission fails
    # before the ledger or product is touched.
    pin = sha(api(C + "/actions/variables/EMO_CI_PUBLIC_CONTROL_WORKER_SHA")["value"])
    exact_rules(api, PUBLIC, "tag", "refs/tags/" + tag, {"update", "deletion"})
    need(gh.worker_tag(tag) == pin, "reviewed native Worker not admitted")
    source_policy = api(C + "/environments/emo-product-source-readonly/deployment-branch-policies")
    need(any(p["type"] == "tag" and p["name"] == tag for p in source_policy["branch_policies"]),
         "reviewed Worker tag is not in the read-only checkout Environment")
    _, filename, workflow_id = ROUTES[route]
    path = ".github/workflows/" + filename
    gh.read_workflow(workflow_id, path)
    origin = item["product_origin_id"]
    attempt = item["product_origin_attempt"]
    event = item["event"]
    opts = {}
    if route == "runtime-windows":
        opts = {"source_ref": item["target_sha"], "packager_ref": item["packager_sha"]}
    if route == "release-source":
        opts = {"release_ref": item["ref"]}
    wire = canonical(dict(schema=2, source_repository=IDS[PUBLIC if event == "workflow_dispatch" else PRODUCT],
                          source_run=origin, source_attempt=attempt, source_event=event,
                          head=item["head_sha"], base=item["base_sha"], execution=item["target_sha"],
                          pr=item["pr_number"], route=route, **opts))
    req = DirectRequest(workflow_id, path, tag, pin, OWNER, wire)
    b = Bound(route=route, run=origin, attempt=attempt, event=event, ref=item["ref"],
              head=item["head_sha"], base=item["base_sha"],
              merge=item["target_sha"] if event == "pull_request" else None, pr=item["pr_number"],
              check=item["target_sha"], execute=item["target_sha"], worker_repository=IDS[PUBLIC],
              worker_workflow=workflow_id, worker_sha=pin, worker_ref="refs/tags/" + tag,
              contexts=(context_for(route, public=public),),
              inputs=tuple(sorted(opts.items())) if route == "runtime-windows" else (),
              packager_sha=item["packager_sha"])
    slot = IDS[PRODUCT], origin, attempt, route
    rev, old = journal.read(slot)
    if old is not None:
        need(old.request == req and old.bound == b, "event already bound to another version")
    else:
        started = int(time())
        signal(gh, marker(origin, attempt))
        need(journal.cas(slot, rev, Admission(b, req, started, started + 86400), token_hex(24)),
             "admission not confirmed")
    claims = DispatchClaims(store, b.check, b.execute)
    if claims.held(req.identifier()):
        return
    worker = send_once(gh, claims, req)
    if worker is not None:
        print(f"origin={origin}/{attempt} worker={worker}: dispatched once")


def main():
    gh = GitHub(os.environ["EMO_CI_TOKEN"])
    api = preflight(gh)
    event = os.environ["GITHUB_EVENT_NAME"]
    payload = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    if event == "workflow_dispatch" and payload.get("inputs", {}).get("operation") == "prepare":
        request_batch = payload["inputs"].get("route", "")
        if request_batch == "qt-focus":
            need(os.environ["GITHUB_RUN_ATTEMPT"] == "1", "do not retry a focus dispatch")
            if prepare(gh, api, focus=True):
                result = gh._request("POST", C + "/actions/workflows/capture-v2-focused.yml/dispatches", {
                    "ref": "ci-worker-qt-focus-v1", "inputs": {}, "return_run_details": True,
                }, expected=200)
                print(f"queued Windows focus: {ident(result['workflow_run_id'])}", flush=True)
            return
        need(request_batch in {"", "remaining"}, "unsupported prepare input")
        if request_batch:
            need(os.environ["GITHUB_RUN_ATTEMPT"] == "1", "do not retry a batch")
            need(all(public_since(api, route) is None for route in UNFINISHED), "batch requires shadow routes")
        created = prepare(gh, api)
        if request_batch:
            need(created, "batch only starts when first admitting the shared Worker")
            failures = []
            routes = [(route, "main") for route in UNFINISHED]
            if release_origin := payload["inputs"].get("release_origin"):
                if public_since(api, "release-source") is None:
                    routes.append(("release-source", release_origin))
                else:
                    failures.append("release-source")
            for route, product_ref in routes:
                try:
                    result = gh._request("POST", C + "/actions/workflows/public-ci-control.yml/dispatches", {
                        "ref": "main", "inputs": {"operation": "dispatch", "route": route, "product_ref": product_ref},
                        "return_run_details": True,
                    }, expected=200)
                    print(f"queued shadow {route}: {ident(result['workflow_run_id'])}", flush=True)
                except (Refused, KeyError, ValueError, RuntimeError) as exc:
                    print(f"queue result not confirmed for {route}: {type(exc).__name__}", flush=True)
                    failures.append(route)
            need(not failures, "one or more dispatch results not confirmed; inspect runs before retrying")
        return
    store, journal = StateStore(gh, anchor()), Admissions(gh, anchor())
    if event == "workflow_run":
        trigger = payload.get("workflow_run", {})
        allowed = {r[2] for r in ROUTES.values()}
        need(trigger.get("workflow_id") in allowed and trigger.get("repository", {}).get("id") == IDS[PUBLIC],
             "unrelated upstream completion")
        settle_existing(gh, api, store, journal, wanted=ident(trigger["id"]))
        return
    settle_existing(gh, api, store, journal)
    choices = payload.get("inputs", {})
    operation = choices.get("operation") if event == "workflow_dispatch" else "discover"
    if operation == "settle":
        return
    need(operation in {"dispatch", "discover"}, "unknown operation")
    requested = [choices.get("route")] if operation == "dispatch" else ROUTES
    need(all(route in ROUTES for route in requested), "unknown route")
    switched = {route: public_since(api, route) for route in requested}
    if operation == "discover" and not any(switched.values()):
        return
    since = None
    if operation == "discover":
        try:
            value = api(C + "/actions/variables/EMO_CI_PUBLIC_CONTROL_SINCE")["value"]
        except Rejected as exc:
            if str(exc) == "read HTTP 404":
                return
            raise
        since = datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    catalog = {}
    for route, cutover in switched.items():
        if operation == "discover" and cutover is None:
            continue
        path = ROUTES[route][0]
        meta = api(P + "/actions/workflows/" + path.split("/")[-1])
        need(meta["path"] == path, "product workflow path changed")
        catalog[route] = ident(meta["id"]), path
    if operation == "dispatch":
        route = choices["route"]
        if route == "release-source":
            need(switched[route] is None, "historical Release Source validation is shadow only")
            requests = [release_validation(api, catalog[route], choices["product_ref"],
                                           owner_id=OWNER, product_id=IDS[PRODUCT])]
        else:
            requests = [manual(api, catalog, route=route, ref=choices["product_ref"],
                               run_id=int(os.environ["GITHUB_RUN_ID"]), attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]))]
    else:
        requests = []
        for route, workflow in catalog.items():
            lower = max(since, switched[route]).isoformat().replace("+00:00", "Z")
            requests.extend(discover(api, {route: workflow}, created_since=lower, actors=("jsdfhasuh",)))
    for item in requests:
        try:
            route = item["route"]
            current = public_since(api, route)
            if current != switched[route]:
                continue  # Changed during scan: no new dispatch.
            dispatch_direct(gh, api, store, journal, item, public=current is not None)
        except (Refused, KeyError, ValueError, RuntimeError) as exc:
            print(f"origin={item['product_origin_id']}/{item['product_origin_attempt']}: kept ({type(exc).__name__})")


if __name__ == "__main__":
    try:
        main()
    except (Refused, KeyError, ValueError, RuntimeError) as exc:
        raise SystemExit(f"public_ci_control=refused ({type(exc).__name__})") from None

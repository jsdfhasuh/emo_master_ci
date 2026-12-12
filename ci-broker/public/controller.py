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
sys.path.insert(0, str(HERE.parents[1] / "scripts"))
HELPERS = HERE.parents[1] / "broker-helpers" / "ci-broker" / "native"
sys.path.insert(0, str(HELPERS))
sys.path.insert(0, str(HELPERS / "core"))

from broker_tick import DefiniteRejection, tick
from discovery import _merge, discover, manual
from dispatch_diagnostics import source_refusal
from dispatch_once import ApprovedRequest, DispatchClaims, match_run, reconcile_run, send_once
from durable_claims import Ledger, State, bind_key
from github_broker_transport import (
    GitHub, IDS, LEDGER, PRIVATE, PRODUCT, PUBLIC, Rejected, Refused,
    StatusWriter, ident, need, sha,
)
from github_state_store import StateStore
from native_journal import Admission, JournalStore, path as journal_path
from owner_preflight import exact_rules
from prepare_worker import CORE_TAG, CORE_VARIABLE, SOURCE_TAG, SOURCE_VARIABLE, TAG, VARIABLE, prepare
from release_event import release_validation
from product_queue import clear, locators, marker, signal
from native_source_scope import push_before
from route_contexts import SUFFIX, context_for, matches
from settlement import assess
from terminal_policy import Generation, Observation, terminal
from trusted_route import Bound

OWNER = 49879362
PACKAGE_WORKFLOW_REVISIONS = {
    True: "fa4d9a282ee6170ee7c60579c6777cdb4f51a9b8",
    False: "9b936f8f6cc3b25e2fce69fd4c56da8ff7142b20",
}
WORKFLOW = ".github/workflows/public-ci-control.yml"
SOURCE_TITLE_BLOB = "bc82a86886d12ff58af01435f755170f4882cd3f"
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
AUTO_ROUTES = ("source", "web", "windows-package")
MANUAL_ROUTES = {route: (path, workflow_id) for route, (path, _, workflow_id) in ROUTES.items()
                 if route not in {"display", "release-source"}}


def route_since(api, route):
    name = "EMO_CI_EXECUTOR_" + SUFFIX[route].upper().replace("-", "_")
    try:
        row = api(P + "/actions/variables/" + name)
    except Rejected as exc:
        if str(exc) == "read HTTP 404":
            return None
        raise
    need(row["name"] == name, "executor variable mismatch")
    mode = row["value"]
    if mode not in ("shadow", "public") or (mode == "shadow" and route not in AUTO_ROUTES):
        return None
    since = datetime.fromisoformat(row["updated_at"].replace("Z", "+00:00")).astimezone(timezone.utc)
    return mode, since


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
             and self.actor == OWNER and (self.tag == TAG
                  or (self.tag == CORE_TAG and obj["route"] in {"source", "web"})
                  or (self.tag == SOURCE_TAG and obj["route"] == "source")),
             "unapproved runner")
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
             and (b.check == b.execute or (b.route == "windows-package"
                  and b.event == "pull_request" and b.check == b.merge and b.execute == b.head))
             and b.worker_sha == r.worker_sha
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
    gh._contexts = frozenset(context_for(route, public=public) for route in ROUTES for public in (False, True))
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


def prior_source(journal, b, request):
    if request.tag != SOURCE_TAG or b.route != "source" or b.event != "pull_request" or b.attempt == 1:
        return None
    # Attempt 2 may be the first admitted attempt if discovery missed attempt 1.
    need(b.attempt == 2, "unsupported Source successor")
    return journal.read((IDS[PRODUCT], b.run, 1, "source"))[1]


def predecessor(gh, api, store, first, b, request):
    """Only the same trusted PR's second native attempt can supersede a v2 failure."""
    native = gh.read_run(PRODUCT, b.run)
    need(b.attempt == 2 and b.contexts == ("emo-ci/source",) and b.check == b.execute == b.merge
         and native["id"] == b.run and native["run_attempt"] == b.attempt
         and native["event"] == b.event and native["path"] == ROUTES["source"][0]
         and native["workflow_id"] == api(P + "/actions/workflows/ci.yml")["id"]
         and native["repository"]["id"] == native["head_repository"]["id"] == IDS[PRODUCT]
         and native["actor"]["id"] == native["triggering_actor"]["id"] == OWNER
         and native["status"] == "completed" and native["conclusion"] == "skipped"
         and _merge(api, native, IDS[PRODUCT]) == (b.pr, b.head, b.base, b.merge),
         "not the current public Source PR rerun")
    need(first and isinstance(first.request, DirectRequest) and first.request.tag == CORE_TAG
         and replace(first.bound, attempt=2, worker_ref=b.worker_ref, worker_sha=b.worker_sha) == b
         and dict(json.loads(first.request.wire), source_attempt=2) == json.loads(request.wire)
         and gh.worker_tag(CORE_TAG) == first.bound.worker_sha == api(C + "/actions/variables/" + CORE_VARIABLE)["value"]
         and gh.worker_tag(SOURCE_TAG) == b.worker_sha == api(C + "/actions/variables/" + SOURCE_VARIABLE)["value"],
         "not the same reviewed Source admission")
    digest = first.request.identifier()
    dispatch = DispatchClaims(store, b.check, b.execute)
    slot = dispatch.slot(digest)
    _, claim = store.read(slot)
    need(claim and dispatch.held(digest), "no prior Source dispatch")
    previous = Generation(digest, b.check, b.execute, b.contexts[0], 1, ident(claim.generation.worker_run), 1)
    need(claim.generation == replace(previous, context=slot[1]), "wrong prior Source worker")
    return previous


def exact_failure(writer, previous, state):
    return (state and state.generation == previous and state.tries > 0 and state.owner is None and state.phase == "sealed"
            and state.decision == ("failure", "verified_failure")
            and writer.read(previous, state.decision) == "exact")


def advance_source(gh, api, store, first, entry, observation, revision, state):
    """Start a separate receipt only after all four new shards and coverage succeeded."""
    generation = observation.generation
    desired = terminal(generation, generation, observation, now=int(time()), deadline=entry.deadline)
    if desired != ("success", "verified") or not state or state.owner is not None:
        return False
    previous = predecessor(gh, api, store, first, entry.bound, entry.request)
    writer = StatusWriter(gh, entry.bound.run)
    key = bind_key(generation)
    if generation.worker_run == previous.worker_run:
        return False
    if state.generation == previous:
        if not exact_failure(writer, previous, state):
            return False
        # Replace this exact sealed revision only. The journal and old receipts remain intact.
        if not store.cas(key, revision, State(generation), token_hex(24)):
            return False
    elif state.generation != generation:
        return False
    elif state.phase == "uncertain":
        # A late, independently authenticated terminal may be sealed, never resent.
        return state.decision == desired and writer.read(generation, desired) == "exact"
    elif state.phase not in ("idle", "sealed"):
        return False
    guard = Ledger(store).acquire(key)
    if guard is None:
        return False
    with guard:
        current = guard.snapshot()
        if current.generation != generation or current.decision not in (None, desired):
            return False
        if current.phase not in ("idle", "sealed"):
            return False
        if current.tries and current.decision == desired and writer.read(generation, desired) in ("exact", "own_pending"):
            return True
        if current.phase != "idle" or current.tries or writer.read(previous, ("failure",)) != "exact":
            return False
        if current.decision is None:
            guard.freeze(desired)
        guard.claim()
        # Never classify a foreign terminal as absent or pending. The normal tick
        # still requires an authenticated, independently read-back new receipt.
        try:
            writer.post(generation, ("pending",))
        except DefiniteRejection:
            guard.release_claim()
            return False
        if writer.read(generation, desired) != "own_pending":
            guard.uncertain()
            return False
        guard.release_claim()
    return True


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
                rerun = prior_source(journal, b, request)
                generation = Generation(key, b.check, b.execute, b.contexts[0], 2 if rerun else 1, worker, 1)
                observation = Observation(generation, report["state"], report["state"], native_jobs=True)
                gkey = bind_key(generation)
                ledger = Ledger(store)
                rev, old = store.read(gkey)
                if rerun:
                    if report["reason"] != "full_source_verified" or not advance_source(
                            gh, api, store, rerun, entry, observation, rev, old):
                        continue
                elif old is None:
                    ledger.install(generation)
                elif old.generation != generation:
                    continue  # Never replace another generation in a migration sweep.
                result = tick(ledger, StatusWriter(gh, origin), gkey, generation, observation,
                              now=int(time()), deadline=entry.deadline)
                _, final = store.read(gkey)
                if (result == "sealed" and final.generation == generation
                    and StatusWriter(gh, origin).read(generation, final.decision) == "exact"):
                    print(f"existing origin={origin}/{attempt} worker={worker}: {final.decision[0]} read back")
                    clear(gh, marker(origin, attempt))
        except (Refused, KeyError, ValueError, RuntimeError) as exc:
            print(f"existing origin={origin}/{attempt}: kept ({type(exc).__name__})")


def fresh_worker(api, route):
    # A pin is created last, after admission. Never migrate a recorded request.
    versions = []
    if route == "source":
        versions.append((SOURCE_TAG, SOURCE_VARIABLE))
    if route in {"source", "web"}:
        versions.append((CORE_TAG, CORE_VARIABLE))
    for tag, variable in versions:
        try:
            api(C + "/actions/variables/" + variable)
        except Rejected as exc:
            if str(exc) != "read HTTP 404":
                raise
        else:
            return tag
    return TAG


def dispatch_direct(gh, api, store, journal, item, *, public):
    route = item["route"]
    origin = item["product_origin_id"]
    attempt = item["product_origin_attempt"]
    slot = IDS[PRODUCT], origin, attempt, route
    rev, old = journal.read(slot)
    tag = old.request.tag if old is not None else fresh_worker(api, route)
    variable = {SOURCE_TAG: SOURCE_VARIABLE, CORE_TAG: CORE_VARIABLE, TAG: VARIABLE}[tag]
    # Deployment supplies one reviewed immutable ref. Missing admission fails
    # before the ledger or product is touched.
    pin = sha(api(C + "/actions/variables/" + variable)["value"])
    exact_rules(api, PUBLIC, "tag", "refs/tags/" + tag, {"update", "deletion"})
    need(gh.worker_tag(tag) == pin, "reviewed native Worker not admitted")
    source_policy = api(C + "/environments/emo-product-source-readonly/deployment-branch-policies")
    need(any(p["type"] == "tag" and p["name"] == tag for p in source_policy["branch_policies"]),
         "reviewed Worker tag is not in the read-only checkout Environment")
    _, filename, workflow_id = ROUTES[route]
    path = ".github/workflows/" + filename
    gh.read_workflow(workflow_id, path)
    event = item["event"]
    target = item["target_sha"]
    designer_pr = route == "windows-package" and event == "pull_request"
    execution = item["head_sha"] if designer_pr else target
    opts = {}
    if route == "source" and tag in (CORE_TAG, SOURCE_TAG):
        before = None
        if old is not None:
            before = json.loads(old.request.wire).get("scope_before")
        elif event == "push" and item["ref"] in ("refs/heads/main", "refs/heads/agent/runtime-workflow-architecture-v1"):
            try:
                row = api(P + "/contents/.github/workflows/ci.yml?ref=" + sha(target))
            except Rejected as exc:
                if str(exc) != "read HTTP 404":
                    raise
            else:
                run = api(f"{P}/actions/runs/{origin}/attempts/{attempt}")
                before = push_before(run, reviewed_title_contract=row.get("sha") == SOURCE_TITLE_BLOB)
        opts = {"scope_ref": item["ref"], "scope_before": before}
    if route == "runtime-windows":
        opts = {"source_ref": item["target_sha"], "packager_ref": item["packager_sha"]}
    if route == "release-source":
        opts = {"release_ref": item["ref"]}
    wire = canonical(dict(schema=2, source_repository=IDS[PUBLIC if event == "workflow_dispatch" else PRODUCT],
                          source_run=origin, source_attempt=attempt, source_event=event,
                          head=item["head_sha"], base=item["base_sha"], execution=execution,
                          pr=item["pr_number"], route=route, **opts))
    req = DirectRequest(workflow_id, path, tag, pin, OWNER, wire)
    b = Bound(route=route, run=origin, attempt=attempt, event=event, ref=item["ref"],
              head=item["head_sha"], base=item["base_sha"],
              merge=item["target_sha"] if event == "pull_request" else None, pr=item["pr_number"],
              check=target, execute=execution, worker_repository=IDS[PUBLIC],
              worker_workflow=workflow_id, worker_sha=pin, worker_ref="refs/tags/" + tag,
              contexts=(context_for(route, public=public),),
              inputs=tuple(sorted(opts.items())) if route == "runtime-windows" else (),
              packager_sha=item["packager_sha"])
    if old is not None:
        # Keep already-admitted Designer PRs bound to their original request.
        if designer_pr and old.bound.execute == target:
            legacy_wire = canonical(dict(json.loads(req.wire), execution=target))
            req, b = replace(req, wire=legacy_wire), replace(b, execute=target)
        need(old.request == req and old.bound == b, "event already bound to another version")
    claims = DispatchClaims(store, b.check, b.execute)
    if old is not None and claims.held(req.identifier()):
        return
    first = prior_source(journal, b, req)
    if first:
        previous = predecessor(gh, api, store, first, b, req)
        _, state = store.read(bind_key(previous))
        need(exact_failure(StatusWriter(gh, origin), previous, state), "prior Source not a sealed failure")
    elif tag == SOURCE_TAG and event == "pull_request" and attempt > 1:
        probe = Generation(req.identifier(), b.check, b.execute, b.contexts[0], 1, None, None)
        _, state = store.read(bind_key(probe))
        need(state is None and StatusWriter(gh, origin).read(probe, ("success",)) == "absent",
             "unverified earlier Source status")
    if old is None:
        started = int(time())
        signal(gh, marker(origin, attempt))
        need(journal.cas(slot, rev, Admission(b, req, started, started + 86400), token_hex(24)),
             "admission not confirmed")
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
            product_main = api(P + "/branches/main")
            need(product_main["protected"] is True, "product main not protected")
            target = sha(product_main["commit"]["sha"])
            if prepare(gh, api, focus=True):
                result = gh._request("POST", C + "/actions/workflows/capture-v2-focused.yml/dispatches", {
                    "ref": "ci-worker-qt-focus-v3", "inputs": {"target_sha": target}, "return_run_details": True,
                }, expected=200)
                print(f"queued Windows focus: {ident(result['workflow_run_id'])}", flush=True)
            return
        need(request_batch in ("", "core-v2", "source-v3"), "unsupported prepare input")
        prepare(gh, api, core=request_batch == "core-v2", source=request_batch == "source-v3")
        return
    store, journal = StateStore(gh, anchor()), Admissions(gh, anchor())
    if event == "workflow_run":
        trigger = payload.get("workflow_run", {})
        allowed = {r[2] for r in ROUTES.values()}
        need(trigger.get("workflow_id") in allowed and trigger.get("repository", {}).get("id") == IDS[PUBLIC],
             "unrelated upstream completion")
        settle_existing(gh, api, store, journal, wanted=ident(trigger["id"]))
    else:
        settle_existing(gh, api, store, journal)
    choices = payload.get("inputs", {})
    operation = choices.get("operation") if event == "workflow_dispatch" else "discover"
    if operation == "settle":
        return
    need(operation in {"dispatch", "discover"}, "unknown operation")
    requested = [choices.get("route")] if operation == "dispatch" else AUTO_ROUTES
    need(all(route in MANUAL_ROUTES or route == "release-source" for route in requested),
         "unknown or retired route")
    switched = {route: route_since(api, route) for route in requested}
    if operation == "discover" and not any(switched.values()):
        print("discovery skipped: no shadow or formally enabled routes")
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
        if (operation == "discover" and cutover is None) or (
                operation == "dispatch" and route != "release-source"):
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
            requests = [manual(api, MANUAL_ROUTES, route=route, ref=choices["product_ref"],
                               run_id=int(os.environ["GITHUB_RUN_ID"]), attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]))]
    else:
        requests = []
        for route, workflow in catalog.items():
            lower = max(since, switched[route][1]).isoformat().replace("+00:00", "Z")
            found = discover(api, {route: workflow}, created_since=lower, actors=("jsdfhasuh",))
            print(f"discovery route={route} mode={switched[route][0]} candidates={len(found)}")
            requests.extend(found)
    for item in requests:
        try:
            route = item["route"]
            current = route_since(api, route)
            if current != switched[route]:
                continue  # Changed during scan: no new dispatch.
            dispatch_direct(gh, api, store, journal, item, public=current is not None and current[0] == "public")
        except (Refused, KeyError, ValueError, RuntimeError) as exc:
            hint = source_refusal(exc) if item["route"] == "source" and isinstance(exc, Refused) else ""
            print(f"origin={item['product_origin_id']}/{item['product_origin_attempt']}: kept ({type(exc).__name__}){hint}")


if __name__ == "__main__":
    try:
        main()
    except (Refused, KeyError, ValueError, RuntimeError) as exc:
        raise SystemExit(f"public_ci_control=refused ({type(exc).__name__})") from None


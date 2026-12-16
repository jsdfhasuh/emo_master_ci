"""Control-only GitHub Actions job. Never check out or invoke the product."""
import ast
from dataclasses import asdict, replace
from datetime import datetime, timezone
from hashlib import sha256
from itertools import zip_longest
import json
import os
from pathlib import Path
import re
from secrets import token_hex
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import build_opener, Request
import sys
from time import monotonic, time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "scripts"))
HELPERS = HERE.parents[1] / "broker-helpers" / "ci-broker" / "native"
sys.path.insert(0, str(HELPERS))
sys.path.insert(0, str(HELPERS / "core"))

from broker_tick import DefiniteRejection, tick
from discovery import _merge, discover, manual
from dispatch_diagnostics import notice, source_refusal
from dispatch_once import ApprovedRequest, DispatchClaims, match_run, reconcile_run, send_once
from durable_claims import Ledger, State, bind_key
from github_broker_transport import (
    GitHub, IDS, LEDGER, PRIVATE, PRODUCT, PUBLIC, Rejected, Refused,
    NoRedirect, StatusWriter as BrokerWriter, ident, need, sha,
)
from settlement_guard import CONTROL_ID, Handoff, StatusStore, archive_fenced, archived_identity, stopped_acquirer
from native_journal import Admission, JournalStore, path as journal_path
from owner_preflight import exact_rules
from prepare_worker import CORE_TAG, CORE_VARIABLE, SOURCE_TAG, SOURCE_VARIABLE, TAG, VARIABLE, prepare
from prepare_worker import RETRY_TAG, SOURCE_REVISION, retry_pin
from prepare_worker import WEB_SDK114_VARIABLE, need_web_sdk114_admission
from web_workflow_identity import LEGACY_WEB_BLOBS, WEB_SDK114_BLOB, WEB_SDK114_TAG
from release_event import release_validation
from product_queue import clear, held_name, locators, marker, present, signal
from native_source_scope import push_before
from route_contexts import SUFFIX, context_for, matches
from scan_budget import Scan
from settlement import RetryRefused, assess, require, source_evidence
from source_dispatch import resumable, send_source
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


class StatusWriter(BrokerWriter):
    """The formal Source context is case-insensitive on GitHub, not on the wire."""
    def read(self, g, decision):
        if g.context != "emo-ci/source":
            return super().read(g, decision)
        need(self.gh._authorized and g.context in self.gh._contexts, "unapproved status context")
        expected = self._description(g, decision[0])
        pending = self._description(g, "pending")
        url = self.gh.target_url(g.worker_run, self.origin_run)
        seen = set()
        for page in range(1, 6):
            rows = self.gh.statuses(g.check_sha, page)
            for row in rows:
                number = ident(row["id"])
                if number in seen:
                    return "ambiguous"
                seen.add(number)
                if row["context"].casefold() != g.context:
                    continue
                # A different spelling can supersede the exact context, but
                # cannot itself be an authenticated broker receipt.
                if row["context"] != g.context or row["creator"]["id"] != self.gh._writer_id or row["target_url"] != url:
                    return "foreign"
                if row["state"] == decision[0] and row["description"] == expected:
                    return "exact"
                if row["state"] == "pending" and row["description"] == pending:
                    return "own_pending"
                return "foreign"
            if len(rows) < 100:
                return "absent"
        return "ambiguous"

    def post(self, g, decision):
        try:
            super().post(g, decision)
        except (DefiniteRejection, Refused) as exc:
            notice("pending-write" if decision[0] == "pending" else "terminal-write",
                   origin=self.origin_run, exc=exc)
            raise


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
                  or (self.tag == WEB_SDK114_TAG and obj["route"] == "web")
                  or (self.tag in (SOURCE_TAG, RETRY_TAG) and obj["route"] == "source"))
             and ((self.tag == RETRY_TAG) == ("retry" in obj)),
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
        lane = RETRY_SLOT if r.tag == RETRY_TAG else b.route
        if r.tag == RETRY_TAG:
            need(b.inputs == (("controller_run", ident(dict(b.inputs)["controller_run"])),
                              ("failure_status", ident(dict(b.inputs)["failure_status"])))
                 and b.route == "source" and b.event == "push" and b.attempt == 1
                 and b.contexts == ("emo-ci/source",) and b.ref == "refs/heads/main",
                 "invalid retry admission")
        need(journal_path(key) == journal_path((IDS[PRODUCT], b.run, b.attempt, lane))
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
         and run["event"] == event and run["path"] == WORKFLOW and run["workflow_id"] == CONTROL_ID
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


RECOVER_TITLE = "emo-ci-recover-source-"
RETRY_TITLE = "emo-ci-retry-source-"
RETRY_SLOT = "source-retry"


def job_log(job):
    """Authenticated Jobs API, then a separate token-free signed download."""
    client = build_opener(NoRedirect())
    url = f"https://api.github.com{C}/actions/jobs/{ident(job)}/logs"
    request = Request(url, headers={"Authorization": "Bearer " + os.environ["EMO_CI_TOKEN"],
                                    "Accept": "application/vnd.github+json"})
    try:
        try:
            with client.open(request, timeout=20):
                raise ValueError("missing log redirect")
        except HTTPError as response:
            if response.code != 302:
                raise
            signed = response.headers["Location"]
            response.close()
        parts = urlsplit(signed)
        need(parts.scheme == "https" and parts.netloc == parts.hostname and parts.query,
             "invalid log redirect")
        with client.open(signed, timeout=30) as stream:
            raw = stream.read(16 * 1024**2 + 1)
        need(0 < len(raw) <= 16 * 1024**2, "unexpected log size")
        return raw.decode("utf-8-sig", errors="replace")
    except (OSError, ValueError, KeyError, TypeError):
        raise RetryRefused("Job log unavailable") from None


def exact_retry_failure(writer, previous, state):
    require(exact_failure(writer, previous, state), "not the original sealed Source failure")
    receipt = failure_receipt(writer, previous)
    require(receipt, "prior failure changed")
    return receipt


def failure_receipt(writer, previous, pending_for=None):
    # Never combine the signature from one response with an ID from another.
    rows = writer.gh.statuses(previous.check_sha)
    same = [r for r in rows if r["context"].casefold() == previous.context]
    if pending_for is not None:
        if not same:
            return None
        row = same.pop(0)
        if not (row["context"] == previous.context and row["state"] == "pending"
                and row["creator"]["id"] == OWNER and row["description"] == writer._description(pending_for, "pending")
                and row["target_url"] == writer.gh.target_url(pending_for.worker_run, writer.origin_run)):
            return None
    latest = same[0] if len(rows) < 100 and len(same) == 1 else None
    if (latest and latest["context"] == previous.context and latest["state"] == "failure"
            and latest["creator"]["id"] == OWNER
            and latest["target_url"] == writer.gh.target_url(previous.worker_run, writer.origin_run)
            and latest["description"] == writer._description(previous, "failure")):
        return ident(latest["id"])
    return None


def retry_target(api, target):
    current = api(P + "/branches/main")
    route = route_since(api, "source")
    require(current["protected"] is True and current["commit"]["sha"] == target
            and route and route[0] == "public", "main changed or public Source disabled")
    return route[1]


def archive_target(api, target):
    current = api(P + "/branches/main")
    head = sha(current["commit"]["sha"])
    route = route_since(api, "source")
    require(current["protected"] is True and route and route[0] == "public",
            "main changed or public Source disabled")
    if head != target:
        result = api(f"{P}/compare/{target}...{head}?per_page=1&page=2")
        require(result["status"] == "ahead" and result["behind_by"] == 0
                and result["merge_base_commit"]["sha"] == result["base_commit"]["sha"] == target,
                "archive target no longer on protected main")
    return route[1]


def admitted_source(gh, api, journal, origin, *, archive=False, unsent=False):
    """Recover exactly the v3 main push, never the manual control run or a PR rerun."""
    _, first = journal.read((IDS[PRODUCT], origin, 1, "source"))
    require(first and isinstance(first.request, DirectRequest) and first.request.tag == SOURCE_TAG
            and first.request.worker_sha == SOURCE_REVISION, "no reviewed original admission")
    b = first.bound
    target = sha(b.check)
    since = archive_target(api, target) if archive else retry_target(api, target)
    native = gh.read_run(PRODUCT, origin)
    path = ROUTES["source"][0]
    workflow = api(P + "/actions/workflows/ci.yml")
    require(native["id"] == origin and native["run_attempt"] == 1 and native["event"] == "push"
            and native["repository"]["id"] == native["head_repository"]["id"] == IDS[PRODUCT]
            and native["actor"]["id"] == native["triggering_actor"]["id"] == OWNER
            and native["head_branch"] == "main" and native["head_sha"] == target
            and native["path"] == workflow["path"] == path and native["workflow_id"] == workflow["id"]
            and native["status"] == "completed" and native["conclusion"] == "skipped"
            and datetime.fromisoformat(native["created_at"].replace("Z", "+00:00")) >= since,
            "not an original public main Source push")
    blob = api(f"{P}/contents/{path}?ref={target}")["sha"]
    before = push_before(native, reviewed_title_contract=blob == SOURCE_TITLE_BLOB)
    # Unreviewed ci.yml means full scope on both discovery and a proven
    # unsent continuation. A shard retry still needs its original push base.
    require((before is not None or unsent) and before not in ("0"*40, target) and b.ref == "refs/heads/main"
            and b.contexts == ("emo-ci/source",) and b.worker_repository == IDS[PUBLIC]
            and b.merge is b.pr is b.base is None and not b.inputs and b.packager_sha is None
            and first.request.wire == canonical(dict(schema=2, source_repository=IDS[PRODUCT],
                source_run=origin, source_attempt=1, source_event="push", head=target, base=None,
                execution=target, pr=None, route="source", scope_ref=b.ref, scope_before=before)),
            "original before, event or request mismatch")
    return first


def original_source(gh, api, store, journal, origin, *, archive=False):
    first = admitted_source(gh, api, journal, origin, archive=archive)
    b, target = first.bound, first.bound.check
    key = first.request.identifier()
    slot = DispatchClaims(store, target, target).slot(key)
    _, held = store.read(slot)
    require(held and held.owner == key[:48] and held.generation.worker_run, "no original dispatch receipt")
    previous = Generation(key, target, target, b.contexts[0], 1, ident(held.generation.worker_run), 1)
    require(held.generation == replace(previous, context=slot[1]), "original dispatch mismatch")
    return first, previous


def retry_request(first, evidence, pin):
    wire = canonical(dict(json.loads(first.request.wire), retry=evidence))
    return replace(first.request, tag=RETRY_TAG, worker_sha=pin, wire=wire)


def retry_marker(entry):
    return marker(ident(dict(entry.bound.inputs)["controller_run"]), 1)


def manual_source(gh, api, choices, title):
    raw = choices.get("origin_run_id", "")
    require(set(choices) <= {"origin_run_id", "operation", "route", "product_ref"}
            and re.fullmatch("[1-9][0-9]{0,17}", raw or "") and not choices.get("route")
            and choices.get("product_ref", "main") == "main", "provide only the original Source run ID")
    origin = ident(int(raw))
    control = ident(int(os.environ["GITHUB_RUN_ID"]))
    require(os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch" and os.environ["GITHUB_RUN_ATTEMPT"] == "1"
            and os.environ["GITHUB_ACTOR_ID"] == str(OWNER)
            and os.environ["GITHUB_ACTOR"] == os.environ["GITHUB_TRIGGERING_ACTOR"]
            and api(C + "/branches/main")["commit"]["sha"] == os.environ["GITHUB_SHA"],
            "retry requires the original owner on current protected main")
    run = gh.read_run(PUBLIC, control)
    require(run["id"] == control and run["workflow_id"] == CONTROL_ID and run["actor"]["id"] == run["triggering_actor"]["id"] == OWNER
            and run["run_attempt"] == 1 and run["display_title"] == title + raw,
            "unverified retry request")
    return origin, control


def retry_source(gh, api, store, journal, choices):
    origin, control = manual_source(gh, api, choices, RETRY_TITLE)
    slot = IDS[PRODUCT], origin, 1, RETRY_SLOT
    revision, old = journal.read(slot)
    if old:
        key, b = old.request.identifier(), old.bound
        _, dispatch = store.read(DispatchClaims(store, b.check, b.execute).slot(key))
        if dispatch:
            require(dispatch.owner == key[:48] and dispatch.generation.binding == key,
                    "retry reservation conflict")
            worker = dispatch.generation.worker_run
            progress = "reserved; reconciliation only"
            if worker:
                current = gh.read_run(PUBLIC, worker)
                require(match_run(current, old.request, key), "retry Worker changed")
                progress = current["conclusion"] or current["status"]
            print(f"Source retry already registered: worker={worker} progress={progress}")
            return
    try:
        pin = retry_pin(gh, api, admitting=True)
    except Refused:
        raise RetryRefused("Source retry paused or reviewed Worker admission missing") from None
    first, previous = original_source(gh, api, store, journal, origin)
    writer = StatusWriter(gh, origin)
    failure_id = exact_retry_failure(writer, previous, store.read(bind_key(previous))[1])
    proof = source_evidence(api, public_claim(first, previous.worker_run), job_log)
    request = retry_request(first, proof, pin)
    b = replace(first.bound, worker_sha=pin, worker_ref="refs/tags/" + RETRY_TAG,
                inputs=(("controller_run", control), ("failure_status", failure_id)))
    if not old:
        now = int(time())
        proposed = Admission(b, request, now, now + 86400)
        # Stable origin + lane, independent of repeated clicks or future policy changes.
        if journal.cas(slot, revision, proposed, token_hex(24)):
            old = proposed
        else:
            _, old = journal.read(slot)
    require(old and old.request == request and replace(old.bound, inputs=b.inputs) == b
            and dict(old.bound.inputs)["failure_status"] == failure_id,
            "different retry already registered")
    retry_target(api, b.check)
    require(exact_retry_failure(writer, previous, store.read(bind_key(previous))[1]) == failure_id,
            "prior receipt changed")
    signal(gh, retry_marker(old))
    print("Source retry:", ",".join(proof["failed"]), "reuse:", ",".join(sorted(proof["reuse"])), flush=True)
    worker = send_once(gh, DispatchClaims(store, b.check, b.execute), request)
    print(f"Source retry origin={origin}/1 worker={worker}: reserved once")


def recovery_live(api, run):
    main = api(C + "/branches/main")
    page = api(f"{C}/actions/workflows/{CONTROL_ID}/runs?status=in_progress&per_page=2")
    require(main["protected"] is True and main["commit"]["sha"] == os.environ["GITHUB_SHA"]
            and page["total_count"] == len(page["workflow_runs"]) == 1
            and page["workflow_runs"][0]["id"] == run, "control execution no longer exclusive")


def queued(gh, name):
    require(present(gh, name) and not present(gh, held_name(name)), "not the active queue locator")


def reconcile_archive(gh, store, origin, g):
    """Recognize an already posted success. No acquire, claim or status POST."""
    require(archived_identity(origin, g), "unverified archive identity")
    name, key = marker(origin, 1), bind_key(g)
    queued(gh, name)
    rev, state = store.read(key)
    sealed = State(g, "sealed", ("success", "verified"), 1)
    writer = StatusWriter(gh, origin)
    if state not in (sealed, replace(sealed, phase="uncertain")) or writer.read(g, sealed.decision) != "exact":
        return False  # Never give another writer permission to POST or remove an owner.
    if state != sealed:
        require(store.cas(key, rev, sealed, token_hex(24)), "seal CAS conflict")
    if store.read(key)[1] != sealed or writer.read(g, sealed.decision) != "exact":
        return False
    clear(gh, name)
    print(f"existing origin={origin}/1 worker={g.worker_run}: success read back")
    return True


def recover_source(gh, api, store, journal, choices):
    """Protected manual operation for exactly one origin. No discovery or dispatch."""
    origin, control = manual_source(gh, api, choices, RECOVER_TITLE)
    recovery_live(api, control)
    _, entry = journal.read((IDS[PRODUCT], origin, 1, RETRY_SLOT))
    if entry:
        name = retry_marker(entry)
        queued(gh, name)
        run = ident(dict(entry.bound.inputs)["controller_run"])
        native = gh.read_run(PUBLIC, run)
        require(native["id"] == run and native["path"] == WORKFLOW and native["workflow_id"] == CONTROL_ID
                and native["repository"]["id"] == IDS[PUBLIC] and native["status"] == "completed"
                and native["display_title"] == RETRY_TITLE + str(origin), "unbound retry locator")
        settle_retry(gh, api, store, journal, native, origin, None, recovery=control)
        require(not present(gh, name), "status unresolved; readback only")
        return

    name = marker(origin, 1)
    queued(gh, name)
    retry_pin(gh, api, admitting=False)
    first, g = original_source(gh, api, store, journal, origin, archive=True)
    require(archived_identity(origin, g), "unverified archive identity")
    claim = public_claim(first, g.worker_run)
    require(assess(api, claim)["reason"] == "full_source_verified", "not a full Source success")
    source_evidence(api, claim, job_log, full_success=True)
    key = bind_key(g)
    rev, state = store.read(key)
    if not state or not state.owner or state != State(g, owner=state.owner):
        require(reconcile_archive(gh, store, origin, g), "not a pristine acquisition")
        return
    changes = store.changes(key, rev, 3)
    stopped_acquirer(api, job_log, WORKFLOW, OWNER, origin, changes, g)
    require(store._read_at(key, changes[1]["sha"])[1] == State(g)
            and store._read_at(key, sha(changes[1]["parents"][0]["sha"]))[1] is None
            and store._read_at(key, changes[0]["sha"])[1] == state, "acquisition differs")
    handoff = Handoff(store, rev, state)
    decision = ("success", "verified")

    class OriginalWriter(StatusWriter):
        def available(self):
            recovery_live(api, control)
            queued(gh, name)
            archive_target(api, g.check_sha)
            rows = gh.statuses(g.check_sha)
            require(len(rows) < 100 and not any(row["context"].casefold() == g.context for row in rows)
                    and self.read(g, decision) == "absent", "original status not absent")

        def post(self, expected, result):
            self.available()
            require(expected == g and result == decision and store.read(key)[1] ==
                    State(g, "inflight", decision, 1, handoff.owner), "writer or revision changed")
            super().post(expected, result)

    writer = OriginalWriter(gh, origin)
    writer.available()
    observation = Observation(g, "success", "success", native_jobs=True)
    result = tick(handoff, writer, key, g, observation, now=int(time()), deadline=first.deadline)
    require(result == "sealed" and store.read(key)[1] == State(g, "sealed", decision, 1)
            and writer.read(g, decision) == "exact", "original status not confirmed")
    clear(gh, name)
    print(f"existing origin={origin}/1 worker={g.worker_run}: success read back")


def reconcile_success(gh, store, entry, generation):
    """Seal an already sent exact terminal even after main moved. Never POST."""
    writer = StatusWriter(gh, entry.bound.run)
    key = bind_key(generation)
    rev, state = store.read(key)
    if not state or state.generation != generation or state.tries < 2:
        return None
    if state.tries == 2 and state.phase in ("blocked", "idle") and state.owner is None:
        return None  # No durable terminal claim; check pending history instead.
    require(state.decision == ("success", "verified"), "retry decision changed")
    if writer.read(generation, state.decision) != "exact":
        return False
    if state.phase != "sealed" or state.owner is not None:
        require(store.cas(key, rev, replace(state, owner=None, phase="sealed"), token_hex(24)),
                "seal CAS conflict")
    _, final = store.read(key)
    return (final and final.generation == generation and final.phase == "sealed" and final.owner is None
            and final.decision == state.decision and writer.read(generation, final.decision) == "exact")


def advance_retry(gh, api, store, previous, entry, generation, *, recovery=None):
    """A missing pending receipt is never authority to repeat a POST."""
    key, origin = bind_key(previous), entry.bound.run
    observation = Observation(generation, "success", "success", native_jobs=True)
    decision = terminal(generation, generation, observation, now=int(time()), deadline=entry.deadline)
    require(decision == ("success", "verified"), "retry has no successful decision")
    failure_id = dict(entry.bound.inputs)["failure_status"]
    pending = State(generation, "uncertain", decision, 1)
    refused = replace(pending, phase="blocked")
    second = replace(refused, tries=2)

    class CheckedWriter(StatusWriter):
        def post(self, g, result):
            if recovery:
                recovery_live(api, recovery)
                queued(gh, retry_marker(entry))
            retry_target(api, g.check_sha)
            require(self.read(g, result) == "own_pending" and failure_receipt(self, previous, g) == failure_id,
                    "pending receipt replaced")
            super().post(g, result)

    writer = CheckedWriter(gh, origin)

    def verify(original):
        retry_target(api, previous.check_sha)
        require(exact_retry_failure(writer, previous, original) == failure_id, "original failure changed")

    def record_refusal(revision):
        # Only this synchronous invocation knows the first POST was not entered
        # or was definitively rejected. Never reconstruct this from an old failure.
        require(store.cas(key, revision, refused, token_hex(24)), "pending CAS conflict")
        notice("pending", origin=origin, reason="not-applied-manual-only")

    rev, state = store.read(key)
    if state and (state.generation == previous or state == refused):
        original, claim = state, pending
        if state == refused:
            if not recovery:
                notice("pending", origin=origin, reason="not-applied-manual-only")
                return False
            original = store.pending_history(key, rev, [refused, pending])
            claim = second  # One more durable claim; never reusable.
        elif recovery:
            # Targeted recovery is not an alternate way to start normal work.
            raise RetryRefused("no pending recovery claim")
        verify(original)
        nonce = token_hex(24)
        try:
            if not store.cas(key, rev, claim, nonce):
                notice("pending-claim", origin=origin, reason="cas-conflict")
                return False
            confirmed, observed = store.read(key)
        except Refused as exc:
            notice("pending-claim", origin=origin, exc=exc)
            if claim == pending:
                adopted = store.own_unposted(key, rev, nonce, claim)
                if adopted:
                    record_refusal(adopted)
            return False
        require(observed == claim, "pending CAS conflict")
        try:
            if recovery:
                recovery_live(api, recovery)
                queued(gh, retry_marker(entry))
            verify(original)
        except (ValueError, KeyError, TypeError, RuntimeError) as exc:
            notice("pending-preflight", origin=origin, exc=exc)
            if claim == pending:
                record_refusal(confirmed)
            return False
        try:
            StatusWriter(gh, origin).post(generation, ("pending",))
        except DefiniteRejection:
            if claim == pending:
                record_refusal(confirmed)
            return False
        except Refused:
            pass  # Transport logged above. Only a fresh receipt can advance.
        rev, state = store.read(key)

    require(state and state.generation == generation and state.decision == decision, "other Source generation")
    if state.owner:
        notice("pending", origin=origin, reason="owner-busy")
        return False
    if state.tries == 2:
        # An interrupted second pending may resume only by receipt, never by
        # resending. Do not confuse an ordinary terminal claim with this case.
        history = [second, refused, pending]
        if state.phase == "idle":
            history.insert(0, replace(second, phase="idle"))
        require(state == history[0], "unexpected recovery claim")
        store.pending_history(key, rev, history)
    elif state not in (pending, replace(pending, phase="idle")):
        return False
    try:
        receipt = writer.read(generation, decision)
        if receipt != "own_pending" or failure_receipt(writer, previous, generation) != failure_id:
            reason = "status-unconfirmed"
            if receipt == "foreign" and failure_receipt(writer, previous) == failure_id:
                reason = "original-failure-retained-no-resend"
            notice("pending-readback", origin=origin, reason=reason)
            return False
    except (ValueError, KeyError, TypeError) as exc:
        notice("pending-readback", origin=origin, exc=exc)
        return False
    if state.phase != "idle":
        require(store.cas(key, rev, replace(state, phase="idle"), token_hex(24)), "pending CAS conflict")
    result = tick(Ledger(store), writer, key, generation, observation, now=int(time()), deadline=entry.deadline)
    if result != "sealed":
        notice("terminal", reason="owner-busy" if result == "busy" else "status-unconfirmed", origin=origin)
        return False
    return reconcile_success(gh, store, entry, generation)


def settle_retry(gh, api, store, journal, native, origin, wanted, *, recovery=None):
    """The authentic controller run is the queue locator, not another product attempt."""
    _, entry = journal.read((IDS[PRODUCT], origin, 1, RETRY_SLOT))
    require(entry and native["event"] == "workflow_dispatch" and native["head_branch"] == "main"
            and native["actor"]["id"] == native["triggering_actor"]["id"] == OWNER
            and native["run_attempt"] == 1 and marker(native["id"], 1) == retry_marker(entry),
            "unbound retry locator")
    request, b = entry.request, entry.bound
    digest = request.identifier()
    claims = DispatchClaims(store, b.check, b.execute)
    _, held = store.read(claims.slot(digest))
    if not held or not claims.held(digest):
        return
    if recovery:
        slot = claims.slot(digest)
        require(held.generation.worker_run and held == State(Generation(
                digest, b.check, b.execute, slot[1], 1, held.generation.worker_run, 1), owner=digest[:48]),
                "no bound retry Worker")
    worker = held.generation.worker_run or reconcile_run(gh, claims, request)
    if not worker or wanted is not None and wanted != worker:
        return
    current = gh.read_run(PUBLIC, worker)
    require(current["id"] == worker and match_run(current, request, digest), "retry Worker identity changed")
    if current["status"] != "completed":
        print(f"Source retry worker={worker}: pending")
        return
    if current["conclusion"] != "success":
        require(not recovery, "no successful retry to recover")
        print(f"Source retry worker={worker}: did not pass; original failure retained")
        clear(gh, retry_marker(entry))
        return
    generation = Generation(digest, b.check, b.execute, b.contexts[0], 2, worker, 1)
    settled = reconcile_success(gh, store, entry, generation)
    if settled is not None:
        if settled:
            print(f"Source retry worker={worker}: exact terminal recovered")
            clear(gh, retry_marker(entry))
        else:
            notice("terminal-readback", origin=origin, reason="status-unconfirmed")
        return
    pin = retry_pin(gh, api, admitting=False)
    first, previous = original_source(gh, api, store, journal, origin)
    proof = source_evidence(api, public_claim(first, previous.worker_run), job_log)
    require(request == retry_request(first, proof, pin) and worker != previous.worker_run
            and b == replace(first.bound, worker_sha=pin, worker_ref="refs/tags/" + RETRY_TAG,
                             inputs=b.inputs), "retry receipt changed")
    source_evidence(api, public_claim(entry, worker), job_log, retry=proof)
    if advance_retry(gh, api, store, previous, entry, generation, recovery=recovery):
        print(f"Source retry origin={origin}/1 worker={worker}: success read back")
        clear(gh, retry_marker(entry))
    else:
        print(f"Source retry worker={worker}: unresolved; no automatic resend")


def settle_existing(gh, api, store, journal, *, wanted=None, retry_only=False,
                    queue=None, scan=None, route_hint=None, seconds=420):
    if queue is None:
        queue = locators(gh)
        if retry_only:
            queue.reverse()
    # A verified terminal removes this locator from the discovery revisit list.
    for origin, attempt in tuple(queue):
        if scan and scan.expired("settlement", seconds):
            break
        try:
            native = live_origin(api, origin, attempt)
            if native is None:
                continue
            title = native.get("display_title", "")
            if native["repository"]["id"] == IDS[PUBLIC] and title.startswith(RETRY_TITLE):
                if wanted is not None and not retry_only:
                    continue
                try:
                    settle_retry(gh, api, store, journal, native, ident(int(title[len(RETRY_TITLE):])), wanted)
                except RetryRefused as exc:
                    notice("retry", origin=origin, exc=exc)
                continue
            if retry_only:
                continue
            routes = ((PATHS.get(native["path"]),) if native["repository"]["id"] == IDS[PRODUCT]
                      else ROUTES)
            for route in routes:
                if route is None or (route_hint is not None and route_hint != route):
                    continue
                if scan and scan.expired("settlement", seconds):
                    return
                _, entry = journal.read((IDS[PRODUCT], origin, attempt, route))
                if not entry:
                    continue
                b, request = entry.bound, entry.request
                archive = route == "source" and archive_fenced(origin, b.check)
                claims = DispatchClaims(store, b.check, b.execute)
                key = request.identifier()
                _, dispatch = store.read(claims.slot(key))
                if not dispatch or not claims.held(key):
                    continue
                worker = dispatch.generation.worker_run
                if archive and not worker:
                    continue  # Never rebind the reviewed archive's Worker.
                if not worker:
                    # Read-only recovery of an already-held dispatch, never a new POST.
                    worker = reconcile_run(gh, claims, request)
                    if not worker and route == "source":
                        notice("dispatch-reconcile", origin=origin, reason="no-matching-worker")
                if not worker or wanted is not None and worker != wanted:
                    continue
                report = assess(api, public_claim(entry, worker))
                if report["state"] not in ("success", "failure"):
                    reason = report["reason"]
                    notice("worker", origin=origin, reason=reason if reason in (
                        "worker_identity_unconfirmed", "worker_not_completed", "worker_jobs_unconfirmed",
                        "worker_result_unconfirmed") else "unverified-evidence")
                    continue
                if not (len(b.contexts) == 1 and matches(route, b.contexts[0]) and
                        (isinstance(request, DirectRequest) or b.contexts == (context_for(route, public=False),))):
                    continue  # Historical schema-1 admissions never gain formal write permission.
                rerun = prior_source(journal, b, request)
                generation = Generation(key, b.check, b.execute, b.contexts[0], 2 if rerun else 1, worker, 1)
                if archive:
                    if (native["repository"]["id"] != IDS[PRODUCT] or native["event"] != "push" or attempt != 1
                            or b.run != origin or b.ref != "refs/heads/main" or native["head_sha"] != b.check
                            or not isinstance(request, DirectRequest) or request.tag != SOURCE_TAG
                            or request.worker_sha != SOURCE_REVISION or report["reason"] != "full_source_verified"
                            or not reconcile_archive(gh, store, origin, generation)):
                        notice("archive", origin=origin, reason="protected-readback-only")
                    continue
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
                if result != "sealed":
                    notice("terminal", origin=origin, reason="owner-busy" if result == "busy" else "status-unconfirmed")
                    continue
                _, final = store.read(gkey)
                if (final and final.generation == generation and final.owner is None and final.phase == "sealed"
                        and StatusWriter(gh, origin).read(generation, final.decision) == "exact"):
                    print(f"existing origin={origin}/{attempt} worker={worker}: {final.decision[0]} read back")
                    clear(gh, marker(origin, attempt))
                    if scan and (origin, attempt) in scan.pending:
                        scan.pending.remove((origin, attempt))
                    if wanted is not None:
                        return
                else:
                    notice("terminal-readback", origin=origin, reason="status-unconfirmed")
        except (KeyError, TypeError, ValueError, RuntimeError, AttributeError) as exc:
            notice("settlement", origin=origin, exc=exc)


def fresh_worker(api, route, target=None):
    # Never choose a new Worker for a stored admission.
    if route == "web":
        workflow = ROUTES[route][0]
        blob = sha(api(f"{P}/contents/{workflow}?ref={sha(target)}")["sha"])
        if blob == WEB_SDK114_BLOB:
            need_web_sdk114_admission(api)
            return WEB_SDK114_TAG  # Missing pin must not fall back to the old Web Worker.
        need(blob in LEGACY_WEB_BLOBS, "unreviewed product Web workflow")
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
    if route == "source" and archive_fenced(origin, item["target_sha"]):
        return  # The historical archive can only reuse its reviewed Worker.
    slot = IDS[PRODUCT], origin, attempt, route
    rev, old = journal.read(slot)
    resume = None
    guarded = (route == "source" and public and attempt == 1 and item["event"] == "push"
               and item["ref"] == "refs/heads/main")
    if old is not None:
        key = old.request.identifier()
        claim = DispatchClaims(store, old.bound.check, old.bound.execute)
        _, held = store.read(claim.slot(key))
        if held is not None:
            need(held.owner == key[:48] and held.generation.binding == key, "reservation changed")
            if held.generation.worker_run or not guarded or old.request.tag != SOURCE_TAG:
                return
            if not resumable(held):
                notice("dispatch-held", origin=origin, reason="readback-only")
                return
            resume = held
    tag = old.request.tag if old is not None else fresh_worker(api, route, item["target_sha"])
    variable = {SOURCE_TAG: SOURCE_VARIABLE, CORE_TAG: CORE_VARIABLE, TAG: VARIABLE,
                WEB_SDK114_TAG: WEB_SDK114_VARIABLE}[tag]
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
    if resume is not None:
        need(admitted_source(gh, api, journal, origin, unsent=True) == old, "reservation changed")
        queued(gh, marker(origin, attempt))
        if reconcile_run(gh, claims, req) is not None:
            return
        need(journal.read((*slot[:3], RETRY_SLOT))[1] is None
             and store.read((target, "emo-ci/source"))[1] is None, "existing Source claim")
        statuses = gh.statuses(target)
        need(len(statuses) < 100 and not any(row["context"].casefold() == "emo-ci/source"
                                             for row in statuses), "existing Source status")
        retry_target(api, target)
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
    if guarded and tag == SOURCE_TAG:
        worker = send_source(gh, store, b, req, resume=resume)
    else:
        worker = send_once(gh, claims, req)
    if worker is not None:
        print(f"origin={origin}/{attempt} worker={worker}: dispatched once", flush=True)


def main():
    started = monotonic()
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
        if request_batch == "web-sdk114-v1":
            need(sha(payload["inputs"].get("product_ref")) == os.environ["GITHUB_SHA"],
                 "provide the reviewed public CI main SHA for Web preparation")
            prepare(gh, api, web_sdk114=True)
            return
        need(request_batch in ("", "core-v2", "source-v3", "source-retry-v1"), "unsupported prepare input")
        prepare(gh, api, core=request_batch == "core-v2", source=request_batch == "source-v3",
                retry=request_batch == "source-retry-v1")
        return
    store, journal = StatusStore(gh, anchor()), Admissions(gh, anchor())
    if event == "workflow_dispatch" and payload.get("inputs", {}).get("operation") == "recover-source":
        recover_source(gh, api, store, journal, payload["inputs"])
        return
    if event == "workflow_dispatch" and payload.get("inputs", {}).get("operation") == "retry-source":
        retry_source(gh, api, store, journal, payload["inputs"])
        return
    choices = payload.get("inputs", {})
    operation = choices.get("operation") if event == "workflow_dispatch" else "discover"
    need(operation in {"settle", "dispatch", "discover"}, "unknown operation")
    scan = Scan(locators(gh), ident(int(os.environ["GITHUB_RUN_NUMBER"])), started)
    print(f"scan stage=queue total={len(scan.queue)} batch={len(scan.pending)}", flush=True)
    if event == "workflow_run":
        trigger = payload.get("workflow_run", {})
        allowed = {r[2]: route for route, r in ROUTES.items()}
        need(trigger.get("workflow_id") in allowed and trigger.get("repository", {}).get("id") == IDS[PUBLIC],
             "unrelated upstream completion")
        wanted = ident(trigger["id"])
        if trigger.get("head_branch") == RETRY_TAG:
            settle_existing(gh, api, store, journal, wanted=wanted, retry_only=True, queue=scan.queue, scan=scan)
            return
        scan.index(journal)
        route = allowed[trigger["workflow_id"]]
        pending = scan.callback(route, trigger.get("display_title"), IDS[PRODUCT])
        print(f"scan stage=callback worker={wanted} candidates={len(pending)}", flush=True)
        settle_existing(gh, api, store, journal, wanted=wanted, queue=pending, route_hint=route, scan=scan)
    else:
        settle_existing(gh, api, store, journal, queue=scan.pending, scan=scan,
                        seconds=420 if operation == "settle" else 180)
        if operation == "settle":
            return
        if operation == "discover":
            scan.index(journal)
    if scan.expired("discovery"):
        need(operation == "discover", "manual dispatch budget exhausted")
        return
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
        batches = []
        for route, workflow in catalog.items():
            if scan.expired("discovery"):
                return
            lower = max(since, switched[route][1]).isoformat().replace("+00:00", "Z")
            found = discover(api, {route: workflow}, created_since=lower, actors=("jsdfhasuh",), scan=scan)
            print(f"discovery route={route} mode={switched[route][0]} candidates={len(found)}", flush=True)
            batches.append(found)
        # Give each enabled route its newest turn before revisiting history.
        requests = [item for group in zip_longest(*batches) for item in group if item is not None]
    for item in requests:
        if scan.expired("dispatch"):
            need(operation == "discover", "manual dispatch budget exhausted")
            break
        try:
            route = item["route"]
            current = route_since(api, route)
            if current != switched[route]:
                continue  # Changed during scan: no new dispatch.
            dispatch_direct(gh, api, store, journal, item, public=current is not None and current[0] == "public")
        except (Refused, KeyError, ValueError, RuntimeError) as exc:
            if item["route"] == "source" and isinstance(exc, Refused):
                print(f"origin={item['product_origin_id']}/{item['product_origin_attempt']}: "
                      f"kept ({type(exc).__name__}){source_refusal(exc)}", flush=True)
            else:
                notice("dispatch", origin=item["product_origin_id"], exc=exc)


if __name__ == "__main__":
    sys.stdout.reconfigure(line_buffering=True)
    try:
        main()
    except (KeyError, TypeError, ValueError, RuntimeError, AttributeError) as exc:
        notice("controller", exc=exc)
        raise SystemExit("public_ci_control=refused") from None

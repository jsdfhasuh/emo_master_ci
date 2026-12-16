"""Recover only proven status transitions; never mutate a dispatch reservation."""
from dataclasses import replace
from hashlib import sha256
from secrets import token_hex
from time import sleep

from durable_claims import Guard, State, bind_key
from github_broker_transport import PUBLIC, IDS, Refused, sha
from github_state_store import StateStore
from settlement import _lines, _step, require

CONTROL_ID = 441751728
LEGACY_ORIGIN = 49449159119
LEGACY_WORKER = 49449835440
LEGACY_TARGET_HASH = "d7028759ee84567addf21c487df563948706b82f14c96542c581ed4390af949e"
LEGACY_RUN = 49457471247
LEGACY_JOB = 152246003453
LEGACY_REV = "7aeae7785005b3a3dd71735ebdb129bbcc519a2a"
# Reviewed together with that protected Run/Job: original push, target, Worker,
# acquisition and install commits. Not a locator supplied by the caller.
LEGACY_PROOF = "0e891e17aae4f529f88a03e35ba90dda8ca692c86a559ce7ab2c7cdda6fedf49"


def archive_fenced(origin, target):
    # Fence the status key as well as the Run; another origin must not write it
    # through the ordinary sweep after an interrupted handoff or rejection.
    return origin == LEGACY_ORIGIN or sha256(sha(target).encode("ascii")).hexdigest() == LEGACY_TARGET_HASH


def archived_identity(origin, g):
    return (origin == LEGACY_ORIGIN and g.context == "emo-ci/source" and g.revision == g.attempt == 1
            and g.worker_run == LEGACY_WORKER and g.check_sha == g.execution_sha
            and sha256(sha(g.check_sha).encode("ascii")).hexdigest() == LEGACY_TARGET_HASH)


class StatusStore(StateStore):
    def _confirmed(self, key, expected, new, commit):
        try:
            return super()._confirmed(key, expected, new, commit)
        except Refused as exc:
            # A stale GET of precisely the old ref: one more read of the SAME
            # candidate. No second PATCH, no inference from equivalent contents.
            if (key[1] != "emo-ci/source" and not key[1].startswith("emo-ci-shadow/dispatch/")) or str(exc) != (
                    f"unconfirmed ledger CAS parent={expected} candidate={commit} observed={expected}"):
                raise
            sleep(1)
            return super()._confirmed(key, expected, new, commit)

    def changes(self, key, tip, count):
        """Newest first, scoped to one canonical member at one anchored Git tip."""
        path = self._member(key)
        rows = self._data("GET", f"/commits?sha={sha(tip)}&path={path}&per_page={count}")
        require(type(rows) is list and 0 < len(rows) <= count
                and len({sha(row["sha"]) for row in rows}) == len(rows)
                and all(len(row["parents"]) == 1 for row in rows), "unverified receipt history")
        return rows

    def own_unposted(self, key, revision, nonce, claim):
        # Called only by the invocation which has NOT entered POST. A similar
        # state, or a later invocation without the exact private nonce, cannot
        # establish this. A lost confirmation is not itself evidence.
        tip, observed = self.read(key)
        if observed != claim:
            return None
        row = self._data("GET", "/git/commits/" + tip)
        if (row["sha"] == tip and [p["sha"] for p in row["parents"]] == [revision]
                and row["message"] == "emo-ci protected state " + nonce):
            return tip
        return None

    def pending_history(self, key, tip, sequence):
        # Each transition must have exactly the specified immediate predecessor.
        # In particular, ordinary broker 'blocked' is NOT a non-delivery proof.
        rows = self.changes(key, tip, len(sequence))
        require(len(rows) == len(sequence), "incomplete pending history")
        expected = sequence[0]
        for row, state in zip(rows, sequence):
            require(expected == state == self._read_at(key, row["sha"])[1], "pending history differs")
            expected = self._read_at(key, sha(row["parents"][0]["sha"]))[1]
        return expected


def stopped_acquirer(api, read_log, path, actor, origin, changes, generation):
    """Attest the one reviewed legacy execution. A timestamp is not a lease."""
    require(len(changes) == 2, "legacy receipt history changed")
    acquired, installed = changes
    evidence = f"{origin}:{generation.check_sha}:{generation.worker_run}:{acquired['sha']}:{installed['sha']}"
    require(sha256(evidence.encode("ascii")).hexdigest() == LEGACY_PROOF
            and [p["sha"] for p in acquired["parents"]] == [installed["sha"]]
            and all(r["author"]["id"] == r["committer"]["id"] == actor for r in changes),
            "unreviewed acquisition")
    base = f"/repos/{PUBLIC}/actions/runs/{LEGACY_RUN}"
    run = api(base)
    require(run["id"] == LEGACY_RUN and run["workflow_id"] == CONTROL_ID and run["path"] == path
            and run["repository"]["id"] == run["head_repository"]["id"] == IDS[PUBLIC]
            and run["actor"]["id"] == run["triggering_actor"]["id"] == actor
            and run["head_branch"] == "main" and run["head_sha"] == LEGACY_REV
            and run["event"] == "workflow_dispatch" and run["run_attempt"] == 1
            and run["status"] == "completed" and run["conclusion"] == "success",
            "original controller not confirmed stopped")
    page = api(base + "/attempts/1/jobs?per_page=100")
    require(page["total_count"] == len(page["jobs"]) == 1, "unexpected controller jobs")
    job = page["jobs"][0]
    require(job["id"] == LEGACY_JOB and job["run_id"] == LEGACY_RUN and job["run_attempt"] == 1
            and job["head_sha"] == LEGACY_REV and job["name"] == "broker" and job["labels"] == ["ubuntu-24.04"]
            and job["status"] == "completed" and job["conclusion"] == "success",
            "original job not confirmed stopped")
    step = _step(job, "Discover and settle without running product or upstream code")
    require(step["number"] == 4 and step["started_at"] <= installed["commit"]["committer"]["date"]
            < acquired["commit"]["committer"]["date"] <= step["completed_at"] <= job["completed_at"]
            and list(_lines(read_log(LEGACY_JOB), step)).count(
                f"existing origin={origin}/1: kept (Refused)") == 1, "controller acquisition not bound")


class Handoff:
    """An input to the existing broker tick, not a general Ledger.acquire override."""
    def __init__(self, store, revision, current):
        self.store, self.revision, self.current = store, revision, current
        self.owner = token_hex(24)

    def acquire(self, key):
        old = self.current
        require(key == bind_key(old.generation) and old.owner and old.owner != self.owner
                and old == State(old.generation, owner=old.owner)
                and self.store.read(key) == (self.revision, old), "writer or revision changed")
        require(self.store.cas(key, self.revision, replace(old, owner=self.owner), token_hex(24)),
                "handoff CAS conflict")
        return Guard(self.store, key, self.owner)

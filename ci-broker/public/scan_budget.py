"""Bounded scheduler hints only. No authority to dispatch, settle or clear a marker."""
from time import monotonic

from dispatch_diagnostics import notice


def batch(keys, turn):
    """Newest first plus two rotating older locators, independent of API order."""
    ordered = sorted(set(keys))
    if len(ordered) <= 3:
        return ordered[::-1]
    newest, older = ordered[-1], ordered[:-1]
    # Grow the cycle in capacity bands, not on every arrival. Its pair count
    # is coprime to 2 and 3 so callbacks interleaved at a regular cadence do
    # not pin sweeps to the same subset of older items.
    pairs = (1 << (len(older) - 1).bit_length()) // 2
    pairs += 1 if pairs % 3 == 1 else 3
    offset = 2 * ((turn - 1) % pairs)
    return [newest, older[offset % len(older)], older[(offset + 1) % len(older)]]


class Scan:
    """Keep five minutes of the 12-minute job for the last CAS / readback.

    Check between units of work, never interrupt the existing protected
    transaction (or infer non-delivery) merely because the budget was reached.
    """
    def __init__(self, queue, turn, started):
        self.queue = sorted(queue, reverse=True)
        self.pending = batch(queue, turn)
        self.turn, self.started = turn, started
        self.paths = set()

    def expired(self, stage, seconds=420):
        elapsed = monotonic() - self.started
        if elapsed < seconds:
            return False
        print(f"scan stage={stage} deferred=budget elapsed={int(elapsed)}s", flush=True)
        return True

    def index(self, journal):
        # One immutable tree replaces repeated policy, admission and held-claim
        # checks for historic events already off the queue. Only positive
        # entries suppress work. All writes still require the live journal/CAS.
        self.journal = journal
        if self.expired("index"):
            return
        self.tip = journal.tip()
        journal.check_anchor(self.tip)
        if self.expired("index"):
            return
        try:
            row = journal._data("GET", f"/git/trees/{self.tip}?recursive=1")
            if row["truncated"] is not False:
                raise ValueError("incomplete index")
            self.paths = {item["path"] for item in row["tree"] if item["type"] == "blob"}
        except (KeyError, TypeError, ValueError, RuntimeError):
            # E.g. the tree outgrew the pinned transport's response bound.
            # Keep the bounded live path. Missing entries never authorize POST.
            notice("queue-index", reason="live-lookup-fallback")

    def callback(self, route, title, product):
        """Locate the completed Worker first, even when it is not the newest.

        The title is a hint. The normal live path still requires the exact
        Worker ID, origin binding, and verified evidence before settlement.
        """
        if not self.paths or not isinstance(title, str) or not title.startswith("emo-ci-candidate-"):
            return self.queue
        for locator in self.queue:
            key = (product, *locator, route)
            if self.journal._member(key) not in self.paths:
                continue
            if self.expired("callback-index", 120):
                break
            try:
                _, entry = self.journal._read_at(key, self.tip)
                if entry and title == "emo-ci-candidate-" + entry.request.identifier():
                    return [locator]
            except (KeyError, TypeError, ValueError, RuntimeError, AttributeError) as exc:
                notice("callback-index", origin=locator[0], exc=exc)
        # No index hit: search newest first, still limited by elapsed time
        # and the callback's exact identity. Never infer a missing Worker.
        return self.queue

    def select(self, product, route, candidates):
        # signal() precedes admission. A queued admission may still need
        # dispatch; reserve slots for it independently of new arrivals.
        fresh, revisit = [], []
        for locator in candidates:
            if self.journal._member((product, *locator, route)) not in self.paths:
                fresh.append(locator)
            elif locator in self.pending:
                revisit.append(locator)
        chosen = batch(fresh, self.turn) + revisit
        print(f"scan route={route} native={len(candidates)} selected={len(chosen)} "
              f"deferred={len(fresh) - min(3, len(fresh))} revisit={len(revisit)}", flush=True)
        return [candidates[key] for key in chosen]

"""A held key isn't proof of a failed POST. Only an exact *unsent* state can advance."""
from dataclasses import replace
from secrets import token_hex

from dispatch_diagnostics import notice
from dispatch_once import DispatchClaims, send_once
from durable_claims import State
from github_broker_transport import PUBLIC, Refused, Rejected, ident, need
from terminal_policy import Generation


def resumable(state):
    # Only dispatch slots use these two decisions. A legacy idle/0, a timed-out
    # POST or a lost response is never an invitation to dispatch again.
    return (state.phase == "blocked" and state.generation.worker_run is None
            and (state.tries, state.decision) in (
                (0, ("error", "dispatch_unsent")),
                (1, ("error", "dispatch_unsent")),
                (1, ("error", "dispatch_rejected"))))


class SourceReservation(DispatchClaims):
    """Use the existing protected state codec and never vacate a dispatch slot."""

    def __init__(self, store, bound, resume):
        super().__init__(store, bound.check, bound.execute)
        self.origin, self.resume = bound.run, resume

    def reserve(self, key):
        self.key = self.slot(key)
        initial = State(Generation(key, self.head, self.execution, self.key[1], 1, None, None),
                        owner=key[:48])
        rev, current = self.store.read(self.key)
        if self.resume is None:
            if current is not None:
                return False
            self.ready = replace(initial, phase="blocked", decision=("error", "dispatch_unsent"))
            need(self.store.cas(self.key, rev, self.ready, token_hex(24)), "reservation CAS conflict")
        else:
            need(current == self.resume and resumable(current)
                 and current == replace(initial, phase="blocked", decision=current.decision,
                                        tries=current.tries), "reservation changed")
            self.ready = current
        notice("dispatch-reserved", origin=self.origin, reason="not-sent")
        return True

    def begin(self):
        # Concurrent contenders can both observe ready, but exactly one can
        # confirm its own candidate. A timeout after begin is readback-only.
        rev, state = self.store.read(self.key)
        need(state == self.ready, "reservation changed")
        self.active = replace(state, phase="idle", decision=None, tries=state.tries + 1)
        nonce = token_hex(24)
        try:
            need(self.store.cas(self.key, rev, self.active, nonce), "send CAS conflict")
        except Refused:
            # This stack frame has not entered POST. Only our exact nonce
            # can prove the candidate landed despite a failed confirmation.
            if self.store.own_unposted(self.key, rev, nonce, self.active):
                self.stop("dispatch_unsent")
            raise

    def stop(self, why):
        rev, current = self.store.read(self.key)
        need(current == self.active and self.store.cas(
            self.key, rev, replace(current, phase="blocked", decision=("error", why)), token_hex(24)),
            "dispatch stop CAS conflict")


def send_source(gh, store, bound, request, *, resume=None):
    """Interpose only at send_once's actual HTTP boundary, not its receipt GETs."""
    claim = SourceReservation(store, bound, resume)

    class Sender:
        _authorized, _writer_id = gh._authorized, gh._writer_id
        read_workflow, worker_tag, read_run = gh.read_workflow, gh.worker_tag, gh.read_run

        def _request(self, method, path, payload, expected):
            need(method == "POST" and path == f"/repos/{PUBLIC}/actions/workflows/{request.workflow}/dispatches"
                 and payload["inputs"]["receipt_key"] == request.identifier(), "unexpected dispatch")
            claim.begin()
            notice("dispatch-http", origin=bound.run, reason="sending")
            try:
                response = gh._request(method, path, payload, expected=expected)
            except Rejected as exc:
                # Only the pinned adapter's definitive POST rejections. Never
                # confer this authority for a later receipt GET failure.
                notice("dispatch-http", origin=bound.run, exc=exc)
                claim.stop("dispatch_rejected")
                raise
            except Refused as exc:
                notice("dispatch-http", origin=bound.run, exc=exc)
                raise
            try:
                number = ident(response["workflow_run_id"])
            except (KeyError, TypeError, Refused):
                notice("dispatch-receipt", origin=bound.run, reason="missing-run-id")
                raise Refused("invalid ID") from None
            notice("dispatch-receipt", origin=bound.run, reason="awaiting-verification", worker=number)
            return response

    return send_once(Sender(), claim, request)

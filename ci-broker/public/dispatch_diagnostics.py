"""Small allowlisted log label for Source refusals. Do not log exception strings or frames."""
import os
import re

_PHASES = (
    (("dispatch_once", "record"), "worker-binding"),
    (("github_state_store", "_confirmed"), "reservation-readback"),
    (("dispatch_once", "reserve"), "reservation"),
    (("source_dispatch", "reserve"), "reservation"),
    (("source_dispatch", "begin"), "send-claim"),
    (("github_broker_transport", "read_run"), "worker-receipt-read"),
    (("github_broker_transport", "read_workflow"), "workflow-read"),
    (("github_broker_transport", "worker_tag"), "worker-tag-read"),
    (("dispatch_once", "held"), "reservation-lookup"),
)
_SITES = {"github_state_store": "store", "github_broker_transport": "transport",
          "dispatch_once": "dispatch", "product_queue": "queue", "owner_preflight": "guard"}
_HTTP = re.compile(r"(?:read HTTP|write rejected HTTP|write result not proven HTTP) ([1-5][0-9]{2})")
_CAS = re.compile(r"unconfirmed ledger CAS parent=([0-9a-f]{40}) candidate=[0-9a-f]{40} observed=([0-9a-f]{40})")


def _label(frames, raw, site):
    send = ("dispatch_once", "send_once") in frames
    phase = next((label for key, label in _PHASES if key in frames), "source-admission")
    if not send and phase == "reservation-readback":
        phase = "admission-readback"
    if send and phase == "source-admission":
        if ("github_broker_transport", "_request") in frames:
            phase = "dispatch-http"
        elif raw == "worker tag changed after claim":
            phase = "post-reservation-tag"
        elif raw in ("invalid ID", "worker receipt differs; keep claim closed"):
            phase = "worker-receipt"
        else:
            phase = "dispatch-check"
    cas, http = _CAS.fullmatch(raw), _HTTP.fullmatch(raw)
    detail = (" reason=cas-read-parent" if cas[1] == cas[2] else " reason=cas-read-other") if cas else ""
    return f" stage={phase}{site}{detail}" + (f" http={http[1]}" if http else "")


def source_refusal(exc):
    frames, site, tb = set(), "", exc.__traceback__
    while tb is not None:
        frame = tb.tb_frame
        module, function = frame.f_globals.get("__name__"), frame.f_code.co_name
        frames.add((module, function))
        # The last non-validator call site in a pinned helper is enough to locate the guard.
        # Never print a filename, source line, frame locals, request, response, or raw exception.
        if module in _SITES and function not in ("need", "ident", "sha"):
            site = f" site={_SITES[module]}:{tb.tb_lineno}"
        tb = tb.tb_next
    raw = exc.args[0] if exc.args and type(exc.args[0]) is str else ""
    return _label(frames, raw, site)


def control_refusal(exc, stage="controller"):
    """Emit only local, finite labels. URLs, error text and frame data stay private."""
    tb = exc.__traceback__ if stage in ("controller", "settlement", "retry", "body") else None
    while tb is not None:
        name = tb.tb_frame.f_code.co_name
        if name in {"preflight", "settle_existing", "settle_retry", "retry_source", "advance_retry",
                    "recover_source", "stopped_acquirer", "original_source", "source_evidence",
                    "retry_pin", "exact_retry_failure", "reconcile_success", "retry_target",
                    "acquire", "__exit__", "claim", "freeze", "seal", "_confirmed", "pending_history"}:
            stage = name
            if stage == "__exit__":
                break
        tb = tb.tb_next
    # tick can wrap an unconfirmed claim, and Guard.__exit__ can mask its body.
    if exc.__cause__ is not None and isinstance(exc, RuntimeError):
        exc = exc.__cause__
        stage = "claim"
    if type(exc).__name__ == "DefiniteRejection" and type(exc.__context__).__name__ == "Rejected":
        exc = exc.__context__
    raw = exc.args[0] if exc.args and type(exc.args[0]) is str else ""
    http, cas = _HTTP.fullmatch(raw), _CAS.fullmatch(raw)
    kind = type(exc).__name__
    if (http and raw.startswith("write rejected")) or kind == "DefiniteRejection":
        reason = "api-rejected"
    elif kind == "UnknownWrite":
        reason = "write-unknown"
    elif http or raw.startswith(("read not confirmed", "read response")):
        reason = "read-failed"
    elif cas:
        reason = "cas-stale-parent" if cas[1] == cas[2] else "cas-unconfirmed"
    elif raw in ("writer owner changed", "writer or revision changed", "unresolved active status writer"):
        reason = "owner-changed"
    elif kind == "Conflict" or raw in ("handoff CAS conflict", "pending CAS conflict", "seal CAS conflict"):
        reason = "cas-conflict"
    elif raw in ("main changed or public Source disabled", "archive target no longer on protected main"):
        reason = "target-changed"
    elif raw in ("prior failure changed", "original failure changed", "original failure was replaced",
                 "not the original sealed Source failure", "pending receipt replaced"):
        reason = "receipt-mismatch"
    elif raw == "Job log unavailable":
        reason = "job-log-unavailable"
    elif stage in ("original_source", "stopped_acquirer") or raw in (
            "unexpected control job identity", "retry Worker identity changed", "unbound retry locator",
            "Worker identity or attempt changed", "original dispatch mismatch"):
        reason = "identity-mismatch"
    elif kind == "KeyError":
        reason = "incomplete-evidence"
    elif kind == "RetryRefused":
        reason = "evidence-refused"
    else:
        reason = "policy-refused"
    return f" stage={stage} reason={reason}" + (f" http={http[1]}" if http else "")


def notice(stage, *, reason=None, exc=None, origin=None, worker=None):
    run = os.environ.get("GITHUB_RUN_ID", "")
    run = run if re.fullmatch("[1-9][0-9]{0,17}", run) else "unknown"
    source = f" origin={origin}" if type(origin) is int else ""
    if type(worker) is int:
        source += f" worker={worker}"
    detail = control_refusal(exc, stage) if exc is not None else f" stage={stage} reason={reason}"
    if exc is not None and "stage=__exit__ " in detail and exc.__context__ is not None:
        detail += " prior:" + control_refusal(exc.__context__, "body")
    print(f"control={run}{source}{detail}", flush=True)

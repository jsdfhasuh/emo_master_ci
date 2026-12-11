"""Small allowlisted log label for Source refusals. Do not log exception strings or frames."""
import re

_PHASES = (
    (("dispatch_once", "record"), "worker-binding"),
    (("github_state_store", "_confirmed"), "reservation-readback"),
    (("dispatch_once", "reserve"), "reservation"),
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

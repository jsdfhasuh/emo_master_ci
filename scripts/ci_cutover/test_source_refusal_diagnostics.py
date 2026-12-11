"""No network or credentials. Only fixed diagnostic labels may appear in public logs."""
import runpy
from pathlib import Path
import unittest

public = Path(__file__).resolve().parents[2] / "ci-broker" / "public"
module = runpy.run_path(str(public / "dispatch_diagnostics.py"))
label, source_refusal = module["_label"], module["source_refusal"]


class SourceDiagnosticTests(unittest.TestCase):
    def test_readback_after_reservation_is_not_admission(self):
        a, b = "a"*40, "b"*40
        message = f"unconfirmed ledger CAS parent={a} candidate={b} observed={a}"
        send, verify = ("dispatch_once", "send_once"), ("github_state_store", "_confirmed")
        self.assertEqual(label({send, ("dispatch_once", "reserve"), verify}, message, " site=store:164"),
                         " stage=reservation-readback site=store:164 reason=cas-read-parent")
        self.assertEqual(label({verify}, message, ""), " stage=admission-readback reason=cas-read-parent")

    def test_tag_dispatch_and_immediate_receipt_are_distinct(self):
        send, req = ("dispatch_once", "send_once"), ("github_broker_transport", "_request")
        self.assertEqual(label({send, ("github_broker_transport", "worker_tag"), req}, "read not confirmed", ""),
                         " stage=worker-tag-read")
        self.assertEqual(label({send, req}, "write rejected HTTP 422", ""), " stage=dispatch-http http=422")
        self.assertEqual(label({send}, "invalid ID", ""), " stage=worker-receipt")

    def test_exception_payload_and_unknown_frames_never_escape(self):
        for private in ("read HTTP 403\nAuthorization: never-print", "private text", {"private": "never-print"}):
            try:
                raise ValueError(private)
            except ValueError as exc:
                self.assertEqual(source_refusal(exc), " stage=source-admission")


if __name__ == "__main__":
    unittest.main()

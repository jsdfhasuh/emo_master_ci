# Protected main Source retry

An owner may request one new Worker for an original, sealed main push failure.
Use the native **product** Source run ID, not a public Worker ID. Do not use
GitHub's “Re-run jobs” or edit a product commit to retry.

1. Review the v3 → retry-v1 recipe pair, merge through the protected PR, then
   run `gh workflow run public-ci-control.yml -R jsdfhasuh/emo_master_ci --ref main -f operation=prepare -f route=source-retry-v1`.
   Check that the exact tag rules forbid update and deletion, the SSH environment
   admits this tag, and the retry pin matches the reviewed merge. Never move v3.
2. Check the current product main, original Source failure, live route and unexpired
   sibling manifests. Request only that original run with
   `gh workflow run public-ci-control.yml -R jsdfhasuh/emo_master_ci --ref main -f operation=retry-source -f origin_run_id=ORIGINAL_PRODUCT_RUN_ID`.
   The owner, push, before, ledger binding, test phase, jobs and manifest receipts
   are verified again before dispatch. The dispatcher derives the matrix.
3. Check the Worker summary for all four sources, both coverage checks, and the
   link back to the original failure. A successful Worker alone is insufficient:
   verify the controller readback and the product commit's latest Source status.
   The original failure stays in history. A second failure requires diagnosis.
4. To stop new retries, create the public repository variable
   `EMO_CI_SOURCE_RETRY_PAUSED` (presence pauses). Preserve the protected tag,
   pin, SSH policy and controller while previously admitted work settles.
   Undo only that pause to reopen. If rolling back code, drain and confirm
   receipts first. Completion callbacks, scheduled scans and `operation=settle`
   reconcile existing claims only; none authorizes another retry. If a POST is
   uncertain, verify the original claimed run or status; never reset its claim.

Public contract tests run without credentials in the PR. For offline tests of
the protected controller, use the same pinned helper checkout as the control
workflow in a private workspace and run
`python3 -B ci-broker/public/test_retry_control.py`. Never stage that checkout.

## Ordinary main Source dispatch (not a shard retry)

Discovery keeps the original admission, queue, receipt and pinned Worker. The
dispatch slot alone tracks permission to send; it is **not** a product status.

* A prepared, unsent reservation must win a separate confirmed CAS before
  entering POST. A stale parent read rechecks only the same CAS candidate.
* A later discovery can continue a prepared request, or make **one** further
  attempt if the first invocation durably proved no POST or a definite API
  rejection. It rechecks the native event, current protected main, pin, queue,
  retry/status absence and existing Worker evidence. Never clear a reservation.
* Legacy idle reservations, uncertain sends and missing response IDs are
  readback-only. An ID logged as awaiting verification is a hint, not a
  binding. The exact Worker must authenticate before record or settlement.
  An empty list, an old timestamp or a stopped controller is not a retry permit.
* For offline verification use the pinned helper checkout described above:
  `python3 -B ci-broker/public/test_source_dispatch.py`.

## Settle one existing Source result; no Worker dispatch

After independent review use the *original product push* run ID only:
`gh workflow run public-ci-control.yml -R jsdfhasuh/emo_master_ci --ref main -f operation=recover-source -f origin_run_id=ORIGINAL_PRODUCT_RUN_ID`.
This owner-only operation bypasses neither the protected queue nor the ledger.
It does not scan other events, create an admission, or launch product tests.

* Ordinary handoff is limited to one reviewed, stopped legacy broker job. The
  fingerprint binds the push, Worker and two immutable ledger changes. The
  exact idle, unclaimed slot passes directly to a new guard by CAS. There is
  no free interval, age-based takeover or recovery of other occupied slots.
  A later main must still contain the original commit; only that commit is written.
  An interrupted or rejected handoff never makes the archive eligible for an
  ordinary sweep to post. A later sweep may only confirm an already posted
  exact terminal receipt under its durable claim.
* For a verified retry, uncertain delivery is read-only until an authenticated
  pending receipt appears. A retained failure is **not** proof of non-delivery.
  Only the original invocation can certify a request never entered POST or
  was definitively rejected. Only that exact transition from the first
  pending claim to blocked, checked against the prior sealed failure, permits
  one manual second pending claim. It stays blocked until exact readback.
  No response ambiguity, missing status or queue age permits a third attempt.
* Require the independent terminal readback and original product status URL.
  A successful Job, a frozen decision or a log of an attempted write isn't
  a receipt. A newer case variant of the Source context supersedes an older
  receipt but is not itself proof. Never clear a marker or change a ledger
  member by hand.

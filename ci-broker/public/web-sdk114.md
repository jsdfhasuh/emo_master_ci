# Fixed Web SDK 1.14 Worker

New Web admissions select a Worker from the exact workflow Git blob at the
product event's execution SHA. The six existing blobs keep the previous route.
Only 0f23f4eef70829cd2cc589c42ce52c4ec2795036 selects
ci-worker-public-web-sdk114-v1. Unknown blobs and unusable new pins fail before
admission. Stored admissions keep their original tag, SHA, request and status context.

## Enable after the protected review

1. Merge the reviewed public CI PR without changing the legacy Worker tags.
   Read back the exact reviewed candidate on protected public CI main.
2. On that SHA, the owner runs the existing controller prepare operation:

       gh workflow run public-ci-control.yml --repo jsdfhasuh/emo_master_ci --ref main -f operation=prepare -f route=web-sdk114-v1 -f product_ref=REVIEWED_PUBLIC_CI_MAIN_SHA

   For this operation the last input is the reviewed public CI SHA, not the
   product SHA or a branch name. The controller checks it against its protected
   run and live main. It confirms the exact no-bypass update/deletion rule,
   fixed tag and exact read-only SSH Environment policy before creating
   EMO_CI_PUBLIC_WEB_SDK114_WORKER_SHA. It never retargets a fixed tag or edits an
   existing pin; prepare does not launch product tests.
3. Read back the rule, tag, Environment admission and pin, and confirm the
   older pins remain intact. For a real new product push or PR, verify its
   original event/SHA, exact Worker and the three applicable Web profiles,
   then read back the formal Web status for that product SHA. Do not use a
   manual run on an older product SHA as a canary.

For rollback, the presence of EMO_CI_PUBLIC_WEB_SDK114_PAUSED blocks future
admission of the new blob only. Keep the pinned SHA, tag, rule, and SSH policy
in place for earlier admissions and their settlement. The old Web and Source
routes do not consult this pause variable. Remove only this variable to resume
after rechecking the same immutable pin. If a prepare response is unclear,
read back the existing resources; do not move a tag or change previous claims.

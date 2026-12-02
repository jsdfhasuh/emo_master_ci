# Authenticated source bundle transport

The worker reads one protected mailbox slot through GitHub's API, decrypts the
receipt, verifies the one-time request commitment and HMAC, and verifies both
run/attempt identities and the exact source and worker SHAs. The trusted
private origin must obtain the short-lived download target from the fixed
GitHub artifact API only after verifying the artifact identity. Use
`receive_from_mailbox(..., allowed_hosts=None, broker_redirect=True)` for
that path; `receive_snapshot` requires an already authenticated receipt and
must not process caller-supplied transport JSON on its own.

The download sends no repository credential, disallows a second redirect,
enforces expiry at request start, and checks size and SHA-256 before restoring
Git. Call `cleanup_source_stage` in a final step. No source, signed URL, or
credential belongs in public logs, caches, artifacts or job outputs.

This library does not enable any routes or change how existing workflows
obtain source. Do not use it to execute untrusted PR content. The encryption
protects transport and storage, not a source tree in use on a hosted worker.

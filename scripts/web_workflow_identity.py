"""Reviewed product Web workflow identities, shared by selection and loading."""

LEGACY_WEB_BLOBS = frozenset((
    "ef1c2ee03cc391475816d5309ad44a5b12cf6448",
    "1b549348647ecb72d26dcaa8008325a1caa55d8e",
    "54f2c370a067eecb34eba1fb5a330fb4cccc0cc0",
    "fece715ed9927bf8ce366e5ac9eeb871694bb65a",
    "991d7d4ceb9467b7ba58013172c361e37e0edf51",
    "39191cb5ac7095a4fb97b77692152866606bbc55",
))
WEB_SDK114_BLOB = "0f23f4eef70829cd2cc589c42ce52c4ec2795036"
WEB_SDK114_TAG = "ci-worker-public-web-sdk114-v1"


def allowed_web_blobs(worker_ref):
    if worker_ref == "refs/tags/" + WEB_SDK114_TAG:
        return frozenset((WEB_SDK114_BLOB,))
    return LEGACY_WEB_BLOBS

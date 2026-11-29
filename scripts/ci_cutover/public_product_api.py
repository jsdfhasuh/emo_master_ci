"""Read public product metadata using only the admission job's scoped GitHub token."""

import json
import os
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

BASE = "https://api.github.com/repos/jsdfhasuh/emo_master"
MAX = 1_048_576


class MetadataReadError(ValueError):
    """Safe for public logs: never include a response body, URL or token."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch(path):
    token = os.environ.get("PUBLIC_ACTIONS_READ_TOKEN", "")
    if not token or not token.isascii() or any(not 33 <= ord(c) <= 126 for c in token):
        raise MetadataReadError("credential_unavailable")
    if path and (not path.startswith("/") or path.startswith("//") or
                 not path.isascii() or any(ord(c) <= 32 or c in "\\#" for c in path)):
        raise MetadataReadError("invalid_path")
    request = Request(BASE + path, headers={
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "emo-ci-public-source-ingress",
        "Authorization": "Bearer " + token,
    })
    try:
        with build_opener(_NoRedirect()).open(request, timeout=15) as response:
            data = response.read(MAX + 1)
    except HTTPError as exc:
        raise MetadataReadError(f"http_{exc.code}") from None
    except (URLError, OSError):
        raise MetadataReadError("transport") from None
    if len(data) > MAX:
        raise MetadataReadError("response_too_large")
    try:
        return json.loads(data)
    except (ValueError, RecursionError):
        raise MetadataReadError("invalid_response") from None

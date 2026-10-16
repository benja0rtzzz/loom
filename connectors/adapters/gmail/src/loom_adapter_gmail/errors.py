"""``GmailKeyRefused`` — Google refused the access token the host handed over.

Raised by ``GmailAdapter.fetch()`` and ``healthcheck()`` so a host can tell
"ask the user to reconnect Gmail" from a network blip. Deliberately not an
``httpx.HTTPError``: ``healthcheck()`` returns ``False`` for those, and a
refused key must keep its reason. ``refusal_kind`` decides what counts: a 401,
or a 403 that Google says is about the token's scope. Any other 403 (quota,
rate limit, API not enabled) is not fixed by reconnecting and stays a generic
HTTP error. ``adapters/gmail/README.md`` documents the three cases.
"""

from __future__ import annotations

import re
from enum import StrEnum

import httpx

__all__ = ["GmailKeyRefused", "RefusalKind"]


class RefusalKind(StrEnum):
    """Which refusal: a ``str`` too, so ``err.kind == "unauthorized"`` works."""

    unauthorized = "unauthorized"  # HTTP 401 -- the key is revoked, expired or malformed
    insufficient_scope = "insufficient_scope"  # HTTP 403 -- the key lacks a scope the call needs


# What Google sends for a scope refusal (a 403). Any one of these three says so;
# none of them appears on a quota, rate-limit or API-not-enabled 403. Sources:
#  - the header: RFC 6750 section 3.1 (`error="insufficient_scope"` with a 403); a
#    captured Google response shows `www-authenticate: Bearer realm="https://
#    accounts.google.com/", error="insufficient_scope", scope="..."` together with
#    the two body shapes below (googleapis/google-api-nodejs-client#3244).
#  - `error.details[].reason`: a `google.rpc.ErrorInfo` reason, listed in Google's
#    own docs (developers.google.com/google-ads/api/docs/get-started/common-errors).
#  - `error.errors[].reason`: Gmail's legacy shape for the same refusal ("Request
#    had insufficient authentication scopes"); seen in captured Gmail responses,
#    not on Gmail's own error page.
# The 403s that are NOT this carry other reasons: Gmail's documented quota and
# policy ones (dailyLimitExceeded, rateLimitExceeded, userRateLimitExceeded,
# domainPolicy -- developers.google.com/workspace/gmail/api/guides/handle-errors)
# and API-not-enabled, which also reports status PERMISSION_DENIED -- so `status`
# is no signal. A response in none of these shapes is "not a refusal": this is a
# trust boundary, and the safe reading is today's generic HTTP error.
_SCOPE_CHALLENGE = re.compile(r'(?<![\w-])error\s*=\s*"?insufficient_scope(?![\w-])', re.IGNORECASE)
_SCOPE_DETAIL_REASON = "ACCESS_TOKEN_SCOPE_INSUFFICIENT"
_SCOPE_ERRORS_REASON = "insufficientPermissions"


def _has_reason(entries: object, reason: str) -> bool:
    return isinstance(entries, list) and any(isinstance(e, dict) and e.get("reason") == reason for e in entries)


def _is_scope_refusal(response: httpx.Response) -> bool:
    if _SCOPE_CHALLENGE.search(response.headers.get("www-authenticate", "")):
        return True
    try:
        body = response.json()
    except ValueError:
        return False
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return False
    return _has_reason(error.get("details"), _SCOPE_DETAIL_REASON) or _has_reason(
        error.get("errors"), _SCOPE_ERRORS_REASON
    )


def refusal_kind(response: httpx.Response) -> RefusalKind | None:
    """The one place a response is judged: ``None`` unless Google refused the key."""
    if response.status_code == 401:
        return RefusalKind.unauthorized
    if response.status_code == 403 and _is_scope_refusal(response):
        return RefusalKind.insufficient_scope
    return None


class GmailKeyRefused(Exception):
    """Google refused the key: a 401, or a 403 about scope. ``kind`` says which; the
    token is never in the message."""

    def __init__(self, kind: RefusalKind) -> None:
        super().__init__(f"Gmail refused the access token: {kind.value}")
        self.kind = kind

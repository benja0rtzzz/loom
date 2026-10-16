"""Minimal stdlib HTTP client for talking to an OpenAI-compatible
`/chat/completions` endpoint — the same wire boundary the core's
`HttpChatTransport` speaks (`src/loom/inference/http.py`, in the Loom core
repo). Deliberately `urllib.request`, not `httpx`/`requests`: one POST and
one JSON parse is well within stdlib's reach, and a bridge author
shouldn't need this kit to drag in an HTTP library of its own choosing —
see the trade-off note in `kit/README.md`.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any


@dataclass
class HttpResult:
    """One request's outcome. ``connected=False`` means the request never
    reached a server at all (refused connection, timeout, DNS failure) —
    distinct from a server that responded with an error status, which is
    ``connected=True`` with ``status >= 400``."""

    connected: bool
    status: int | None = None
    body_json: Any = None
    body_text: str = ""
    error: str | None = None


def post_json(
    url: str,
    payload: dict[str, Any],
    *,
    timeout: float = 30.0,
    headers: dict[str, str] | None = None,
) -> HttpResult:
    """POST ``payload`` as JSON to ``url`` and parse the response. Never
    raises on an HTTP error status or a non-JSON body — both are reported
    on the returned ``HttpResult`` for the caller (a check) to judge."""
    data = json.dumps(payload).encode("utf-8")
    request_headers = {"Content-Type": "application/json", **(headers or {})}
    request = urllib.request.Request(url, data=data, headers=request_headers, method="POST")

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8")
            status = response.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8") if exc.fp is not None else ""
        status = exc.code
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return HttpResult(connected=False, error=str(exc))

    try:
        parsed = json.loads(raw) if raw else None
    except ValueError:
        parsed = None
    return HttpResult(connected=True, status=status, body_json=parsed, body_text=raw)

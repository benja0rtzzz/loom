"""Individual conformance checks against a live OpenAI-compatible
`/chat/completions` endpoint, plus `run_checks` which runs all of them and
collects every failure (not just the first) into one `ConformanceReport`.

Each check's docstring names the observable behavior it derives from in
the Loom core repo's inference client (`src/loom/inference/http.py`,
`src/loom/inference/structured.py`) — see `kit/README.md` for the full
implemented-vs-TODO list; this module is deliberately a small set done
well, not full OpenAI-API coverage.
"""

from __future__ import annotations

import json as _json
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from .client import HttpResult, post_json

_CheckFailures = list[str]
_PostFn = Callable[..., HttpResult]

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


@dataclass
class ConformanceReport:
    failures: dict[str, _CheckFailures] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.failures

    def describe(self) -> str:
        lines = ["bridge conformance failures:"]
        for check_name, failures in self.failures.items():
            lines.append(f"  [{check_name}]")
            lines.extend(f"    - {msg}" for msg in failures)
        return "\n".join(lines)


def _extract_json(text: str) -> Any:
    """The same three-tier tolerance the core uses to pull JSON out of a
    model reply — bare JSON, then a fenced code block, then the outermost
    ``{...}`` span (``structured.py``'s ``_extract_json``, in the Loom
    core repo). Reimplemented, not imported — this package holds no
    dependency on Loom (see the repo README)."""
    for candidate in (text, *(m.strip() for m in _FENCE_RE.findall(text))):
        try:
            return _json.loads(candidate)
        except ValueError:
            continue
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        try:
            return _json.loads(text[start : end + 1])
        except ValueError:
            pass
    raise ValueError("no parseable JSON object found in the reply")


def _chat_completion(
    base_url: str,
    model: str,
    messages: list[dict[str, str]],
    *,
    timeout: float,
    post_fn: _PostFn,
) -> HttpResult:
    return post_fn(
        f"{base_url.rstrip('/')}/chat/completions",
        {"model": model, "messages": messages},
        timeout=timeout,
    )


def _content_of(result: HttpResult) -> tuple[str | None, _CheckFailures]:
    """Pull ``choices[0].message.content`` out of a completion response,
    or the failure(s) that explain why it couldn't be found."""
    if not result.connected:
        return None, [f"could not reach the endpoint: {result.error}"]
    if result.status is None or result.status >= 400:
        return None, [f"request failed: status {result.status}, body {result.body_text[:200]!r}"]
    if not isinstance(result.body_json, dict):
        return None, [f"response body is not a JSON object: {result.body_text[:200]!r}"]
    try:
        content = result.body_json["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        return None, [f"response missing choices[0].message.content: {exc}"]
    if not isinstance(content, str):
        return None, [f"choices[0].message.content is not a string: {content!r}"]
    return content, []


def check_chat_completion_shape(
    base_url: str,
    model: str,
    *,
    timeout: float = 30.0,
    post_fn: _PostFn = post_json,
) -> _CheckFailures:
    """A basic chat request must round-trip to a string reply at
    ``choices[0].message.content`` — the exact shape
    ``HttpChatTransport.complete`` reads (``http.py``, in the Loom core
    repo); anything else becomes a ``TransportError`` there, never
    coerced."""
    result = _chat_completion(
        base_url,
        model,
        [{"role": "user", "content": "Say hello in one short sentence."}],
        timeout=timeout,
        post_fn=post_fn,
    )
    _, failures = _content_of(result)
    return failures


def check_structured_output_roundtrip(
    base_url: str,
    model: str,
    *,
    timeout: float = 30.0,
    post_fn: _PostFn = post_json,
) -> _CheckFailures:
    """The ``prompt_fallback`` structured-output mechanism end to end: a
    system message instructs the model to reply with a single JSON object
    holding exactly ``proposals`` (a list) and ``output`` (an object) —
    mirroring ``format_instruction`` — and the reply, run through the same
    tolerant extraction (``_extract_json`` above), must yield an object
    satisfying that generic shape — ``parse_emission``'s structural checks
    (``structured.py``, in the Loom core repo) before any bundle-specific
    ``output_schema`` is applied; that part is bundle config, not this
    seam's job."""
    instruction = (
        "Respond with a single JSON object and nothing else -- no prose "
        "outside it. It must have exactly two top-level keys: 'proposals' "
        "(a list, use [] if there are none) and 'output' (a JSON object)."
    )
    result = _chat_completion(
        base_url,
        model,
        [
            {"role": "system", "content": instruction},
            {"role": "user", "content": "Emit an empty-proposals emission."},
        ],
        timeout=timeout,
        post_fn=post_fn,
    )
    content, failures = _content_of(result)
    if content is None:
        return failures

    try:
        data = _extract_json(content)
    except ValueError as exc:
        return [f"no JSON object extractable from the reply: {exc} (content: {content[:200]!r})"]
    if not isinstance(data, dict):
        return [f"extracted JSON is not an object: {data!r}"]

    unknown = sorted(set(data) - {"proposals", "output"})
    if unknown:
        failures.append(f"unexpected top-level key(s): {unknown}")
    if not isinstance(data.get("proposals"), list):
        failures.append(f"'proposals' must be a list: {data.get('proposals')!r}")
    if not isinstance(data.get("output"), dict):
        failures.append(f"'output' must be a JSON object: {data.get('output')!r}")
    return failures


def check_bad_request_error_surface(
    base_url: str,
    model: str,
    *,
    timeout: float = 30.0,
    post_fn: _PostFn = post_json,
) -> _CheckFailures:
    """A malformed request (no ``messages``) must come back as a >=400
    status with a readable body — never a hang, a dropped connection, or a
    200 with garbage. Mirrors the boundary ``HttpChatTransport.complete``
    itself enforces: any ``status_code >= 400`` becomes a loud
    ``TransportError`` (``http.py``, in the Loom core repo); a bridge that
    returns 200 on a broken request denies the core that signal."""
    result = post_fn(f"{base_url.rstrip('/')}/chat/completions", {"model": model}, timeout=timeout)
    if not result.connected:
        return [f"could not reach the endpoint: {result.error}"]
    if result.status is None or result.status < 400:
        return [f"expected a >=400 status on a malformed request, got {result.status}"]
    if not result.body_text:
        return ["error response had an empty body -- no signal for a caller to log"]
    return []


# Checks always run, in this order (report order matches run order).
_ALWAYS = [
    check_chat_completion_shape,
    check_structured_output_roundtrip,
    check_bad_request_error_surface,
]


def run_checks(
    base_url: str,
    model: str,
    *,
    timeout: float = 30.0,
    post_fn: _PostFn = post_json,
) -> ConformanceReport:
    """Run every implemented check against ``base_url``/``model``,
    collecting failures per-check."""
    report = ConformanceReport()
    for check in _ALWAYS:
        failures = check(base_url, model, timeout=timeout, post_fn=post_fn)
        if failures:
            report.failures[check.__name__] = failures
    return report

"""Unit tests for the individual checks -- a stubbed `post_fn`, no real
HTTP server. `test_kit_against_bridge_example.py` covers the real
subprocess+socket path end to end; these cover each check's pass/fail
boundary directly.
"""

from __future__ import annotations

from loom_bridge_kit.checks import (
    check_bad_request_error_surface,
    check_chat_completion_shape,
    check_structured_output_roundtrip,
)
from loom_bridge_kit.client import HttpResult


def _ok_chat(content):
    def post_fn(url, payload, *, timeout, headers=None):
        return HttpResult(
            connected=True,
            status=200,
            body_json={"choices": [{"message": {"content": content}}]},
            body_text="{}",
        )

    return post_fn


def test_chat_completion_shape_ok():
    failures = check_chat_completion_shape("http://x", "m", post_fn=_ok_chat("hello"))
    assert failures == []


def test_chat_shape_missing_content_fails():
    def post_fn(url, payload, *, timeout, headers=None):
        return HttpResult(connected=True, status=200, body_json={"choices": [{}]}, body_text="{}")

    failures = check_chat_completion_shape("http://x", "m", post_fn=post_fn)
    assert failures


def test_chat_shape_unreachable_fails():
    def post_fn(url, payload, *, timeout, headers=None):
        return HttpResult(connected=False, error="connection refused")

    failures = check_chat_completion_shape("http://x", "m", post_fn=post_fn)
    assert failures
    assert "connection refused" in failures[0]


def test_chat_shape_error_status_fails():
    def post_fn(url, payload, *, timeout, headers=None):
        return HttpResult(connected=True, status=500, body_json=None, body_text="boom")

    failures = check_chat_completion_shape("http://x", "m", post_fn=post_fn)
    assert failures


def test_structured_ok_bare_json():
    failures = check_structured_output_roundtrip(
        "http://x", "m", post_fn=_ok_chat('{"proposals": [], "output": {}}')
    )
    assert failures == []


def test_structured_ok_fenced_json():
    failures = check_structured_output_roundtrip(
        "http://x",
        "m",
        post_fn=_ok_chat('```json\n{"proposals": [], "output": {"a": 1}}\n```'),
    )
    assert failures == []


def test_structured_wrong_shape_fails():
    failures = check_structured_output_roundtrip(
        "http://x", "m", post_fn=_ok_chat('{"proposals": "not-a-list", "output": {}}')
    )
    assert failures


def test_structured_extra_key_fails():
    failures = check_structured_output_roundtrip(
        "http://x", "m", post_fn=_ok_chat('{"proposals": [], "output": {}, "extra": 1}')
    )
    assert failures


def test_structured_unparseable_fails():
    failures = check_structured_output_roundtrip("http://x", "m", post_fn=_ok_chat("no json here"))
    assert failures


def test_bad_request_error_surface_ok():
    def post_fn(url, payload, *, timeout, headers=None):
        return HttpResult(
            connected=True,
            status=400,
            body_json={"error": {"message": "bad"}},
            body_text='{"error": {"message": "bad"}}',
        )

    failures = check_bad_request_error_surface("http://x", "m", post_fn=post_fn)
    assert failures == []


def test_bad_request_status_ok_fails():
    def post_fn(url, payload, *, timeout, headers=None):
        return HttpResult(connected=True, status=200, body_json={}, body_text="{}")

    failures = check_bad_request_error_surface("http://x", "m", post_fn=post_fn)
    assert failures


def test_bad_request_empty_body_fails():
    def post_fn(url, payload, *, timeout, headers=None):
        return HttpResult(connected=True, status=400, body_json=None, body_text="")

    failures = check_bad_request_error_surface("http://x", "m", post_fn=post_fn)
    assert failures

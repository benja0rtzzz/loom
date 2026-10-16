"""Unit tests for the individual checks -- hand-built `TapResult`s, no
subprocess. `test_kit_against_tap_example.py` covers the real subprocess
path end to end; these cover each check's pass/fail boundary directly.
"""

from __future__ import annotations

from loom_tap_kit.checks import run_checks
from loom_tap_kit.runner import TapResult


def _result(messages, *, returncode=0, invalid_lines=None) -> TapResult:
    return TapResult(
        returncode=returncode,
        messages=messages,
        invalid_lines=invalid_lines or [],
        stderr="",
    )


def test_clean_run_reports_ok():
    messages = [
        {"type": "SCHEMA", "stream": "widgets", "schema": {}},
        {"type": "RECORD", "stream": "widgets", "record": {"id": "1"}},
        {"type": "STATE", "value": {"last_id": "1"}},
    ]
    report = run_checks(_result(messages))
    assert report.ok, report.describe()


def test_record_before_schema_fails():
    messages = [
        {"type": "RECORD", "stream": "widgets", "record": {"id": "1"}},
        {"type": "SCHEMA", "stream": "widgets", "schema": {}},
        {"type": "STATE", "value": {}},
    ]
    report = run_checks(_result(messages))
    assert not report.ok
    assert "check_schema_precedes_record" in report.failures


def test_record_non_object_payload_fails():
    messages = [
        {"type": "SCHEMA", "stream": "widgets", "schema": {}},
        {"type": "RECORD", "stream": "widgets", "record": "not-an-object"},
        {"type": "STATE", "value": {}},
    ]
    report = run_checks(_result(messages))
    assert not report.ok
    assert "check_record_payloads_are_objects" in report.failures


def test_state_with_non_object_value_fails():
    messages = [{"type": "STATE", "value": "not-an-object"}]
    report = run_checks(_result(messages), require_state=False)
    assert not report.ok
    assert "check_state_messages_well_formed" in report.failures


def test_missing_state_fails_when_required():
    messages = [
        {"type": "SCHEMA", "stream": "widgets", "schema": {}},
        {"type": "RECORD", "stream": "widgets", "record": {"id": "1"}},
    ]
    report = run_checks(_result(messages), require_state=True)
    assert not report.ok
    assert "check_emits_state" in report.failures


def test_missing_state_ok_when_not_required():
    messages = [
        {"type": "SCHEMA", "stream": "widgets", "schema": {}},
        {"type": "RECORD", "stream": "widgets", "record": {"id": "1"}},
    ]
    report = run_checks(_result(messages), require_state=False)
    assert report.ok, report.describe()


def test_invalid_json_line_fails():
    report = run_checks(_result([], invalid_lines=[(3, "not json {")]), require_state=False)
    assert not report.ok
    assert "check_valid_json_lines" in report.failures


def test_nonzero_exit_fails():
    report = run_checks(_result([], returncode=1), require_state=False)
    assert not report.ok
    assert "check_clean_exit" in report.failures

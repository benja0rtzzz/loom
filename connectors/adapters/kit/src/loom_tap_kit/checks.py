"""Individual conformance checks against a parsed ``TapResult``, plus
``run_checks`` which runs all of them and collects every failure (not just
the first) into one ``ConformanceReport``.

Each check's docstring names the observable behavior it derives from in
Loom's launcher (``src/loom/adapters/singer.py``) — see
``kit/README.md`` for the full implemented-vs-TODO list; this module is
deliberately a small set done well, not full protocol coverage.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .runner import TapResult

_CheckFailures = list[str]


@dataclass
class ConformanceReport:
    failures: dict[str, _CheckFailures] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.failures

    def describe(self) -> str:
        lines = ["tap conformance failures:"]
        for check_name, failures in self.failures.items():
            lines.append(f"  [{check_name}]")
            lines.extend(f"    - {msg}" for msg in failures)
        return "\n".join(lines)


def check_valid_json_lines(result: TapResult) -> _CheckFailures:
    """Every non-blank stdout line must parse as JSON. Mirrors the
    launcher's ``_iter_singer_messages``, which raises on the first invalid
    line — a tap emitting garbage on stdout is broken, not ignorable."""
    return [
        f"line {lineno}: not valid JSON: {line!r}"[:200] for lineno, line in result.invalid_lines
    ]


def check_record_payloads_are_objects(result: TapResult) -> _CheckFailures:
    """Every RECORD message's ``record`` field must be a JSON object.
    Mirrors ``_records_from_messages``, which raises ``ValueError`` on a
    RECORD without an object ``record``."""
    failures = []
    for message in result.messages_of_type("RECORD"):
        record = message.get("record")
        if not isinstance(record, dict):
            failures.append(
                f"RECORD on stream {message.get('stream')!r} has non-object 'record': {record!r}"[:200]
            )
    return failures


def check_schema_precedes_record(result: TapResult) -> _CheckFailures:
    """For every stream that emits RECORD messages, a SCHEMA message for
    that stream must appear earlier in the stream. Mirrors the ordering
    every real Singer tap (and the launcher's fixture tap in
    ``tests/test_singer_launcher.py``) is expected to hold: a downstream
    consumer needs the shape before the data."""
    seen_schema: set[str] = set()
    failures = []
    reported: set[str] = set()
    for message in result.messages:
        msg_type = message.get("type")
        stream = message.get("stream")
        if msg_type == "SCHEMA" and isinstance(stream, str):
            seen_schema.add(stream)
        elif msg_type == "RECORD" and isinstance(stream, str):
            if stream not in seen_schema and stream not in reported:
                failures.append(f"RECORD on stream {stream!r} emitted before any SCHEMA for that stream")
                reported.add(stream)
    return failures


def check_state_messages_well_formed(result: TapResult) -> _CheckFailures:
    """Every STATE message's ``value`` field must be a JSON object. Mirrors
    ``_latest_state``, which only ever reads a dict ``value``."""
    failures = []
    for message in result.messages_of_type("STATE"):
        value = message.get("value")
        if not isinstance(value, dict):
            failures.append(f"STATE has non-object 'value': {value!r}"[:200])
    return failures


def check_emits_state(result: TapResult) -> _CheckFailures:
    """At least one STATE message by the end of the run. The launcher
    persists only the *last* STATE message as the next cycle's bookmark
    (``_latest_state``); a tap that never emits one can never resume."""
    if not result.messages_of_type("STATE"):
        return ["no STATE message emitted — the launcher has nothing to persist as a bookmark"]
    return []


def check_clean_exit(result: TapResult) -> _CheckFailures:
    """Subprocess exits 0 on an ordinary run (no injected failure)."""
    if result.timed_out:
        return ["tap did not exit within the timeout"]
    if result.returncode != 0:
        return [f"tap exited {result.returncode}, expected 0"]
    return []


# Checks always run, in this order (report order matches run order).
_ALWAYS = [
    check_valid_json_lines,
    check_record_payloads_are_objects,
    check_schema_precedes_record,
    check_state_messages_well_formed,
    check_clean_exit,
]


def run_checks(result: TapResult, *, require_state: bool = True) -> ConformanceReport:
    """Run every implemented check against ``result``, collecting failures
    per-check. ``require_state=False`` skips ``check_emits_state`` for a tap
    that is legitimately stateless (e.g. a fixed reference/demo stream)."""
    report = ConformanceReport()
    checks = list(_ALWAYS)
    if require_state:
        checks.append(check_emits_state)
    for check in checks:
        failures = check(result)
        if failures:
            report.failures[check.__name__] = failures
    return report

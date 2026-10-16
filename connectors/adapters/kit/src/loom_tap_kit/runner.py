"""Launches a tap executable as a subprocess and parses its stdout as a
Singer message stream: newline-delimited JSON, one message per line.

Deliberately re-implemented here rather than imported — this package must
not depend on Loom's codebase (only the protocol, which is language- and
repo-agnostic by design). The parsing tolerance mirrors the same two rules
Loom's own launcher enforces at this exact boundary: a line that isn't valid
JSON is a broken tap (recorded as a failure, not swallowed); a line that
parses but isn't a message object (not a dict, or missing ``type``) is
tolerated and simply excluded from ``messages``.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass
class TapResult:
    """One subprocess run's outcome: exit code, the raw stderr text, every
    line that failed to parse as JSON (``invalid_lines``), and every parsed
    line that *is* a Singer message object (``messages``) — SCHEMA, RECORD,
    STATE, or any other declared ``type``, in stream order."""

    returncode: int
    messages: list[dict[str, Any]]
    invalid_lines: list[tuple[int, str]]
    stderr: str
    timed_out: bool = False

    def messages_of_type(self, message_type: str) -> list[dict[str, Any]]:
        return [m for m in self.messages if m.get("type") == message_type]


def _parse_lines(raw_stdout: str) -> tuple[list[dict[str, Any]], list[tuple[int, str]]]:
    messages: list[dict[str, Any]] = []
    invalid: list[tuple[int, str]] = []
    for lineno, line in enumerate(raw_stdout.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            invalid.append((lineno, line))
            continue
        if isinstance(parsed, dict) and "type" in parsed:
            messages.append(parsed)
        # else: valid JSON but not a message object -- tolerated, excluded.
    return messages, invalid


def run_tap(
    command: list[str],
    *,
    timeout: float = 30.0,
    state_path: Path | None = None,
) -> TapResult:
    """Run ``command`` (a tap's argv) to completion and parse its stdout.

    ``state_path``, if given and it exists, is passed as ``--state <path>``
    — the same convention Loom's launcher uses to hand a tap its last
    bookmark. Omit it for a first-run / stateless check."""
    argv = list(command)
    if state_path is not None and state_path.exists():
        argv.extend(["--state", str(state_path)])

    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout or ""
        stderr = exc.stderr or ""
        messages, invalid = _parse_lines(stdout if isinstance(stdout, str) else stdout.decode())
        return TapResult(
            returncode=-1,
            messages=messages,
            invalid_lines=invalid,
            stderr=stderr if isinstance(stderr, str) else stderr.decode(),
            timed_out=True,
        )

    messages, invalid = _parse_lines(proc.stdout)
    return TapResult(
        returncode=proc.returncode,
        messages=messages,
        invalid_lines=invalid,
        stderr=proc.stderr,
    )

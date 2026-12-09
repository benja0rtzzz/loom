"""Replay a delegated run's audit outbox into Loom's observations (goal #17).

loom-code appends one JSON line per tool call to `<run dir>/outbox.jsonl`: `<session>:<call id>:before`
before the tool runs, and `<session>:<call id>:after` once it returns. Each line is a record of the
run's push adapter, so `replay` hands them to `post` (the caller's `POST /observations`, one record
per call) in file order. The adapter's natural key is the line's `key`, so a record already stored
is stored no second time: replaying the whole file after a crash adds nothing (ADR 0013: a tool call
is an observation, never a ledger row).

A crash mid-write can leave a last line cut short: it is skipped and reported. A line in the middle
that is not a record, or an `after` with no earlier `before` for its call, is refused with
`OutboxCorrupt` before anything is posted, so a damaged file never replays a prefix silently.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = ["OutboxCorrupt", "ReplayResult", "replay"]

_PHASES = ("before", "after")


class OutboxCorrupt(ValueError):
    """The outbox holds a line that is not a record, or an `after` whose `before` is missing.
    Raised before any record is posted; `str()` names the line."""


@dataclass(frozen=True)
class ReplayResult:
    posted: int
    torn: bool  # the last line was cut short by a crash and was not posted


def _parse(line_no: int, raw: bytes) -> dict[str, Any]:
    try:
        record = json.loads(raw)
    except ValueError as exc:
        raise OutboxCorrupt(f"outbox line {line_no}: not JSON ({exc})") from exc
    if not isinstance(record, dict) or not isinstance(record.get("key"), str):
        raise OutboxCorrupt(f"outbox line {line_no}: not a record with a string 'key'")
    call, _, phase = record["key"].rpartition(":")
    if not call or phase not in _PHASES:
        raise OutboxCorrupt(f"outbox line {line_no}: key {record['key']!r} is not '<session>:<call id>:before|after'")
    return record


def replay(path: Path | str, post: Callable[[dict[str, Any]], Any]) -> ReplayResult:
    """Post each line of the outbox at `path` through `post`, in order. A missing file is an empty
    outbox: a run that called no tool wrote none."""
    target = Path(path)
    if not target.exists():
        return ReplayResult(posted=0, torn=False)
    data = target.read_bytes()
    complete, _, tail = data.rpartition(b"\n")
    lines = complete.split(b"\n") if complete else []
    records = [_parse(n, raw) for n, raw in enumerate(lines, 1)]
    torn = False
    if tail:
        try:
            records.append(_parse(len(lines) + 1, tail))
        except OutboxCorrupt:
            torn = True  # the crash cut this line short: it is the last write, nothing follows it
    seen_before: set[str] = set()
    for n, record in enumerate(records, 1):
        call, _, phase = record["key"].rpartition(":")
        if phase == "before":
            seen_before.add(call)
        elif call not in seen_before:
            raise OutboxCorrupt(f"outbox record {n}: {record['key']!r} has no earlier 'before' line")
    for record in records:
        post(record)
    return ReplayResult(posted=len(records), torn=torn)

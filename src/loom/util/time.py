"""The ONE UTC-timestamp rule, shared by every module that stamps, validates,
or round-trips a Loom-owned timestamp through storage.

Consolidates hand-rolled copies found across `storage/`, `adapters/gate.py`,
`safety/measures.py`, and `audit/ledger.py` — a prior test-hardening pass
found bugs in exactly this territory (non-UTC normalization, ordering
assumptions). Do not fork these functions (precedent:
`loom.storage.rollup.numeric_value`).

`contracts/envelope.py` keeps one more, textually distinct copy of
`require_utc`'s rule on purpose — the contracts package is read-only by
convention (schema changes are a separate, reviewed decision).
"""

from __future__ import annotations

from datetime import datetime, timezone

__all__ = ["now_utc", "to_utc", "require_utc", "to_utc_iso", "from_utc_iso"]


def now_utc() -> datetime:
    """The current instant, UTC, timezone-aware. The ONE "now" every default
    timestamp (a `Field(default_factory=...)`, a `now: datetime | None = None`
    parameter) anchors on — never a naive `datetime.now()` or `utcnow()`."""
    return datetime.now(timezone.utc)


def to_utc(dt: datetime) -> datetime:
    """An aware datetime, normalized to UTC. Does not validate awareness —
    callers that must reject a naive value use `require_utc` instead; this one
    exists for the sites that already know `dt` is aware and just want the UTC
    representation (matching Python's own `astimezone` semantics: a naive
    input is reinterpreted as local time, never silently assumed to be UTC)."""
    return dt.astimezone(timezone.utc)


def require_utc(dt: datetime | None) -> datetime | None:
    """The pydantic-validator rule shared by every persisted-record model:
    `None` passes through untouched (an optional timestamp field), a naive
    value is rejected outright (never silently guessed to be UTC), an aware
    value normalizes to UTC. Do not fork this — a naive-value guess anywhere
    is exactly the ambiguity this rule exists to close off."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return to_utc(dt)


def to_utc_iso(dt: datetime) -> str:
    """The ONE persisted-timestamp string rule: an aware datetime -> its
    canonical UTC ISO-8601 form for a SQLite TEXT column. Lexicographic
    ordering of this format matches chronological ordering (verified: the
    no-fractional-seconds form Python emits when `microsecond == 0` is always
    immediately followed by the `+`/`-` offset sign, which sorts before the
    `.` that starts a fractional form — and the no-fraction instant is always
    chronologically earliest within a shared whole second) — compaction
    (`storage/rollup.py`) and the measures engine (`safety/measures.py`) both
    rely on this invariant holding for every row this function ever writes."""
    return to_utc(dt).isoformat()


def from_utc_iso(s: str) -> datetime:
    """The inverse of `to_utc_iso`: a stored canonical string -> an aware,
    UTC-normalized datetime. Every writer already guarantees a `+00:00`
    offset, so this is mostly `fromisoformat`, but the trailing `to_utc` keeps
    the contract explicit rather than assumed."""
    return to_utc(datetime.fromisoformat(s))

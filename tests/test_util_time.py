"""`loom.util.time` — the ONE UTC-timestamp rule (see module docstring). Covers
each function's contract directly; the seven call sites this consolidates
already exercise it indirectly via test_storage.py / test_gate.py / etc.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from loom.util.time import from_utc_iso, now_utc, require_utc, to_utc, to_utc_iso


def test_now_utc_is_aware_and_utc() -> None:
    ts = now_utc()
    assert ts.tzinfo is not None
    assert ts.utcoffset() == timedelta(0)


def test_to_utc_converts_non_utc() -> None:
    plus_five = timezone(timedelta(hours=5))
    local = datetime(2026, 1, 1, 10, 0, 0, tzinfo=plus_five)
    converted = to_utc(local)
    assert converted == datetime(2026, 1, 1, 5, 0, 0, tzinfo=timezone.utc)
    assert converted.utcoffset() == timedelta(0)


def test_require_utc_passes_none_through() -> None:
    assert require_utc(None) is None


def test_require_utc_rejects_naive() -> None:
    naive = datetime(2026, 1, 1, 12, 0, 0)
    with pytest.raises(ValueError, match="timezone-aware"):
        require_utc(naive)


def test_require_utc_normalizes_aware_to_utc() -> None:
    plus_five = timezone(timedelta(hours=5))
    local = datetime(2026, 1, 1, 10, 0, 0, tzinfo=plus_five)
    result = require_utc(local)
    assert result == datetime(2026, 1, 1, 5, 0, 0, tzinfo=timezone.utc)
    assert result.tzinfo is timezone.utc


def test_to_utc_iso_roundtrips_from() -> None:
    original = datetime(2026, 3, 14, 9, 26, 53, 589793, tzinfo=timezone.utc)
    stored = to_utc_iso(original)
    assert isinstance(stored, str)
    assert from_utc_iso(stored) == original


def test_to_utc_iso_roundtrips_non_utc() -> None:
    minus_eight = timezone(timedelta(hours=-8))
    original = datetime(2026, 3, 14, 1, 26, 53, tzinfo=minus_eight)
    stored = to_utc_iso(original)
    restored = from_utc_iso(stored)
    assert restored == original  # same instant
    assert restored.tzinfo == timezone.utc  # canonicalized representation


def test_to_utc_iso_canonicalizes_offset() -> None:
    """Assert on the stored string directly, not on a round-trip through
    `from_utc_iso` — `from_utc_iso` re-normalizes on read, so a round-trip
    assertion alone cannot tell "to_utc_iso canonicalized to UTC" apart from
    "to_utc_iso stored the original offset verbatim and the read side fixed
    it up". A mutant `to_utc_iso` that returns `dt.isoformat()` (dropping the
    `to_utc(...)` call) passes every round-trip test in this file but must
    fail this one."""
    minus_eight = timezone(timedelta(hours=-8))
    non_utc = datetime(2026, 3, 14, 1, 26, 53, tzinfo=minus_eight)
    stored = to_utc_iso(non_utc)
    assert stored.endswith("+00:00"), stored
    assert "-08:00" not in stored


def test_to_utc_iso_lexicographic_order() -> None:
    """`to_utc_iso`'s docstring claims lexicographic ordering of its output
    matches chronological ordering of the input — storage/rollup.py and
    safety/measures.py both rely on this (SQLite `ORDER BY timestamp` /
    string comparison instead of parsing datetimes back out). The one place
    this could plausibly break is `microsecond == 0`, where Python's
    `isoformat()` omits the fractional-seconds suffix entirely instead of
    padding it — a variable-width encoding is exactly what usually breaks
    lexicographic-vs-numeric comparisons. Pin it down across the boundary
    cases where a zero-microsecond instant sits next to a fractional one.

    Also covers non-UTC-offset inputs directly: two *different* non-UTC
    offsets whose UTC instants are chronologically ordered but whose raw,
    un-canonicalized `isoformat()` strings are NOT — comparing the offset
    digits ("+05:00" vs "-03:00") before the string reaches a common
    reference sorts them wrong. A mutant `to_utc_iso` that skips the
    `to_utc(...)` call (returns `dt.isoformat()` verbatim) passes every
    UTC-only pair below but fails this one."""
    pairs = [
        (
            datetime(2026, 1, 1, 0, 0, 0, 0, tzinfo=timezone.utc),
            datetime(2026, 1, 1, 0, 0, 0, 999999, tzinfo=timezone.utc),
        ),
        (
            datetime(2026, 1, 1, 0, 0, 0, 999999, tzinfo=timezone.utc),
            datetime(2026, 1, 1, 0, 0, 1, 0, tzinfo=timezone.utc),
        ),
        (
            datetime(2026, 1, 1, 0, 0, 0, 500000, tzinfo=timezone.utc),
            datetime(2026, 1, 1, 0, 0, 1, 0, tzinfo=timezone.utc),
        ),
        (
            # 10:00 +05:00 -> 05:00 UTC; 08:00 -03:00 -> 11:00 UTC. Chronologically
            # ordered (05:00 < 11:00), but raw isoformat() compares "10:00:00+05:00"
            # against "08:00:00-03:00" and gets it backwards ('1' > '0').
            datetime(2026, 1, 1, 10, 0, 0, tzinfo=timezone(timedelta(hours=5))),
            datetime(2026, 1, 1, 8, 0, 0, tzinfo=timezone(timedelta(hours=-3))),
        ),
    ]
    for earlier, later in pairs:
        assert earlier < later  # sanity: fixture really is chronologically ordered
        assert to_utc_iso(earlier) < to_utc_iso(later)

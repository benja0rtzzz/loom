"""The `tiered` cold tier in `memory.policies.context.assemble`:
rolled-up statistics reach the assembled block, share `token_budget` with the
hot window by a declared rule, and leave every other shape untouched."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from loom.contracts import (
    Aggregation,
    Bundle,
    Envelope,
    MeasureSpec,
    ObjectiveSpec,
    OnConflict,
    RollingWindowMemory,
    TieredMemory,
)
from loom.memory.policies import assemble
from loom.memory.policies.context import COLD_HEADER, COLD_TRUNCATED
from loom.storage import SqliteStorageBackend

from .support import make_bundle
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_NOW = datetime(2026, 7, 26, 12, 0, 0, tzinfo=timezone.utc)
_OLD = _NOW - timedelta(days=3)

_MEASURES = {
    "latency": MeasureSpec(aggregation=Aggregation.avg, field="fields.ms", filter="type == 'req'"),
    "errors": MeasureSpec(aggregation=Aggregation.count, filter="type == 'err'", group_by="fields.svc"),
}


def _bundle(**overrides) -> Bundle:
    return make_bundle(
        "memory-context-test", objectives={"fast": "m.latency < 100"}, directive="a test agent",
        **{"measures": _MEASURES, **overrides},
    )


def _write(storage, id: str, type: str, ts: datetime, **fields) -> None:
    storage.write_envelope(
        Envelope(id=id, source="s", type=type, timestamp=ts, ingested_at=ts, fields=fields),
        OnConflict.update,
    )


@pytest.fixture
def storage(tmp_path):
    s = SqliteStorageBackend(_bundle(), base_dir=tmp_path)
    yield s
    s.close()


def _compacted_history(storage) -> None:
    """Three old requests (avg 300ms) and three old errors rolled up; one live
    request (10ms) left in the raw log."""
    for i, ms in enumerate((200, 300, 400)):
        _write(storage, f"old-req-{i}", "req", _OLD + timedelta(minutes=i), ms=ms)
    _write(storage, "old-err-0", "err", _OLD, svc="db")
    _write(storage, "old-err-1", "err", _OLD, svc="db")
    _write(storage, "old-err-2", "err", _OLD, svc="api")
    storage.compact(_MEASURES, _NOW - timedelta(days=1))
    _write(storage, "live-req", "req", _NOW, ms=10)


def test_tiered_cold_tier_rolled_up(storage):
    _compacted_history(storage)
    lines = assemble(_bundle(memory=TieredMemory(hot=5)), storage)
    assert COLD_HEADER in lines
    assert "- m.latency: avg=300 over 3 value(s)" in lines
    assert '- m.errors [group ["api"]]: count=1' in lines
    assert '- m.errors [group ["db"]]: count=2' in lines
    # Hot first, then a blank separator, then the cold block.
    assert lines.index(COLD_HEADER) == lines.index("") + 1 > 0
    assert lines.index("") == 1 and "'ms': 10" in lines[0]


def test_hot_only_lacks_cold_tier(storage):
    # DoD: the aggregates' information is absent when only the hot window is
    # assembled -- the history's own mean and sample size are not in the raw
    # log, and `m.latency` (merged: 910/4) carries neither.
    _compacted_history(storage)
    hot_only = assemble(_bundle(memory=RollingWindowMemory(policy="rolling_window", window=5)), storage)
    assert not any("over 3 value(s)" in line or "avg=300" in line for line in hot_only)
    assert storage.compute_measures(_MEASURES, now=_NOW)["latency"] == pytest.approx(227.5)


def test_tiered_no_rollup_no_cold(storage):
    _write(storage, "live", "req", _NOW, ms=10)
    tiered = assemble(_bundle(memory=TieredMemory(hot=5)), storage)
    windowed = assemble(_bundle(memory=RollingWindowMemory(policy="rolling_window", window=5)), storage)
    assert tiered == windowed  # identical to the hot-only block: no header, no separator


def test_tiered_empty_store(storage):
    assert assemble(_bundle(memory=TieredMemory()), storage) is None


def test_cold_tier_alone_no_raw_rows(storage):
    _compacted_history(storage)
    storage.compact(_MEASURES, _NOW + timedelta(seconds=1))  # roll up the live row too
    lines = assemble(_bundle(memory=TieredMemory(hot=5)), storage)
    assert lines[0] == COLD_HEADER  # no leading blank separator over an empty hot tier
    assert "- m.latency: avg=227.5 over 4 value(s)" in lines


def test_rolling_window_no_cold_tier(storage):
    _compacted_history(storage)
    lines = assemble(_bundle(memory=RollingWindowMemory(policy="rolling_window", window=5)), storage)
    assert COLD_HEADER not in lines and "" not in lines


def test_omitted_memory_gets_cold_tier(storage):
    # An omitted `memory:` IS the declared `TieredMemory` default.
    _compacted_history(storage)
    omitted = _bundle()
    assert "memory" not in omitted.model_fields_set
    assert assemble(omitted, storage) == assemble(_bundle(memory=TieredMemory()), storage)
    assert COLD_HEADER in assemble(omitted, storage)


def _cost(line: str) -> int:
    return max(1, len(line) // 4)


def test_tight_budget_cuts_cold_marker(storage):
    _compacted_history(storage)
    hot = assemble(_bundle(memory=RollingWindowMemory(policy="rolling_window", window=5)), storage)
    first_cold = "- m.latency: avg=300 over 3 value(s)"
    budget = sum(map(_cost, hot)) + _cost("") + _cost(COLD_HEADER) + _cost(first_cold) + _cost(COLD_TRUNCATED)
    lines = assemble(_bundle(memory=TieredMemory(hot=5, token_budget=budget)), storage)
    assert lines == [*hot, "", COLD_HEADER, first_cold, COLD_TRUNCATED]


def test_budget_no_room_omits_cold(storage):
    _compacted_history(storage)
    hot = assemble(_bundle(memory=RollingWindowMemory(policy="rolling_window", window=5)), storage)
    budget = sum(map(_cost, hot)) + _cost("") + _cost(COLD_HEADER)  # header fits, nothing under it
    lines = assemble(_bundle(memory=TieredMemory(hot=5, token_budget=budget)), storage)
    assert lines == hot


def test_zero_sample_stats_not_data(storage):
    # Requests matched the filter but carried no numeric `ms`: the rolled-up avg
    # has zero contributing values -- `m.latency` reads no_data, so the cold
    # tier must not print a fabricated average.
    _write(storage, "old-a", "req", _OLD, other=1)
    storage.compact(_MEASURES, _NOW - timedelta(days=1))
    assert assemble(_bundle(memory=TieredMemory()), storage) is None


def test_windowed_measure_state_is_not_read(tmp_path):
    # Stale all-time state for a measure the bundle now declares windowed is not
    # what `m.<name>` folds in, so the cold tier must not show it either.
    storage = SqliteStorageBackend(_bundle(), base_dir=tmp_path)
    _compacted_history(storage)
    windowed = {**_MEASURES, "latency": _MEASURES["latency"].model_copy(update={"window": "1h"})}
    lines = assemble(_bundle(measures=windowed, memory=TieredMemory()), storage)
    assert not any(line.startswith("- m.latency") for line in lines)
    assert '- m.errors [group ["db"]]: count=2' in lines
    storage.close()


def test_read_cut_by_budget_marked(tmp_path):
    # `rollup_state` reads at most `token_budget` rows. When zero-sample rows
    # (not rendered) fill that read, the few rendered lines fit -- yet rows past
    # the read bound were never seen, so the block must still say it was cut.
    by_svc = {"lat": MeasureSpec(aggregation=Aggregation.avg, field="fields.ms", group_by="fields.svc")}
    bundle = _bundle(measures=by_svc, goal=ObjectiveSpec(objectives={"fast": "1 == 1"}))
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    _write(storage, "a", "req", _OLD, svc="a", ms=5)
    for i in range(80):
        _write(storage, f"b{i}", "req", _OLD, svc=f"b{i:02}")  # no `ms`: zero-sample groups
    _write(storage, "z", "req", _OLD, svc="z", ms=7)
    storage.compact(by_svc, _NOW - timedelta(days=1))
    first = '- m.lat [group ["a"]]: avg=5 over 1 value(s)'
    budget = _cost(COLD_HEADER) + _cost(first) + _cost(COLD_TRUNCATED)
    assert budget < 82  # the read bound really cuts before the `z` group
    lines = assemble(bundle.model_copy(update={"memory": TieredMemory(hot=0, token_budget=budget)}), storage)
    assert lines == [COLD_HEADER, first, COLD_TRUNCATED]
    storage.close()

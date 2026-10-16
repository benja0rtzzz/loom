"""Limits — the bundle's safety circuit breaker (`loom.safety.limits`).

Covers the DoD: under-cap clear, over-cap tripped (reason names the cap, count,
window), window rollover un-trips (time injected, never sleeps across a
boundary), counting is a genuine SQL aggregate (asserted, not just claimed),
and a breaks-when-broken mutation. `max_cost` is not a `Limits` field in v1
(DESIGN.md §9 — no price table); its rejection at the contract layer is
covered in `tests/test_contracts.py`, not here.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from loom.audit import AuditEntry, CheckpointStage
from loom.contracts import (
    Bundle,
    Limits,
)
from loom.safety.limits import check_limits
from loom.storage.records import LimitsCap
from loom.storage import SqliteStorageBackend

from .support import make_bundle

_NOW = datetime(2026, 7, 20, 12, 0, 0, tzinfo=timezone.utc)


def _bundle(**overrides) -> Bundle:
    return make_bundle("limits-test", **overrides)


@pytest.fixture
def backend(tmp_path):
    b = SqliteStorageBackend(_bundle(), base_dir=tmp_path)
    yield b
    b.close()


def _call(proposal_id: str, *, ts: datetime, input_tokens: int = 10, output_tokens: int = 5) -> AuditEntry:
    """One model-call attempt's `inferred` ledger row — the unit of counting
    `check_limits` reads (`storage.backend.AuditWindowUsage`)."""
    return AuditEntry(
        proposal_id=proposal_id,
        timestamp=ts,
        checkpoint_stage=CheckpointStage.inferred,
        gen_ai_usage_input_tokens=input_tokens,
        gen_ai_usage_output_tokens=output_tokens,
    )


def test_under_cap_is_clear(backend):
    backend.write_audit(_call("p1", ts=_NOW - timedelta(minutes=5)))
    limits = Limits(max_calls=5, window="1d")
    decision = check_limits(backend, limits, now=_NOW)
    assert decision.tripped is False
    assert decision.reason is None
    assert decision.cap is None


def test_over_cap_trips_with_reason(backend):
    for i in range(3):
        backend.write_audit(_call(f"p{i}", ts=_NOW - timedelta(minutes=i)))
    limits = Limits(max_calls=3, window="1d")
    decision = check_limits(backend, limits, now=_NOW)
    assert decision.tripped is True
    assert "max_calls" in decision.reason
    assert "3" in decision.reason
    assert "1d" in decision.reason
    assert decision.cap is LimitsCap.max_calls


def test_window_rollover_untrips(backend):
    # 3 calls inside a 1h window as of _NOW -> tripped against a max_calls=3 cap.
    for i in range(3):
        backend.write_audit(_call(f"p{i}", ts=_NOW - timedelta(minutes=i)))
    limits = Limits(max_calls=3, window="1h")
    assert check_limits(backend, limits, now=_NOW).tripped is True
    # Rolling `now` forward past the window (no sleep, time injected) leaves
    # those same rows outside the trailing 1h -> the breaker clears on its own.
    later = _NOW + timedelta(hours=2)
    decision = check_limits(backend, limits, now=later)
    assert decision.tripped is False
    assert decision.reason is None


def test_max_tokens_over_cap_trips(backend):
    backend.write_audit(_call("p1", ts=_NOW - timedelta(minutes=1), input_tokens=100, output_tokens=50))
    limits = Limits(max_tokens=150, window="1d")
    decision = check_limits(backend, limits, now=_NOW)
    assert decision.tripped is True
    assert "max_tokens" in decision.reason
    assert "150" in decision.reason
    assert decision.cap is LimitsCap.max_tokens


def test_pipeline_rows_not_counted(backend):
    # A capability proposal's checkpoint transitions (proposed -> validated ->
    # approved -> executed) are ledger rows for an action, not model calls --
    # pinned meaning: max_calls counts `inferred` rows only (AuditWindowUsage).
    backend.write_audit(_call("call-1", ts=_NOW - timedelta(minutes=5)))  # 1 real call
    stages = (CheckpointStage.proposed, CheckpointStage.validated, CheckpointStage.approved, CheckpointStage.executed)
    for stage in stages:
        backend.write_audit(
            AuditEntry(proposal_id="prop-1", timestamp=_NOW - timedelta(minutes=4), checkpoint_stage=stage)
        )
    limits = Limits(max_calls=2, window="1d")
    decision = check_limits(backend, limits, now=_NOW)
    assert decision.tripped is False  # 1 call counted, not 5 ledger rows


def test_counting_in_sql_no_row_scan(backend, monkeypatch):
    backend.write_audit(_call("p1", ts=_NOW - timedelta(minutes=1)))

    def _boom(*args, **kwargs):
        raise AssertionError("check_limits must not fetch full ledger rows into Python")

    monkeypatch.setattr(backend, "query_audit", _boom)
    limits = Limits(max_calls=1, window="1d")
    decision = check_limits(backend, limits, now=_NOW)
    assert decision.tripped is True  # the SQL-aggregate path still works


def test_no_caps_clear_without_query(backend, monkeypatch):
    def _boom(*args, **kwargs):
        raise AssertionError("no caps configured -> nothing to query")

    monkeypatch.setattr(backend, "audit_window_usage", _boom)
    decision = check_limits(backend, Limits(), now=_NOW)
    assert decision.tripped is False


def test_now_must_be_timezone_aware(backend):
    with pytest.raises(ValueError):
        check_limits(backend, Limits(max_calls=1), now=datetime(2026, 7, 20, 12, 0, 0))

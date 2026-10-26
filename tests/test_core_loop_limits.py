"""The `limits` breaker, end to end through `run_cycle` (ADR 0013 §5).

Every model-call attempt writes one `inferred` ledger row as it returns
(`core/loop.py::_LedgeredTransport`), and `check_limits` counts those rows
(`storage.backend.AuditWindowUsage`). Pins the DoD: under `max_calls: N` the
(N+1)th off-target cycle in the window never calls the model, and the same for
`max_tokens` with a provider that reports usage. Also the Decided counting
rule (usage-less calls, rejected replies and transport failures all count),
the row shape (ADR 0013 §5), and that call rows stay out of crash recovery and
out of the fleet bundle's export projection. The breaker is checked
before every attempt, so retries inside one cycle never overshoot a cap either.
"""

from __future__ import annotations

import gzip
import json
from datetime import datetime, timedelta, timezone

import pytest

from loom.audit import AuditEntry, CheckpointStage, LedgerOutcome
from loom.audit import ledger as audit_ledger
from loom.config.loader import load_bundle
from loom.contracts import Bundle, Principal, PrincipalKind
from loom.core.loop import CycleResult, run_cycle
from loom.export import export_projection
from loom.inference import ChatTransport, Completion
from loom.inference.types import TokenUsage, TransportError
from loom.safety.executor import Executor
from loom.safety.registry import Registry
from loom.storage import LimitsCap, SqliteStorageBackend

from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_NOW = datetime(2026, 9, 26, 12, 0, tzinfo=timezone.utc)
_ACTOR = Principal(id="scheduler", kind=PrincipalKind.schedule, roles=[], authenticated=True)

_VALID = json.dumps({"proposals": [], "output": {"recommendation": "hold", "rationale": "n is low"}})
_INVALID = json.dumps({"proposals": [], "output": {}})  # missing the built-in recommendation/rationale


class _Transport(ChatTransport):
    """Replays scripted steps in order — a reply text, or an exception to
    raise — and counts every `complete` call that reached it."""

    def __init__(
        self,
        steps: list[str | Exception],
        *,
        usage: TokenUsage | None = None,
        raw: dict | None = None,
    ) -> None:
        self.steps = steps
        self.usage = usage
        self.raw = raw or {}
        self.calls = 0

    async def complete(self, messages, *, temperature=None, max_tokens=None) -> Completion:
        step = self.steps[min(self.calls, len(self.steps) - 1)]
        self.calls += 1
        if isinstance(step, Exception):
            raise step
        return Completion(text=step, model="served-model", usage=self.usage, raw=self.raw)


def _bundle(limits: dict, **overrides) -> Bundle:
    """Always off-target (`m.n` stays 0), so every cycle wants to reason."""
    data = {
        "name": "limits-loop",
        "schema_version": "v1",
        "goal": {"objectives": {"enough": "m.n > 5"}},
        "measures": {"n": {"aggregation": "count", "default": 0}},
        "behavior": {"directive": "a terse test agent"},
        "inference": {"provider": "openai", "model": "requested-model"},
        "limits": limits,
    }
    data.update(overrides)
    return Bundle.model_validate(data)


def _store(tmp_path, bundle: Bundle) -> tuple[SqliteStorageBackend, Registry, Executor]:
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    registry = Registry(bundle)
    return storage, registry, Executor(registry, storage, audit=bundle.audit)


async def _cycle(bundle, storage, registry, executor, transport, now) -> CycleResult:
    return await run_cycle(
        bundle, storage, registry, executor,
        actor=_ACTOR, transport=transport, now=now, last_notified={},
    )


def _calls(storage) -> list[AuditEntry]:
    return [e for e in storage.query_audit() if e.checkpoint_stage is CheckpointStage.inferred]


# --- the DoD: the (N+1)th cycle does not call the model ---------------------------


async def test_max_calls_stops_after_n(tmp_path):
    # codex-cli shape: the provider reports no usage at all. Decided: those
    # calls still count, adding 0 tokens.
    bundle = _bundle({"max_calls": 2, "window": "1d"})
    storage, registry, executor = _store(tmp_path, bundle)
    transport = _Transport([_VALID], usage=None)

    results = [
        await _cycle(bundle, storage, registry, executor, transport, _NOW + timedelta(minutes=i))
        for i in range(3)
    ]

    assert [r.reasoned for r in results] == [True, True, False]
    assert transport.calls == 2
    assert results[2].limits.tripped is True
    assert "max_calls" in results[2].limits.reason
    usage = storage.audit_window_usage(_NOW - timedelta(days=1), _NOW + timedelta(minutes=2))
    assert (usage.calls, usage.tokens) == (2, 0)

    # The window rolls: a day later the breaker clears and the model is called again.
    later = await _cycle(bundle, storage, registry, executor, transport, _NOW + timedelta(days=1, minutes=5))
    assert later.limits.tripped is False
    assert transport.calls == 3
    storage.close()


async def test_max_tokens_stops_at_cap(tmp_path):
    bundle = _bundle({"max_tokens": 300, "window": "1d"})
    storage, registry, executor = _store(tmp_path, bundle)
    usage = TokenUsage(prompt_tokens=100, completion_tokens=50, total_tokens=150)
    transport = _Transport([_VALID], usage=usage)

    results = [
        await _cycle(bundle, storage, registry, executor, transport, _NOW + timedelta(minutes=i))
        for i in range(3)
    ]

    assert [r.reasoned for r in results] == [True, True, False]
    assert transport.calls == 2
    assert results[2].limits.tripped is True
    assert "max_tokens" in results[2].limits.reason
    assert storage.audit_window_usage(_NOW - timedelta(days=1), _NOW + timedelta(minutes=2)).tokens == 300
    storage.close()


# --- every attempt counts: retries, rejected replies, transport failures ----------


async def test_rejected_attempts_trip_breaker(tmp_path):
    bundle = _bundle({"max_calls": 3, "window": "1d"})  # default max_retries 2 -> 3 attempts
    storage, registry, executor = _store(tmp_path, bundle)
    transport = _Transport([_INVALID])

    first = await _cycle(bundle, storage, registry, executor, transport, _NOW)
    second = await _cycle(bundle, storage, registry, executor, transport, _NOW + timedelta(minutes=1))

    assert first.emission is None and first.emission_errors  # parked errored
    assert transport.calls == 3  # the second cycle never reached the model
    assert second.limits.tripped is True
    rows = _calls(storage)
    assert [r.outcome for r in rows] == [LedgerOutcome.invalid] * 3
    assert all(r.validation_result["errors"] for r in rows)
    storage.close()


async def test_one_row_per_attempt_verdict(tmp_path):
    bundle = _bundle({})
    storage, registry, executor = _store(tmp_path, bundle)
    transport = _Transport([_INVALID, _VALID])

    result = await _cycle(bundle, storage, registry, executor, transport, _NOW)

    assert result.emission is not None
    rows = _calls(storage)
    assert [r.outcome for r in rows] == [LedgerOutcome.invalid, LedgerOutcome.success]
    # The rejected reply's errors are the ones the retry loop fed back to the model.
    assert rows[0].validation_result["errors"][0].startswith("output")
    assert rows[1].validation_result is None
    storage.close()


async def test_transport_error_counted_row(tmp_path):
    bundle = _bundle({"max_calls": 1, "window": "1d"})
    storage, registry, executor = _store(tmp_path, bundle)
    transport = _Transport([TransportError("endpoint unreachable")])

    with pytest.raises(TransportError):
        await _cycle(bundle, storage, registry, executor, transport, _NOW)
    after = await _cycle(bundle, storage, registry, executor, transport, _NOW + timedelta(minutes=1))

    assert transport.calls == 1  # a failing endpoint polled every cycle is a runaway loop too
    assert after.limits.tripped is True
    [row] = _calls(storage)
    assert row.outcome is LedgerOutcome.transport_error
    assert row.validation_result == {"error": "TransportError: endpoint unreachable"}
    assert row.gen_ai_request_model == "requested-model"
    assert row.gen_ai_response_model is None
    assert row.token_usage is None
    # Duration is measured around the attempt itself, so a failed
    # attempt still gets one -- the breaker counts failures, this records them too.
    assert row.gen_ai_client_operation_duration is not None
    storage.close()


# --- the breaker binds every attempt, retries included ----------------------------------


async def test_retries_never_overshoot_calls(tmp_path):
    # Without the per-attempt check this cycle made 21 calls against a cap of 1.
    bundle = _bundle({"max_calls": 1, "window": "1d"}, output_schema={"max_retries": 20})
    storage, registry, executor = _store(tmp_path, bundle)
    transport = _Transport([_INVALID])

    first = await _cycle(bundle, storage, registry, executor, transport, _NOW)

    assert transport.calls == 1
    assert first.reasoned is True
    assert first.limits.tripped is True
    assert "max_calls reached: 1 calls >= cap 1" in first.limits.reason
    # A limits-tripped cycle, not an emission error.
    assert first.emission is None and first.emission_errors == []
    # The blocked attempt was never a call, so it writes no row.
    assert [r.outcome for r in _calls(storage)] == [LedgerOutcome.invalid]

    second = await _cycle(bundle, storage, registry, executor, transport, _NOW + timedelta(minutes=1))
    assert (second.reasoned, second.limits.tripped, transport.calls) == (False, True, 1)
    storage.close()


async def test_max_calls_window_bounds(tmp_path):
    # 3 attempts per cycle (default max_retries 2) against a cap of 4: cycle 0
    # spends 3 and parks errored, cycle 1 trips before its second attempt, and
    # cycle 2 never reaches the model.
    bundle = _bundle({"max_calls": 4, "window": "1d"})
    storage, registry, executor = _store(tmp_path, bundle)
    transport = _Transport([_INVALID])

    results = [
        await _cycle(bundle, storage, registry, executor, transport, _NOW + timedelta(minutes=i))
        for i in range(3)
    ]

    assert transport.calls == 4
    assert [r.reasoned for r in results] == [True, True, False]
    assert [r.limits.tripped for r in results] == [False, True, True]
    assert results[0].emission_errors and results[1].emission_errors == []
    usage = storage.audit_window_usage(_NOW - timedelta(days=1), _NOW + timedelta(minutes=2))
    assert usage.calls == 4
    storage.close()


async def test_max_tokens_binds_each_retry(tmp_path):
    # 150 tokens a call against a cap of 200: the second attempt starts at 150
    # (under the cap), the third would start at 300 and is never made.
    bundle = _bundle({"max_tokens": 200, "window": "1d"}, output_schema={"max_retries": 5})
    storage, registry, executor = _store(tmp_path, bundle)
    usage = TokenUsage(prompt_tokens=100, completion_tokens=50, total_tokens=150)
    transport = _Transport([_INVALID], usage=usage)

    result = await _cycle(bundle, storage, registry, executor, transport, _NOW)

    assert transport.calls == 2
    assert result.limits.tripped is True
    assert "max_tokens reached: 300 tokens >= cap 200" in result.limits.reason
    assert result.emission_errors == []
    storage.close()


# --- a tripped breaker leaves a durable record -------------------------------


async def test_trip_writes_durable_row(tmp_path):
    bundle = _bundle({"max_calls": 2, "window": "1d"})
    storage, registry, executor = _store(tmp_path, bundle)
    transport = _Transport([_VALID])

    results = [
        await _cycle(bundle, storage, registry, executor, transport, _NOW + timedelta(minutes=i))
        for i in range(3)
    ]
    assert results[2].limits.tripped is True  # the pin this record rides on

    [trip] = storage.query_limit_trips()
    assert trip.cap is LimitsCap.max_calls
    assert trip.window == "1d"
    assert "max_calls" in trip.reason
    assert trip.timestamp == _NOW + timedelta(minutes=2)
    # Tagged with its own cycle -- the tripped (third) cycle never got far
    # enough to write an `inferred` row of its own (the check is the very
    # first thing it does), so the trip's id is disjoint from every prior
    # successful cycle's own `inferred` rows.
    prior_calls = _calls(storage)
    assert len(prior_calls) == 2  # the two successful cycles, not the tripped one
    assert trip.cycle_id is not None
    assert trip.cycle_id not in {r.cycle_id for r in prior_calls}
    storage.close()


async def test_untripped_writes_no_trip_row(tmp_path):
    bundle = _bundle({"max_calls": 5, "window": "1d"})
    storage, registry, executor = _store(tmp_path, bundle)
    transport = _Transport([_VALID])

    await _cycle(bundle, storage, registry, executor, transport, _NOW)

    assert storage.query_limit_trips() == []
    storage.close()


async def test_mid_retry_trip_one_row(tmp_path):
    # Same scenario as `test_retries_never_overshoot_calls`:
    # the trip fires from inside the retry loop (`_LimitsTripped`), not the
    # pre-reasoning check -- still recorded exactly once.
    bundle = _bundle({"max_calls": 1, "window": "1d"}, output_schema={"max_retries": 20})
    storage, registry, executor = _store(tmp_path, bundle)
    transport = _Transport([_INVALID])

    first = await _cycle(bundle, storage, registry, executor, transport, _NOW)

    assert first.limits.tripped is True
    [trip] = storage.query_limit_trips()
    assert trip.cap is LimitsCap.max_calls
    assert trip.window == "1d"
    storage.close()


# --- the row itself (ADR 0013 §5) ---------------------------


@pytest.mark.parametrize("payloads", ["full", "lean"])
async def test_call_row_shape(tmp_path, payloads):
    bundle = _bundle({}, audit={"payloads": payloads})
    storage, registry, executor = _store(tmp_path, bundle)
    raw_usage = {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150, "cost": 0.0012}
    transport = _Transport(
        [_VALID],
        usage=TokenUsage(prompt_tokens=100, completion_tokens=50, total_tokens=150),
        raw={"id": "resp-1", "usage": raw_usage},
    )

    await _cycle(bundle, storage, registry, executor, transport, _NOW)

    [row] = _calls(storage)
    assert row.proposal_id.startswith("call-")
    assert row.timestamp == _NOW  # the cycle clock `check_limits` windows on
    assert row.outcome is LedgerOutcome.success
    assert row.gen_ai_request_model == "requested-model"
    assert row.gen_ai_response_model == "served-model"
    assert (row.gen_ai_usage_input_tokens, row.gen_ai_usage_output_tokens) == (100, 50)
    assert row.token_usage == raw_usage  # the provider's raw payload, `cost` included
    # The attempt's own wall-clock duration, never gated by
    # `audit.payloads` either -- present identically under both policies.
    assert isinstance(row.gen_ai_client_operation_duration, float)
    assert row.gen_ai_client_operation_duration >= 0.0
    # Neither payload column, under any policy.
    assert row.model_output is None and row.context_ref is None
    storage.close()


async def test_token_usage_normalized_fallback(tmp_path):
    # mlx shape: usage counted by the transport, no provider `usage` dict in `raw`.
    bundle = _bundle({})
    storage, registry, executor = _store(tmp_path, bundle)
    usage = TokenUsage(prompt_tokens=7, completion_tokens=3, total_tokens=10)
    transport = _Transport([_VALID], usage=usage, raw={"generation_tps": 42.0})

    await _cycle(bundle, storage, registry, executor, transport, _NOW)

    [row] = _calls(storage)
    assert row.token_usage == usage.model_dump()
    storage.close()


async def test_call_rows_never_recoverable(tmp_path):
    bundle = _bundle({})
    storage, registry, executor = _store(tmp_path, bundle)
    transport = _Transport([_INVALID, _VALID])

    await _cycle(bundle, storage, registry, executor, transport, _NOW)

    assert len(_calls(storage)) == 2
    assert storage.recoverable_proposals() == {}
    assert storage.pending_release() == []
    archive = audit_ledger.archive_settled(
        storage._conn, _NOW + timedelta(seconds=1), tmp_path, "limits-loop.sqlite3"
    )
    assert archive is not None
    with gzip.open(archive, "rt") as f:
        archived = [json.loads(line) for line in f]
    assert [r["checkpoint_stage"] for r in archived] == ["inferred", "inferred"]
    assert _calls(storage) == []
    storage.close()


# --- the fleet bundle's export projection returns the same rows ------------------


def test_fleet_export_unchanged_by_calls(tmp_path):
    fleet = load_bundle("tests/bundles/bundle.fleet.yaml")
    projection = "restart_decisions"
    storage = SqliteStorageBackend(fleet, base_dir=tmp_path)
    for stage in (
        CheckpointStage.proposed, CheckpointStage.validated,
        CheckpointStage.approved, CheckpointStage.executed,
    ):
        storage.write_audit(
            AuditEntry(
                proposal_id="prop-1", timestamp=_NOW, checkpoint_stage=stage,
                outcome=LedgerOutcome.success if stage is CheckpointStage.executed else None,
                context_ref="cycle-1", model_output={"method": "restart"},
            )
        )

    def exported() -> list[dict]:
        rows = list(export_projection(fleet, projection, tmp_path))
        for row in rows:
            row["meta"].pop("loom.exported_at")
        return rows

    before = exported()
    for outcome in (LedgerOutcome.success, LedgerOutcome.invalid, LedgerOutcome.transport_error):
        storage.write_audit(
            AuditEntry(
                proposal_id=f"call-{outcome.value}", timestamp=_NOW,
                checkpoint_stage=CheckpointStage.inferred, outcome=outcome,
                gen_ai_request_model=fleet.inference.model,
            )
        )

    assert [r["meta"]["loom.proposal_id"] for r in before] == ["prop-1"]
    assert exported() == before
    storage.close()

"""`loom.safety.release` — the engine-side lifecycle logic (ADR 0003 §7): list what
the gate holds pending, then resolve one proposal by approving (re-validate/
re-gate/execute) or rejecting it.

Covers the DoD: listable while parked; approve re-evaluates measures/gate then
executes and records the approving actor; approve fails naming why when the
gate's condition no longer holds, without executing; reject never executes and
records its actor; two releases of the same proposal (or approve-after-reject)
are impossible, asserted off ledger state; a process restart (a fresh
Registry/Executor/SqliteStorageBackend over the same file) leaves a pending
proposal releasable exactly once. A `deny` capability whose
condition reads a NO_DATA measure is rejected, never parked or approved.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from loom.audit.ledger import CheckpointStage
from loom.contracts import (
    Aggregation,
    ActionProposal,
    ApprovalMode,
    AuditColumn,
    AuditConfig,
    AuditPayloads,
    Bundle,
    Capability,
    Envelope,
    MeasureSpec,
    OnConflict,
    Principal,
    PrincipalKind,
    RiskTier,
)
from loom.safety import NO_DATA, release
from loom.safety.executor import Executor
from loom.safety.gate import GateDecision, evaluate_gate
from loom.safety.registry import Registry
from loom.storage import SqliteStorageBackend

from .support import make_bundle, park, transfer_cap, wire
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _never_called_handler(**kwargs):
    raise AssertionError("handler must not be invoked for a rejected/denied release")


# Module-level so `_SLOW_CALLS.clear()` at each concurrency test's start is
# the reset -- the handler itself is resolved by dotted 'pkg.module:func'
# path (Registry._resolve_handler), so it can't be a per-test closure.
_SLOW_CALLS: list[int] = []


async def _slow_handler(**kwargs):
    _SLOW_CALLS.append(1)
    await asyncio.sleep(0.05)
    return {"echo": kwargs}


TRANSFER_CAP = transfer_cap(condition="m.big_spend_count == 0")

SLOW_TRANSFER_CAP = TRANSFER_CAP.model_copy(
    update={"handler": "tests.test_safety_release:_slow_handler"}
)


def _bundle(capabilities=None, **overrides) -> Bundle:
    defaults = dict(
        measures={
            "big_spend_count": MeasureSpec(
                aggregation=Aggregation.count, filter="type == 'big_spend'", default=0
            ),
        },
        capabilities=[TRANSFER_CAP] if capabilities is None else capabilities,
    )
    return make_bundle("release-test", **{**defaults, **overrides})


def _rig(tmp_path, capabilities=None, **overrides):
    """A fresh (bundle, storage, registry, executor) rig, all over the same
    on-disk SQLite file -- `tmp_path` is the seam a restart-safety test reopens."""
    bundle = _bundle(capabilities, **overrides)
    return (bundle, *wire(tmp_path, bundle))


def _human_actor() -> Principal:
    return Principal(id="operator-1", kind=PrincipalKind.human, authenticated=True)


# --- list_pending ----------------------------------------------------------------


async def test_list_pending_projects_parked(tmp_path):
    bundle, storage, registry, executor = _rig(tmp_path)
    await park(executor, "p-1", amount=42, reason="needs a treasurer")

    pending = release.list_pending(storage)

    assert len(pending) == 1
    p = pending[0]
    assert p.proposal_id == "p-1"
    assert p.method == "transfer"
    assert p.params == {"amount": 42}
    assert p.rationale == "r"
    assert p.reason == "needs a treasurer"


async def test_list_pending_empty(tmp_path):
    _, storage, _, _ = _rig(tmp_path)
    assert release.list_pending(storage) == []


async def test_list_pending_excludes_executed(tmp_path):
    bundle, storage, registry, executor = _rig(tmp_path)
    proposal = ActionProposal(method="transfer", params={"amount": 1}, rationale="r")
    await executor.run(proposal, "p-auto", GateDecision(mode=ApprovalMode.auto))
    assert release.list_pending(storage) == []


# --- approve: happy path -----------------------------------------------------------


async def test_approve_executes_records_actor(tmp_path):
    bundle, storage, registry, executor = _rig(tmp_path)
    await park(executor, "p-2", amount=42)
    actor = _human_actor()

    result = await release.approve(bundle, storage, registry, executor, proposal_id="p-2", actor=actor)

    assert result.checkpoint_stage.value == "executed"
    assert result.outcome == "success"
    assert result.result == {"echo": {"amount": 42}}

    rows = storage.query_audit(proposal_id="p-2")
    assert [r.checkpoint_stage.value for r in rows] == [
        "proposed", "validated", "validated", "approved", "executed"
    ]
    approved_row = rows[-2]
    assert approved_row.validation_result["released_by"]["id"] == "operator-1"
    assert approved_row.validation_result["release_action"] == "approve"


async def test_run_actor_releases_nothing(tmp_path):
    """Regression: a run's token could release an ordinary proposal, since only its own escalations were guarded.
    A run releases nothing: neither approve nor reject takes its token, and the proposal stays parked."""
    bundle, storage, registry, executor = _rig(tmp_path)
    await park(executor, "p-run", amount=42)
    run = Principal(id="run-00000000-0000", kind=PrincipalKind.service, authenticated=True)

    with pytest.raises(release.NotAnApprover):
        await release.approve(bundle, storage, registry, executor, proposal_id="p-run", actor=run)
    with pytest.raises(release.NotAnApprover):
        await release.reject(storage, executor, proposal_id="p-run", actor=run)

    assert [p.proposal_id for p in release.list_pending(storage)] == ["p-run"]


# --- approve: condition no longer holds -> fails, never executes -------------------


async def test_approve_condition_fails_now(tmp_path):
    bundle, storage, registry, executor = _rig(tmp_path)
    await park(executor, "p-3", amount=42)

    # Flip the measure the capability's condition reads: at park time
    # big_spend_count was 0 (condition true); now write a matching row so
    # re-evaluation at release time sees it as false.
    storage.write_envelope(
        Envelope(id="e1", source="test", type="big_spend", timestamp=_T0, ingested_at=_T0),
        OnConflict.update,
    )

    result = await release.approve(
        bundle, storage, registry, executor, proposal_id="p-3", actor=_human_actor()
    )

    assert result.checkpoint_stage.value == "failed"
    assert result.outcome == "rejected"
    assert "big_spend_count" in result.errors[0]

    rows = storage.query_audit(proposal_id="p-3")
    assert rows[-1].checkpoint_stage.value == "failed"
    assert rows[-1].outcome == "rejected"
    assert "approved" not in [r.checkpoint_stage.value for r in rows]
    assert "executed" not in [r.checkpoint_stage.value for r in rows]


async def test_approve_fails_when_revalidate_fails(tmp_path):
    # Simulate a bundle revision where the capability no longer exists: the
    # proposal parked under the original registry, but release re-validates
    # against a *different* one -- proves the re-validate call is real, not
    # a pass-through.
    bundle, storage, registry, executor = _rig(tmp_path)
    await park(executor, "p-4", amount=42)

    empty_bundle = _bundle(capabilities=[])
    empty_registry = Registry(empty_bundle)

    result = await release.approve(
        bundle, storage, empty_registry, executor, proposal_id="p-4", actor=_human_actor()
    )

    assert result.checkpoint_stage.value == "failed"
    assert result.outcome == "invalid"
    assert any("unknown capability method" in e for e in result.errors)


# --- a deny floor stays deny on a cold start (ADR 0003 §4) -------------------

# The condition reads a measure with no `default`: NO_DATA on an empty store.
COLD_DENY_CAP = Capability(
    method="transfer",
    risk=RiskTier.dangerous,
    approval=ApprovalMode.deny,
    condition="m.fresh_count == 0",
    params_schema=TRANSFER_CAP.params_schema,
    handler="tests.test_safety_release:_never_called_handler",
)
_COLD_MEASURES = {"fresh_count": MeasureSpec(aggregation=Aggregation.count)}


async def test_cold_start_deny_rejected(tmp_path):
    bundle, storage, registry, executor = _rig(
        tmp_path, capabilities=[COLD_DENY_CAP], measures=_COLD_MEASURES
    )
    measures = storage.compute_measures(bundle.measures, now=_T0)
    assert measures["fresh_count"] is NO_DATA

    proposal = ActionProposal(method="transfer", params={"amount": 1}, rationale="r")
    decision = evaluate_gate(COLD_DENY_CAP, _human_actor(), measures, proposal)
    result = await executor.run(proposal, "p-cold", decision)

    assert result.outcome == "rejected"
    assert release.list_pending(storage) == []


async def test_approve_regates_parked_deny(tmp_path):
    # A row the old gate parked (NO_DATA -> human over a deny floor): approving
    # re-runs the gate, which now keeps the floor, so the handler never runs.
    bundle, storage, registry, executor = _rig(
        tmp_path, capabilities=[COLD_DENY_CAP], measures=_COLD_MEASURES
    )
    await park(executor, "p-stale", amount=1)

    result = await release.approve(
        bundle, storage, registry, executor, proposal_id="p-stale", actor=_human_actor(), now=_T0
    )

    assert result.outcome == "rejected"
    assert "fresh_count" in result.errors[0]
    assert "executed" not in [r.checkpoint_stage.value for r in storage.query_audit(proposal_id="p-stale")]


# --- reject: never executes, records actor -----------------------------------------


async def test_reject_never_executes(tmp_path):
    never_cap = TRANSFER_CAP.model_copy(
        update={"handler": "tests.test_safety_release:_never_called_handler"}
    )
    bundle, storage, registry, executor = _rig(tmp_path, capabilities=[never_cap])
    await park(executor, "p-5", amount=42)

    result = await release.reject(storage, executor, proposal_id="p-5", actor=_human_actor())

    assert result.checkpoint_stage.value == "failed"
    assert result.outcome == "rejected"

    rows = storage.query_audit(proposal_id="p-5")
    assert rows[-1].validation_result["released_by"]["id"] == "operator-1"
    assert rows[-1].validation_result["release_action"] == "reject"
    assert "executed" not in [r.checkpoint_stage.value for r in rows]


# --- cycle_id: the proposing cycle's id survives to release ------------------------


async def test_approve_tags_gate_rows_cycle_id(tmp_path):
    """A human approves through `/proposals` -- a different call, often a
    different process, from the cycle that parked the proposal. The gate
    rows `approve` writes must carry THAT cycle's id, read back off the
    parked `proposed` row, never any ambient state on this call's own
    `storage`/`executor` (the governor's finding: a prior ambient-state
    design left these null)."""
    bundle, storage, registry, executor = _rig(tmp_path)
    await park(executor, "p-cyc-1", amount=42, cycle_id="cycle-origin-1")

    await release.approve(bundle, storage, registry, executor, proposal_id="p-cyc-1", actor=_human_actor())

    rows = storage.query_audit(proposal_id="p-cyc-1")
    gate_stages = {CheckpointStage.approved, CheckpointStage.executed}
    gate_rows = [r for r in rows if r.checkpoint_stage in gate_stages]
    assert len(gate_rows) == 2  # sanity: approved + executed both landed
    assert all(r.cycle_id == "cycle-origin-1" for r in gate_rows)


async def test_reject_tags_gate_row_cycle_id(tmp_path):
    bundle, storage, registry, executor = _rig(tmp_path)
    await park(executor, "p-cyc-2", amount=42, cycle_id="cycle-origin-2")

    await release.reject(storage, executor, proposal_id="p-cyc-2", actor=_human_actor())

    rows = storage.query_audit(proposal_id="p-cyc-2")
    assert rows[-1].checkpoint_stage is CheckpointStage.failed
    assert rows[-1].cycle_id == "cycle-origin-2"


async def test_approve_cycle_id_payloads_drop(tmp_path):
    """`cycle_id` is never gated by `audit.payloads` (ADR 0013 §6) --
    unlike `context_ref`, which a `custom` policy here drops by naming only
    `model_output` in `keep` (a `human`-approval capability needs that one
    kept, see `Bundle`'s own validator, so `lean` itself isn't releasable).
    `release.approve` must still read the real `cycle_id` back (not the
    now-null `context_ref`) and thread it through."""
    bundle = _bundle(
        audit=AuditConfig(payloads=AuditPayloads.custom, keep=[AuditColumn.model_output])
    )
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    registry = Registry(bundle)
    executor = Executor(registry, storage, audit=bundle.audit)
    await park(executor, "p-lean-cyc", amount=42, cycle_id="cycle-lean")

    proposed = storage.query_audit(proposal_id="p-lean-cyc")[0]
    assert proposed.context_ref is None  # dropped by the lean policy
    assert proposed.cycle_id == "cycle-lean"  # never gated

    await release.approve(bundle, storage, registry, executor, proposal_id="p-lean-cyc", actor=_human_actor())

    rows = storage.query_audit(proposal_id="p-lean-cyc")
    assert rows[-1].checkpoint_stage is CheckpointStage.executed
    assert rows[-1].cycle_id == "cycle-lean"


# --- restart safety: executable exactly once ---------------------------------------


async def test_double_approve_is_impossible(tmp_path):
    bundle, storage, registry, executor = _rig(tmp_path)
    await park(executor, "p-6", amount=42)
    actor = _human_actor()

    first = await release.approve(bundle, storage, registry, executor, proposal_id="p-6", actor=actor)
    assert first.checkpoint_stage.value == "executed"

    with pytest.raises(release.ProposalNotReleasable, match="not parked at the gate"):
        await release.approve(bundle, storage, registry, executor, proposal_id="p-6", actor=actor)


async def test_approve_after_reject_is_impossible(tmp_path):
    never_cap = TRANSFER_CAP.model_copy(
        update={"handler": "tests.test_safety_release:_never_called_handler"}
    )
    bundle, storage, registry, executor = _rig(tmp_path, capabilities=[never_cap])
    await park(executor, "p-7", amount=42)
    actor = _human_actor()

    await release.reject(storage, executor, proposal_id="p-7", actor=actor)

    with pytest.raises(release.ProposalNotReleasable, match="not parked at the gate"):
        await release.approve(bundle, storage, registry, executor, proposal_id="p-7", actor=actor)


async def test_unknown_proposal_raises(tmp_path):
    bundle, storage, registry, executor = _rig(tmp_path)
    with pytest.raises(release.UnknownProposal, match="no such proposal"):
        await release.approve(bundle, storage, registry, executor, proposal_id="nope", actor=_human_actor())
    with pytest.raises(release.UnknownProposal, match="no such proposal"):
        await release.reject(storage, executor, proposal_id="nope", actor=_human_actor())


async def test_restart_releases_exactly_once(tmp_path):
    bundle, storage, registry, executor = _rig(tmp_path)
    await park(executor, "p-8", amount=7)
    storage.close()

    # A fresh process: new bundle/storage/registry/executor instances over the
    # same on-disk file -- nothing in-memory carries over.
    bundle2, storage2, registry2, executor2 = _rig(tmp_path)
    try:
        pending = release.list_pending(storage2)
        assert [p.proposal_id for p in pending] == ["p-8"]

        result = await release.approve(
            bundle2, storage2, registry2, executor2, proposal_id="p-8", actor=_human_actor()
        )
        assert result.checkpoint_stage.value == "executed"
        assert release.list_pending(storage2) == []

        with pytest.raises(release.ProposalNotReleasable):
            await release.approve(
                bundle2, storage2, registry2, executor2, proposal_id="p-8", actor=_human_actor()
            )
    finally:
        storage2.close()


# --- concurrency: two releases of the same proposal must not both execute -----
#
# `_require_parked` and everything up to `await
# executor._invoke`/`_write` is ordinary `async def` code with no `await` of
# its own before that point -- nothing yields the event loop, so a second
# concurrent call can't observe the first call's write until the first call
# actually reaches an `await`. A slow async handler makes that window wide
# enough for `asyncio.gather` to land both calls inside it, proving the race
# without relying on timing luck for the *assertion* (the lock closes the
# window; the sleep only needs to be wide enough for both coroutines to have
# started before either awaits `_invoke`, which cooperative scheduling
# already guarantees for two `gather`ed coroutines hitting the same `await`
# point in sequence).
#
# Each test below re-seats `release._RELEASE_LOCK` to a fresh `asyncio.Lock()`
# first -- a TEST-ONLY accommodation, not a production concern: a real
# deployment runs one `python -m loom.api` process with exactly one event
# loop for its whole lifetime, so the module-level lock binds to that loop
# once (on its first *contended* acquire) and stays valid forever. pytest-
# asyncio instead hands each test function its own fresh event loop
# (`asyncio_default_test_loop_scope=function`), and `asyncio.Lock` binds
# itself to whichever loop first contends it (cpython's `_get_loop()`) --
# reusing the same module-level `Lock` object across two *contended* tests
# under two different loops raises "bound to a different event loop", a
# harness artifact this reset avoids without touching the lock's real,
# correct production shape.


async def test_concurrent_double_approve_once(tmp_path):
    release._RELEASE_LOCK = asyncio.Lock()
    _SLOW_CALLS.clear()
    bundle, storage, registry, executor = _rig(tmp_path, capabilities=[SLOW_TRANSFER_CAP])
    await park(executor, "p-9", amount=42)
    actor = _human_actor()

    results = await asyncio.gather(
        release.approve(bundle, storage, registry, executor, proposal_id="p-9", actor=actor),
        release.approve(bundle, storage, registry, executor, proposal_id="p-9", actor=actor),
        return_exceptions=True,
    )

    assert len(_SLOW_CALLS) == 1  # the handler ran exactly once, never twice

    successes = [r for r in results if isinstance(r, release.ReleaseResult)]
    failures = [r for r in results if isinstance(r, BaseException)]
    assert len(successes) == 1
    assert successes[0].checkpoint_stage.value == "executed"
    assert len(failures) == 1
    assert isinstance(failures[0], release.ProposalNotReleasable)

    rows = storage.query_audit(proposal_id="p-9")
    terminal = [r for r in rows if r.checkpoint_stage.value in ("executed", "failed")]
    assert len(terminal) == 1  # a single resolution on the ledger, not two
    assert terminal[0].checkpoint_stage.value == "executed"


async def test_concurrent_approve_reject_one_wins(tmp_path):
    release._RELEASE_LOCK = asyncio.Lock()
    _SLOW_CALLS.clear()
    bundle, storage, registry, executor = _rig(tmp_path, capabilities=[SLOW_TRANSFER_CAP])
    await park(executor, "p-10", amount=42)
    actor = _human_actor()

    results = await asyncio.gather(
        release.approve(bundle, storage, registry, executor, proposal_id="p-10", actor=actor),
        release.reject(storage, executor, proposal_id="p-10", actor=actor),
        return_exceptions=True,
    )

    successes = [r for r in results if isinstance(r, release.ReleaseResult)]
    failures = [r for r in results if isinstance(r, BaseException)]
    assert len(successes) == 1
    assert len(failures) == 1
    assert isinstance(failures[0], release.ProposalNotReleasable)
    assert len(_SLOW_CALLS) <= 1  # the handler ran only if approve was the winner

    rows = storage.query_audit(proposal_id="p-10")
    terminal = [r for r in rows if r.checkpoint_stage.value in ("executed", "failed")]
    assert len(terminal) == 1


async def test_release_lock_held_across_approve(tmp_path):
    """Directly proves `approve()` acquires and holds `_RELEASE_LOCK` across
    its body. The two tests above cannot isolate this on their own: `Executor.
    _invoke` already writes the intermediate `approved` checkpoint BEFORE
    awaiting the handler, which independently closes the specific "handler
    runs twice" race window regardless of the lock -- probed directly (three
    independent reproductions: a bare `asyncio.gather` of two direct
    `approve()` calls, the same wrapped in a fresh per-call `asyncio.Lock()`,
    and a full end-to-end `httpx.ASGITransport` request pair against the real
    FastAPI app -- all three showed exactly one handler invocation even with
    the lock entirely removed). This test instead holds `_RELEASE_LOCK`
    externally and proves a concurrent `approve()` call genuinely blocks on
    it rather than racing past -- a mutation that drops `async with
    _RELEASE_LOCK:` from `approve`'s body fails this test immediately
    (verified below)."""
    release._RELEASE_LOCK = asyncio.Lock()
    bundle, storage, registry, executor = _rig(tmp_path)
    await park(executor, "p-11", amount=1)
    actor = _human_actor()

    order: list[str] = []

    async def hold_lock_then_release():
        async with release._RELEASE_LOCK:
            order.append("external-acquired")
            await asyncio.sleep(0.05)
            order.append("external-released")

    async def call_approve():
        await asyncio.sleep(0.01)  # let the external holder acquire first
        result = await release.approve(
            bundle, storage, registry, executor, proposal_id="p-11", actor=actor
        )
        order.append("approve-returned")
        return result

    holder_task = asyncio.create_task(hold_lock_then_release())
    approve_task = asyncio.create_task(call_approve())
    _, result = await asyncio.gather(holder_task, approve_task)

    # approve() only returned AFTER the external holder released the lock --
    # proves it genuinely waited on `_RELEASE_LOCK`, never raced past it.
    assert order.index("external-released") < order.index("approve-returned")
    assert result.checkpoint_stage.value == "executed"

"""Executor (`loom.safety.executor`) — DESIGN.md §6 stage 4.

Covers the DoD (`docs/briefs/safety-pipeline/03-executor.md`): the happy path
writes the full ordered `checkpoint_stage` sequence; a `deny` decision lands a
`failed`/`rejected` row; a `human` decision parks (latest row stays
`validated`, shows up in `recoverable_proposals`); a handler exception is
contained as a `failed`/`handler_error` row; a `Capability.returns` violation
is a `failed`/`invalid_result` row naming the mismatch; a `Registry.validate()`
failure never reaches the gate/handler at all.

Also covers the `payloads` DoD (ADR 0013 §7): `full`/`lean`/`custom` each write
exactly the payload columns the policy names, asserted by reading rows back
out of SQLite; the non-knobs stay present under every policy; the erasure v1
posture (ADR 0008 §3 — `erasure_key_id` NULL always) is asserted, not assumed.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from loom.audit import CheckpointStage
from loom.contracts import (
    ActionProposal,
    ApprovalMode,
    AuditColumn,
    AuditConfig,
    AuditPayloads,
    Bundle,
    Capability,
    ErasureScope,
    RiskTier,
)
from loom.safety.executor import Executor
from loom.safety.gate import GateDecision
from loom.safety.registry import Registry
from loom.storage import SqliteStorageBackend

from .support import make_bundle
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)


# --- module-level handlers, resolved by dotted 'pkg.module:func' path --------


def _raising_handler(**kwargs):
    raise ValueError("handler blew up")


def _bad_shape_handler(**kwargs):
    return "not-an-object"  # violates an object-shaped `returns` schema


async def _async_echo_handler(**kwargs):
    return {"echo": kwargs, "async": True}


def _never_called_handler(**kwargs):
    raise AssertionError("handler must not be invoked for a non-auto decision")


# --- fixtures ------------------------------------------------------------------


def _bundle(capabilities: list[Capability], **overrides) -> Bundle:
    return make_bundle("executor-test", capabilities=capabilities, **overrides)


ECHO_CAP = Capability(
    method="echo",
    risk=RiskTier.mutating,
    approval=ApprovalMode.auto,
    params_schema={
        "type": "object",
        "properties": {"msg": {"type": "string"}},
        "required": ["msg"],
        "additionalProperties": False,
    },
    handler="tests.support:echo_handler",
)


def _executor(
    tmp_path, capabilities, *, audit: AuditConfig | None = None
) -> tuple[Executor, SqliteStorageBackend]:
    bundle_kwargs = {} if audit is None else {"audit": audit}
    bundle = _bundle(capabilities, **bundle_kwargs)
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    registry = Registry(bundle)
    # Mirrors `core/__main__.py`'s production wiring (`Executor(registry,
    # storage, audit=bundle.audit)`) rather than passing `audit` a second,
    # independent time — the bundle's own config is what reaches the executor.
    return Executor(registry, storage, audit=bundle.audit), storage


def _rows(storage: SqliteStorageBackend, proposal_id: str):
    return storage.query_audit(proposal_id=proposal_id)


# --- happy path: full ordered stage sequence -----------------------------------


async def test_happy_path_stage_sequence(tmp_path):
    executor, storage = _executor(tmp_path, [ECHO_CAP])
    proposal = ActionProposal(method="echo", params={"msg": "hi"}, rationale="r")
    decision = GateDecision(mode=ApprovalMode.auto)

    result = await executor.run(proposal, "p-1", decision)

    assert result.checkpoint_stage is CheckpointStage.executed
    assert result.outcome == "success"
    assert result.result == {"echo": {"msg": "hi"}}

    rows = _rows(storage, "p-1")
    assert [r.checkpoint_stage for r in rows] == [
        CheckpointStage.proposed,
        CheckpointStage.validated,
        CheckpointStage.approved,
        CheckpointStage.executed,
    ]
    assert rows[-1].outcome == "success"


# --- deny: failed/rejected row, never reaches the handler ----------------------


async def test_deny_lands_rejected_no_handler(tmp_path):
    executor, storage = _executor(tmp_path, [ECHO_CAP])
    proposal = ActionProposal(method="echo", params={"msg": "hi"}, rationale="r")
    decision = GateDecision(mode=ApprovalMode.deny, reason="over budget")

    result = await executor.run(proposal, "p-2", decision)

    assert result.checkpoint_stage is CheckpointStage.failed
    assert result.outcome == "rejected"
    assert result.errors == ["over budget"]

    rows = _rows(storage, "p-2")
    assert [r.checkpoint_stage for r in rows] == [
        CheckpointStage.proposed,
        CheckpointStage.validated,
        CheckpointStage.failed,
    ]
    assert rows[-1].outcome == "rejected"
    # never reached "approved" or "executed" — the handler was never invoked.
    assert CheckpointStage.approved not in [r.checkpoint_stage for r in rows]
    assert CheckpointStage.executed not in [r.checkpoint_stage for r in rows]


# --- human: parks, shows up in recoverable_proposals ----------------------------


async def test_human_decision_parks(tmp_path):
    executor, storage = _executor(tmp_path, [ECHO_CAP])
    proposal = ActionProposal(method="echo", params={"msg": "hi"}, rationale="r")
    decision = GateDecision(mode=ApprovalMode.human, reason="needs a treasurer")

    result = await executor.run(proposal, "p-3", decision)

    assert result.checkpoint_stage is CheckpointStage.validated
    assert result.outcome == "pending"

    rows = _rows(storage, "p-3")
    assert [r.checkpoint_stage for r in rows] == [
        CheckpointStage.proposed,
        CheckpointStage.validated,
        CheckpointStage.validated,
    ]
    assert rows[-1].outcome == "pending"
    assert rows[-1].validation_result == {"gate_reason": "needs a treasurer"}

    recoverable = storage.recoverable_proposals()
    assert recoverable["p-3"] is CheckpointStage.validated


# --- handler exception: contained as a failed/handler_error row ----------------

RAISING_CAP = Capability(
    method="explode",
    risk=RiskTier.mutating,
    approval=ApprovalMode.auto,
    handler="tests.test_executor:_raising_handler",
)


async def test_handler_exception_contained(tmp_path):
    executor, storage = _executor(tmp_path, [RAISING_CAP])
    proposal = ActionProposal(method="explode", params={}, rationale="r")
    decision = GateDecision(mode=ApprovalMode.auto)

    result = await executor.run(proposal, "p-4", decision)  # must not raise

    assert result.checkpoint_stage is CheckpointStage.failed
    assert result.outcome == "handler_error"
    assert "handler blew up" in result.errors[0]

    rows = _rows(storage, "p-4")
    assert [r.checkpoint_stage for r in rows] == [
        CheckpointStage.proposed,
        CheckpointStage.validated,
        CheckpointStage.approved,
        CheckpointStage.failed,
    ]
    assert rows[-1].outcome == "handler_error"
    assert "handler blew up" in rows[-1].validation_result["error"]


# --- returns violation: failed row naming the mismatch --------------------------

BAD_SHAPE_CAP = Capability(
    method="bad_shape",
    risk=RiskTier.mutating,
    approval=ApprovalMode.auto,
    handler="tests.test_executor:_bad_shape_handler",
    returns={"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]},
)


async def test_returns_violation_failed_row(tmp_path):
    executor, storage = _executor(tmp_path, [BAD_SHAPE_CAP])
    proposal = ActionProposal(method="bad_shape", params={}, rationale="r")
    decision = GateDecision(mode=ApprovalMode.auto)

    result = await executor.run(proposal, "p-5", decision)

    assert result.checkpoint_stage is CheckpointStage.failed
    assert result.outcome == "invalid_result"
    assert any("not of type 'object'" in e for e in result.errors)

    rows = _rows(storage, "p-5")
    assert [r.checkpoint_stage for r in rows] == [
        CheckpointStage.proposed,
        CheckpointStage.validated,
        CheckpointStage.approved,
        CheckpointStage.failed,
    ]
    assert rows[-1].outcome == "invalid_result"
    assert any("not of type 'object'" in e for e in rows[-1].validation_result["errors"])


# --- invalid proposal: never reaches the gate decision or the handler ----------


async def test_unknown_method_skips_decision(tmp_path):
    executor, storage = _executor(tmp_path, [ECHO_CAP])
    proposal = ActionProposal(method="nope", params={}, rationale="r")
    # A decision that would otherwise auto-execute — proves validate() gates first.
    decision = GateDecision(mode=ApprovalMode.auto)

    result = await executor.run(proposal, "p-6", decision)

    assert result.checkpoint_stage is CheckpointStage.failed
    assert result.outcome == "invalid"
    assert any("unknown capability method" in e for e in result.errors)

    rows = _rows(storage, "p-6")
    assert [r.checkpoint_stage for r in rows] == [
        CheckpointStage.proposed,
        CheckpointStage.failed,
    ]
    assert rows[-1].outcome == "invalid"


# --- async handler: awaited, not called blocking --------------------------------

ASYNC_ECHO_CAP = Capability(
    method="async_echo",
    risk=RiskTier.mutating,
    approval=ApprovalMode.auto,
    handler="tests.test_executor:_async_echo_handler",
)


async def test_async_handler_is_awaited(tmp_path):
    executor, storage = _executor(tmp_path, [ASYNC_ECHO_CAP])
    proposal = ActionProposal(method="async_echo", params={"msg": "hi"}, rationale="r")
    decision = GateDecision(mode=ApprovalMode.auto)

    result = await executor.run(proposal, "p-7", decision)

    assert result.checkpoint_stage is CheckpointStage.executed
    assert result.result == {"echo": {"msg": "hi"}, "async": True}


# --- parent: fail-closed by construction, never falls through to auto ----------
#
# Governor amendment: the moment ApprovalMode grew a third
# non-terminal tier (`parent`), the old fall-through (only `deny`/`human`
# special-cased, everything else executes) would have silently auto-executed
# a `parent`-gated proposal — exactly the sign-off bypass `parent` exists to
# prevent. `run()` now inverts the check: `auto` is the only mode that
# proceeds; any other mode (`human` today, `parent` here, and any future
# ApprovalMode value) takes the same pending path. This is the regression
# test for that fix — confirmed to fail (falls through and calls the handler)
# against the pre-amendment executor before the guard landed.

PARENT_GATED_CAP = Capability(
    method="parent_gated",
    risk=RiskTier.mutating,
    approval=ApprovalMode.parent,
    handler="tests.test_executor:_never_called_handler",
)


async def test_parent_pends_handler_not_run(tmp_path):
    executor, storage = _executor(tmp_path, [PARENT_GATED_CAP])
    proposal = ActionProposal(method="parent_gated", params={}, rationale="r")
    decision = GateDecision(mode=ApprovalMode.parent)

    result = await executor.run(proposal, "p-8", decision)  # must not raise

    assert result.checkpoint_stage is CheckpointStage.validated
    assert result.outcome == "pending"

    rows = _rows(storage, "p-8")
    assert [r.checkpoint_stage for r in rows] == [
        CheckpointStage.proposed,
        CheckpointStage.validated,
        CheckpointStage.validated,
    ]
    assert rows[-1].outcome == "pending"
    # never reached "approved" or "executed" -- the handler (which raises if
    # called) was never invoked, and the run still completed cleanly.
    assert CheckpointStage.approved not in [r.checkpoint_stage for r in rows]
    assert CheckpointStage.executed not in [r.checkpoint_stage for r in rows]


# --- payloads: full/lean/custom honored on the ledger write path (ADR 0013 §7) ----


async def test_full_policy_keeps_columns(tmp_path):
    executor, storage = _executor(
        tmp_path, [ECHO_CAP], audit=AuditConfig(payloads=AuditPayloads.full)
    )
    proposal = ActionProposal(method="echo", params={"msg": "hi"}, rationale="r")
    decision = GateDecision(mode=ApprovalMode.auto)

    await executor.run(proposal, "p-full", decision, context_ref="ctx-full")

    rows = _rows(storage, "p-full")
    assert rows[0].checkpoint_stage is CheckpointStage.proposed
    assert rows[0].model_output is not None
    assert all(r.context_ref == "ctx-full" for r in rows)


async def test_lean_policy_drops_columns(tmp_path):
    executor, storage = _executor(
        tmp_path, [ECHO_CAP], audit=AuditConfig(payloads=AuditPayloads.lean)
    )
    proposal = ActionProposal(method="echo", params={"msg": "hi"}, rationale="r")
    decision = GateDecision(mode=ApprovalMode.auto)

    await executor.run(proposal, "p-lean", decision, context_ref="ctx-lean")

    rows = _rows(storage, "p-lean")
    assert rows  # sanity: rows were actually written
    assert all(r.model_output is None for r in rows)
    assert all(r.context_ref is None for r in rows)
    # non-knobs unaffected: same stage trail + terminal outcome as `full`.
    assert [r.checkpoint_stage for r in rows] == [
        CheckpointStage.proposed,
        CheckpointStage.validated,
        CheckpointStage.approved,
        CheckpointStage.executed,
    ]
    assert rows[-1].outcome == "success"


async def test_custom_policy_keeps_model_output(tmp_path):
    executor, storage = _executor(
        tmp_path,
        [ECHO_CAP],
        audit=AuditConfig(payloads=AuditPayloads.custom, keep=[AuditColumn.model_output]),
    )
    proposal = ActionProposal(method="echo", params={"msg": "hi"}, rationale="r")
    decision = GateDecision(mode=ApprovalMode.auto)

    await executor.run(proposal, "p-custom-mo", decision, context_ref="ctx-custom-mo")

    rows = _rows(storage, "p-custom-mo")
    assert rows[0].model_output is not None  # named in `keep`
    assert all(r.context_ref is None for r in rows)  # not named in `keep` -> NULL


async def test_custom_policy_keeps_context_ref(tmp_path):
    executor, storage = _executor(
        tmp_path,
        [ECHO_CAP],
        audit=AuditConfig(payloads=AuditPayloads.custom, keep=[AuditColumn.context_ref]),
    )
    proposal = ActionProposal(method="echo", params={"msg": "hi"}, rationale="r")
    decision = GateDecision(mode=ApprovalMode.auto)

    await executor.run(proposal, "p-custom-cr", decision, context_ref="ctx-custom-cr")

    rows = _rows(storage, "p-custom-cr")
    assert all(r.model_output is None for r in rows)  # not named in `keep` -> NULL
    assert rows[0].context_ref == "ctx-custom-cr"  # named in `keep`


async def test_non_knobs_same_across_policies(tmp_path):
    """The checkpoint-stage trail and terminal outcome must be identical no
    matter what `payloads` names -- a policy that could vary them would make
    the safety record itself a knob (ADR 0013 §7's non-knob rule)."""
    trails = {}
    policies = {
        "full": AuditConfig(payloads=AuditPayloads.full),
        "lean": AuditConfig(payloads=AuditPayloads.lean),
        "custom": AuditConfig(payloads=AuditPayloads.custom, keep=[AuditColumn.model_output]),
    }
    for label, audit in policies.items():
        executor, storage = _executor(tmp_path, [ECHO_CAP], audit=audit)
        proposal = ActionProposal(method="echo", params={"msg": "hi"}, rationale="r")
        decision = GateDecision(mode=ApprovalMode.auto)
        await executor.run(proposal, f"p-nonknob-{label}", decision)
        rows = _rows(storage, f"p-nonknob-{label}")
        trails[label] = ([r.checkpoint_stage for r in rows], rows[-1].outcome)

    assert trails["full"] == trails["lean"] == trails["custom"]


async def test_erasure_v1_writes_no_key(tmp_path):
    """ADR 0008 §3: v1 records erasure intent only -- `erasure_key_id` must
    stay NULL on every row even when a surface opts in (`erasure: surface`),
    since no key-management exists yet. Asserted
    against the real write path, not assumed from the ADR text. A Bundle now
    refuses `erasure: surface` at load, so the opt-in is handed to the
    Executor directly: the write-path posture stays pinned beneath the refusal."""
    bundle = _bundle([ECHO_CAP])
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    executor = Executor(
        Registry(bundle),
        storage,
        audit=AuditConfig(payloads=AuditPayloads.full, erasure=ErasureScope.surface),
    )
    proposal = ActionProposal(method="echo", params={"msg": "hi"}, rationale="r")
    decision = GateDecision(mode=ApprovalMode.auto)

    await executor.run(proposal, "p-erasure", decision)

    rows = _rows(storage, "p-erasure")
    assert rows  # sanity: rows were actually written
    assert all(r.erasure_key_id is None for r in rows)


async def test_default_audit_full_unaffected(tmp_path):
    """A bundle declaring no `audit:` block defaults to `payloads: full`
    (DoD) -- and so does an `Executor` built with no `audit=` argument at
    all, matching every call site that never passed one."""
    bundle = _bundle([ECHO_CAP])
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    registry = Registry(bundle)
    executor = Executor(registry, storage)  # no audit= kwarg

    proposal = ActionProposal(method="echo", params={"msg": "hi"}, rationale="r")
    decision = GateDecision(mode=ApprovalMode.auto)
    await executor.run(proposal, "p-default", decision, context_ref="ctx-default")

    rows = _rows(storage, "p-default")
    assert rows[0].model_output is not None
    assert rows[0].context_ref == "ctx-default"


# --- handler bounds: unbounded by default, bounded per call, a handler's own TimeoutError is its error ---


async def _slow_async_handler(**kwargs):
    await asyncio.sleep(0.3)
    return {"late": True}


def _slow_sync_handler(**kwargs):
    time.sleep(0.3)
    return {"late": True}


async def _own_timeout_handler(**kwargs):
    raise TimeoutError("upstream")


def _slow_cap(method: str, handler: str) -> Capability:
    return Capability(
        method=method, risk=RiskTier.mutating, approval=ApprovalMode.auto,
        params_schema={"type": "object", "properties": {}, "additionalProperties": False},
        handler=f"tests.test_executor:{handler}",
    )


@pytest.mark.parametrize("handler", ["_slow_async_handler", "_slow_sync_handler"])
async def test_handler_unbounded_by_default(tmp_path, handler):
    # A cycle's handler outlives a 0.1 s bound and succeeds: no bound applies unless a call names one.
    executor, _storage = _executor(tmp_path, [_slow_cap("slow", handler)])
    result = await executor.run(
        ActionProposal(method="slow", params={}, rationale="r"), "p-slow", GateDecision(mode=ApprovalMode.auto),
    )
    assert result.outcome == "success" and result.result == {"late": True}


@pytest.mark.parametrize("handler", ["_slow_async_handler", "_slow_sync_handler"])
async def test_per_call_bound_fails_handler(tmp_path, handler):
    # A turn's own bound (`handler_timeout`) fails the same handler, async or run in a thread, as a timeout.
    executor, storage = _executor(tmp_path, [_slow_cap("slow", handler)])
    result = await executor.run(
        ActionProposal(method="slow", params={}, rationale="r"), "p-bound",
        GateDecision(mode=ApprovalMode.auto), handler_timeout=0.05,
    )
    assert result.outcome == "handler_error"
    assert "did not return within 0.05 s" in result.errors[0]
    assert _rows(storage, "p-bound")[-1].outcome == "handler_error"


async def test_handler_own_timeout_is_error(tmp_path):
    # A TimeoutError the handler raises itself is a handler error naming that error, not a bound that fired.
    executor, _storage = _executor(tmp_path, [_slow_cap("own", "_own_timeout_handler")])
    result = await executor.run(
        ActionProposal(method="own", params={}, rationale="r"), "p-own",
        GateDecision(mode=ApprovalMode.auto), handler_timeout=5.0,
    )
    assert result.outcome == "handler_error"
    assert result.errors == ["TimeoutError: upstream"]


# --- an adopted run's close: checked as `_invoke` checks it, and written once ----

ADOPT_CAP = Capability(
    method="adopt",
    risk=RiskTier.mutating,
    approval=ApprovalMode.human,
    handler="tests.test_executor:_never_called_handler",
    returns={"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]},
)


async def _park_adopt(executor, proposal_id: str) -> None:
    """A proposal parked at the gate with no terminal row: what an earlier Loom left for the next start to close."""
    proposal = ActionProposal(method="adopt", params={}, rationale="r")
    result = await executor.run(proposal, proposal_id, GateDecision(mode=ApprovalMode.human))
    assert result.checkpoint_stage is CheckpointStage.validated


async def test_adopted_checked_against_returns(tmp_path):
    executor, storage = _executor(tmp_path, [ADOPT_CAP])
    await _park_adopt(executor, "p-adopt")

    assert executor.close_adopted("p-adopt", "adopt", result={"ok": "yes"}) is True

    last = _rows(storage, "p-adopt")[-1]
    assert last.checkpoint_stage is CheckpointStage.failed
    assert last.outcome == "invalid_result"
    assert any("not of type 'boolean'" in e for e in last.validation_result["errors"])


async def test_adopted_close_only_once(tmp_path):
    executor, storage = _executor(tmp_path, [ADOPT_CAP])
    await _park_adopt(executor, "p-once")
    assert executor.close_adopted("p-once", "adopt", result={"ok": True}) is True
    written = len(_rows(storage, "p-once"))

    assert executor.close_adopted("p-once", "adopt", result={"ok": "yes"}) is False  # a resend finds its row
    assert len(_rows(storage, "p-once")) == written
    assert _rows(storage, "p-once")[-1].checkpoint_stage is CheckpointStage.executed


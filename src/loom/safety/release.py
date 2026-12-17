"""Release — the lifecycle surface's engine-side logic (ADR 0003 §7, DESIGN.md
§12's uniform half): list what the gate holds pending, then resolve one
proposal by approving (re-validate/re-gate/execute) or rejecting it.
`api/lifecycle.py` is the HTTP-facing router that calls into this module,
closing over the same `Registry`/`Executor`/`StorageBackend` `api.app.
create_app` already builds once per bundle — this module never touches
FastAPI, only the safety pipeline's own pure functions.

`approve` reuses `Registry.validate` and `safety.gate.evaluate_gate`
UNCHANGED: recompute measures, re-run both, then execute
through `Executor._invoke` (the same handler-call/returns-check/ledger-write
tail `Executor.run`'s own `auto` path uses) — never a second validate/gate/
execute implementation. Every write goes through `Executor._write`/`_invoke`
so the payload-column policy those own (ADR 0013 §7) applies uniformly to
release-written rows too.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..audit.ledger import CheckpointStage, LedgerOutcome
from ..contracts.action import ActionProposal, ApprovalMode, Principal, PrincipalKind
from ..contracts.bundle import Bundle
from ..delegated.caller import is_run_caller
from ..errors import LoomError
from ..storage.backend import StorageBackend
from ..util.time import now_utc
from .executor import Executor
from .gate import evaluate_gate
from .registry import Registry
from .zone import validate_host_timezone

__all__ = [
    "PendingProposal",
    "ReleaseResult",
    "UnknownProposal",
    "NotAnApprover",
    "require_approver",
    "require_not_a_run",
    "ProposalNotReleasable",
    "list_pending",
    "approve",
    "reject",
]

# Process-wide, held across the ENTIRE body of both `approve` and `reject`
# (acquired before `_require_parked`, released after the final ledger write).
#
# Exactly-once currently holds even without this lock: `Executor._invoke`
# writes the `approved` row SYNCHRONOUSLY, before its first `await` (the
# handler call), and the event loop is single-threaded/cooperative -- a task
# runs uninterrupted until its own first genuine suspend, so whichever
# concurrent `approve()`/`reject()` call starts first always commits that
# write before a second call gets a turn to read (verified: three
# independent reproductions, up to a real `httpx.ASGITransport` request pair
# against the live app, all showed exactly one handler invocation with this
# lock removed entirely -- see `tests/test_safety_release.py` and the
# journal). But that guarantee is INCIDENTAL, not structural: it depends on
# nothing between `_require_parked` and that write ever yielding. An async
# storage backend, or any `await` introduced ahead of that write (a future
# refactor, a slower validate/gate path), would silently reopen the race
# with no test failing except the lock-held one below. This lock upgrades
# the guarantee from incidental to structural, independent of that ordering
# -- `test_release_lock_held_across_approve` pins it directly.
#
# Full serialization, not a storage-level claim row: the API is a single
# process and human-release volume is tiny, so this is the correct v1 shape
# -- a claim row would grow the closed `CheckpointStage` vocabulary (ADR
# 0007 §4, a maintainer-gated schema change), which this fix deliberately does
# not do.
_RELEASE_LOCK = asyncio.Lock()


class UnknownProposal(LoomError):
    """No ledger row exists for the given ``proposal_id`` at all."""


class ProposalNotReleasable(LoomError):
    """``proposal_id`` exists but its latest ledger row isn't parked at the gate
    (``validated``/``outcome=pending``) — already resolved (a second approval or
    an approval after rejection), or still mid-flight with no `GateDecision` yet
    to act on. Asserts ledger state, never in-memory state (two approvals
    of one proposal must be impossible)."""


class NotAnApprover(LoomError):
    """The caller holds none of the roles the held capability's `approvers` names: nothing was released."""


def require_not_a_run(actor: Principal) -> None:
    """Refuse a release by a run's token, for any proposal: a run releases nothing (ADR 0016 rule 4). Its own escalations
    are refused by `require_escalation_releaser` too; this one covers every other proposal and every other run's."""
    if is_run_caller(actor.id):
        raise NotAnApprover(f"{actor.id!r} is a run: a run releases nothing")


def require_approver(registry: Registry, model_output: dict[str, Any] | None, *, actor: Principal) -> None:
    """Refuse a release by a caller outside the capability's `approvers`; an empty `approvers` keeps today's
    rule (any signed-in caller). A proposal whose recorded `model_output` is missing names no capability to
    check against, so it is refused rather than passed (`approve` and `reject` call this for every caller)."""
    if model_output is None:
        raise NotAnApprover(f"{actor.id!r} cannot be checked against the approvers: the proposal records no method")
    capability = registry.capability(ActionProposal.model_validate(model_output).method)
    if capability is not None and capability.approvers and not set(actor.roles) & set(capability.approvers):
        raise NotAnApprover(
            f"{actor.id!r} holds none of the roles {capability.approvers} that may release {capability.method!r}"
        )


def _escalation_origin(storage: StorageBackend, proposal_id: str) -> dict[str, Any] | None:
    """The origin a delegated escalation parked with (ADR 0016), read off the parked row; `None` for an
    ordinary proposal, which parks with none."""
    parked = storage.query_audit(proposal_id=proposal_id)[-1].validation_result or {}
    return parked.get("escalation")


def require_escalation_releaser(storage: StorageBackend, proposal_id: str, *, actor: Principal) -> None:
    """Refuse a release of a delegated escalation (ADR 0016) by the run that parked it, and a `human` one by
    anything but a person. A proposal with no origin is no escalation and passes. Called inside
    `_RELEASE_LOCK`, after `_require_parked`."""
    origin = _escalation_origin(storage, proposal_id)
    if origin is None:
        return
    if actor.id == origin["run_caller"]:
        raise NotAnApprover(f"{actor.id!r} is the run that parked this escalation: a run never releases its own")
    if origin["verdict"] == "human" and actor.kind is not PrincipalKind.human:
        raise NotAnApprover(f"{actor.id!r} is a {actor.kind.value}: a human escalation is released by a person")


@dataclass(frozen=True)
class PendingProposal:
    """One proposal currently parked at the gate — exactly what `GET /proposals`
    projects. Read straight off the ledger's own `proposed` row (the
    `ActionProposal` `Executor._write` stored as `model_output`) and the latest
    `validated`/`pending` row; never the capability registry (the uniform
    surface must not read it to list)."""

    proposal_id: str
    method: str
    params: dict[str, Any]
    rationale: str
    parked_at: datetime
    reason: str | None


@dataclass(frozen=True)
class ReleaseResult:
    """One `approve`/`reject` call's outcome — the same shape `safety.executor.
    ExecutionResult` gives a same-cycle caller, for the same reason: the durable
    record is the ledger rows this writes, this is only the synchronous handle
    back to the HTTP caller."""

    proposal_id: str
    checkpoint_stage: CheckpointStage
    outcome: LedgerOutcome | None
    result: Any | None = None
    errors: list[str] = field(default_factory=list)


def list_pending(storage: StorageBackend) -> list[PendingProposal]:
    """Every proposal parked at the gate, oldest first (`pending_release`'s own
    sort). Storage-only — see `PendingProposal` docstring."""
    out: list[PendingProposal] = []
    for proposal_id in storage.pending_release():
        rows = storage.query_audit(proposal_id=proposal_id)
        proposed = next(r for r in rows if r.checkpoint_stage is CheckpointStage.proposed)
        latest = rows[-1]
        assert proposed.model_output is not None, (
            f"proposal {proposal_id!r} is parked at the gate but its 'proposed' "
            "row carries no model_output -- unreachable given the load-time "
            "refusal pairing approval: human/parent with a payload policy that "
            "discards it (contracts/bundle.py Bundle._human_gate_needs_model_output); "
            "a corrupt ledger row otherwise"
        )
        proposal = ActionProposal.model_validate(proposed.model_output)
        reason = (latest.validation_result or {}).get("gate_reason")
        out.append(
            PendingProposal(
                proposal_id=proposal_id,
                method=proposal.method,
                params=proposal.params,
                rationale=proposal.rationale,
                parked_at=latest.timestamp,
                reason=reason,
            )
        )
    return out


def _require_parked(
    storage: StorageBackend, proposal_id: str
) -> tuple[str | None, str | None, dict[str, Any]]:
    """The parked proposal's `(context_ref, cycle_id, params)` for `method`
    lookup, after asserting its latest ledger row is exactly the park state --
    everything both `approve` and `reject` need before acting. Raises
    `UnknownProposal`/`ProposalNotReleasable` rather than returning a
    sentinel: a caller that forgets to check would otherwise silently act on
    a stale/absent proposal. `cycle_id` is read off the
    `proposed` row's own column, ungated -- unlike `context_ref`, it
    survives an `audit.payloads` policy that drops `context_ref` entirely,
    so a release long after (a different process from) the proposing cycle
    still tags its own rows with that cycle's real id, never null."""
    rows = storage.query_audit(proposal_id=proposal_id)
    if not rows:
        raise UnknownProposal(f"no such proposal: {proposal_id!r}")
    latest = rows[-1]
    if latest.checkpoint_stage is not CheckpointStage.validated or latest.outcome is not LedgerOutcome.pending:
        raise ProposalNotReleasable(
            f"proposal {proposal_id!r} is not parked at the gate (latest stage="
            f"{latest.checkpoint_stage.value!r}, outcome="
            f"{latest.outcome.value if latest.outcome is not None else None!r}) -- "
            "already resolved (a second approve/reject, or approve-after-reject), "
            "or it never reached the gate"
        )
    proposed = next(r for r in rows if r.checkpoint_stage is CheckpointStage.proposed)
    assert proposed.model_output is not None, (
        f"proposal {proposal_id!r} reached the gate but its 'proposed' row carries "
        "no model_output -- unreachable given the load-time refusal (see "
        "list_pending's own assertion); a corrupt ledger row otherwise"
    )
    return proposed.context_ref, proposed.cycle_id, proposed.model_output


async def reject(
    storage: StorageBackend, executor: Executor, *, proposal_id: str, actor: Principal
) -> ReleaseResult:
    """Reject a parked proposal: never executes, the ledger records the
    rejection with `actor`. No re-validation — the human is declining
    regardless of whether the gate's condition still holds (rejecting one by
    proposal id, after which it never executes)."""
    async with _RELEASE_LOCK:
        context_ref, cycle_id, model_output = _require_parked(storage, proposal_id)
        require_not_a_run(actor)
        require_approver(executor._registry, model_output, actor=actor)  # the registry the executor runs against
        require_escalation_releaser(storage, proposal_id, actor=actor)
        executor._write(
            proposal_id,
            CheckpointStage.failed,
            context_ref=context_ref,
            cycle_id=cycle_id,
            outcome=LedgerOutcome.rejected,
            validation_result={
                "released_by": actor.model_dump(mode="json"),
                "release_action": "reject",
            },
        )
        return ReleaseResult(proposal_id, CheckpointStage.failed, LedgerOutcome.rejected)


def _release_escalation(
    executor: Executor,
    proposal_id: str,
    context_ref: str | None,
    cycle_id: str | None,
    released_by: dict[str, Any],
) -> ReleaseResult:
    """Record the release of a delegated escalation and nothing more (ADR 0016 rule 4). Its params are the
    verdict's, not the capability's: they are neither re-validated nor handed to the handler, which would
    start a new run for `code`. The waiting runtime reads the release (`escalation_status`) and runs the tool
    itself. The `executed` row means the release executed; no tool ran here."""
    executor._write(
        proposal_id,
        CheckpointStage.approved,
        context_ref=context_ref,
        cycle_id=cycle_id,
        validation_result=released_by,
    )
    executor._write(
        proposal_id,
        CheckpointStage.executed,
        context_ref=context_ref,
        cycle_id=cycle_id,
        outcome=LedgerOutcome.success,
        validation_result=released_by,
    )
    return ReleaseResult(proposal_id, CheckpointStage.executed, LedgerOutcome.success)


async def approve(
    bundle: Bundle,
    storage: StorageBackend,
    registry: Registry,
    executor: Executor,
    *,
    proposal_id: str,
    actor: Principal,
    now: datetime | None = None,
    timezone: str | None = None,
) -> ReleaseResult:
    """Approve a parked proposal: recompute measures, re-run `Registry.validate`
    and `evaluate_gate` (both UNCHANGED, reused exactly as
    the propose-time pipeline calls them), then execute unless the re-run gate
    now denies (its condition no longer holds — reported by name, never a
    silent no-op). A delegated escalation is the exception: its release only
    records (`_release_escalation`), since its params are not the capability's.

    `timezone` is the host's IANA zone name, exactly as `run_cycle` takes it: required
    when the bundle declares `timezone: host`, refused otherwise, checked by the same
    `validate_host_timezone` before any work -- no measures computed, no ledger row
    (ADR 0012 §4). The measures' calendar periods are read in it (ADR 0004 §9)."""
    host_zone = validate_host_timezone(bundle, timezone, caller="approve")
    if host_zone is not None and now is not None and now.tzinfo is None:
        # `astimezone` below would read a naive value as this machine's local time
        raise ValueError("now must be timezone-aware (measure windows anchor on UTC)")
    async with _RELEASE_LOCK:
        context_ref, cycle_id, model_output = _require_parked(storage, proposal_id)
        require_not_a_run(actor)
        require_approver(registry, model_output, actor=actor)
        require_escalation_releaser(storage, proposal_id, actor=actor)
        released_by = {"released_by": actor.model_dump(mode="json"), "release_action": "approve"}
        if _escalation_origin(storage, proposal_id) is not None:
            return _release_escalation(executor, proposal_id, context_ref, cycle_id, released_by)
        proposal = ActionProposal.model_validate(model_output)

        if host_zone is not None:  # the same instant, seen in the host's zone (as `run_cycle` does)
            now = (now if now is not None else now_utc()).astimezone(host_zone)
        measures = storage.compute_measures(bundle.measures, now=now)
        validation = registry.validate(proposal)
        if not validation.ok:
            executor._write(
                proposal_id,
                CheckpointStage.failed,
                context_ref=context_ref,
                cycle_id=cycle_id,
                outcome=LedgerOutcome.invalid,
                validation_result={"errors": validation.errors, **released_by},
            )
            return ReleaseResult(
                proposal_id, CheckpointStage.failed, LedgerOutcome.invalid, errors=validation.errors
            )

        capability = registry.capability(proposal.method)
        assert capability is not None, "Registry.validate() returned ok=True but capability is missing"
        decision = evaluate_gate(capability, actor, measures, proposal)
        if decision.mode is ApprovalMode.deny:
            executor._write(
                proposal_id,
                CheckpointStage.failed,
                context_ref=context_ref,
                cycle_id=cycle_id,
                outcome=LedgerOutcome.rejected,
                validation_result={"gate_reason": decision.reason, **released_by},
            )
            return ReleaseResult(
                proposal_id,
                CheckpointStage.failed,
                LedgerOutcome.rejected,
                errors=[decision.reason] if decision.reason else [],
            )

        # Not `deny`: the operator's approval through this endpoint IS the
        # human sign-off `decision.mode` (still `human`/`parent` — the
        # capability's own approval floor never changes) was waiting on, so
        # execution proceeds. Still inside `_RELEASE_LOCK`: the handler runs
        # here, which is exactly the `await` a concurrent second call must
        # not race past `_require_parked` during (module docstring above).
        result = await executor._invoke(
            proposal, proposal_id, context_ref, cycle_id, approved_validation_result=released_by
        )
        return ReleaseResult(
            proposal_id,
            result.checkpoint_stage,
            result.outcome,
            result=result.result,
            errors=result.errors,
        )

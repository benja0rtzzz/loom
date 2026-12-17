"""Escalations: a `parent` or `human` verdict a delegated run reaches becomes a parked proposal of the
capability its lease binds, released through the existing `safety.release` path (`/proposals/{id}/approve`
or `reject`). Nothing here releases or executes anything: the ledger rows are written here, and a release
only records itself (`safety.release.approve`); the waiting runtime runs the tool (ADR 0016 rule 4).

The verdict's fields are not the capability's params: its params are the task, and an escalation's are the
verdict's own shape, checked by the API body (`api.delegated.EscalationBody`) and never against the
capability's `params_schema`. The capability must exist and delegate (`tools` set).

The parked mode is the stricter of the verdict and the capability's own `approval` (ADR 0003: the rank is
declaration order, `auto < parent < human < deny`), so a verdict never loosens a floor. A `deny` floor
parks as `deny`, which is recorded as `rejected` at once.

The proposal id is `uuid5(lease id, key)`: a resend finds its proposal already in the ledger and parks nothing
again, and one that names another call under the key is refused, since the ledger's row says which call it parked.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from ..audit.ledger import CheckpointStage, LedgerOutcome
from ..contracts.action import ActionProposal, ApprovalMode
from ..errors import LoomError
from .caller import is_run_caller, run_caller_id
from ..safety.executor import Executor
from ..safety.gate import GateDecision
from ..safety.registry import Registry
from ..storage.backend import StorageBackend

__all__ = [
    "CapabilityNotInBundle",
    "EscalationKeyReused",
    "NotDelegating",
    "escalation_lease_id",
    "escalation_release",
    "escalation_status",
    "is_run_caller",
    "park_escalation",
    "proposal_id_for",
    "run_caller_id",
]

# A fixed namespace for the escalation ids: `uuid5` of the lease and key under it is the same on every host.
_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "loom:delegated-escalation")


class CapabilityNotInBundle(LoomError):
    """The lease binds a capability the bundle no longer declares: nothing can be parked against it."""


class EscalationKeyReused(LoomError):
    """A resend names a key that parked a different call (another tool, input or agent): nothing is parked, and the
    first call's proposal is not handed back for this one."""


class NotDelegating(LoomError):
    """The lease binds a capability that declares no `tools`, so no delegated runtime stands behind it:
    an escalation of it would release a tool no runtime is waiting to run."""


def proposal_id_for(lease_id: str, key: str) -> str:
    return str(uuid.uuid5(_NAMESPACE, f"{lease_id}:{key}"))


def _stricter(a: ApprovalMode, b: ApprovalMode) -> ApprovalMode:
    return max(a, b, key=list(ApprovalMode).index)


async def park_escalation(
    *,
    storage: StorageBackend,
    registry: Registry,
    executor: Executor,
    lease_id: str,
    capability_method: str,
    key: str,
    verdict: Literal["parent", "human"],
    tool: str,
    tool_input: dict[str, Any],
    agent: dict[str, Any],
    reason: str,
) -> str:
    """Park one escalation as a proposal of `capability_method` and return its id. A resend under this key with the
    same tool, input and agent gets the proposal back as it stands, parked nowhere again; one naming another call is
    refused (`EscalationKeyReused`). The caller serializes concurrent calls."""
    proposal_id = proposal_id_for(lease_id, key)
    parked = storage.query_audit(proposal_id=proposal_id)
    if parked:
        _same_call(parked, key=key, tool=tool, tool_input=tool_input, agent=agent)
        return proposal_id
    capability = registry.capability(capability_method)
    if capability is None:
        raise CapabilityNotInBundle(f"the lease binds {capability_method!r}, which the bundle does not declare")
    if capability.tools is None:
        raise NotDelegating(f"the lease binds {capability_method!r}, which declares no delegated runtime")
    proposal = ActionProposal(
        method=capability.method,
        params={"tool": tool, "input": tool_input, "agent": agent, "reason": reason},
        rationale=reason,
    )
    mode = _stricter(capability.approval, ApprovalMode(verdict))
    decision = GateDecision(mode=mode, reason=f"delegated {verdict} verdict: {reason}")
    origin = {"run_caller": run_caller_id(lease_id), "verdict": verdict, "lease_id": lease_id}
    _record_park(executor, proposal, proposal_id, decision, escalation=origin)
    return proposal_id


def _same_call(rows: list[Any], *, key: str, tool: str, tool_input: dict[str, Any], agent: dict[str, Any]) -> None:
    """Refuse a resend whose tool, input or agent differ from the call its key parked (the proposal id is the key's)."""
    proposed = next(r for r in rows if r.checkpoint_stage is CheckpointStage.proposed)
    params = ActionProposal.model_validate(proposed.model_output).params
    if params.get("tool") != tool or params.get("input") != tool_input or params.get("agent") != agent:
        raise EscalationKeyReused(
            f"key {key!r} already parked another call: a resend must name the same tool, input and agent"
        )


def escalation_lease_id(storage: StorageBackend, proposal_id: str) -> str | None:
    """The lease that parked this escalation, read back off its ledger origin, or `None` when no row carries
    one (no such escalation, or one parked before origins named their lease)."""
    for row in storage.query_audit(proposal_id=proposal_id):
        origin = (row.validation_result or {}).get("escalation") or {}
        if "lease_id" in origin:
            return origin["lease_id"]
    return None


def _record_park(
    executor: Executor,
    proposal: ActionProposal,
    proposal_id: str,
    decision: GateDecision,
    *,
    escalation: dict[str, Any],
) -> None:
    """The ledger rows of one escalation, written here rather than by `Executor.run`: `run` validates the
    proposal against the capability's `params_schema`, which an escalation's verdict params never satisfy.
    The wire body validated them (ADR 0016 rule 4), so the `validated` row carries no validation result.
    Shape otherwise mirrors `run`'s park and deny tails."""
    executor._write(proposal_id, CheckpointStage.proposed, model_output=proposal.model_dump(mode="json"))
    executor._write(proposal_id, CheckpointStage.validated)
    if decision.mode is ApprovalMode.deny:
        executor._write(
            proposal_id,
            CheckpointStage.failed,
            outcome=LedgerOutcome.rejected,
            validation_result={"gate_reason": decision.reason, "escalation": escalation},
        )
        return
    executor._write(
        proposal_id,
        CheckpointStage.validated,
        outcome=LedgerOutcome.pending,
        validation_result={"gate_reason": decision.reason, "escalation": escalation},
    )


def escalation_release(storage: StorageBackend, proposal_id: str) -> tuple[dict[str, Any], datetime] | None:
    """Who released this escalation and when, off its release row, or `None` while none has."""
    for row in reversed(storage.query_audit(proposal_id=proposal_id)):
        if "released_by" in (row.validation_result or {}):
            return row.validation_result["released_by"], row.timestamp
    return None


def escalation_status(storage: StorageBackend, proposal_id: str) -> str | None:
    """`pending`, `approved` or `rejected` read off the ledger, or `None` when no row carries the id.
    A release reached execution (an `approved` row) is `approved`; a parked row with no release yet is
    `pending`; anything else that stopped at the gate or a reject is `rejected`."""
    rows = storage.query_audit(proposal_id=proposal_id)
    if not rows:
        return None
    if any(r.checkpoint_stage is CheckpointStage.approved for r in rows):
        return "approved"
    latest = rows[-1]
    if latest.checkpoint_stage is CheckpointStage.validated and latest.outcome is LedgerOutcome.pending:
        return "pending"
    return "rejected"

"""Escalations: a `parent` or `human` verdict a delegated run reaches becomes a parked proposal of the
capability its lease binds, released through the existing `safety.release` path (`/proposals/{id}/approve`
or `reject`). Nothing here releases or executes anything: the executor parks it, and the release reuses
`Registry.validate` and `evaluate_gate` unchanged.

The parked mode is the stricter of the verdict and the capability's own `approval` (ADR 0003: the rank is
declaration order, `auto < parent < human < deny`), so a verdict never loosens a floor. A `deny` floor
parks as `deny`, which the executor records as `rejected` at once.

The proposal id is `uuid5(lease id, key)`: a resend with the same key finds the proposal already in the
ledger and parks nothing again, so the key needs no table of its own.
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

from ..audit.ledger import CheckpointStage, LedgerOutcome
from ..contracts.action import ActionProposal, ApprovalMode
from ..errors import LoomError
from ..safety.executor import Executor
from ..safety.gate import GateDecision
from ..safety.registry import Registry
from ..storage.backend import StorageBackend

__all__ = [
    "CapabilityNotInBundle",
    "EscalationInvalid",
    "escalation_status",
    "park_escalation",
    "proposal_id_for",
]

# A fixed namespace for the escalation ids: `uuid5` of the lease and key under it is the same on every host.
_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "loom:delegated-escalation")


class CapabilityNotInBundle(LoomError):
    """The lease binds a capability the bundle no longer declares: nothing can be parked against it."""


class EscalationInvalid(LoomError):
    """The escalation's params break the capability's own schema: refused before any ledger row is written."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors) or "the escalation's params are invalid")
        self.errors = errors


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
    """Park one escalation as a proposal of `capability_method` and return its id. A proposal already under
    this key's id is returned as it stands, parked nowhere again. The caller serializes concurrent calls."""
    proposal_id = proposal_id_for(lease_id, key)
    if storage.query_audit(proposal_id=proposal_id):
        return proposal_id
    capability = registry.capability(capability_method)
    if capability is None:
        raise CapabilityNotInBundle(f"the lease binds {capability_method!r}, which the bundle does not declare")
    proposal = ActionProposal(
        method=capability.method,
        params={"tool": tool, "input": tool_input, "agent": agent, "reason": reason},
        rationale=reason,
    )
    validation = registry.validate(proposal)
    if not validation.ok:
        raise EscalationInvalid(validation.errors)
    mode = _stricter(capability.approval, ApprovalMode(verdict))
    decision = GateDecision(mode=mode, reason=f"delegated {verdict} verdict: {reason}")
    await executor.run(proposal, proposal_id, decision)
    return proposal_id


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

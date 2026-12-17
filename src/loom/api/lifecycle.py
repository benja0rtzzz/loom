"""``GET /proposals`` / ``POST /proposals/{id}/approve`` / ``POST
/proposals/{id}/reject`` — the uniform lifecycle surface (DESIGN.md
§12's uniform-by-construction half: "every bundle has proposals and none of
this varies with config"). Fixed routes regardless of the bundle's
capabilities — never generated per capability method, the same "GraphQL
mutation schema is per-bundle config in a costume" argument §12 already makes
against a discriminated write surface (it must not read the
capability registry to *list* or to shape this *surface*).

HTTP plumbing only: every route calls straight into `safety.release`, which
re-runs `Registry.validate`/`safety.gate.evaluate_gate` UNCHANGED — this
module never re-implements policy, only maps `release`'s own outcomes to
4xx/200. A release of a chat turn's held action also appends one `event` turn
to that conversation (`_release_event`), its text built from the recorded
outcome, never asked of a model.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict

from ..audit.ledger import CheckpointStage, LedgerOutcome
from ..contracts.action import ActionProposal, Principal
from ..contracts.bundle import Bundle
from ..delegated.escalation import escalation_lease_id
from ..safety import release
from ..safety.executor import Executor
from ..safety.registry import Registry
from ..storage.backend import StorageBackend
from ..util.time import now_utc
from .zone import refuse_host_timezone

__all__ = ["build_router", "PendingProposalView", "ReleaseRequest", "ReleaseView"]

_log = logging.getLogger(__name__)


class PendingProposalView(BaseModel):
    """One `GET /proposals` row — `safety.release.PendingProposal`'s wire shape."""

    model_config = ConfigDict(extra="forbid")

    proposal_id: str
    method: str
    params: dict[str, Any]
    rationale: str
    parked_at: datetime
    reason: str | None = None
    # A delegated run's held call names its lease, so a client shows it on that run (ADR 0016).
    lease_id: str | None = None


class ReleaseRequest(BaseModel):
    """Body for approve/reject, which takes none: the releasing actor is the caller its bearer token
    names (`api/tokens.py`), stamped onto the ledger entry the release writes, never model-sourced
    (ADR 0003 §3). A body that names an `actor` is refused (422), never taken or ignored."""

    model_config = ConfigDict(extra="forbid")


class ReleaseView(BaseModel):
    """One approve/reject call's outcome — `safety.release.ReleaseResult`'s
    wire shape."""

    model_config = ConfigDict(extra="forbid")

    proposal_id: str
    checkpoint_stage: str
    outcome: str | None = None
    result: Any | None = None
    errors: list[str] = []
    # Set when the release ran but its chat event could not be appended: the release's own answer stands.
    event_error: str | None = None


def _view(r: release.ReleaseResult, event_error: str | None) -> ReleaseView:
    return ReleaseView(
        proposal_id=r.proposal_id,
        checkpoint_stage=r.checkpoint_stage.value,
        outcome=r.outcome.value if r.outcome is not None else None,
        result=r.result,
        errors=r.errors,
        event_error=event_error,
    )


def _append_event(
    storage: StorageBackend, proposal_id: str, *, action: str, actor: Principal, result: release.ReleaseResult
) -> str | None:
    """`_release_event`, after an executed release: its failure is logged and returned, never raised, so a
    release that already ran is never answered 500. The text returned is the reason, for the answer."""
    try:
        _release_event(storage, proposal_id, action=action, actor=actor, result=result)
    except Exception as exc:  # the release already ran and its ledger rows stand; only the chat event failed
        _log.exception("release of proposal %s ran, but its chat event was not appended", proposal_id)
        return f"{type(exc).__name__}: {exc}"
    return None


def _event_text(
    action: str, method: str, actor_id: str, result: release.ReleaseResult
) -> str:
    """One release's event line, stated from the recorded outcome: a person's reject, or the approve's
    own outcome (ran, refused by the gate on release, or failed with its errors)."""
    if action == "reject":
        return f"{actor_id} rejected the held action {method}; it did not run."
    if result.outcome is LedgerOutcome.success:
        return (
            f"{actor_id} approved the held action {method}; it ran. "
            f"Its result: {json.dumps(result.result, sort_keys=True)}"
        )
    reason = "; ".join(result.errors) or "no reason given"
    if result.outcome is LedgerOutcome.rejected:
        return f"{actor_id} approved the held action {method}, but the gate refused it: {reason}. It did not run."
    return f"{actor_id} approved the held action {method}, but it failed ({result.outcome.value}): {reason}."


def _release_event(
    storage: StorageBackend, proposal_id: str, *, action: str, actor: Principal, result: release.ReleaseResult
) -> None:
    """Append one `event` turn to the conversation whose turn proposed `proposal_id`. The proposal's
    `proposed` row carries that turn's id as its cycle id (`core.chat`); a cycle's id names no turn, so a
    cycle's proposal appends nothing. Written after the release's own ledger rows, one turn row."""
    rows = storage.query_audit(proposal_id=proposal_id)
    proposed = next(r for r in rows if r.checkpoint_stage is CheckpointStage.proposed)
    if proposed.cycle_id is None:
        return
    conversation_id = storage.conversation_of_turn(proposed.cycle_id)
    if conversation_id is None:
        return
    assert proposed.model_output is not None, (
        f"proposal {proposal_id!r} was released from a chat turn but its 'proposed' row carries no model_output"
    )
    method = ActionProposal.model_validate(proposed.model_output).method
    recorded = {
        "method": method, "proposal_id": proposal_id, "outcome": result.outcome.value,
        "result": result.result, "errors": result.errors,
    }
    storage.append_turn(
        conversation_id,
        turn_id=f"turn-{uuid.uuid4().hex}",
        role="event",
        text=_event_text(action, method, actor.id, result),
        ts=now_utc(),
        actions=[recorded],
    )


def build_router(
    bundle: Bundle, storage: StorageBackend, registry: Registry, executor: Executor,
    caller: Callable[..., Principal],
) -> APIRouter:
    """Mirrors `observations.build_router`/`signals.build_router`: closes over
    the same caller-owned `storage` (plus the `Registry`/`Executor`
    `api.app.create_app` builds once per bundle), never a module-level router.
    `caller` is the bearer-token dependency (`api/tokens.py`) that names the actor."""
    router = APIRouter()

    @router.get("/proposals", response_model=list[PendingProposalView])
    def list_proposals() -> list[PendingProposalView]:
        return [
            PendingProposalView(
                proposal_id=p.proposal_id,
                method=p.method,
                params=p.params,
                rationale=p.rationale,
                parked_at=p.parked_at,
                reason=p.reason,
                lease_id=escalation_lease_id(storage, p.proposal_id),
            )
            for p in release.list_pending(storage)
        ]

    @router.post("/proposals/{proposal_id}/approve", response_model=ReleaseView)
    async def approve_proposal(
        proposal_id: str, body: ReleaseRequest | None = None, actor: Principal = Depends(caller)
    ) -> ReleaseView:
        # Re-evaluates measures, so a `timezone: host` bundle is refused first (api/zone.py).
        refuse_host_timezone(bundle, "POST /proposals/{id}/approve")
        try:
            result = await release.approve(
                bundle, storage, registry, executor, proposal_id=proposal_id, actor=actor
            )
        except release.NotAnApprover as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except release.UnknownProposal as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except release.ProposalNotReleasable as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        event_error = _append_event(storage, proposal_id, action="approve", actor=actor, result=result)
        return _view(result, event_error)

    @router.post("/proposals/{proposal_id}/reject", response_model=ReleaseView)
    async def reject_proposal(
        proposal_id: str, body: ReleaseRequest | None = None, actor: Principal = Depends(caller)
    ) -> ReleaseView:
        try:
            result = await release.reject(
                storage, executor, proposal_id=proposal_id, actor=actor
            )
        except release.NotAnApprover as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except release.UnknownProposal as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except release.ProposalNotReleasable as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        event_error = _append_event(storage, proposal_id, action="reject", actor=actor, result=result)
        return _view(result, event_error)

    return router

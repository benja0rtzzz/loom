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
4xx/200.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict

from ..contracts.action import Principal
from ..contracts.bundle import Bundle
from ..safety import release
from ..safety.executor import Executor
from ..safety.registry import Registry
from ..storage.backend import StorageBackend
from .zone import refuse_host_timezone

__all__ = ["build_router", "PendingProposalView", "ReleaseRequest", "ReleaseView"]


class PendingProposalView(BaseModel):
    """One `GET /proposals` row — `safety.release.PendingProposal`'s wire shape."""

    model_config = ConfigDict(extra="forbid")

    proposal_id: str
    method: str
    params: dict[str, Any]
    rationale: str
    parked_at: datetime
    reason: str | None = None


class ReleaseRequest(BaseModel):
    """Body for both approve/reject: the approving actor, engine-stamped onto
    the ledger entry it writes — never model-sourced (ADR
    0003 §3's `actor.*` distinction applies here too: this is the human/service
    caller releasing the proposal, not the proposal's own content)."""

    model_config = ConfigDict(extra="forbid")

    actor: Principal


class ReleaseView(BaseModel):
    """One approve/reject call's outcome — `safety.release.ReleaseResult`'s
    wire shape."""

    model_config = ConfigDict(extra="forbid")

    proposal_id: str
    checkpoint_stage: str
    outcome: str | None = None
    result: Any | None = None
    errors: list[str] = []


def _view(r: release.ReleaseResult) -> ReleaseView:
    return ReleaseView(
        proposal_id=r.proposal_id,
        checkpoint_stage=r.checkpoint_stage.value,
        outcome=r.outcome.value if r.outcome is not None else None,
        result=r.result,
        errors=r.errors,
    )


def build_router(
    bundle: Bundle, storage: StorageBackend, registry: Registry, executor: Executor
) -> APIRouter:
    """Mirrors `observations.build_router`/`signals.build_router`: closes over
    the same caller-owned `storage` (plus the `Registry`/`Executor`
    `api.app.create_app` builds once per bundle), never a module-level router."""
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
            )
            for p in release.list_pending(storage)
        ]

    @router.post("/proposals/{proposal_id}/approve", response_model=ReleaseView)
    async def approve_proposal(proposal_id: str, body: ReleaseRequest) -> ReleaseView:
        # Re-evaluates measures, so a `timezone: host` bundle is refused first (api/zone.py).
        refuse_host_timezone(bundle, "POST /proposals/{id}/approve")
        try:
            result = await release.approve(
                bundle, storage, registry, executor, proposal_id=proposal_id, actor=body.actor
            )
        except release.UnknownProposal as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except release.ProposalNotReleasable as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return _view(result)

    @router.post("/proposals/{proposal_id}/reject", response_model=ReleaseView)
    async def reject_proposal(proposal_id: str, body: ReleaseRequest) -> ReleaseView:
        try:
            result = await release.reject(
                storage, executor, proposal_id=proposal_id, actor=body.actor
            )
        except release.UnknownProposal as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except release.ProposalNotReleasable as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return _view(result)

    return router

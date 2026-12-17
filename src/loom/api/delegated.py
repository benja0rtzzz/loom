"""``POST /delegated/escalations``, ``GET /delegated/escalations/{proposal_id}``, ``GET /delegated/leases/{lease_id}``:
the wire a delegated run uses to park a `parent` or `human` verdict for release, and to read back whether it
was released and what its lease still allows (ADR 0016).

HTTP plumbing only: the escalation is parked by `loom.delegated.escalation` through the app's own
`Executor`, and released by the uniform `/proposals/{id}/approve|reject` routes that already exist. A lease
read is the store's row; the one derived field, an escalation's lease state, is `lease_state` over that row.

The escalation GET answers at once; a run learns of releases and lease changes over `WS /stream` (ADR 0016).
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime
from pathlib import Path
from collections.abc import Callable
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from ..delegated.context import run_dir_for
from ..contracts.action import Principal
from ..delegated.escalation import (
    CapabilityNotInBundle,
    EscalationKeyReused,
    NotDelegating,
    escalation_lease_id,
    escalation_release,
    escalation_status,
    is_run_caller,
    park_escalation,
    run_caller_id,
)
from ..delegated.leases import LeaseStore, lease_state
from ..safety.executor import Executor
from ..safety.registry import Registry
from ..storage.backend import StorageBackend
from ..util.time import now_utc

__all__ = ["build_router", "EscalationBody", "LeaseView"]


class AgentRef(BaseModel):
    """The delegated agent a verdict concerns: its name and its depth under the root agent."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    depth: int = Field(ge=0)


class EscalationBody(BaseModel):
    """One verdict to park. `key` makes a resend return the proposal the first send parked."""

    model_config = ConfigDict(extra="forbid")

    lease_id: str = Field(min_length=1)
    tool: str = Field(min_length=1)
    input: dict[str, Any]
    agent: AgentRef
    verdict: Literal["parent", "human"]
    reason: str = Field(min_length=1)
    key: str = Field(min_length=1)


class ProposalIssued(BaseModel):
    proposal_id: str


class EscalationStatusView(BaseModel):
    status: Literal["pending", "approved", "rejected"]
    lease: Literal["live", "revoked", "expired", "unknown"]
    released_by: dict[str, Any] | None = None
    released_at: datetime | None = None


class LeaseView(BaseModel):
    """`GET /delegated/leases/{lease_id}`: the stored epoch, expiry and revoke flag, as the verdict reads them, and
    `run_dir`, the folder Loom gave that run (`delegated.context.run_dir_for`): a client finds the run's files there."""

    epoch: int
    expires_at: datetime
    revoked: bool
    run_dir: str | None


def _own_lease(principal: Principal, lease_id: str | None) -> None:
    """A run's token reads and parks only its own lease (ADR 0016 rule 4): another lease, or none, is refused.
    Any other caller passes."""
    if is_run_caller(principal.id) and (lease_id is None or principal.id != run_caller_id(lease_id)):
        raise HTTPException(status_code=403, detail="a run's token reads and parks only its own lease")


def build_router(
    storage: StorageBackend,
    leases: LeaseStore | None,
    registry: Registry,
    executor: Executor,
    caller: Callable[..., Principal],
    *,
    run_root: Path | None = None,
) -> APIRouter:
    """Closes over the same caller-owned `storage` and the app's `Registry`/`Executor`, as the other routers do.
    `caller` is the bearer check that admits a run's token (`api.tokens.bearer_caller(runs=True)`): the routes here are
    the run's own, so a run may call them, and each one checks the lease it names is the run's (`_own_lease`).
    `leases` is `None` when the app's storage has no SQLite file to hold the lease table: the lease routes
    then answer 503 rather than guessing a store. `run_root` is the folder the runs' dirs sit in (`run_dir_for`)."""
    if run_root is not None:
        # a default store is a relative path: fix the folder where the API starts, not where a later request reads it
        run_root = run_root.absolute()
    router = APIRouter()
    # One lock per app: two resends of one escalation may not both find no ledger rows and park twice.
    park_lock = asyncio.Lock()

    def _leases() -> LeaseStore:
        if leases is None:
            raise HTTPException(status_code=503, detail="delegated leases need a SQLite store")
        return leases

    @router.post("/delegated/escalations", status_code=202, response_model=ProposalIssued)
    async def escalate(body: EscalationBody, principal: Principal = Depends(caller)) -> ProposalIssued:
        _own_lease(principal, body.lease_id)
        try:
            lease = _leases().read(body.lease_id)
        except sqlite3.OperationalError as exc:  # the store has never been bootstrapped: no lease table yet
            raise HTTPException(status_code=503, detail=f"lease store not ready: {exc}") from exc
        if lease is None:
            raise HTTPException(status_code=404, detail=f"no such lease: {body.lease_id!r}")
        if lease.revoked:
            raise HTTPException(status_code=409, detail="lease revoked")
        if now_utc() >= lease.expires_at:
            raise HTTPException(status_code=409, detail="lease expired")
        async with park_lock:
            try:
                proposal_id = await park_escalation(
                    storage=storage,
                    registry=registry,
                    executor=executor,
                    lease_id=lease.id,
                    capability_method=lease.capability,
                    key=body.key,
                    verdict=body.verdict,
                    tool=body.tool,
                    tool_input=body.input,
                    agent=body.agent.model_dump(),
                    reason=body.reason,
                )
            except (CapabilityNotInBundle, NotDelegating, EscalationKeyReused) as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
        return ProposalIssued(proposal_id=proposal_id)

    def _escalation_snapshot(proposal_id: str) -> tuple[str | None, str | None, str]:
        """The escalation's status, its lease and that lease's state now, read off the store (`None` status: no such
        one). Runs in a worker thread: the store is sync SQLite."""
        status = escalation_status(storage, proposal_id)
        if status is None:
            return None, None, "unknown"
        lease_id = escalation_lease_id(storage, proposal_id)
        if leases is None or lease_id is None:
            return status, lease_id, "unknown"
        try:
            lease = leases.read(lease_id)
        except sqlite3.OperationalError:
            return status, lease_id, "unknown"
        return status, lease_id, lease_state(lease, now_utc())

    @router.get("/delegated/escalations/{proposal_id}", response_model=EscalationStatusView, response_model_exclude_none=True)
    async def read_escalation(proposal_id: str, principal: Principal = Depends(caller)) -> EscalationStatusView:
        status, lease_id, lease = await asyncio.to_thread(_escalation_snapshot, proposal_id)
        if status is None:
            raise HTTPException(status_code=404, detail=f"no such escalation: {proposal_id!r}")
        _own_lease(principal, lease_id)
        by, at = await asyncio.to_thread(escalation_release, storage, proposal_id) or (None, None)
        return EscalationStatusView(status=status, lease=lease, released_by=by, released_at=at)  # type: ignore[arg-type]

    @router.get("/delegated/leases/{lease_id}", response_model=LeaseView)
    def read_lease(lease_id: str, principal: Principal = Depends(caller)) -> LeaseView:
        _own_lease(principal, lease_id)
        try:
            lease = _leases().read(lease_id)
        except sqlite3.OperationalError as exc:
            raise HTTPException(status_code=503, detail=f"lease store not ready: {exc}") from exc
        if lease is None:
            raise HTTPException(status_code=404, detail=f"no such lease: {lease_id!r}")
        run_dir = str(run_dir_for(run_root, lease.id)) if run_root is not None else None
        return LeaseView(epoch=lease.epoch, expires_at=lease.expires_at, revoked=lease.revoked, run_dir=run_dir)

    return router

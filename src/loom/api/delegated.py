"""``POST /delegated/escalations``, ``GET /delegated/escalations/{proposal_id}``, ``GET /delegated/leases/{lease_id}``:
the wire a delegated run uses to park a `parent` or `human` verdict for release, and to read back whether it
was released and what its lease still allows (goal #17).

HTTP plumbing only: the escalation is parked by `loom.delegated.escalation` through the app's own
`Executor`, and released by the uniform `/proposals/{id}/approve|reject` routes that already exist. A lease
read is the store's row, never recomputed here.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from ..delegated.escalation import (
    CapabilityNotInBundle,
    EscalationInvalid,
    escalation_status,
    park_escalation,
)
from ..delegated.leases import LeaseStore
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


class LeaseView(BaseModel):
    """`GET /delegated/leases/{lease_id}`: the stored epoch, expiry and revoke flag, as the verdict reads them."""

    epoch: int
    expires_at: datetime
    revoked: bool


def build_router(
    storage: StorageBackend,
    leases: LeaseStore | None,
    registry: Registry,
    executor: Executor,
) -> APIRouter:
    """Closes over the same caller-owned `storage` and the app's `Registry`/`Executor`, as the other routers do.
    `leases` is `None` when the app's storage has no SQLite file to hold the lease table: the lease routes
    then answer 503 rather than guessing a store."""
    router = APIRouter()
    # One lock per app: two resends of one escalation may not both find no ledger rows and park twice.
    park_lock = asyncio.Lock()

    def _leases() -> LeaseStore:
        if leases is None:
            raise HTTPException(status_code=503, detail="delegated leases need a SQLite store")
        return leases

    @router.post("/delegated/escalations", status_code=202, response_model=ProposalIssued)
    async def escalate(body: EscalationBody) -> ProposalIssued:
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
            except CapabilityNotInBundle as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except EscalationInvalid as exc:
                raise HTTPException(status_code=422, detail=exc.errors) from exc
        return ProposalIssued(proposal_id=proposal_id)

    @router.get("/delegated/escalations/{proposal_id}", response_model=EscalationStatusView)
    def read_escalation(proposal_id: str) -> EscalationStatusView:
        status = escalation_status(storage, proposal_id)
        if status is None:
            raise HTTPException(status_code=404, detail=f"no such escalation: {proposal_id!r}")
        return EscalationStatusView(status=status)  # type: ignore[arg-type]

    @router.get("/delegated/leases/{lease_id}", response_model=LeaseView)
    def read_lease(lease_id: str) -> LeaseView:
        try:
            lease = _leases().read(lease_id)
        except sqlite3.OperationalError as exc:
            raise HTTPException(status_code=503, detail=f"lease store not ready: {exc}") from exc
        if lease is None:
            raise HTTPException(status_code=404, detail=f"no such lease: {lease_id!r}")
        return LeaseView(epoch=lease.epoch, expires_at=lease.expires_at, revoked=lease.revoked)

    return router

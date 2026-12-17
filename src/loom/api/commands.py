"""``POST /cycles`` and ``POST /observations``: thin callers of `loom.core.commands`, the
functions a host with no FastAPI calls in-process (ADR 0012 §1), so the two transports can
only agree. A cycle's body is its key; the 200 is `CycleCommandResult.to_wire()` (a failed
cycle too: its ``error``, ``error_kind`` and ``error_type`` set), a resend of a key within 30 days
returns the first result, and a new key while any cycle runs is a 409 naming it. An add's body is ``{adapter, records}``; the 200
is `ObservationsResult`, each record stored or refused with the gate's reason, and a call
it cannot take (an adapter that takes no records, wiring that contradicts the bundle, too
many records) is a 422 naming why. A 503 names the reason when the wiring cannot be built
or a lock cannot be taken here, and the fix behind a `PendingStorage` with no store or one
behind this Loom's version: this process never creates or migrates a store (ADR 0005 §10).

The cycle's actor is the caller its bearer token names (`api/tokens.py`), never read from the
body: a caller-declared `Principal` could claim any role a capability's `condition` reads, and the
engine supplies `actor.*` (ADR 0003 §3).
``create_app`` mounts the router only when handed the caller's `Commands`.
"""

from __future__ import annotations

from dataclasses import asdict
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from ..contracts.action import Principal
from ..contracts.bundle import Bundle
from ..core.commands import (
    MAX_KEY_LENGTH, Commands, CommandsUnavailable, CycleRunning, LazyCommands,
)
from ..core.intake import MAX_RECORDS, AddRefused
from ..storage.backend import CycleLockUnavailable, StorageBackend, StorageFull
from .lazy_storage import PendingStorage
from .zone import refuse_host_timezone

__all__ = ["build_router", "AddObservationsRequest", "RunCycleRequest"]

class RunCycleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=MAX_KEY_LENGTH)


class AddObservationsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    adapter: str = Field(min_length=1)
    # Any JSON value: a record that is no object is the gate's to refuse, in the reply beside the rest.
    records: list[Any] = Field(min_length=1, max_length=MAX_RECORDS)


def _require_store(storage: StorageBackend) -> None:
    if isinstance(storage, PendingStorage) and (why := storage.unusable_reason()) is not None:
        raise HTTPException(
            status_code=503, detail=f"{why}; run `python -m loom.core <bundle>` once, then resend"
        )


def build_router(
    bundle: Bundle, storage: StorageBackend, commands: Commands | LazyCommands,
    caller: Callable[..., Principal],
    *,
    run_caller: Callable[..., Principal] | None = None,
) -> APIRouter:
    """Every route checks its own caller: `caller` admits no run's token, and `run_caller` (`api.tokens.bearer_caller(runs=True)`)
    is the check `POST /observations` takes, since a delegated run ships its observations there (ADR 0016 rule 5)."""
    router = APIRouter()

    @router.post("/observations")
    async def add_observations(
        body: AddObservationsRequest, actor: Principal = Depends(run_caller or caller),
    ) -> dict[str, Any]:
        _require_store(storage)
        try:
            result = await commands.add_observations(body.adapter, body.records)
        except AddRefused as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except (CommandsUnavailable, CycleLockUnavailable) as exc:
            raise HTTPException(status_code=503, detail=f"cannot add observations here: {exc}") from exc
        except StorageFull as exc:
            raise HTTPException(status_code=507, detail=str(exc)) from exc
        return asdict(result)

    @router.post("/cycles")
    async def run_cycle_now(body: RunCycleRequest, actor: Principal = Depends(caller)) -> dict[str, Any]:
        # A `timezone: host` bundle's zone is the host's to supply, and this API is never given it.
        refuse_host_timezone(bundle, "POST /cycles")
        _require_store(storage)
        try:
            result = await commands.run_now(body.key, actor=actor)
        except CycleRunning as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (CommandsUnavailable, CycleLockUnavailable) as exc:
            raise HTTPException(status_code=503, detail=f"cannot start a cycle here: {exc}") from exc
        return result.to_wire()

    return router

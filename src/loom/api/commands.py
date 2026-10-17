"""``POST /cycles`` — run a cycle now: a thin caller of `loom.core.commands`, the
one function a host with no FastAPI calls in-process (ADR 0012 §1), so the two
transports can only agree. The body is the command's key and nothing else; the 200
is `CycleCommandResult` as JSON (a failed cycle too, its ``error`` set), and a
resend of a key returns the first result. A new key while any cycle runs on the
store is a 409 naming that cycle. A 503 names the reason when the wiring cannot be
built or the lock cannot be taken here, and the fix behind a `PendingStorage` with no
store or one behind this Loom's version: this process never creates or migrates a
store (ADR 0005 §10), so `python -m loom.core` runs once first.

The cycle's actor is stamped here, never read from the body: with no authentication
yet (ADR 0008) a caller-declared `Principal` could claim any role a capability's
`condition` reads, and the engine supplies `actor.*` (ADR 0003 §3).
``create_app`` mounts the router only when handed the caller's `Commands`.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from ..contracts.action import Principal, PrincipalKind
from ..contracts.bundle import Bundle
from ..core.commands import (
    MAX_KEY_LENGTH, Commands, CommandsUnavailable, CycleRunning, LazyCommands,
)
from ..storage.backend import CycleLockUnavailable, StorageBackend
from .lazy_storage import PendingStorage
from .zone import refuse_host_timezone

__all__ = ["build_router", "RunCycleRequest"]

_API_ACTOR = Principal(id="api", kind=PrincipalKind.service)


class RunCycleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=MAX_KEY_LENGTH)


def build_router(
    bundle: Bundle, storage: StorageBackend, commands: Commands | LazyCommands
) -> APIRouter:
    router = APIRouter()

    @router.post("/cycles")
    async def run_cycle_now(body: RunCycleRequest) -> dict[str, Any]:
        # A `timezone: host` bundle's zone is the host's to supply, and this API is never given it.
        refuse_host_timezone(bundle, "POST /cycles")
        if isinstance(storage, PendingStorage) and (why := storage.unusable_reason()) is not None:
            raise HTTPException(
                status_code=503, detail=f"{why}; run `python -m loom.core <bundle>` once, then resend"
            )
        try:
            result = await commands.run_now(body.key, actor=_API_ACTOR)
        except CycleRunning as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (CommandsUnavailable, CycleLockUnavailable) as exc:
            raise HTTPException(status_code=503, detail=f"cannot start a cycle here: {exc}") from exc
        return asdict(result)

    return router

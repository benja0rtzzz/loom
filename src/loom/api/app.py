"""``create_app`` — the Agent API DESIGN.md §12 names: the read half
(``/health``, ``/info``, ``/status``, ``/definition``, ``/observations``,
``/reports``, ``/cycles``, ``WS /stream``) plus the uniform lifecycle surface (``/proposals``,
:mod:`loom.api.lifecycle`) that releases a proposal the gate
parked. The read half never recomputes a cycle — the agent and the API can
never disagree about whether a goal is met (DESIGN.md §12, "status is stored,
single-source"); lifecycle is the one write path here, and it never bypasses
validate→approve→execute (`safety.release`, reused unchanged).

Still NOT the write surface DESIGN.md §12 also names — the generic
discriminated capability-invocation ``POST`` — deferred to the capabilities
ledger. The line: lifecycle is uniform (every bundle
has proposals), that POST is agent-specific (keyed on the bundle's registry).
Given `Commands` (`core.commands`), the app also serves ``POST /cycles``, run a
cycle now, and ``POST /observations``, add observations (`api/commands.py`).
"""

from __future__ import annotations

from collections.abc import Sequence
from functools import partial
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.staticfiles import StaticFiles

from ..contracts.bundle import Bundle
from ..contracts.runtime import AgentStatus, Liveness, ObjectiveStatusView
from ..core.commands import Commands, CommandsUnavailable, LazyCommands
from ..core.definition import fetch_transport
from ..safety.executor import Executor
from ..safety.registry import Registry
from ..storage.backend import StorageBackend
from ..storage.workspace import workspace_dir
from ..util.time import now_utc
from . import observations
from .commands import build_router as build_commands_router
from .cycles import build_router as build_cycles_router
from .definition import build_router as build_definition_router
from .lazy_storage import PendingStorage
from .lifecycle import build_router as build_lifecycle_router
from .reports import create_reports_router
from .signals import build_router as build_signals_router
from .stream import build_router as build_stream_router

__all__ = ["LOOPBACK_HOSTS", "create_app"]

# Host-header allow-list (ADR 0008): a DNS-rebound page reaches a
# loopback-bound server under its own domain name, so refusing every other
# Host closes that browser path. Not authentication -- authn is later work.
LOOPBACK_HOSTS: tuple[str, ...] = ("127.0.0.1", "localhost")


class _FromCommands:
    """The registry or the executor `commands` wires, looked up when a release uses it. A held
    request to spawn a child, approved over `/proposals/{id}/approve`, must run through the
    supervised registry the parent's own cycles dispatch through, never a plain one that cannot
    bind it; `LazyCommands` builds that on first use, and a build that fails is a 503."""

    def __init__(self, commands: Commands | LazyCommands, which: str) -> None:
        self._commands = commands
        self._which = which

    def __getattr__(self, name: str) -> Any:
        try:
            engine = getattr(self._commands, self._which)
        except CommandsUnavailable as exc:
            raise HTTPException(status_code=503, detail=f"cannot release here: {exc}") from exc
        return getattr(engine, name)


def _read_status(bundle: Bundle, storage: StorageBackend) -> AgentStatus:
    """Project `AgentStatus` off stored state only: `storage.list_status()` for
    the per-objective rows, `storage.last_observation_at()` for the durable
    (whole-log, cross-restart) `last_signal_at` — the view `core.loop.run_cycle`
    itself only ever has one cycle's worth of (see `StorageBackend.last_observation_at`
    docstring). `last_cycle_at` is the most recent `updated_at` any objective's
    status row carries; `idle` is "the log has never produced a signal"."""
    records = storage.list_status()
    last_signal_at = storage.last_observation_at()
    last_cycle_at = max((r.updated_at for r in records), default=None)
    return AgentStatus(
        name=bundle.name,
        revision=bundle.revision,
        objectives=[
            ObjectiveStatusView(
                objective=r.objective,
                status=r.status.value,
                lifecycle=r.lifecycle.value,
                evaluated_at=r.evaluated_at,
            )
            for r in records
        ],
        liveness=Liveness(
            last_signal_at=last_signal_at,
            last_cycle_at=last_cycle_at,
            idle=last_signal_at is None,
        ),
    )


def create_app(
    bundle: Bundle,
    storage: StorageBackend,
    *,
    allowed_hosts: Sequence[str] = LOOPBACK_HOSTS,
    viewer_dir: Path | None = None,
    commands: Commands | LazyCommands | None = None,
) -> FastAPI:
    """One agent, one app: `bundle` + the `storage` its loop already writes to.
    `storage`'s lifecycle (including `close()`) stays caller-owned, never this
    function's — mirrors `python -m loom.core`'s own convention (it never
    closes its `SqliteStorageBackend` either). Deliberately not an ASGI
    lifespan-managed close: `sqlite3.Connection` is thread-bound to whichever
    thread called `connect()`, and an ASGI runner's lifespan shutdown is not
    guaranteed to run on that same thread (observed under `TestClient`, which
    runs it via an `anyio` portal thread) — closing there would work by
    accident under some runners and raise `sqlite3.ProgrammingError` under
    others.

    `allowed_hosts` is the Host-header allow-list every route (HTTP and
    WebSocket) enforces; anything else gets 400 (`LOOPBACK_HOSTS` note).
    `commands` is opt-in the same way: the model transport and adapters a cycle
    needs are the caller's, so ``POST /cycles`` and ``POST /observations`` exist only
    when it hands them in.
    `viewer_dir` is opt-in: the API is
    headless by default (lane goal "UIs stay clients"), so `/viewer` exists
    only when a caller names a directory -- never inferred from where this
    file happens to sit on disk, which would serve from a source checkout
    and silently 404 from an installed wheel with nothing declaring why."""
    app = FastAPI(title=f"loom agent: {bundle.name}")
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(allowed_hosts))
    app.state.started_at = now_utc()

    @app.get("/health")
    def health() -> dict[str, str]:
        # Liveness only, plus one reason when the store is behind this Loom's
        # version and every read answers empty until a cycle migrates it
        # (ADR 0005 §10; `PendingStorage.not_ready_reason`).
        reason = storage.not_ready_reason() if isinstance(storage, PendingStorage) else None
        return {"status": "ok"} if reason is None else {"status": "ok", "storage": reason}

    @app.get("/info")
    def info() -> dict[str, Any]:
        return {
            "name": bundle.name,
            "revision": bundle.revision,
            "uptime_seconds": (now_utc() - app.state.started_at).total_seconds(),
            "adapters": [
                {"name": a.name, "transport": t.value if (t := fetch_transport(a)) else None}
                for a in bundle.adapters
            ],
        }

    @app.get("/status", response_model=AgentStatus)
    def status() -> AgentStatus:
        return _read_status(bundle, storage)

    # Built once per bundle, same convention as `core/__main__.py`'s own
    # wiring — `Registry(bundle)` resolves every capability's `handler` up
    # front, so a bad `handler` spec fails app creation, not a later request.
    registry = Registry(bundle)
    # A release runs the handler here, in this process, not the cycle's: the same
    # `workspace_dir` resolver over the same bundle is what makes both processes
    # hand a `workspace: true` handler the same folder (ADR 0008 §1).
    executor = Executor(registry, storage, workspace_for=partial(workspace_dir, bundle))

    if commands is not None and bundle.agents.children:
        registry, executor = _FromCommands(commands, "registry"), _FromCommands(commands, "executor")  # type: ignore[assignment]

    app.include_router(build_definition_router(bundle))
    app.include_router(observations.build_router(storage))
    app.include_router(create_reports_router(bundle, storage))
    app.include_router(build_signals_router(storage))
    app.include_router(build_stream_router(storage))
    app.include_router(build_cycles_router(storage))
    app.include_router(build_lifecycle_router(bundle, storage, registry, executor))
    if commands is not None:
        app.include_router(build_commands_router(bundle, storage, commands))

    if viewer_dir is not None:
        # The live viewer (`clients/viewer/`): plain HTML/JS/CSS,
        # no build step, served BESIDE the API rather than through a separate
        # CORS origin -- so the page needs
        # no new allow-list and the same `TrustedHostMiddleware` above
        # (`LOOPBACK_HOSTS`) protects it exactly like every JSON route; the
        # loopback posture (docs/instructions/security-model.md) does not
        # widen. `StaticFiles` ships with `starlette`, already a `fastapi`
        # dependency -- no new one for `src/loom`. The caller (`__main__.py`'s
        # `--viewer`) is the one that resolves and validates the path; this
        # function only mounts what it's given.
        app.mount("/viewer", StaticFiles(directory=viewer_dir, html=True), name="viewer")

    return app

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

import asyncio
import threading
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.staticfiles import StaticFiles

from ..adapters.gate import NormalizeGate
from ..contracts.adapter import TriggerMode
from ..contracts.bundle import Bundle
from ..contracts.runtime import AgentStatus, Liveness, ObjectiveStatusView
from ..core.chat import TurnLocks
from ..core.commands import Commands, CommandsUnavailable, LazyCommands
from ..core.definition import fetch_transport
from ..core.intake import add_observations
from ..delegated.context import delegation_factory, run_root_for
from ..delegated.leases import LeaseStore
from ..delegated.run import resume_runs
from ..safety.executor import Executor
from ..safety.registry import Registry
from ..secrets import SecretBackend
from ..storage.backend import StorageBackend
from ..storage.sqlite_backend import SqliteStorageBackend
from ..storage.workspace import workspace_dir
from ..util.time import now_utc
from . import observations
from .delegated import build_router as build_delegated_router
from .chat import build_router as build_chat_router, sweep_forever, sweeps
from .commands import build_router as build_commands_router
from .cycles import build_router as build_cycles_router
from .definition import build_router as build_definition_router
from .lazy_storage import PendingStorage
from .lifecycle import build_router as build_lifecycle_router
from .notifications import build_router as build_notifications_router
from .reports import create_reports_router
from .signals import build_router as build_signals_router
from .stream import build_router as build_stream_router
from .tokens import TokenCheck, bearer_caller, issue, namespace_for, revoke

__all__ = ["LOOPBACK_HOSTS", "create_app"]

# Host-header allow-list (ADR 0008): a DNS-rebound page reaches a
# loopback-bound server under its own domain name, so refusing every other
# Host closes that browser path. Host is not authentication: every route but
# liveness and the viewer's static files also needs a bearer token (`tokens.py`).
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


def _ingest_for(bundle: Bundle, storage: StorageBackend, commands: Commands | LazyCommands | None):
    """The ingest a delegated run's record goes through: `commands.add_observations`, what `POST /observations` runs,
    when the app has commands; else the same intake (`core.intake.add_observations`) over the store with the bundle's
    push gates, so a record is kept whether or not the app serves the command routes."""
    if commands is not None:
        # Looked up per call: reading it now would build `LazyCommands`, and so the store, at startup.
        async def through_commands(adapter: str, records: list[dict[str, Any]]):
            return await commands.add_observations(adapter, records)

        return through_commands
    gates = {a.name: NormalizeGate(a) for a in bundle.adapters if a.trigger.mode is TriggerMode.push}

    async def ingest(adapter: str, records: list[dict[str, Any]]):
        return await add_observations(bundle, storage, gates, adapter, records, transport=None, adapters=())

    return ingest


def delegation_for_api(
    bundle: Bundle, *, storage: StorageBackend, store_path: Path | None, public_url: str | None,
    secrets: SecretBackend | None, commands: Commands | LazyCommands | None = None,
    stopping: threading.Event | None = None,
    base_dir: Path | None = None,
):
    """The `Executor(delegation_for=...)` a served bundle's delegating capabilities run with: its leases in the store
    file, its runs under `runs/<bundle>` beside it, its runtime calling back to `public_url`, its run tokens minted
    in `secrets` under the bundle's namespace (`api/tokens.py`), and its run records ingested into the push adapter
    (`_ingest_for`). None when any of those is missing: the executor then fails a delegating proposal as a
    `handler_error` (ADR 0016)."""
    if store_path is None or public_url is None or secrets is None:
        return None
    namespace = namespace_for(bundle.name)
    return delegation_factory(
        bundle,
        leases=LeaseStore(store_path),
        loom_url=public_url,
        run_root=run_root_for(store_path, bundle.name),
        mint_token=partial(issue, secrets, namespace),
        revoke_token=partial(revoke, secrets, namespace),
        secrets=secrets,
        ingest=_ingest_for(bundle, storage, commands),
        stopping=stopping,
        base_dir=base_dir,
    )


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
    signin: TokenCheck,
    allowed_hosts: Sequence[str] = LOOPBACK_HOSTS,
    viewer_dir: Path | None = None,
    commands: Commands | LazyCommands | None = None,
    secrets: SecretBackend | None = None,
    public_url: str | None = None,
    workspace: Path | None = None,
    stopping: threading.Event | None = None,
    base_dir: Path | None = None,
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

    `signin` is the bearer-token check (`api/tokens.py`), required so no app is built without one:
    every route but ``GET /health`` and the static ``/viewer`` files refuses a request whose token
    is missing, malformed, unknown or revoked (401), and the caller it names is the actor.
    `allowed_hosts` is the Host-header allow-list every route (HTTP and
    WebSocket) enforces; anything else gets 400 (`LOOPBACK_HOSTS` note).
    `commands` is opt-in the same way: the model transport and adapters a cycle
    needs are the caller's, so ``POST /cycles`` and ``POST /observations`` exist only
    when it hands them in.
    `secrets` is the store a released handler's `secret_ref` resolves through (ADR 0008 §2);
    a bundle with such a capability and no store is refused at build.
    `public_url` is this API's own base URL, the one a delegated run calls back to; with it, a store and a
    `secrets` store, the executor can run a delegating capability (`delegated/run.py`). Without them such a
    proposal fails as a `handler_error`. `workspace` is one folder every `workspace: true` capability is
    handed, as `core.run.drive` does; omitted, each capability gets its own (`workspace_dir`).
    `stopping` is the event a stop sets: `python -m loom.api` sets it on SIGINT/SIGTERM, before in-flight requests
    drain, and the app's own shutdown sets it too. A delegated run a stop reaches ends unrecorded and resumes at the
    next start (ADR 0016 rule 5). Omitted, the app makes its own.
    `viewer_dir` is opt-in: the API is
    headless by default (lane goal "UIs stay clients"), so `/viewer` exists
    only when a caller names a directory -- never inferred from where this
    file happens to sit on disk, which would serve from a source checkout
    and silently 404 from an installed wheel with nothing declaring why."""
    # FastAPI's default docs and schema URLs answer without a token and would list every route to an
    # unsigned caller, so they are off; `app.openapi()` still builds the schema for in-process tests.
    locks = TurnLocks()  # one per app: two turns at once on one conversation are refused (`core.chat`)
    stopping = stopping if stopping is not None else threading.Event()  # set when Loom stops (ADR 0016 rule 5)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        # A chat bundle's idle conversations are closed and deleted on a timer, on the event loop (`api.chat`).
        timer = asyncio.create_task(sweep_forever(bundle, storage, locks)) if sweeps(bundle) else None
        # A run an earlier Loom stopped or lost is resumed in the background; startup does not wait for it (ADR 0016 rule 5).
        resumed = (
            resume_runs(delegation_for, leases, run_root, close_proposal=close_proposal)
            if delegation_for is not None and leases is not None and run_root is not None else []
        )
        try:
            yield
        finally:
            stopping.set()  # before any cancel below, so the runs those cancels reach end unrecorded
            if timer is not None:
                timer.cancel()
                await asyncio.gather(timer, return_exceptions=True)
            for task in resumed:  # cancelled, not ended: a resume cut short is taken up by the next start
                task.cancel()
            await asyncio.gather(*resumed, return_exceptions=True)

    app = FastAPI(
        title=f"loom agent: {bundle.name}", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan,
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(allowed_hosts))
    app.state.started_at = now_utc()
    caller = bearer_caller(signin)
    guard = [Depends(caller)]
    # A run's token reaches only the routes its run needs (ADR 0016): `POST /observations`, its delegated routes (each
    # checks its own lease) and the stream, which checks its own token. Every other route refuses it (`bearer_caller`).
    run_caller = bearer_caller(signin, runs=True)

    @app.get("/health")
    def health() -> dict[str, str]:
        # Liveness only, plus one reason when the store is behind this Loom's
        # version and every read answers empty until a cycle migrates it
        # (ADR 0005 §10; `PendingStorage.not_ready_reason`).
        reason = storage.not_ready_reason() if isinstance(storage, PendingStorage) else None
        return {"status": "ok"} if reason is None else {"status": "ok", "storage": reason}

    @app.get("/info", dependencies=guard)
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

    @app.get("/status", response_model=AgentStatus, dependencies=guard)
    def status() -> AgentStatus:
        return _read_status(bundle, storage)

    # Built once per bundle, same convention as `core/__main__.py`'s own
    # wiring — `Registry(bundle)` resolves every capability's `handler` up
    # front, so a bad `handler` spec fails app creation, not a later request.
    registry = Registry(bundle)
    # A release runs the handler here, in this process, not the cycle's: the same
    # `workspace_dir` resolver over the same bundle is what makes both processes
    # hand a `workspace: true` handler the same folder (ADR 0008 §1).
    # The store's own file holds the leases (`delegated/leases.py`): a storage with no SQLite file has none to lease from.
    store_path = storage.path if isinstance(storage, (SqliteStorageBackend, PendingStorage)) else None
    leases = LeaseStore(store_path) if store_path is not None else None
    run_root = run_root_for(store_path, bundle.name) if store_path is not None else None
    workspace_for = (lambda _method: workspace) if workspace is not None else partial(workspace_dir, bundle)
    delegation_for = delegation_for_api(
        bundle, storage=storage, store_path=store_path, public_url=public_url, secrets=secrets, commands=commands,
        stopping=stopping, base_dir=base_dir,
    )
    executor = Executor(registry, storage, workspace_for=workspace_for, secrets=secrets, delegation_for=delegation_for)

    def close_proposal(proposal_id: str, method: str, result: dict[str, Any] | None, error: str | None) -> bool:
        """A resumed run's proposal gets the terminal row the executor would have written (`Executor.close_adopted`)."""
        return executor.close_adopted(proposal_id, method, result=result, error=error)

    if commands is not None and bundle.agents.children:
        registry, executor = _FromCommands(commands, "registry"), _FromCommands(commands, "executor")  # type: ignore[assignment]

    app.include_router(build_definition_router(bundle), dependencies=guard)
    app.include_router(observations.build_router(storage), dependencies=guard)
    app.include_router(create_reports_router(bundle, storage), dependencies=guard)
    app.include_router(build_signals_router(storage), dependencies=guard)
    app.include_router(build_notifications_router(storage), dependencies=guard)
    # The stream checks its own token: a WebSocket carries it as a subprotocol, and refuses before accepting.
    # It tails lease changes too (a delegated run learns of them there, ADR 0016).
    app.include_router(build_stream_router(storage, signin, leases=leases))
    app.include_router(build_cycles_router(storage), dependencies=guard)
    app.include_router(build_lifecycle_router(bundle, storage, registry, executor, caller), dependencies=guard)
    # The delegated wire (ADR 0016): leases live in the store's own file, so the router needs its path; a
    # storage with no SQLite file answers its lease routes 503 rather than guessing one.
    app.include_router(build_delegated_router(storage, leases, registry, executor, run_caller, run_root=run_root))
    if commands is not None:
        app.include_router(build_commands_router(bundle, storage, commands, caller, run_caller=run_caller))
        app.include_router(build_chat_router(bundle, storage, commands, locks, caller), dependencies=guard)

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

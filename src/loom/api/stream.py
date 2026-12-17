"""``WS /stream`` — a live tail over stored-state changes: seven event kinds
— new observation rows, objective-status changes, three more read off
the audit ledger (model-call, proposal, gate), each conversation turn off
the turn journal, and each delegated lease change off the lease table — all
read verbatim off the read-only ``StorageBackend`` this process polls (leases through
`LeaseStore`). Never recompute, never a model, never a delivery channel.

``select``/``filter`` reuse ``GET /observations``'s own validator; poll
interval is a module constant, injectable via `build_router`. ``cycle`` —
every event kind carries it, off each row's own ``cycle_id``.
The row -> event assembly lives in :mod:`loom.core.history` so
a historical read (``GET /cycles``) and this tail never draw the wire apart.

Cross-kind order: each tick reads the tables in REVERSE of the
writer's commit order, then emits in commit order — see ``_read_tick``.
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from dataclasses import dataclass
from typing import Any

from celpy import CELParseError
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from fastapi.encoders import jsonable_encoder

from ..core.history import DEFAULT_SELECT as _DEFAULT_SELECT
from ..core.history import GATE_KIND as _GATE_KIND
from ..core.history import MODEL_CALL_KIND as _MODEL_CALL_KIND
from ..core.history import PROPOSAL_KIND as _PROPOSAL_KIND
from ..core.history import audit_event as _assemble_audit_event
from ..core.history import observation_event as _assemble_observation_event
from ..core.history import status_event as _assemble_status_event
from ..core.history import turn_event as _assemble_turn_event
from ..delegated.leases import Lease, LeaseStore
from ..storage.backend import GENESIS_CURSOR, ObservationCursor, ObservationQueryError, StorageBackend
from ..util.time import to_utc_iso
from .tokens import SUBPROTOCOL, TokenCheck, websocket_token

__all__ = ["build_router", "DEFAULT_POLL_INTERVAL"]

DEFAULT_POLL_INTERVAL = 1.0

# A generous per-call batch for the read loops below. Its size only bounds
# how many round trips one poll tick costs during a large burst -- never
# correctness: `_read_observations`/`_read_audit` keep calling until a short
# page comes back, so a burst of any size is fully drained every tick
# regardless of this constant.
_DRAIN_BATCH = 200

# `query_audit(after=...)`'s cursor is a plain `AuditEntry.id` (autoincrement,
# never 0 or below -- SQLite's rowid floor is 1); this sentinel is the audit-ledger
# analogue of `GENESIS_CURSOR` -- "no real row can ever be `<=` this", so bootstrapping
# a connection against an empty (or not-yet-written-to) ledger costs no special case.
_AUDIT_GENESIS = 0

# The cycle correlator's own column on `observations`/`status` --
# always fetched for a stream event regardless of the caller's own `select`,
# then surfaced under the uniform `"cycle"` key every event kind uses by
# `_assemble_observation_event` (`loom.core.history`).
_CYCLE_COLUMN = "cycle_id"

# A turn is tailed by its turn-journal id (`StorageBackend.turns_after`), genesis before any turn exists.
_TURN_GENESIS = 0

# A lease is tailed by the store-wide `change_seq` its last write stamped (`LeaseStore.changes_after`),
# genesis before any write. Expiry is no event: a client reads it off `expires_at`.
_LEASE_GENESIS = 0


class _ActiveStreams:
    """Test/inspection hook: how many `_poll_loop` tasks are currently
    running against this router. Exists so a disconnect test can assert no
    poll task leaks without reaching into
    ``asyncio.all_tasks()`` across the ``TestClient``'s portal thread."""

    def __init__(self) -> None:
        self.count = 0


def _bootstrap_cursor(
    storage: StorageBackend, select: list[str], filter_: str | None
) -> ObservationCursor | None:
    """Validates ``select``/``filter`` through the one seam authority
    (``query_observations`` itself: exactly one
    validator, `ObservationQueryError`/`CELParseError` propagate to the
    caller) and returns the current tail position so the stream emits only
    rows written *after* connecting — a live tail, never a historical
    replay (`GET /observations` already serves history).

    ``before=None, limit=1`` peeks the single newest row; ``page.last_cursor``
    is that row's own cursor regardless of whether a second (older) row
    exists to peek past — unlike ``next_cursor`` (a "does another page
    exist" signal), ``last_cursor`` is populated whenever the page is
    non-empty, so a log holding exactly one row at connect time is watermarked
    correctly too: that row is never replayed, only rows written after it are."""
    page = storage.query_observations(select=select, filter=filter_, limit=1)
    return page.last_cursor  # None exactly when the log is empty -- nothing to skip


def _status_snapshot(storage: StorageBackend) -> dict[str, tuple[str, str]]:
    """``objective -> (status, lifecycle)`` as last observed — the change-
    detection key. The requirement is "objective-status *changes*": a value
    transition, not every re-evaluation heartbeat that leaves status/
    lifecycle unchanged (`storage.records.StatusRecord`'s own docstring:
    the engine overwrites this row every cycle it evaluates that objective,
    whether or not the value moved)."""
    return {r.objective: (r.status.value, r.lifecycle.value) for r in storage.list_status()}


async def _emit(websocket: WebSocket, kind: str, data: dict[str, Any]) -> None:
    await websocket.send_json(jsonable_encoder({"kind": kind, "data": data}))


_Event = tuple[str, dict[str, Any]]


@dataclass(frozen=True)
class _Tick:
    """What one poll tick found: ``events`` in wire order, plus the four
    watermarks the next tick resumes from -- passed back explicitly, never
    kept as state on an instance."""

    events: list[_Event]
    cursor: ObservationCursor | None
    status_seen: dict[str, tuple[str, str]]
    audit_cursor: int
    turn_cursor: int
    lease_cursor: int


def _lease_event(lease: Lease) -> dict[str, Any]:
    """One stored lease -> its wire shape. ``cycle`` is always null: a lease belongs to no cycle, and the
    uniform key every kind carries is kept so a client reads one shape across kinds."""
    return {
        "lease_id": lease.id,
        "epoch": lease.epoch,
        "expires_at": to_utc_iso(lease.expires_at),
        "revoked": lease.revoked,
        "cycle": None,
    }


def _read_leases(leases: LeaseStore | None, cursor: int) -> tuple[list[_Event], int]:
    """Repeatedly pages `LeaseStore.changes_after` (oldest write first) until a short page comes back, the
    same drain-to-exhaustion as `_read_audit`: one ``lease`` event per lease row changed, at the state it
    holds when read (two writes between two ticks read as one event). A store with no lease table yet has
    never issued a lease, so there is nothing to tail."""
    if leases is None:
        return [], cursor
    events: list[_Event] = []
    while True:
        try:
            page = leases.changes_after(cursor, limit=_DRAIN_BATCH)
        except sqlite3.OperationalError:
            return events, cursor
        events.extend(("lease", _lease_event(lease)) for _, lease in page)
        if page:
            cursor = page[-1][0]
        if len(page) < _DRAIN_BATCH:
            return events, cursor


def _read_turns(storage: StorageBackend, cursor: int) -> tuple[list[_Event], int]:
    """Repeatedly pages `turns_after` (the turn journal, append order across every conversation) until a
    short page comes back, the same drain-to-exhaustion as `_read_audit`."""
    events: list[_Event] = []
    while True:
        page = storage.turns_after(cursor, limit=_DRAIN_BATCH)
        events.extend(("turn", _assemble_turn_event(turn)) for _, turn in page)
        if page:
            cursor = page[-1][0]
        if len(page) < _DRAIN_BATCH:
            return events, cursor


def _read_observations(
    storage: StorageBackend, select: list[str], filter_: str | None, cursor: ObservationCursor | None
) -> tuple[list[_Event], ObservationCursor | None]:
    """Repeatedly pages `query_observations(after=...)` (oldest-first) until
    a short page comes back, returning each row as an ``observation`` event
    in-order — draining a burst of any size within one poll tick, never
    just one page's worth (ADR 0004 no-loss: see the module docstring).

    ``cycle_id`` is always fetched (appended to ``select`` when the caller's
    own selection omits it) and surfaced as ``"cycle"`` on every emitted
    event, regardless of what the caller asked to see —
    never left as a `select`-gated column like the rest of the row."""
    if cursor is None:
        cursor = GENESIS_CURSOR
    fetch_select = select if _CYCLE_COLUMN in select else [*select, _CYCLE_COLUMN]
    events: list[_Event] = []
    while True:
        page = storage.query_observations(
            select=fetch_select, filter=filter_, after=cursor, limit=_DRAIN_BATCH
        )
        events.extend(("observation", _assemble_observation_event(row)) for row in page.rows)
        if page.next_cursor is not None:
            cursor = page.next_cursor
        if len(page.rows) < _DRAIN_BATCH:
            return events, cursor


def _read_status(
    storage: StorageBackend, seen: dict[str, tuple[str, str]]
) -> tuple[list[_Event], dict[str, tuple[str, str]]]:
    next_seen = dict(seen)
    events: list[_Event] = []
    for r in storage.list_status():
        key = (r.status.value, r.lifecycle.value)
        if seen.get(r.objective) == key:
            continue
        next_seen[r.objective] = key
        events.append(("status", _assemble_status_event(r)))
    return events, next_seen


def _read_audit(storage: StorageBackend, cursor: int) -> tuple[list[_Event], int]:
    """Repeatedly pages `query_audit(after=...)` (ascending ``id`` —
    insertion order, the same order `core.loop.run_cycle` writes in: every
    ``inferred`` retry attempt first, then each dispatched proposal's
    ``proposed``/``validated``/``approved``/``executed``/``failed`` rows) —
    mirrors `_read_observations`'s own drain-to-exhaustion loop, so a burst
    of any size empties within one poll tick, never just one page's worth."""
    events: list[_Event] = []
    while True:
        page = storage.query_audit(limit=_DRAIN_BATCH, after=cursor)
        events.extend(_assemble_audit_event(entry, storage) for entry in page)
        if page:
            cursor = page[-1].id
        if len(page) < _DRAIN_BATCH:
            return events, cursor


def _read_tick(
    storage: StorageBackend,
    select: list[str],
    filter_: str | None,
    cursor: ObservationCursor | None,
    status_seen: dict[str, tuple[str, str]],
    audit_cursor: int,
    turn_cursor: int = _TURN_GENESIS,
    leases: LeaseStore | None = None,
    lease_cursor: int = _LEASE_GENESIS,
) -> _Tick:
    """One poll tick's reads -- sync, so the route runs them in ONE worker-
    thread call -- turns first, then ledger, then statuses, then observations,
    with the events returned in the opposite order: observations, statuses,
    ledger, turns.

    A cycle commits its observations (`_consume`), then each objective's
    status, then its ledger rows (`inferred` retry attempts, then each
    proposal's stages), one commit apiece, and the three reads below are
    separate statements the writer can commit between. Read in write order, a
    tick could see a later row yet miss an earlier one that landed in the gap:
    a ``status`` or ``model_call`` ahead of the ``observation`` it follows.
    Read in reverse, a row seen in a later-written table was committed before
    that table was read, hence before every read still to come, so the
    earlier-written rows it follows are seen too (each kind drains fully, pages
    included, before the next starts). Emitted in write order, the stream never
    shows a row without the earlier-written ones it follows.

    Not a transaction: the storage seam offers no snapshot, and the one read
    connection is shared by every stream and request, so a per-tick ``BEGIN``
    would collide between streams (SQLite refuses a nested one) and hold a
    stale view for other readers while it stayed open. Order needs no
    connection state. Events are held until all three reads end, so a tick's
    memory is what the writer committed since the last one.

    The limit: events are grouped by kind within a tick -- no commit sequence
    spans the tables to merge them by. (1) A tick spanning two cycles can emit
    the newer one's observation ahead of the older one's last ledger rows; the
    order holds within each cycle, and ``cycle`` is how a client tells them
    apart. (2) A bundle that extracts writes each record's ``inferred``
    ledger row BEFORE the record's observation and the cycle's status, so that
    ``model_call`` can reach a client after both -- no kind order
    guaranteed that before this change either. A human release
    (`safety/release.py`) writes only ledger rows, tagged with the proposing
    cycle: one table, ``id`` order, never interleaved with an observation."""
    turn_events, turn_cursor = _read_turns(storage, turn_cursor)
    audit_events, audit_cursor = _read_audit(storage, audit_cursor)
    status_events, status_seen = _read_status(storage, status_seen)
    observation_events, cursor = _read_observations(storage, select, filter_, cursor)
    # Lease writes share no commit with the other tables (`delegated/leases.py` runs its own short
    # transactions), so they are outside that order: read here, emitted last, tailed by their own counter.
    lease_events, lease_cursor = _read_leases(leases, lease_cursor)
    return _Tick(
        events=[*observation_events, *status_events, *audit_events, *turn_events, *lease_events],
        cursor=cursor,
        status_seen=status_seen,
        audit_cursor=audit_cursor,
        turn_cursor=turn_cursor,
        lease_cursor=lease_cursor,
    )


async def _poll_loop(
    websocket: WebSocket,
    storage: StorageBackend,
    select: list[str],
    filter_: str | None,
    cursor: ObservationCursor | None,
    status_seen: dict[str, tuple[str, str]],
    audit_cursor: int,
    turn_cursor: int,
    poll_interval: float,
    signin: TokenCheck,
    token: str | None,
    leases: LeaseStore | None,
    lease_cursor: int,
) -> None:
    # Boundary tolerance (CLAUDE.md): a send can fail mid-poll for reasons
    # entirely outside this code's control (the client went away between
    # ticks) -- `stream()`'s own disconnect-detection loop is already
    # cancelling this task the moment that happens; swallowing the race here
    # just avoids a spurious traceback for an already-handled disconnect.
    with contextlib.suppress(WebSocketDisconnect, RuntimeError):
        while True:
            tick = await asyncio.to_thread(
                _read_tick, storage, select, filter_, cursor, status_seen, audit_cursor, turn_cursor,
                leases, lease_cursor,
            )
            cursor, status_seen = tick.cursor, tick.status_seen
            audit_cursor, turn_cursor = tick.audit_cursor, tick.turn_cursor
            lease_cursor = tick.lease_cursor
            for kind, data in tick.events:
                # The token is checked against the store before each event (never cached), so a revoke
                # closes an open stream at its next event rather than living on until the client leaves.
                if signin.authenticate(token) is None:
                    await websocket.close(code=1008, reason="the bearer token is no longer valid")
                    return
                await _emit(websocket, kind, data)
            await asyncio.sleep(poll_interval)


def _lease_watermark(leases: LeaseStore | None) -> int:
    """The connect-time lease watermark: the store's counter now, so only writes after connecting are tailed.
    A store with no lease table yet reads as genesis, the same as an empty one (see `_read_leases`)."""
    if leases is None:
        return _LEASE_GENESIS
    try:
        return leases.latest_change()
    except sqlite3.OperationalError:
        return _LEASE_GENESIS


def build_router(
    storage: StorageBackend,
    signin: TokenCheck,
    *,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    leases: LeaseStore | None = None,
) -> APIRouter:
    """One route, closed over ``storage`` -- the same caller-owned instance
    ``create_app`` already holds (mirrors `observations.build_router`/
    `reports.create_reports_router`'s own convention). ``signin`` refuses a stream whose
    offered subprotocols carry no valid token (close 1008 before accepting; `tokens.py`).
    ``leases`` is the store's own lease table (`delegated/leases.py`); `None` tails no lease changes."""
    router = APIRouter()
    active = _ActiveStreams()
    router.active_streams = active  # test hook (no leaked poll task)

    @router.websocket("/stream")
    async def stream(websocket: WebSocket) -> None:
        token = websocket_token(websocket.scope.get("subprotocols", []))
        if signin.authenticate(token) is None:
            await websocket.close(code=1008, reason="a valid bearer token is required")
            return
        select = websocket.query_params.getlist("select") or _DEFAULT_SELECT
        filter_ = websocket.query_params.get("filter")

        # The three connect-time watermarks are read in the same REVERSE commit
        # order as a tick's reads (`_read_tick`): the stream is then a
        # clean suffix of the writer's commits -- a client connecting mid-cycle
        # can miss a cycle's early rows (history, `GET /cycles`), never see an
        # earlier row while a later one is skipped as "already there".
        # Same watermark-at-connect convention for each: a fresh connection sees
        # only rows written *after* it connects (module docstring /
        # `_bootstrap_cursor`), never history -- `GET /reports`/an export query
        # already serve that. `latest_audit_id()` is `None` for an empty ledger,
        # which `_AUDIT_GENESIS` stands in for.
        turn_cursor = await asyncio.to_thread(storage.latest_turn_cursor)
        if turn_cursor is None:
            turn_cursor = _TURN_GENESIS
        audit_cursor = await asyncio.to_thread(storage.latest_audit_id)
        if audit_cursor is None:
            audit_cursor = _AUDIT_GENESIS
        status_seen = await asyncio.to_thread(_status_snapshot, storage)
        lease_cursor = await asyncio.to_thread(_lease_watermark, leases)
        try:
            cursor = await asyncio.to_thread(_bootstrap_cursor, storage, select, filter_)
        except (ObservationQueryError, CELParseError) as exc:
            # Handshake rejection -- `close` before
            # `accept` is a valid ASGI reject, not "accept then immediately
            # hang up"; a close reason is capped at 123 bytes (RFC 6455's
            # 125-byte control-frame payload minus the 2-byte status code).
            await websocket.close(code=1008, reason=str(exc)[:123])
            return

        await websocket.accept(subprotocol=SUBPROTOCOL)
        active.count += 1
        poll_task = asyncio.create_task(
            _poll_loop(
                websocket, storage, select, filter_, cursor, status_seen, audit_cursor, turn_cursor, poll_interval,
                signin, token, leases, lease_cursor,
            )
        )
        try:
            while True:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    break
                # A one-way stream: anything else the client sends is ignored.
        finally:
            poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await poll_task
            active.count -= 1

    return router

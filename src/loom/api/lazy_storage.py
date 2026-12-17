"""``PendingStorage`` — the ``StorageBackend`` ``python -m loom.api`` hands to
`create_app` so the process can start before `python -m loom.core` has ever
run. Reads go through a read-only connection, always —
never DDL, so this can never race a cycle's own first ``bootstrap()`` (the
reopened bounce: the old write-mode "become ready" open did exactly that,
racing `_reconcile_generated_columns`'s unlocked ``ALTER TABLE``). Writes
open writable lazily, only once reached: to release a proposal a real cycle
already wrote, or to run a command (``POST /cycles``, ``/observations``) on a store that exists.

A missing file answers every read empty, silently; one that exists but
won't even open read-only (permissions, a non-sqlite file) raises loudly
instead of being read as "not created yet" forever. One that opens but is
still mid-``bootstrap`` also answers empty (a per-call ``"no such table"``
tolerance), and so does a store behind ``_STORE_VERSION``: not ready until a
cycle migrates it -- a read-only open never can (ADR 0005 §10).
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AbstractContextManager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, TypeVar

from ..audit.ledger import AuditEntry, CheckpointStage, ModelCallTranscript
from ..contracts.adapter import OnConflict
from ..contracts.bundle import Bundle, MeasureSpec
from ..contracts.envelope import Envelope
from ..contracts.runtime import Notification
from ..safety.measures import MeasureValue, empty_value
from ..storage import (
    AuditWindowUsage,
    TokenCounts,
    ChildExit,
    ConversationState,
    CycleCommandRecord,
    CycleCursor,
    CyclePage,
    CycleRecord,
    DeliveryRecord,
    KeptSession,
    LimitTripRecord,
    LineageRecord,
    NotificationRow,
    MeasureSample,
    ObjectiveStatus,
    ObservationCursor,
    ObservationPage,
    ObservationTally,
    RevisionRecord,
    RollupPlan,
    RollupState,
    SessionOwner,
    SkipRecord,
    SqliteStorageBackend,
    StatsFidelity,
    StatsRow,
    StatusRecord,
    TurnRecord,
    StorageBackend,
)
from ..storage import describe_rollup as _describe_rollup
from ..storage.sqlite_backend import DEFAULT_DATA_DIR

__all__ = ["PendingStorage"]

_T = TypeVar("_T")


def _db_path(bundle: Bundle, base_dir: str | Path | None) -> Path:
    """Mirrors `loom.storage.sqlite_backend._resolve_db_path`'s own rule —
    duplicated, not imported, because that function is private and this
    check runs before any connection (or `SqliteStorageBackend` instance)
    exists to delegate to. Read-only (`Path.exists()` below never creates
    anything), so a stale copy of this literal degrades to "treated as not
    created yet" at worst, never a wrong write. No `mkdir`: unlike the real
    resolver, this is only ever used to check whether the FILE already
    exists, never to prepare a place to write one (the API never creates
    the directory either)."""
    configured = bundle.storage.options.get("path")
    if configured:
        return Path(configured).expanduser()
    root = Path(base_dir) if base_dir is not None else DEFAULT_DATA_DIR
    return root / f"{bundle.name}.sqlite3"


class PendingStorage(StorageBackend):
    def __init__(self, bundle: Bundle, base_dir: str | Path | None = None) -> None:
        self._bundle = bundle
        self._base_dir = base_dir
        self._path = _db_path(bundle, base_dir)
        self._reader: SqliteStorageBackend | None = None
        self._writer: SqliteStorageBackend | None = None
        self._lock = threading.Lock()
        # CPython's sqlite3 shares one cached statement per SQL text across a connection's
        # cursors: two threads on the one reader reset it under each other and `fetchone()`
        # returns None. Reentrant: `_read` holds it across `_ready` and the call.
        self._reader_lock = threading.RLock()

    @property
    def path(self) -> Path:
        """The store file this wrapper reads and writes: the same one `SqliteStorageBackend.path` names."""
        return self._path

    def _ready(self) -> SqliteStorageBackend | None:
        """The read-only connection once the store is readable, else `None`:
        before `loom.core` has ever created the file, or while the store is
        behind `_STORE_VERSION` -- an older store lacks columns a
        read selects (SQLite reads a double-quoted unknown column as a string
        literal, so `query_observations` would raise `IndexError`, not "no
        such column"). The version is re-read on every call, never latched:
        the already-open reader sees the writer's migration the moment it
        commits, and the migration and the version bump are one transaction
        (`_migrate`), so a reader never sees the new version with old columns."""
        reader = self._open_reader()
        if reader is None:
            return None
        with self._reader_lock:
            return None if reader.pending_migration() is not None else reader

    def not_ready_reason(self) -> str | None:
        """Why reads answer empty although the file exists (a store behind
        `_STORE_VERSION`), for `/health`; `None` otherwise -- a missing file is
        the expected first-run state and says nothing. Never raises:
        `/health` stays a liveness probe, and a store that will not open
        surfaces loudly on the data reads themselves."""
        try:
            reader = self._open_reader()
            if reader is None:
                behind = None
            else:
                with self._reader_lock:
                    behind = reader.pending_migration()
        except (ValueError, sqlite3.Error):
            return None
        if behind is None:
            return None
        found, needed = behind
        return (
            f"not ready: the store is at version {found} and this Loom needs {needed}; "
            "it is migrated when python -m loom.core next runs"
        )

    def unusable_reason(self) -> str | None:
        """Why a command cannot run on this store now: none exists yet, or it is behind
        this Loom's version. This process never creates or migrates one (ADR 0005 §10),
        so both wait for `python -m loom.core`. ``None`` when the store is usable."""
        if self._ready() is not None:
            return None
        return self.not_ready_reason() or f"not ready: no store at {self._path}"

    def _open_reader(self) -> SqliteStorageBackend | None:
        """A read-only connection to the real store, or `None` before `loom.core`
        has ever created the file — cached forever once opened (a WAL
        read-only connection transparently sees tables a writer commits
        later, verified by hand: opening on an empty file, then having
        another connection create+commit a table, the already-open reader
        sees it on its very next query with no reopen). Double-checked under
        `_lock`: the `/stream` poll loop's drain calls and an HTTP request
        can race here, both off FastAPI's threadpool."""
        if self._reader is not None:
            return self._reader
        with self._lock:
            if self._reader is not None:
                return self._reader
            if not self._path.exists():
                return None  # loom.core has not created it yet -- expected, not an error
            try:
                self._reader = SqliteStorageBackend(
                    self._bundle, self._base_dir, read_only=True, shared_across_threads=True
                )
            except ValueError as exc:
                if isinstance(exc.__cause__, sqlite3.OperationalError):
                    # The file exists (checked above) but a read-only open still
                    # failed -- permissions, a non-sqlite file at that path, a
                    # corrupt header. Never read as "not created yet": that
                    # would hide a real misconfiguration behind a plausible,
                    # empty-looking agent forever.
                    raise ValueError(
                        f"storage file at {self._path} exists but a read-only open "
                        f"failed: {exc.__cause__}"
                    ) from exc
                raise  # backend-type/threadsafety misconfiguration -- always loud
            return self._reader

    def _read(self, default: _T, call: Callable[[SqliteStorageBackend], _T]) -> _T:
        """One delegated read. `default` covers two cases identically: no
        store yet (`_ready()` is `None`), or a store that opened but is
        still mid-`bootstrap()` — `call` then raises `sqlite3.OperationalError`
        for a table `bootstrap()` hasn't committed yet, which this answers
        exactly like "no store at all" rather than special-casing which of
        `bootstrap`'s dozen `CREATE TABLE`s a given read happens to need (a
        read-only connection never runs one itself, so this is the only
        window left). Any other database error is unexpected and re-raised
        (CLAUDE.md: tolerate at the boundary, fail loudly inside)."""
        with self._reader_lock:
            real = self._ready()
            if real is None:
                return default
            try:
                return call(real)
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc):
                    return default
                raise

    def _open_writer(self) -> SqliteStorageBackend:
        if self._writer is not None:
            return self._writer
        with self._lock:
            if self._writer is not None:
                return self._writer
            # Reached only through `_require()`, which needs a ready store: either a
            # read found real data to act on (`GET /proposals`' `pending_release()`
            # is empty until a cycle has written one), or a command (`POST /cycles`,
            # `POST /observations`) was let through, which `api/commands.py` does only
            # for a store that exists at the current version. Either way `python -m
            # loom.core` already made the file and ran its first `bootstrap()`, so this
            # writable open, and the `bootstrap()` call `SqliteStorageBackend.__init__`
            # always makes, never races a first one -- though a command can be the first
            # to write to it. A later bundle-revision reconcile race is a pre-existing,
            # separate risk this does not newly create.
            self._writer = SqliteStorageBackend(
                self._bundle, self._base_dir, shared_across_threads=True
            )
            return self._writer

    def _require(self) -> SqliteStorageBackend:
        if self._ready() is None:
            raise RuntimeError(
                f"no usable storage yet for bundle {self._bundle.name!r} "
                f"({self.not_ready_reason() or 'python -m loom.core has not run against it yet'})"
                " -- python -m loom.api never creates, migrates or writes one itself"
            )
        return self._open_writer()

    # --- bootstrap (never reached: core bootstraps its own connection) -------

    def bootstrap(self, bundle: Bundle) -> None:
        self._require().bootstrap(bundle)

    # --- observation log ------------------------------------------------------

    def write_envelope(
        self,
        envelope: Envelope,
        on_conflict: OnConflict,
        *,
        now: datetime | None = None,
        cycle_id: str | None = None,
    ) -> None:
        self._require().write_envelope(envelope, on_conflict, now=now, cycle_id=cycle_id)

    def get_envelope(self, source: str, id: str) -> Envelope | None:
        return self._read(None, lambda real: real.get_envelope(source, id))

    def is_rolled_up(self, source: str, id: str) -> bool:
        return self._read(False, lambda real: real.is_rolled_up(source, id))

    def last_observation_at(self) -> datetime | None:
        return self._read(None, lambda real: real.last_observation_at())

    def query_observations(
        self,
        *,
        select: list[str],
        filter: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        before: ObservationCursor | None = None,
        after: ObservationCursor | None = None,
        limit: int,
        cycle_id: str | None = None,
    ) -> ObservationPage:
        return self._read(
            ObservationPage(rows=[], next_cursor=None, last_cursor=None),
            lambda real: real.query_observations(
                select=select, filter=filter, start=start, end=end, before=before, after=after,
                limit=limit, cycle_id=cycle_id,
            ),
        )

    def query_changes(self, *, limit: int) -> list[dict[str, Any]]:
        return self._read([], lambda real: real.query_changes(limit=limit))

    def describe_rollup(self, measures: dict[str, MeasureSpec]) -> RollupPlan:
        # Pure derivation -- `rollup.describe_rollup`'s own docstring: "no DB
        # access required" -- so this answers identically whether or not the
        # store exists yet, never gated on `_ready()`.
        return _describe_rollup(measures)

    def compact(self, measures: dict[str, MeasureSpec], cutoff: datetime) -> RollupPlan:
        return self._require().compact(measures, cutoff)

    def rollup_state(self, measures: Sequence[str], *, limit: int) -> list[RollupState]:
        return self._read([], lambda real: real.rollup_state(measures, limit=limit))

    def compute_measures(
        self, measures: dict[str, MeasureSpec], now: datetime | None = None
    ) -> dict[str, MeasureValue]:
        # The exact fallback `safety.measures.compute_measure` itself takes for
        # an empty bucket (its own "Empty-result semantics" docstring) -- a
        # `group_by` measure's "no groups matched" is `{}`, a scalar measure's
        # is its own declared `default` or `NO_DATA` -- never duplicated SQL,
        # just this one already-public rule, applied with nothing to query.
        fallback = {
            name: ({} if spec.group_by is not None else empty_value(spec))
            for name, spec in measures.items()
        }
        return self._read(fallback, lambda real: real.compute_measures(measures, now=now))

    # --- status -----------------------------------------------------------------

    def write_status(self, record: StatusRecord, *, cycle_id: str | None = None) -> None:
        self._require().write_status(record, cycle_id=cycle_id)

    def get_status(self, objective: str) -> StatusRecord | None:
        return self._read(None, lambda real: real.get_status(objective))

    def list_status(self) -> list[StatusRecord]:
        return self._read([], lambda real: real.list_status())

    def query_status_history(
        self, objective: str | None = None, limit: int | None = None, cycle_id: str | None = None
    ) -> list[StatusRecord]:
        return self._read([], lambda real: real.query_status_history(objective, limit, cycle_id))

    def query_cycles(self, *, before: CycleCursor | None = None, limit: int) -> CyclePage:
        return self._read(
            CyclePage(cycles=[], next_cursor=None), lambda real: real.query_cycles(before=before, limit=limit)
        )

    # --- audit ledger (append-only) ---------------------------------------------

    def write_audit(self, entry: AuditEntry) -> int:
        return self._require().write_audit(entry)

    def query_audit(
        self,
        proposal_id: str | None = None,
        limit: int | None = None,
        *,
        after: int | None = None,
        cycle_id: str | None = None,
    ) -> list[AuditEntry]:
        return self._read(
            [], lambda real: real.query_audit(proposal_id, limit, after=after, cycle_id=cycle_id)
        )

    def latest_audit_id(self) -> int | None:
        return self._read(None, lambda real: real.latest_audit_id())

    def kept_session(self) -> KeptSession | None:
        return self._read(None, lambda real: real.kept_session())

    def conversation_session(self, conversation_id: str) -> KeptSession | None:
        return self._read(None, lambda real: real.conversation_session(conversation_id))

    def recoverable_proposals(self) -> dict[str, CheckpointStage]:
        return self._read({}, lambda real: real.recoverable_proposals())

    def pending_release(self) -> list[str]:
        return self._read([], lambda real: real.pending_release())

    def audit_window_usage(self, start: datetime, end: datetime) -> AuditWindowUsage:
        return self._read(AuditWindowUsage(calls=0, tokens=0), lambda real: real.audit_window_usage(start, end))

    # --- limit trips (append-only) -----------------------------------------------

    def write_limit_trip(self, record: LimitTripRecord) -> int:
        return self._require().write_limit_trip(record)

    def query_limit_trips(self, limit: int | None = None) -> list[LimitTripRecord]:
        return self._read([], lambda real: real.query_limit_trips(limit))

    # --- model-call transcripts (append-only) ------------------------------------

    def write_transcript(
        self,
        ledger_id: int,
        prompt: list[dict[str, Any]],
        answer: str | None,
        *,
        timestamp: datetime | None = None,
    ) -> int:
        return self._require().write_transcript(ledger_id, prompt, answer, timestamp=timestamp)

    def get_transcript(self, ledger_id: int) -> ModelCallTranscript | None:
        return self._read(None, lambda real: real.get_transcript(ledger_id))

    def write_model_call(
        self,
        entry: AuditEntry,
        *,
        prompt: list[dict[str, Any]] | None = None,
        answer: str | None = None,
        conversation: SessionOwner | None = None,
    ) -> int:
        return self._require().write_model_call(entry, prompt=prompt, answer=answer, conversation=conversation)

    # --- stats (append-only, forward-only) ---------------------------------------

    def write_stats(
        self,
        vector: list[float],
        fidelity: StatsFidelity,
        goal_present: bool,
        objective_status: ObjectiveStatus,
        *,
        model: str | None = None,
        context_ref: str | None = None,
        cycle_id: str | None = None,
        timestamp: datetime | None = None,
    ) -> StatsRow:
        return self._require().write_stats(
            vector,
            fidelity,
            goal_present,
            objective_status,
            model=model,
            context_ref=context_ref,
            cycle_id=cycle_id,
            timestamp=timestamp,
        )

    def query_stats(
        self,
        fidelity: StatsFidelity | None = None,
        goal_present: bool | None = None,
        objective_status: ObjectiveStatus | None = None,
        limit: int | None = None,
    ) -> list[StatsRow]:
        return self._read([], lambda real: real.query_stats(fidelity, goal_present, objective_status, limit))

    # --- notifications (append-only) --------------------------------------------

    def write_notification(
        self, notification: Notification, *, cycle_id: str | None = None, suppressed: bool = False
    ) -> int:
        return self._require().write_notification(notification, cycle_id=cycle_id, suppressed=suppressed)

    def query_notifications(self, rule: str | None = None, limit: int | None = None) -> list[Notification]:
        return self._read([], lambda real: real.query_notifications(rule, limit))

    def notifications_after(self, after_id: int, limit: int) -> list[NotificationRow]:
        return self._read([], lambda real: real.notifications_after(after_id, limit))

    def count_notifications_since(self, rule: str, since: datetime) -> int:
        return self._read(0, lambda real: real.count_notifications_since(rule, since))

    def last_notification_times(self) -> dict[str, datetime]:
        return self._read({}, lambda real: real.last_notification_times())

    # --- notification deliveries (append-only) ------------------------------------

    def write_delivery(self, record: DeliveryRecord) -> int:
        return self._require().write_delivery(record)

    def query_deliveries(self, notification_id: int | None = None, limit: int | None = None) -> list[DeliveryRecord]:
        return self._read([], lambda real: real.query_deliveries(notification_id, limit))

    # --- cycle records (append-only, ADR 0005 §5) --------------------------------

    def write_cycle_record(
        self,
        bundle: Bundle,
        *,
        cycle_id: str,
        started_at: datetime,
        ended_at: datetime,
        measures: Mapping[str, MeasureSample],
        objective_status: Mapping[str, ObjectiveStatus],
        definition: Mapping[str, Any],
        error: str | None = None,
        skips: Sequence[SkipRecord] = (),
    ) -> int:
        return self._require().write_cycle_record(
            bundle,
            cycle_id=cycle_id,
            started_at=started_at,
            ended_at=ended_at,
            measures=measures,
            objective_status=objective_status,
            definition=definition,
            error=error,
            skips=skips,
        )

    def query_skips(self, cycle_id: str) -> list[SkipRecord]:
        return self._read([], lambda real: real.query_skips(cycle_id))

    def query_cycle_records(self, limit: int | None = None, cycle_id: str | None = None) -> list[CycleRecord]:
        return self._read([], lambda real: real.query_cycle_records(limit, cycle_id))

    # --- conversations (`core.chat`) ----------------------------------------------------

    def open_conversation(
        self,
        conversation_id: str,
        *,
        opened_at: datetime,
        opened_by: str,
        channel: str | None = None,
        customer: str | None = None,
    ) -> None:
        self._require().open_conversation(
            conversation_id, opened_at=opened_at, opened_by=opened_by, channel=channel, customer=customer,
        )

    def find_open_conversation(self, channel: str, customer: str) -> str | None:
        return self._read(None, lambda real: real.find_open_conversation(channel, customer))

    def close_conversation(self, conversation_id: str, at: datetime) -> None:
        self._require().close_conversation(conversation_id, at)

    def conversation_state(self, conversation_id: str) -> ConversationState | None:
        return self._read(None, lambda real: real.conversation_state(conversation_id))

    def set_conversation_state(
        self, conversation_id: str, *, expect: str, state: str, operator: str | None,
        expect_operator: str | None = None,
    ) -> bool:
        return self._require().set_conversation_state(
            conversation_id, expect=expect, state=state, operator=operator, expect_operator=expect_operator,
        )

    def count_customer_turns(self, channel: str, customer: str, since: datetime) -> int:
        return self._read(0, lambda real: real.count_customer_turns(channel, customer, since))

    def idle_conversations(self, before: datetime, *, limit: int = 500) -> list[str]:
        return self._read([], lambda real: real.idle_conversations(before, limit=limit))

    def closed_conversations(self, before: datetime, *, limit: int = 500) -> list[str]:
        return self._read([], lambda real: real.closed_conversations(before, limit=limit))

    def delete_conversation_text(self, conversation_id: str, at: datetime) -> None:
        self._require().delete_conversation_text(conversation_id, at)

    def conversation_exists(self, conversation_id: str) -> bool:
        return self._read(False, lambda real: real.conversation_exists(conversation_id))

    def append_turn(
        self,
        conversation_id: str,
        *,
        turn_id: str,
        role: str,
        text: str,
        ts: datetime,
        output: dict[str, Any] | None = None,
        actions: list[dict[str, Any]] | None = None,
        error: str | None = None,
        choice: dict[str, Any] | None = None,
    ) -> int:
        return self._require().append_turn(
            conversation_id, turn_id=turn_id, role=role, text=text, ts=ts,
            output=output, actions=actions, error=error, choice=choice,
        )

    def read_turns(self, conversation_id: str, *, after_seq: int = 0, limit: int | None = None) -> list[TurnRecord]:
        return self._read([], lambda real: real.read_turns(conversation_id, after_seq=after_seq, limit=limit))

    def latest_turn_cursor(self) -> int | None:
        return self._read(None, lambda real: real.latest_turn_cursor())

    def turns_after(self, cursor: int, *, limit: int) -> list[tuple[int, TurnRecord]]:
        return self._read([], lambda real: real.turns_after(cursor, limit=limit))

    def turn_tokens(self, turn_id: str) -> TokenCounts:
        return self._read(TokenCounts(), lambda real: real.turn_tokens(turn_id))

    def conversation_tokens(self, conversation_id: str) -> TokenCounts:
        return self._read(TokenCounts(), lambda real: real.conversation_tokens(conversation_id))

    def conversation_of_turn(self, turn_id: str) -> str | None:
        return self._read(None, lambda real: real.conversation_of_turn(turn_id))

    # --- the cycle lock, then cycle commands (a keyed run-now, `core.commands`) -------

    def hold_cycle(self, cycle_id: str) -> AbstractContextManager[None]:
        return self._require().hold_cycle(cycle_id)

    def hold_add(self) -> AbstractAsyncContextManager[None]:
        return self._require().hold_add()

    def claim_cycle_command(self, key: str, cycle_id: str, *, started_at: datetime) -> None:
        self._require().claim_cycle_command(key, cycle_id, started_at=started_at)

    def finish_cycle_command(
        self,
        key: str,
        *,
        finished_at: datetime,
        error: str | None = None,
        error_kind: str | None = None,
        error_type: str | None = None,
        summary: dict[str, Any] | None = None,
    ) -> None:
        self._require().finish_cycle_command(
            key, finished_at=finished_at, error=error, error_kind=error_kind, error_type=error_type,
            summary=summary,
        )

    def get_cycle_command(self, key: str) -> CycleCommandRecord | None:
        return self._read(None, lambda real: real.get_cycle_command(key))

    def prune_cycle_commands(self, before: datetime) -> int:
        return self._require().prune_cycle_commands(before)

    def tally_cycle_observations(self, cycle_id: str) -> ObservationTally:
        return self._read(
            ObservationTally(by_source={}, set_aside={}), lambda real: real.tally_cycle_observations(cycle_id)
        )

    # --- child lineage (a parent served from here keeps its lineage in this store) ---

    def record_spawn(self, record: LineageRecord) -> LineageRecord:
        return self._require().record_spawn(record)

    def update_lineage_endpoint(self, instance: str, *, handle: str, api: str | None) -> None:
        self._require().update_lineage_endpoint(instance, handle=handle, api=api)

    def get_lineage(self, instance: str) -> LineageRecord | None:
        return self._read(None, lambda real: real.get_lineage(instance))

    def query_lineage(self, *, open_only: bool = False) -> list[LineageRecord]:
        return self._read([], lambda real: real.query_lineage(open_only=open_only))

    def close_lineage(
        self, instance: str, *, reaped_at: datetime, exit_state: ChildExit, archive: str | None = None
    ) -> None:
        self._require().close_lineage(instance, reaped_at=reaped_at, exit_state=exit_state, archive=archive)

    def get_revision(self, revision: str) -> RevisionRecord | None:
        return self._read(None, lambda real: real.get_revision(revision))

    def close(self) -> None:
        with self._reader_lock:
            if self._reader is not None:
                self._reader.close()
        if self._writer is not None:
            self._writer.close()

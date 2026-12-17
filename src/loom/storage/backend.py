"""``StorageBackend`` — the persistence interface (ADR 0005, DESIGN.md §7).

One SQLite file per bundle today
(:class:`~loom.storage.sqlite_backend.SqliteStorageBackend`); the interface
exists so a backend beyond SQLite can implement the same surface later
without touching callers. Loom is a *tenant* (CLAUDE.md): every method here
reads/writes only tables a backend itself creates. Four tables, split into
the two retention classes ADR 0005 §2 names — see `sqlite_backend.py` for the
table-by-table breakdown.

Concrete methods are synchronous: SQLite access doesn't earn async
orchestration.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from collections.abc import Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AbstractContextManager
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from ..audit.ledger import SESSION_LOST, AuditEntry, CheckpointStage, LedgerOutcome, ModelCallTranscript
from ..contracts.adapter import OnConflict
from ..contracts.bundle import Bundle, MeasureSpec
from ..contracts.envelope import Envelope
from ..contracts.runtime import Notification
from ..errors import LoomError
from .records import (
    ChildExit,
    CycleCommandRecord,
    CycleRecord,
    DeliveryRecord,
    LimitTripRecord,
    LineageRecord,
    NotificationRow,
    MeasureSample,
    ObjectiveStatus,
    RevisionRecord,
    SkipRecord,
    StatsFidelity,
    StatsRow,
    StatusRecord,
    ConversationState,
    TurnRecord,
)
from .rollup import RollupPlan, RollupState

if TYPE_CHECKING:  # runtime import stays lazy: storage never imports safety at import time
    from ..safety.measures import MeasureValue


class ObservationQueryError(LoomError):
    """`query_observations` was asked for an unrepresentable query — an unknown
    `select` column/path, or a non-positive `limit`. Never raised for a data fact
    (an empty result page is a normal, successful ``ObservationPage([], None)``)."""


class StorageFull(LoomError):
    """The storage circuit breaker (``StorageConfig.retention``) refused a write:
    disk usage is at/over ``retention.max_bytes`` and ``retention.on_full`` is
    ``'block'``. Raised by ``write_envelope`` before the write reaches
    the connection — never after a partial write."""


class CycleRunning(LoomError):
    """A cycle was asked for while another holds the store's cycle lock, in this
    process or any other (`StorageBackend.hold_cycle`): refused, never queued.
    `cycle_id` names the running one, which `GET /cycles/{id}` reads."""

    def __init__(self, cycle_id: str) -> None:
        super().__init__(f"cycle {cycle_id} is running; resend once it has ended")
        self.cycle_id = cycle_id


class CycleLockUnavailable(LoomError):
    """The store's cycle lock, or its add lock, cannot be taken on this platform, so no cycle
    or add may start on it: refused with the reason, never run unguarded (ADR 0012 §2: refuse
    where a capability is missing)."""


@dataclass(frozen=True)
class ObservationCursor:
    """A keyset pagination position: one observation row's ``(timestamp, rowid)`` —
    ADR 0004 §2's canonical order (envelope ts, ties broken by insertion order/rowid).
    Round-trips as ``query_observations(..., before=...)``'s ``next_cursor`` from
    the previous page; opaque beyond that — any wire encoding is the API layer's
    job ("the projection lives with the consumer")."""

    timestamp: datetime
    rowid: int


# `after=None` means "not using after mode" — symmetric with
# `before=None`'s "not using before mode" (plain newest-first, no upper
# bound); it deliberately does NOT mean "ascending from the true start of the
# log" (there would be no way to tell that apart from "after wasn't passed at
# all"). A caller that wants every row the log currently holds, oldest-first,
# passes this instead: a cursor no real row can ever be `<=` (rowid 0 is
# below SQLite's rowid floor of 1).
GENESIS_CURSOR = ObservationCursor(timestamp=datetime.min.replace(tzinfo=timezone.utc), rowid=0)


@dataclass(frozen=True)
class ObservationTally:
    """What one cycle's observation rows add up to (`tally_cycle_observations`): ``by_source``
    the rows per ``source``, ``set_aside`` the held fields per `SetAsideReason` value."""

    by_source: dict[str, int]
    set_aside: dict[str, int]


@dataclass(frozen=True)
class ObservationPage:
    """One page of ``query_observations``: ``rows`` are ``{select-ref: value}``
    dicts, newest-first, each with exactly the keys named in ``select``.
    ``next_cursor`` is the ``before`` to pass for the next page, or ``None`` when
    this page reached the end of the (time/filter-bounded) log — never a
    dangling cursor to an empty page (the backend peeks one row past ``limit``
    to tell the two cases apart).

    ``last_cursor`` is the cursor of the FINAL row in ``rows`` under this
    page's own scan order — populated whenever ``rows`` is non-empty, ``None``
    for an empty page. Unlike ``next_cursor`` it never signals "is there
    more": in ``before``-mode (newest-first) it names the *newest* row's own
    position (e.g. ``limit=1`` with no other bound gives you the current
    tail, whether or not a second row exists to peek past); in ``after``-mode
    it coincides with ``next_cursor`` whenever both are set (harmless,
    intentional overlap — the WS-stream bootstrap consumes exactly
    this field so it never depends on ``next_cursor``'s peek-only
    semantics)."""

    rows: list[dict[str, object]]
    next_cursor: ObservationCursor | None
    last_cursor: ObservationCursor | None = None


@dataclass(frozen=True)
class CycleCursor:
    """A keyset pagination position over the cycle listing:
    one cycle's own representative timestamp (``MIN`` of its
    ``status_history`` rows' ``updated_at`` — every row a single
    ``run_cycle`` turn writes shares the one ``now`` it ran with, so ``MIN``
    is exact, never an approximation) plus its ``cycle_id`` as the tiebreak —
    mirrors :class:`ObservationCursor`'s own shape. Round-trips as
    ``query_cycles(..., before=...)``'s ``next_cursor`` from the previous
    page; opaque beyond that (the API layer's own wire encoding, same
    convention)."""

    timestamp: datetime
    cycle_id: str


@dataclass(frozen=True)
class CyclePage:
    """One page of ``query_cycles``: ``cycles`` are ``(cycle_id, timestamp)``
    pairs, newest first. ``next_cursor`` is the ``before`` to pass for the
    next page, or ``None`` once the listing is exhausted — mirrors
    :class:`ObservationPage`'s own "no more pages" contract (a peeked row
    past ``limit`` tells the two cases apart)."""

    cycles: list[tuple[str, datetime]]
    next_cursor: CycleCursor | None


def turn_cycle_id(turn_id: str) -> str:
    """The id of the cycle a turn runs: how that cycle's ledger rows are found again from the turn."""
    return f"cycle-{turn_id}"


@dataclass(frozen=True)
class TokenCounts:
    """The tokens some model-call (``inferred``) ledger rows report, each count summed over the rows that
    report it and ``None`` when none does: never estimated. ``input_tokens`` is the whole prompt, cached
    parts included."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    reasoning_tokens: int | None = None


@dataclass(frozen=True)
class AuditWindowUsage:
    """One rolling-window aggregate over the audit ledger: how many inference
    calls it recorded and how many tokens they used, over ``[start, end]``
    (inclusive both ends). ``calls`` counts ``inferred`` rows — one per
    model-call attempt, whatever its verdict (``success``/``invalid``/
    ``transport_error``) and whether or not the provider reported usage (ADR
    0013 §5); proposal-pipeline rows never count. ``tokens`` sums the
    ``gen_ai.usage.input_tokens`` + ``output_tokens`` those rows report, a
    missing count adding 0. Feeds ``safety.limits.check_limits`` — the SQL
    aggregate behind the ``Limits`` circuit breaker (CLAUDE.md "structured
    data is queried, not loaded wholesale": never a full-ledger scan in Python)."""

    calls: int
    tokens: int


@dataclass(frozen=True)
class KeptSession:
    """The coding-agent session a bundle keeps (`inference.session: keep`), as its audit rows
    left it: ``id`` as the agent's CLI names it; ``replied_at`` and ``replied_cycle`` are the
    cycle clock and cycle id of the call that last got a reply in it (``None`` while none
    has); ``cycle`` is the cycle of the newest call in it, whatever came of the call; and
    ``failures`` is how many calls in a row, at its end, got no good reply."""

    id: str
    replied_at: datetime | None
    replied_cycle: str | None
    cycle: str | None
    failures: int
    #: The bundle revision a conversation's session began under (``None`` for the bundle's own
    #: cycle session, whose revision its cycle records vouch for).
    revision: str | None = None


@dataclass(frozen=True)
class SessionOwner:
    """Whose kept session a model call's ledger row folds into: a conversation's own session
    (`core.chat`), keyed by ``conversation_id``, begun under ``revision``. A call with no owner
    folds into the bundle's own session (`core.loop`)."""

    conversation_id: str
    revision: str


def session_after(
    current: KeptSession | None, entry: AuditEntry, *, revision: str | None = None,
) -> KeptSession | None:
    """The kept session once `entry` joins the ledger: what `StorageBackend.kept_session`
    answers is this fold over every `inferred` row that named a session, kept as a row of its
    own so that archiving the ledger (ADR 0013 §9) cannot lose it. A call the agent found
    gone ends its session; a row naming another session begins that one, and the session it
    replaced is not kept. ``revision`` is the bundle revision a session begun here runs under
    (a conversation's, `SessionOwner`); the bundle's own session passes none."""
    named = entry.gen_ai_conversation_id
    if entry.checkpoint_stage is not CheckpointStage.inferred or named is None:
        return current
    if (entry.validation_result or {}).get(SESSION_LOST):
        return None if current is not None and current.id == named else current
    if current is None or current.id != named:
        current = KeptSession(named, None, None, None, 0, revision=revision)
    answered = entry.outcome in (LedgerOutcome.success, LedgerOutcome.invalid)
    return KeptSession(
        named,
        replied_at=entry.timestamp if answered else current.replied_at,
        replied_cycle=entry.cycle_id if answered else current.replied_cycle,
        cycle=entry.cycle_id,
        failures=0 if entry.outcome is LedgerOutcome.success else current.failures + 1,
        revision=current.revision,
    )


_NO_LINEAGE = "this store handle keeps no child lineage: spawn children over a SqliteStorageBackend"


class StorageBackend(ABC):
    """Per-bundle persistence: observation log, status (+ its append-only
    history), audit ledger, stats, notifications (+ their per-channel
    delivery outcomes), limit trips."""

    @abstractmethod
    def bootstrap(self, bundle: Bundle) -> None:
        """Create tables if absent and reconcile generated columns against
        ``bundle.measures`` — add columns for newly-referenced ``fields.<path>``s,
        drop ones no measure references anymore. Idempotent; safe to call again
        after a bundle revision changes its measures."""

    # --- observation log -----------------------------------------------------
    @abstractmethod
    def write_envelope(
        self,
        envelope: Envelope,
        on_conflict: OnConflict,
        *,
        now: datetime | None = None,
        cycle_id: str | None = None,
    ) -> None:
        """Ingest one envelope. ``now`` is the cycle clock retention sweeps run
        against (``--now`` replays reproduce); ``None`` = wall clock.
        ``cycle_id`` is the plain, ungated correlator stamped
        verbatim onto the row — ``None`` when the caller isn't inside any
        cycle. Passed explicitly by the caller every time, never ambient
        instance state (ADR 0013 §6: a reused instance — an embedded host, or
        a release call between cycles — must never leak one write's id onto
        another). ``Envelope`` itself carries no such field (a contract
        shape, out of this issue's scope to extend), so it sits here instead."""

    @abstractmethod
    def get_envelope(self, source: str, id: str) -> Envelope | None: ...

    @abstractmethod
    def is_rolled_up(self, source: str, id: str) -> bool:
        """True when ``(source, id)`` is tombstoned: its row rolled up
        (`rollup._tombstone`) and ``write_envelope`` drops a record with that key.
        A key search, never a scan, and a pure read: only a write refreshes a
        tombstone."""

    @abstractmethod
    def last_observation_at(self) -> datetime | None:
        """The most recent envelope ``timestamp`` across the whole log, or
        ``None`` if it is empty. The durable, cross-restart liveness signal
        `core.loop.run_cycle`'s own docstring flags as the Agent API's job
        rather than the loop's — `CycleResult.status.liveness`
        only ever reflects *one cycle's* local `_consume()` view."""

    @abstractmethod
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
        """The read seam over the observation log: a field/filter-selective page.

        ``select`` — one or more of the closed envelope column vocabulary
        (``source``/``id``/``type``/``timestamp``/``ingested_at``/
        ``timestamp_imputed``/``raw_ref``/``tags``/``fields``/``cycle_id``,
        the last the plain correlator ``write_envelope`` stamps;
        ``extracted``/``unextracted``)
        or a ``fields.<path>`` JSON path; an unknown entry raises
        `ObservationQueryError` before any query runs. ``filter`` is a CEL
        predicate over the row, honoring ADR 0004 §4's one-decider posture: this
        method may narrow the SQL scan when a fragment is *provably* a
        superset (``safety.pushdown.narrow``), but celpy (`storage.rollup.
        row_matches`) renders every final verdict — never a second CEL→SQL
        path. ``start``/``end`` bound the envelope ``timestamp``. ``limit``
        is required (no default) — this method never returns an unbounded
        set; the maximum it may be is a caller (API-layer) policy, not
        enforced here. ``cycle_id`` is a plain equality narrow,
        separate from ``filter``: the CEL row-verdict activation
        (`storage.rollup.row_matches`) never exposes ``cycle_id`` as a
        variable, so a caller that wants one cycle's own observations (never
        a *filtered* subset of them) passes this instead of trying to spell
        it in CEL.

        ``before``/``after`` are mutually exclusive keyset cursors (passing
        both raises `ObservationQueryError`) and pick the scan direction:

        - ``before`` — newest-first, strictly older than the
          cursor; resumes a prior page's ``next_cursor`` for backward
          (REST) pagination. ``next_cursor`` is ``None`` exactly when this
          page reached the true end of the (time/filter-bounded) log — a
          pure "is there a further page" signal a paginator stops on.
        - ``after`` — oldest-first, strictly newer than the
          cursor; the primitive a live tail polls with. Its ``next_cursor``
          is a *resume point*, not a continuation signal: populated
          whenever this page returned at least one row, even when every
          currently-available matching row fit in this one page (a poller
          has no "true end" to reach — it must never lose its place just
          because nothing new has arrived yet).

        Compacted history (ADR 0004 §12, ADR 0005 §2) is gone from the raw log — this
        serves only what the log currently holds, never resurrected from
        rollup statistics."""

    @abstractmethod
    def query_changes(self, *, limit: int) -> list[dict[str, Any]]:
        """The newest ``limit`` observations by event time (the scan `query_observations`
        makes with no filter), each as ``timestamp``, ``source``, ``type`` and ``fields``
        plus ``changed_at`` and ``changed_cycle``: when, and in which cycle, its content last
        changed. A re-read of a record that says nothing new (a polled source yields every
        record each cycle) rewrites its ``ingested_at`` and ``cycle_id`` and keeps both of
        these, so they say whether a record is new to a reader that saw it earlier."""

    @abstractmethod
    def query_cycles(self, *, before: CycleCursor | None = None, limit: int) -> CyclePage:
        """Every distinct ``cycle_id`` that ever wrote a ``status_history``
        row, newest first by each cycle's own
        representative timestamp — see `CycleCursor`. A bundle with a goal
        writes at least one ``status_history`` row per ``run_cycle`` turn
        (`write_status`), so a quiet cycle is listed exactly like a reasoning
        one; a goal-less bundle writes none, so its cycles are not listed. ``before`` resumes a prior
        page — keyset, never offset. ``limit`` is
        required and must be positive."""

    @abstractmethod
    def describe_rollup(self, measures: dict[str, MeasureSpec]) -> RollupPlan:
        """The validate-time transparency plan: what a rollup of the observation
        log must preserve per measure. Pure derivation, no DB access required."""

    @abstractmethod
    def compact(self, measures: dict[str, MeasureSpec], cutoff: datetime) -> RollupPlan:
        """Roll rows older than ``cutoff`` up into sufficient statistics per the
        plan, then delete them. Observation log only — audit/stats are the two
        append-only classes and neither ever compacts (ADR 0005 §2)."""

    @abstractmethod
    def rollup_state(self, measures: Sequence[str], *, limit: int) -> list[RollupState]:
        """The compacted sufficient statistics (`_rollup_state`) for the named
        measures only, ordered by each measure's position in ``measures`` then
        group key; at most ``limit`` rows. ``limit`` is required and must be
        positive (``ValueError`` otherwise) -- never an unbounded read. Rows are
        returned as stored; no measure value is derived here."""

    @abstractmethod
    def compute_measures(
        self, measures: dict[str, MeasureSpec], now: datetime | None = None
    ) -> dict[str, MeasureValue]:
        """Every measure -> its ``m.<name>`` value (scalar, ``{group: scalar}``
        map, or the ``NO_DATA`` sentinel), per the engine in
        ``loom.safety.measures``: SQL narrows (window + provably-superset
        pushdown), celpy renders every row verdict, all-time measures fold in the
        compacted sufficient statistics. ``now`` anchors ``window``/``offset``
        (defaults to the current UTC instant); a calendar ``period`` also reads
        its zone off ``now``'s ``ZoneInfo`` tzinfo -- the backend applies a zone
        the bundle names, a ``timezone: host`` caller anchors ``now`` itself
        (ADR 0004)."""

    # --- status ----------------------------------------------------------------
    @abstractmethod
    def write_status(self, record: StatusRecord, *, cycle_id: str | None = None) -> None:
        """Upsert one objective's status row — the latest-value projection —
        and append an immutable row to the per-cycle status history alongside
        it (ADR 0005 §4): one write, both effects, so the two can never drift
        apart. ``cycle_id`` is the plain, ungated correlator, passed explicitly
        by the caller every time — never ambient instance state — and stamped
        on both rows."""

    @abstractmethod
    def get_status(self, objective: str) -> StatusRecord | None: ...

    @abstractmethod
    def list_status(self) -> list[StatusRecord]: ...

    @abstractmethod
    def query_status_history(
        self, objective: str | None = None, limit: int | None = None, cycle_id: str | None = None
    ) -> list[StatusRecord]:
        """Every status row ever written for ``objective`` (or every
        objective when omitted), oldest first — the full per-cycle evaluation
        history `write_status` appends alongside its upsert.
        `get_status`/`list_status` stay the latest-value view this table has
        always been; this is the append-only history beside it, never rolled
        up (ADR 0005 §2). ``cycle_id`` narrows to one cycle's own
        rows — every objective it evaluated, in write order — AND-composed
        with ``objective`` when both are given."""

    # --- audit ledger (append-only) ---------------------------------------------
    @abstractmethod
    def write_audit(self, entry: AuditEntry) -> int:
        """Append one ledger row; returns its rowid. ``entry.cycle_id``
        is written verbatim (ADR 0013 §6), whatever the caller set it to —
        ``safety.executor.Executor``/``core.loop._LedgeredTransport`` set it
        explicitly from the id their own caller passed them, never ambient
        instance state."""

    @abstractmethod
    def query_audit(
        self,
        proposal_id: str | None = None,
        limit: int | None = None,
        *,
        after: int | None = None,
        cycle_id: str | None = None,
    ) -> list[AuditEntry]:
        """Rows ordered by ``id`` ascending (insertion order), optionally narrowed to
        one ``proposal_id`` and/or capped at ``limit``. ``after`` is a keyset cursor —
        an ``AuditEntry.id`` — restricting the scan to ``id > after``: the primitive
        `api.stream`'s live tail polls with (mirrors `query_observations`'s own
        ``after`` mode; a single autoincrement column needs no cursor dataclass, just
        the last-seen id). ``None`` (default) means no lower bound. ``cycle_id``
        narrows to one cycle's own ledger rows, AND-composed with
        ``proposal_id``/``after`` when given — the primitive a historical "one
        cycle's stages" read uses, mirroring ``query_observations``'s own
        dedicated equality narrow (never spelled through a CEL filter)."""

    @abstractmethod
    def latest_audit_id(self) -> int | None:
        """The highest ``AuditEntry.id`` currently stored, or ``None`` if the ledger
        is empty — the bootstrap primitive `api.stream` uses to watermark a live tail
        at connect time (so it emits only rows written *after* connecting, mirroring
        `query_observations`'s own ``before=None, limit=1`` peek for the same purpose,
        which `query_audit` cannot do itself: unlike observations it has no
        newest-first scan direction)."""

    @abstractmethod
    def recoverable_proposals(self) -> dict[str, CheckpointStage]:
        """``{proposal_id: latest_stage}`` for every proposal not yet ``executed``/
        ``failed`` — what a crash-recovery scan resumes."""

    @abstractmethod
    def pending_release(self) -> list[str]:
        """``proposal_id``s parked at the gate (latest row ``validated``/
        ``outcome=pending``) — the exact-state subset of `recoverable_proposals`
        the lifecycle surface (`safety/release.py`, ADR 0003 §7) lists and may
        approve/reject. Sorted for a deterministic listing order."""

    @abstractmethod
    def audit_window_usage(self, start: datetime, end: datetime) -> AuditWindowUsage:
        """Inference-call count (``inferred`` rows) + token sum over ``[start,
        end]`` (inclusive) — the rolling-window aggregate
        ``safety.limits.check_limits`` reads; see `AuditWindowUsage`."""

    @abstractmethod
    def kept_session(self) -> KeptSession | None:
        """The session the bundle's model calls keep, or ``None`` when it has none (or its last
        was found gone). Read from the store on every call, never held: a restarted Loom, or a
        reused handle, finds the same answer. One row of its own (`session_after` writes it with
        each ledger row), so it is not found by reading the ledger, and survives its archival."""

    @abstractmethod
    def conversation_session(self, conversation_id: str) -> KeptSession | None:
        """The session one conversation's turns keep, or ``None`` when it has none yet (or its
        last was found gone). A row per conversation, folded with its own ledger rows
        (`SessionOwner`); read on every turn, never held, like `kept_session`."""

    # --- limit trips (append-only) -----------------------------------------------
    @abstractmethod
    def write_limit_trip(self, record: LimitTripRecord) -> int:
        """Append one durable row for a tripped `limits` breaker check; returns
        its rowid."""

    @abstractmethod
    def query_limit_trips(self, limit: int | None = None) -> list[LimitTripRecord]:
        """Every trip ever recorded, oldest first, optionally capped at ``limit``."""

    # --- model-call transcripts (append-only, ADR 0013 §8) -----------------------
    @abstractmethod
    def write_transcript(
        self,
        ledger_id: int,
        prompt: list[dict[str, Any]],
        answer: str | None,
        *,
        timestamp: datetime | None = None,
    ) -> int:
        """Append one model-call transcript row, keyed to an existing ``inferred``
        ledger row (``ledger_id`` — the id `write_audit`/`write_model_call`
        returned for it). ``answer`` is ``None`` for an attempt that never
        produced a reply (``transport_error``). `core.loop._LedgeredTransport`
        does not call this directly — see `write_model_call`, which writes the
        ledger row and its transcript together; this stays for callers that
        already hold a ``ledger_id`` from a separate `write_audit` call (and
        for direct test fixtures). Returns the new row's id (kept for symmetry
        with `write_audit`)."""

    @abstractmethod
    def get_transcript(self, ledger_id: int) -> ModelCallTranscript | None:
        """The transcript for one ``inferred`` ledger row, or ``None`` when
        ``audit.transcripts`` was off (or this row predates it). A single keyed
        lookup, never a wholesale scan."""

    @abstractmethod
    def write_model_call(
        self,
        entry: AuditEntry,
        *,
        prompt: list[dict[str, Any]] | None = None,
        answer: str | None = None,
        conversation: SessionOwner | None = None,
    ) -> int:
        """Append one ``inferred`` ledger row and, when ``prompt`` is not
        ``None``, its transcript — in one transaction, committed once
        (ADR 0013 §8). The two rows are one fact: a `/stream` reader tails
        the ledger by row id and never revisits one it already read, so two
        separate commits (the original shape) leave a window where it could
        observe the ledger row with no transcript and never come back for it.
        ``prompt=None`` (``bundle.audit.transcripts`` was off) writes only the
        ledger row, exactly `write_audit`. A failure inserting the transcript
        rolls back the ledger insert too and re-raises — the same failure mode
        as the store failing on the ledger write by itself, just widened to
        cover both rows; a half-written model-call fact is not a legal state.
        ``entry.checkpoint_stage`` must be ``inferred`` — the only stage a
        transcript pairs with."""

    # --- stats (append-only, forward-only) ---------------------------------------
    @abstractmethod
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
        """Append one raw float32 sample + updated running moments for its
        ``(fidelity, goal_present, objective_status)`` group. ``goal_present`` (the
        experimental manipulation) and ``objective_status`` (the measured outcome)
        are independent columns — ADR 0006. Callers gate this on
        ``bundle.observability.stats`` — this primitive itself is ungated.
        ``cycle_id`` is passed explicitly by the caller every time, never
        ambient instance state."""

    @abstractmethod
    def query_stats(
        self,
        fidelity: StatsFidelity | None = None,
        goal_present: bool | None = None,
        objective_status: ObjectiveStatus | None = None,
        limit: int | None = None,
    ) -> list[StatsRow]: ...

    # --- notifications (append-only) --------------------------------------------
    @abstractmethod
    def write_notification(
        self, notification: Notification, *, cycle_id: str | None = None, suppressed: bool = False
    ) -> int:
        """Append one fired row; returns its rowid. Called post-cooldown
        (`core.loop._apply_cooldown`'s ``kept`` list). A ``suppressed`` row is one a
        ``max_per_day`` cap held back: stored for the record, delivered to no channel, and
        it seeds no cooldown and counts toward no cap (ADR 0010 §1). No new
        emission shape: ``notification`` is exactly `contracts.runtime.Notification`,
        the same ``{rule, severity, text, ts, context}`` `safety.notify.FiredNotification`
        already defines. ``cycle_id`` sits on this method's own signature,
        passed explicitly every time — ``Notification`` carries no such field
        itself."""

    @abstractmethod
    def query_notifications(
        self, rule: str | None = None, limit: int | None = None
    ) -> list[Notification]:
        """Every fired row, suppressed ones included, oldest first, optionally narrowed to one
        ``rule``. ``Notification`` carries no suppressed flag, so a caller that must tell them
        apart reads ``notifications_after`` instead."""

    @abstractmethod
    def notifications_after(self, after_id: int, limit: int) -> list[NotificationRow]:
        """The next page of the `notifications` queue: rows with ``id > after_id``, in id order,
        at most ``limit``. A suppressed row is returned too, flagged. The caller keeps its own
        cursor (the last id it saw); the store keeps none."""

    @abstractmethod
    def count_notifications_since(self, rule: str, since: datetime) -> int:
        """How many of ``rule``'s delivered (non-suppressed) rows are dated after ``since``:
        the ``max_per_day`` count, read per cycle (`core.loop.run_cycle`)."""

    @abstractmethod
    def last_notification_times(self) -> dict[str, datetime]:
        """``{rule: latest fired ts}`` — the persisted cooldown seed. Derived from the
        latest ``notifications`` row per ``rule`` rather than a second dedicated table
        (ADR 0005 §7: one fewer place to keep consistent).
        `core.loop.run_cycle` reads this at cycle start whenever its caller doesn't
        thread ``last_notified`` itself — the seam that makes cooldown survive a fresh
        ``python -m loom.core`` process (ADR 0005 §7), since the one-cycle-per-process
        CLI never threads it in-memory across invocations."""

    # --- notification deliveries (append-only) ------------------------------------
    @abstractmethod
    def write_delivery(self, record: DeliveryRecord) -> int:
        """Append one channel's durable delivery outcome, keyed to the
        ``notifications`` row it belongs to via ``record.notification_id``
        (ADR 0010 §1 — a persistence surface that, until now, did not exist:
        `safety.deliver.deliver_fired` returned outcomes in-memory only).
        Returns the new row's id."""

    @abstractmethod
    def query_deliveries(
        self, notification_id: int | None = None, limit: int | None = None
    ) -> list[DeliveryRecord]:
        """Every delivery outcome ever recorded, oldest first, optionally
        narrowed to one ``notification_id`` and/or capped at ``limit``."""

    # --- cycle records (append-only, ADR 0005 §5) ---------------------------------
    @abstractmethod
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
        """Append one `CycleRecord` row plus, exactly once per revision, a
        `bundle_revisions` row for ``bundle.revision``, plus one `cycle_skips`
        row per entry of ``skips`` (what the cycle skipped for streams the
        bundle never declared) — one transaction, one commit (rows a later
        read needs together are written together, same idiom as
        `write_status`'s upsert+history pair and `write_model_call`'s
        ledger+transcript pair). ``measures`` is
        already sentinel-translated — no `NO_DATA` identity here, see
        `records.MeasureSample` — and ``objective_status`` is the cycle's
        own already-computed result, never recomputed. Each objective's
        margin comes from `storage.margin.compute_margin` over its own
        ``condition`` (``bundle.goal.resolved()``) and the concrete
        (non-``no_data``) measures only.

        ``definition`` is the caller-built,
        already-redacted JSON for ``bundle.revision`` — ``core.loop.run_cycle``
        passes ``core.definition.definition_view(bundle)``'s own dump. This
        method stores it verbatim, exactly once per revision (`INSERT OR
        IGNORE`), and never calls ``bundle.model_dump()`` itself: one
        builder for the redacted shape means a `bundle_revisions` row can
        never carry more than `GET /definition` already exposes (ADR 0008 —
        a wholesale dump would leak a declared `secret_ref`).

        ``error`` is set when the caller
        is writing this record from a `finally` after the cycle raised past
        the point its measures/objectives were already final — exception
        type and message, e.g. ``f"{type(exc).__name__}: {exc}"``. ``None``
        for an ordinary cycle. A cycle that raises *before* ``measures``/
        ``objective_status`` exist has nothing to call this with at all —
        this method is never reached for that case, so no row is written
        (never a half-filled one). Returns the new ``cycle_records`` row's
        id."""

    @abstractmethod
    def query_cycle_records(
        self, limit: int | None = None, cycle_id: str | None = None
    ) -> list[CycleRecord]:
        """Every cycle record ever written, oldest first, optionally capped
        at ``limit`` — same convention as every other append-only
        ``query_*`` here (`query_limit_trips`, `query_deliveries`, ...).
        ``cycle_id`` narrows to the one row
        `run_cycle`'s own minted id can ever match — `core.history`'s own
        read joins each cycle to its record this way."""

    @abstractmethod
    def query_skips(self, cycle_id: str) -> list[SkipRecord]:
        """What ``cycle_id`` skipped, one `SkipRecord` per
        `(adapter, stream)` ordered by adapter then stream; empty for a cycle
        that skipped nothing, or one with no `write_cycle_record` row at all."""

    # --- conversations (`core.chat`, append-only) --------------------------------------
    @abstractmethod
    def open_conversation(
        self,
        conversation_id: str,
        *,
        opened_at: datetime,
        opened_by: str,
        channel: str | None = None,
        customer: str | None = None,
    ) -> None:
        """Open ``conversation_id``, naming the actor that opened it and, for a customer's, the
        ``channel`` and ``customer`` it belongs to. A conversation already open raises ``ValueError``:
        an id is opened once, never reopened or merged."""

    @abstractmethod
    def find_open_conversation(self, channel: str, customer: str) -> str | None:
        """The id of that customer's newest conversation on ``channel`` not closed or deleted, else ``None``."""

    @abstractmethod
    def close_conversation(self, conversation_id: str, at: datetime) -> None:
        """Mark the conversation closed at ``at`` (the first close stands). Unknown id: ``ValueError``."""

    @abstractmethod
    def conversation_state(self, conversation_id: str) -> ConversationState | None:
        """Who holds the conversation and whether it ended, or ``None`` for an unknown id."""

    @abstractmethod
    def set_conversation_state(
        self, conversation_id: str, *, expect: str, state: str, operator: str | None,
        expect_operator: str | None = None,
    ) -> bool:
        """Compare-and-set: move the conversation from ``expect`` to ``state`` (holding ``operator``)
        only if it is still in ``expect``; return whether it applied. Of two callers expecting the same
        state exactly one wins; ``expect_operator``, when given, also requires that operator to be the holder.
        An unknown ``state`` raises ``ValueError``."""

    @abstractmethod
    def count_customer_turns(self, channel: str, customer: str, since: datetime) -> int:
        """How many ``customer``-role turns that customer wrote on ``channel`` at or after ``since``,
        across all their conversations."""

    @abstractmethod
    def idle_conversations(self, before: datetime, *, limit: int = 500) -> list[str]:
        """Ids of at most ``limit`` open conversations (not closed or deleted) whose last turn (its
        opening, when it has none) is older than ``before``, oldest first."""

    @abstractmethod
    def closed_conversations(self, before: datetime, *, limit: int = 500) -> list[str]:
        """Ids of at most ``limit`` conversations closed and not yet deleted whose last turn (its opening,
        when it has none) is older than ``before``, oldest first."""

    @abstractmethod
    def delete_conversation_text(self, conversation_id: str, at: datetime) -> None:
        """Delete the conversation's turns, turn journal, kept-session rows and the model-call transcripts of its turns' ledger rows, and set its ``deleted_at``,
        in one transaction. The audit ledger is never touched. Unknown id: ``ValueError``."""

    @abstractmethod
    def conversation_exists(self, conversation_id: str) -> bool:
        """Whether ``conversation_id`` has been opened."""

    @abstractmethod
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
        """Append one turn to an open conversation and return its ``seq``. The seq is assigned in the
        same transaction that writes the row, so two appends never share one. An unopened conversation
        raises ``ValueError`` and writes nothing. ``choice`` is a customer's pick, ``{id, label}``."""

    @abstractmethod
    def read_turns(self, conversation_id: str, *, after_seq: int = 0, limit: int | None = None) -> list[TurnRecord]:
        """The turns of ``conversation_id`` with ``seq`` above ``after_seq``, in seq order, at most
        ``limit`` of them when given (a page: the caller names its bound, never an unbounded read)."""

    @abstractmethod
    def latest_turn_cursor(self) -> int | None:
        """The highest turn-journal id stored, or ``None`` if no turn was ever appended: the watermark
        `api.stream` takes at connect time, as `latest_audit_id` is for the ledger."""

    @abstractmethod
    def turns_after(self, cursor: int, *, limit: int) -> list[tuple[int, TurnRecord]]:
        """Up to ``limit`` turns appended after journal id ``cursor``, in append order across every
        conversation, each with its journal id: the store-wide tail `api.stream` drains."""

    @abstractmethod
    def turn_tokens(self, turn_id: str) -> TokenCounts:
        """The tokens of one turn's model calls, its opening cycle's included (`turn_cycle_id`)."""

    @abstractmethod
    def conversation_tokens(self, conversation_id: str) -> TokenCounts:
        """`turn_tokens` over every turn the conversation holds: a query of the ledger, no stored counter. Rows
        no longer in the store (archived, ADR 0013 §9) and a conversation whose turns were deleted add nothing."""

    @abstractmethod
    def conversation_of_turn(self, turn_id: str) -> str | None:
        """The conversation whose turn carries ``turn_id``, or ``None``: a cycle's id names no turn, so a
        released cycle proposal finds no conversation."""

    # --- the cycle lock ----------------------------------------------------------------
    @abstractmethod
    def hold_cycle(self, cycle_id: str) -> AbstractContextManager[None]:
        """Hold this store's one-cycle-at-a-time lock as ``cycle_id`` for the
        ``with`` block, or raise `CycleRunning` naming the cycle that holds it.
        The lock outlives no process (a crash frees it) and is never waited on.
        `core.loop.run_cycle` takes it for its whole turn, so every path that
        runs a cycle passes it; the same process asking again for the id it
        holds passes through (`core.commands` claims its key under the lock)."""

    @abstractmethod
    def hold_add(self) -> AbstractAsyncContextManager[None]:
        """Hold this store's one-add-at-a-time lock for the ``async with`` block, waiting for
        any other add on it, in this process or another (`core.intake` takes it for a whole
        call). Never the cycle lock: an add lands while a cycle runs. A crash frees it."""

    # --- cycle commands (a keyed run-now, `core.commands`) --------------------------
    @abstractmethod
    def claim_cycle_command(self, key: str, cycle_id: str, *, started_at: datetime) -> None:
        """Record that the command ``key`` runs ``cycle_id``. One command per key and
        one per cycle by construction: a key or a cycle already claimed raises
        ``ValueError``, so a second cycle for the same command cannot be written.
        Kept as long as the store: a row is a key and two timestamps, and the
        cycle records it joins are never rolled up (ADR 0005 §2)."""

    @abstractmethod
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
        """Mark the claimed ``key`` ended. ``error`` is the failure text when the cycle raised,
        ``error_kind`` and ``error_type`` its closed kind and exception class, ``summary`` the
        JSON of how the command went, kept for a resend; the store holds them as given.
        ``ValueError`` for a key never claimed or already finished."""

    @abstractmethod
    def get_cycle_command(self, key: str) -> CycleCommandRecord | None:
        """The command recorded under ``key``, or ``None``."""

    @abstractmethod
    def prune_cycle_commands(self, before: datetime) -> int:
        """Delete every command claimed before ``before`` and return how many went: a key is
        kept 30 days, then a resend of it runs a new cycle (ADR 0005 §2). The cycle records
        those commands ran are untouched."""

    @abstractmethod
    def tally_cycle_observations(self, cycle_id: str) -> ObservationTally:
        """The observation rows last written under ``cycle_id``, counted per source and,
        for the fields they hold, per closed `SetAsideReason` (an index search on ``cycle_id``,
        never a read of the rows)."""

    # --- child lineage (the parent's own store, `core.children`) ----------------------
    # Concrete, not abstract: only a backend that keeps a parent's lineage overrides them,
    # and a handle that answers reads alone (`api.lazy_storage.PendingStorage`) is not one.
    def record_spawn(self, record: LineageRecord) -> LineageRecord:
        """Append the lineage row of a child just spawned, open, and return it with its id.
        One row per `instance` (``ValueError`` when it already has one)."""
        raise NotImplementedError(_NO_LINEAGE)

    def update_lineage_endpoint(self, instance: str, *, handle: str, api: str | None) -> None:
        """Replace the `handle` and `api` of `instance`'s open row: a parent writes the row before
        it starts the child (so a parent killed meanwhile leaves a row that names the child) and
        fills in what the start returned. ``ValueError`` for an unknown or closed row."""
        raise NotImplementedError(_NO_LINEAGE)

    def get_lineage(self, instance: str) -> LineageRecord | None:
        """The row of `instance`, open or closed, or ``None``."""
        raise NotImplementedError(_NO_LINEAGE)

    def query_lineage(self, *, open_only: bool = False) -> list[LineageRecord]:
        """Every child ever spawned, oldest first; ``open_only`` keeps the rows not yet closed.
        An open row is a child its parent has not reaped, not proof it lives: the runner decides that."""
        raise NotImplementedError(_NO_LINEAGE)

    def close_lineage(
        self, instance: str, *, reaped_at: datetime, exit_state: ChildExit, archive: str | None = None
    ) -> None:
        """Close the open row of `instance`, once: ``ValueError`` for an unknown or already
        closed one. `archive` names where its audit record was kept."""
        raise NotImplementedError(_NO_LINEAGE)

    @abstractmethod
    def get_revision(self, revision: str) -> RevisionRecord | None:
        """One ``bundle.revision``'s stored definition, or ``None`` if no
        cycle has ever run under it. Ungated — the same exposure as
        ``GET /definition``: author config, not observed data (ADR 0005 §8)."""

    @abstractmethod
    def close(self) -> None: ...

    def __enter__(self) -> StorageBackend:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

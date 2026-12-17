"""The shared read over stored cycles: ``list_cycles`` (summaries,
newest first) and ``cycle_detail`` (one cycle's stages, in the order
``core.loop.run_cycle`` wrote them), off a read-only ``StorageBackend`` only
— never recomputes a measure, never calls a model. Lives outside ``loom.api``
so it imports and runs with the server libraries absent (ADR 0012 §1) —
``tests/test_core_history.py`` exercises it end to end, store and all, under
that same block.

``WS /stream`` (``api/stream.py``) used to assemble its five event kinds
itself (one observation/status/audit-ledger row -> its wire shape); that
assembly now lives here (``/stream`` keeps its event shapes exactly; only
the assembly moves into the shared module), so a
historical read and a live tail can never draw the shape apart. A quiet
cycle is read back with exactly the stages it ran — an observation and a
status event, nothing more (`status_history` guarantees >= 1 row/cycle).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..audit.ledger import AuditEntry, CheckpointStage
from ..contracts.runtime import ObjectiveStatusView
from ..storage.backend import GENESIS_CURSOR, CycleCursor, CyclePage, StorageBackend
from ..storage.records import CycleRecord, MeasureSample, SkipRecord, StatusRecord, TurnRecord
from ..storage.sqlite_backend import SELECTABLE_ENVELOPE_COLUMNS

__all__ = [
    "CYCLE_COLUMN",
    "DEFAULT_SELECT",
    "CycleDetail",
    "CycleStage",
    "CycleSummary",
    "ListCyclesPage",
    "ProposalSummary",
    "audit_event",
    "cycle_detail",
    "list_cycles",
    "observation_event",
    "proposal_summaries",
    "status_event",
]

# The cycle correlator's own column on `observations`/`status_history`
# -- `/stream`'s own prior-private `_CYCLE_COLUMN`, made public
# here since it is now this module's own concern, not `api.stream`'s.
CYCLE_COLUMN = "cycle_id"

# The WS connection default when `select` is omitted ("the full closed
# envelope column set", `api/stream.py`'s own docstring) -- reuses the one
# vocabulary `query_observations` itself enforces (`SELECTABLE_ENVELOPE_COLUMNS`),
# never a restated copy. Also `cycle_detail`'s own observation `select`.
DEFAULT_SELECT = sorted(SELECTABLE_ENVELOPE_COLUMNS)

# A generous per-cycle cap on how many observation rows `cycle_detail` reads
# back for one cycle -- what one `run_cycle` turn's own `_consume` wrote,
# never the whole log (bounded by `cycle_id`, not a wholesale scan). Not a
# user-facing page size (that's `list_cycles`' own `limit`): a single cycle
# consuming more than this many envelopes in one turn is not a shape this
# reads today, and widening it costs nothing later.
_MAX_ROWS_PER_CYCLE = 10_000

# `AuditEntry.checkpoint_stage` -> the event kind it becomes. Mirrors
# `api/stream.py`'s own prior-private constants (now this module's).
MODEL_CALL_KIND = "model_call"
PROPOSAL_KIND = "proposal"
GATE_KIND = "gate"


# --- assembly: one stored row -> its wire event shape (moved from `api/stream.py`) ----


def observation_event(row: dict[str, Any]) -> dict[str, Any]:
    """One `query_observations` row -> its wire event shape: `cycle_id`
    (whatever the caller's own `select` fetched it under) surfaces as the
    uniform `"cycle"` key every event kind uses, regardless of what else the
    caller asked to see."""
    data = dict(row)
    data["cycle"] = data.pop(CYCLE_COLUMN, None)
    return data


def status_event(record: StatusRecord) -> dict[str, Any]:
    """One `StatusRecord` -> its wire event shape: `ObjectiveStatusView`'s
    own wire fields plus `"cycle"`, merged on here since
    `ObjectiveStatusView` (contracts/runtime.py) carries no `cycle_id` field
    of its own."""
    view = ObjectiveStatusView(
        objective=record.objective,
        status=record.status.value,
        lifecycle=record.lifecycle.value,
        evaluated_at=record.evaluated_at,
    )
    data = view.model_dump(mode="json")
    data["cycle"] = record.cycle_id
    return data


def turn_choices(turn: TurnRecord) -> list[dict[str, Any]]:
    """The options an agent turn offered, `{id, label}` each as `core.chat` stored them (labels resolved at
    write time); `[]` when the turn offered none, or is not an agent turn. Read by the turn route and the stream."""
    if turn.role != "agent" or turn.output is None:
        return []
    return list(turn.output.get("choices", []))


def turn_event(turn: TurnRecord) -> dict[str, Any]:
    """One turn of a conversation (`core.chat`) -> the `turn` event the stream tails: who it is in, its
    place there, who said it, what it says, the actions an agent turn proposed with their outcomes, the options
    it offered (`turn_choices`), the option a customer picked (`choice`, `None` otherwise), and a failed turn's
    `error` kind and `cause` (both `None` otherwise). The stored
    `error` is `"<kind>: <cause>"` (`storage.records.TurnRecord`), so the kind is what precedes the first colon-space."""
    kind, _, cause = turn.error.partition(": ") if turn.error is not None else (None, None, None)
    return {
        "conversation": turn.conversation_id, "seq": turn.seq, "turn_id": turn.turn_id, "role": turn.role,
        "text": turn.text, "actions": turn.actions, "choices": turn_choices(turn), "choice": turn.choice,
        "error": kind, "cause": cause,
    }


def audit_event(entry: AuditEntry, storage: StorageBackend) -> tuple[str, dict[str, Any]]:
    """One audit-ledger row -> its event kind + wire shape. The ledger's
    closed `checkpoint_stage` vocabulary (`audit/ledger.py`) partitions
    exhaustively into three kinds: `inferred` (one row per model-call
    attempt) is `model_call`; `proposed` (the model's raw
    `{method, params, rationale}` emission, DESIGN.md §6) is `proposal`;
    everything the safety pipeline then does with that proposal —
    `validated`/`approved`/`executed`/`failed`, DESIGN.md §6 stages 2-4 —
    collapses into one `gate` kind (the gate decision, singular).

    `prompt`/`answer` (ADR 0013 §8) are merged onto a `model_call` event only
    when a `ModelCallTranscript` row exists for this `entry.id` — gated by
    data, never by re-reading `bundle.audit.transcripts` here.

    Synchronous (unlike `api/stream.py`'s former `_audit_event`, which
    awaited `storage.get_transcript` off-thread itself): `StorageBackend`
    methods are already synchronous (`storage/backend.py`'s own module
    docstring — "SQLite access doesn't earn async orchestration"); a caller
    on an event loop (`api/stream.py`) wraps this whole call in
    `asyncio.to_thread` instead, the same off-thread posture, now at the
    call site rather than inside this function."""
    base: dict[str, Any] = {
        "cycle": entry.cycle_id,
        "proposal_id": entry.proposal_id,
        "timestamp": entry.timestamp,
    }
    if entry.checkpoint_stage is CheckpointStage.inferred:
        data: dict[str, Any] = {
            **base,
            "outcome": entry.outcome.value if entry.outcome is not None else None,
            "gen_ai.request.model": entry.gen_ai_request_model,
            "gen_ai.response.model": entry.gen_ai_response_model,
            "gen_ai.usage.input_tokens": entry.gen_ai_usage_input_tokens,
            "gen_ai.usage.output_tokens": entry.gen_ai_usage_output_tokens,
            "gen_ai.usage.cache_read.input_tokens": entry.gen_ai_usage_cache_read_input_tokens,
            "gen_ai.usage.cache_creation.input_tokens": entry.gen_ai_usage_cache_creation_input_tokens,
            "gen_ai.usage.reasoning.output_tokens": entry.gen_ai_usage_reasoning_output_tokens,
            "gen_ai.client.operation.duration": entry.gen_ai_client_operation_duration,
            "gen_ai.conversation.id": entry.gen_ai_conversation_id,
            "validation_result": entry.validation_result,
        }
        assert entry.id is not None  # read back from storage -- always has a real id
        transcript = storage.get_transcript(entry.id)
        if transcript is not None:
            data["prompt"] = transcript.prompt
            data["answer"] = transcript.answer
        return MODEL_CALL_KIND, data
    if entry.checkpoint_stage is CheckpointStage.proposed:
        proposal = entry.model_output or {}
        return PROPOSAL_KIND, {
            **base,
            "method": proposal.get("method"),
            "params": proposal.get("params"),
            "rationale": proposal.get("rationale"),
        }
    return GATE_KIND, {
        **base,
        "checkpoint_stage": entry.checkpoint_stage.value,
        "outcome": entry.outcome.value if entry.outcome is not None else None,
        "validation_result": entry.validation_result,
    }


# --- list_cycles: newest first, keyset-paginated summaries ---------------------------


@dataclass(frozen=True)
class ProposalSummary:
    """One proposal this cycle dispatched, reduced to what a listing needs:
    its method (read off the `proposed`-stage row's own `model_output`, gated
    exactly like that row — `None` under a `lean` audit policy or a
    `proposed` row this cycle never reached) and its latest known
    `checkpoint_stage`/`outcome` (terminal when the proposal settled this
    cycle; `validated`/`outcome=pending` when it parked at a human gate)."""

    proposal_id: str
    method: str | None
    checkpoint_stage: str
    outcome: str | None


@dataclass(frozen=True)
class CycleSummary:
    """One cycle, reduced to what a listing shows: when it
    ran, how many new observation rows it consumed, each objective's status,
    whether the model was asked, and its proposals with their outcome.

    `measures`/`margins`/`revision`/`error` come
    from this cycle's own `CycleRecord`, keyed by `cycle_id` -- `None`, all
    four together, for a cycle with no record (one that ran before cycle
    records existed, or in principle any gap): "no record", never an error.
    `error` alone would read the same as an
    ordinary successful cycle's `None` in that case, but the other three
    carry the "nothing to show" signal unambiguously.

    `truncated`: `True` exactly when
    this cycle wrote more observation rows than `_MAX_ROWS_PER_CYCLE` --
    `new_records` stays capped at that same ceiling either way (never a
    second, larger count to reconcile), but a reader now sees that the
    count is a floor, not the whole story, instead of the cap applying
    silently."""

    cycle_id: str
    timestamp: datetime
    new_records: int
    objective_status: dict[str, str]
    reasoned: bool
    proposals: list[ProposalSummary] = field(default_factory=list)
    measures: dict[str, MeasureSample] | None = None
    margins: dict[str, float | None] | None = None
    revision: str | None = None
    error: str | None = None
    truncated: bool = False


@dataclass(frozen=True)
class ListCyclesPage:
    """One page of `list_cycles`: `cycles` newest first, `next_cursor` the
    `before` to pass for the next page (``None`` once exhausted) — mirrors
    `storage.backend.CyclePage`'s own contract, one layer up."""

    cycles: list[CycleSummary]
    next_cursor: CycleCursor | None


def proposal_summaries(entries: list[AuditEntry]) -> list[ProposalSummary]:
    """`entries` (one cycle's own ledger rows, insertion order) -> one
    `ProposalSummary` per distinct `proposal_id` among the *non*-`inferred`
    rows (a model-call attempt is not a proposal) — `method` from that
    proposal's own `proposed` row (the only stage `model_output` is ever
    set on, `safety/executor.py`), `checkpoint_stage`/`outcome` from its
    latest row (insertion order, so the last one seen per id)."""
    proposed_method: dict[str, str | None] = {}
    latest: dict[str, AuditEntry] = {}
    order: list[str] = []
    for entry in entries:
        if entry.checkpoint_stage is CheckpointStage.inferred:
            continue
        if entry.proposal_id not in latest:
            order.append(entry.proposal_id)
        latest[entry.proposal_id] = entry
        if entry.checkpoint_stage is CheckpointStage.proposed:
            proposed_method[entry.proposal_id] = (entry.model_output or {}).get("method")
    return [
        ProposalSummary(
            proposal_id=pid,
            method=proposed_method.get(pid),
            checkpoint_stage=latest[pid].checkpoint_stage.value,
            outcome=latest[pid].outcome.value if latest[pid].outcome is not None else None,
        )
        for pid in order
    ]


def _cycle_record_margins(record: CycleRecord) -> dict[str, float | None]:
    """`{objective: margin}` off a `CycleRecord`'s own `objectives` map --
    `status` is already carried separately (`CycleSummary.objective_status`,
    from `status_history`), so only the margin half joins here."""
    return {label: outcome.margin for label, outcome in record.objectives.items()}


def _cycle_record_for(storage: StorageBackend, cycle_id: str) -> CycleRecord | None:
    """This cycle's own `write_cycle_record` row, or `None` (a cycle with no
    record reads as no record, never as an error) -- a cycle that ran before
    cycle records existed, or any other gap, has none. At most one row per
    `cycle_id` by construction (the id
    `run_cycle` mints is unique per turn), so the first match is the only
    one."""
    records = storage.query_cycle_records(cycle_id=cycle_id)
    return records[0] if records else None


def _cycle_observations(
    storage: StorageBackend, cycle_id: str, select: list[str]
) -> tuple[list[dict[str, Any]], bool]:
    """This cycle's own observation rows, capped at `_MAX_ROWS_PER_CYCLE`,
    plus whether it actually wrote more than that (the cap never applies
    silently). Asks the backend for one
    row past the cap (`limit=_MAX_ROWS_PER_CYCLE + 1`) rather than a second,
    separate count query -- a cycle that wrote exactly the cap has nothing
    past it to peek, so ``len(rows) > _MAX_ROWS_PER_CYCLE`` is `False` right
    at the boundary; one past it, `True`. The peeked row itself is never
    returned to a caller."""
    page = storage.query_observations(
        select=select, cycle_id=cycle_id, after=GENESIS_CURSOR, limit=_MAX_ROWS_PER_CYCLE + 1
    )
    truncated = len(page.rows) > _MAX_ROWS_PER_CYCLE
    return page.rows[:_MAX_ROWS_PER_CYCLE], truncated


def _summarize_cycle(storage: StorageBackend, cycle_id: str, timestamp: datetime) -> CycleSummary:
    status_rows = storage.query_status_history(cycle_id=cycle_id)
    observation_rows, truncated = _cycle_observations(storage, cycle_id, ["id"])
    audit_entries = storage.query_audit(cycle_id=cycle_id)
    reasoned = any(e.checkpoint_stage is CheckpointStage.inferred for e in audit_entries)
    record = _cycle_record_for(storage, cycle_id)
    return CycleSummary(
        cycle_id=cycle_id,
        timestamp=timestamp,
        new_records=len(observation_rows),
        objective_status={r.objective: r.status.value for r in status_rows},
        reasoned=reasoned,
        proposals=proposal_summaries(audit_entries),
        measures=record.measures if record is not None else None,
        margins=_cycle_record_margins(record) if record is not None else None,
        revision=record.revision if record is not None else None,
        error=record.error if record is not None else None,
        truncated=truncated,
    )


def list_cycles(storage: StorageBackend, *, before: CycleCursor | None = None, limit: int) -> ListCyclesPage:
    """Cycles newest first, keyset-paginated (never
    offset) — `storage.query_cycles` names which cycles and their order;
    this function fills in each one's summary. A page of `limit` cycles costs
    `limit` additional backend round trips (status/observations/audit, each
    narrowed to one `cycle_id`) — bounded by the page size a caller asks for,
    never the whole store."""
    page: CyclePage = storage.query_cycles(before=before, limit=limit)
    cycles = [_summarize_cycle(storage, cycle_id, ts) for cycle_id, ts in page.cycles]
    return ListCyclesPage(cycles=cycles, next_cursor=page.next_cursor)


# --- cycle_detail: one cycle's stages, in the order they ran -------------------------


@dataclass(frozen=True)
class CycleStage:
    """One event within a cycle's own history: the same `kind`/`data` shape
    `WS /stream` emits live, read back after the fact."""

    kind: str
    data: dict[str, Any]


@dataclass(frozen=True)
class CycleDetail:
    """One cycle's full stage history, in the order `core.loop.run_cycle`
    itself writes them: every observation it consumed (oldest first), then
    every objective's status this cycle evaluated, then — only when it
    reasoned — each `inferred`/`proposed`/`validated`/`approved`/`executed`/
    `failed` ledger row, in insertion (ledger `id`) order. A quiet cycle's
    `stages` holds only its observation(s) and status row(s).

    `measures`/`margins`/`revision`/`error`:
    see `CycleSummary`'s own docstring -- same fields, same "no record ->
    all four `None`" convention.

    `truncated`: see `CycleSummary`'s own docstring -- `True`
    exactly when this cycle's observation rows exceed `_MAX_ROWS_PER_CYCLE`;
    `stages` then holds that same ceiling's worth of `"observation"` stages,
    never more.

    `skips`: what this cycle skipped instead of storing, one
    `SkipRecord` per adapter and undeclared stream (count + first-seen record
    id) -- empty for a cycle that skipped nothing, and so for every adapter that
    declares no `streams`."""

    cycle_id: str
    stages: list[CycleStage]
    measures: dict[str, MeasureSample] | None = None
    margins: dict[str, float | None] | None = None
    revision: str | None = None
    error: str | None = None
    truncated: bool = False
    skips: list[SkipRecord] = field(default_factory=list)


def cycle_detail(storage: StorageBackend, cycle_id: str) -> CycleDetail | None:
    """``None`` when `cycle_id` never wrote a `status_history` row — every
    cycle that ran one does (module docstring), so this is the one
    not-found signal a caller (`GET /cycles/{id}`) maps to 404."""
    status_rows = storage.query_status_history(cycle_id=cycle_id)
    if not status_rows:
        return None
    observation_rows, truncated = _cycle_observations(storage, cycle_id, DEFAULT_SELECT)
    audit_entries = storage.query_audit(cycle_id=cycle_id)

    stages = [CycleStage("observation", observation_event(row)) for row in observation_rows]
    stages.extend(CycleStage("status", status_event(r)) for r in status_rows)
    for entry in audit_entries:
        kind, data = audit_event(entry, storage)
        stages.append(CycleStage(kind, data))
    record = _cycle_record_for(storage, cycle_id)
    return CycleDetail(
        cycle_id=cycle_id,
        stages=stages,
        measures=record.measures if record is not None else None,
        margins=_cycle_record_margins(record) if record is not None else None,
        revision=record.revision if record is not None else None,
        error=record.error if record is not None else None,
        truncated=truncated,
        skips=storage.query_skips(cycle_id),
    )

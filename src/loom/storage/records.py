"""Small persisted record shapes that round-trip through the storage layer but
aren't part of the bundle *contract* (`contracts/bundle.py`) — they're runtime state,
not config. `Envelope` (`contracts/envelope.py`) and the audit ledger's `AuditEntry`
(`audit/ledger.py`) already have homes; this module doesn't restate them.

`LimitTripRecord`/`DeliveryRecord` are two more: a durable row for a
tripped `limits` breaker check, and one channel's durable delivery outcome for a
persisted notification (ADR 0010 §1).
Both own `cycle_id` directly (unlike `Notification`'s own write-method kwarg) since
nothing outside storage/safety names either shape. `LimitsCap` lives here rather
than in `safety/limits.py` so that module can import it without storage ever
importing safety (same convention `ObjectiveStatus` already sets: defined here,
consumed by `safety/evaluator.py`).

See DESIGN.md §7 (state), §8 (audit/stats), §12 (status is stored, single-source).
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator

from ..contracts.bundle import NotificationTransport, Severity
from ..util.time import now_utc, require_utc


class ObjectiveStatus(str, Enum):
    """Per-cycle evaluation outcome for one objective (DESIGN.md §5)."""

    passed = "pass"
    failed = "fail"
    no_data = "no_data"


class ObjectiveLifecycle(str, Enum):
    """Where an objective sits in the invariant/terminal lifecycle (`bundle.Objective`)."""

    active = "active"
    met = "met"
    expired = "expired"
    served = "served"


class TerminalState(BaseModel):
    """What the engine keeps to resolve one terminal objective (DESIGN.md §5): the
    `condition` its clock is pinned to, the pinned absolute `deadline_at`, the run of
    passing evaluations so far (`streak_since`, `streak_count`) and the bundle
    `resolved_revision` a met or expired objective was resolved under, which only a
    different revision re-arms. Engine bookkeeping beside the status row, not part of
    the per-cycle history (`status_history` carries lifecycle, not pins)."""

    condition: str
    deadline_at: datetime | None = None
    streak_since: datetime | None = None
    streak_count: int = Field(default=0, ge=0)
    resolved_revision: str | None = None

    @field_validator("deadline_at", "streak_since")
    @classmethod
    def _require_utc(cls, dt: datetime | None) -> datetime | None:
        return require_utc(dt)


class StatusRecord(BaseModel):
    """One row of the status table — what the loop last concluded for one objective.
    Single stored source the Agent API later reads verbatim (DESIGN.md §12); the
    engine overwrites this row every cycle it evaluates that objective (upsert, not
    append — the observation log and audit ledger are the append-only history, this
    is the current-state projection). `terminal` is the engine's bookkeeping for a
    terminal objective and `None` for an invariant one; it is written in the same
    transaction as the row.
    """

    objective: str
    status: ObjectiveStatus
    lifecycle: ObjectiveLifecycle = ObjectiveLifecycle.active
    evaluated_at: datetime
    activated_at: datetime | None = None
    updated_at: datetime = Field(default_factory=now_utc)
    terminal: TerminalState | None = None
    cycle_id: str | None = Field(
        default=None,
        description=(
            "The run_cycle turn that last wrote this row (ungated "
            "unlike audit's context_ref); null on a pre-existing/migrated row."
        ),
    )

    @field_validator("evaluated_at", "activated_at", "updated_at")
    @classmethod
    def _require_utc(cls, dt: datetime | None) -> datetime | None:
        return require_utc(dt)


class StatsFidelity(str, Enum):
    """Which representation a sampled vector came from — `proxy` (embed the
    validated output text) or `faithful` (the reasoning model's own hidden state).
    See ADR 0006 — proxy ships with `LocalEmbedder` (`inference/embeddings.py`),
    faithful is deferred (not yet built)."""

    proxy = "proxy"
    faithful = "faithful"


class StatsRow(BaseModel):
    """One append-only sample of the representation-statistics cloud
    (`observability.stats`). Forward-only, never rolled up — the opposite retention
    policy from the observation log (`contracts.bundle.RetentionSpec` does not apply
    here; ADR 0006 §1 names stats one of the two classes that never compact). `vector`
    is the raw float32 sample (never quantized — ADR 0006);
    `running_mean`/`running_m2` are Welford's online sufficient statistics for the
    `(fidelity, goal_present, objective_status)` group this row belongs to, so a
    cheap running mean/variance is available without replaying the whole history —
    the raw vector is still kept for anything that needs the full sample
    (covariance, whitening, isotropy/Gaussianity/R² — the offline analysis script,
    ADR 0006). `goal_present` (the experimental manipulation) and `objective_status`
    (the measured outcome, reusing `ObjectiveStatus`) are two independent columns —
    ADR 0006 — because a single enum let the goal-off arm's outcome go unrecorded
    and had no slot for `no_data`.
    """

    id: int | None = None
    timestamp: datetime
    fidelity: StatsFidelity
    goal_present: bool
    objective_status: ObjectiveStatus
    model: str | None = Field(
        default=None, description="Which embedder/reasoning model produced this vector."
    )
    context_ref: str | None = Field(
        default=None, description="Optional pointer correlating this sample to a cycle/proposal."
    )
    cycle_id: str | None = Field(
        default=None,
        description="The run_cycle turn that wrote this row, ungated unlike context_ref.",
    )
    vector: list[float]
    l2_norm: float
    running_count: int
    running_mean: list[float]
    running_m2: list[float]

    @field_validator("timestamp")
    @classmethod
    def _require_utc(cls, dt: datetime) -> datetime:
        # `timestamp` is required (never None); require_utc's Optional-in/out
        # signature is shared with StatusRecord's optional fields above.
        return require_utc(dt)  # type: ignore[return-value]


class LimitsCap(str, Enum):
    """Which configured `Limits` cap tripped the breaker (ADR 0007: a closed
    vocabulary, never a free string) — mirrored 1:1 by
    `safety.limits.LimitsDecision.cap`. Exactly the two `Limits` fields
    (`contracts/bundle.py`) that can trip the breaker today; a third cap
    (e.g. a future `max_cost`) would grow this enum, never a new bool."""

    max_calls = "max_calls"
    max_tokens = "max_tokens"


class LimitTripRecord(BaseModel):
    """One durable row for a tripped `limits` breaker check —
    until now only printed by the CLI's own `_report` (`core/__main__.py`),
    never recorded. `cap` names which configured cap reached its ceiling;
    `window` is `Limits.window` as of the trip (a bundle revision can change
    it between cycles, so the row states its own value rather than
    re-deriving it from a possibly-since-changed bundle). Append-only, never
    rolled up — a member of ADR 0005 §2's append-only class."""

    id: int | None = None
    timestamp: datetime
    cap: LimitsCap
    window: str
    reason: str
    cycle_id: str | None = Field(
        default=None,
        description="The run_cycle turn whose breaker check tripped, ungated.",
    )

    @field_validator("timestamp")
    @classmethod
    def _require_utc(cls, dt: datetime) -> datetime:
        return require_utc(dt)  # type: ignore[return-value]


class NotificationRow(BaseModel):
    """One persisted `notifications` row as a reader sees it: the id a client's cursor
    keeps, the rule, severity, text, time, the cycle that fired it, and whether a
    `max_per_day` cap held it back (`suppressed`, ADR 0010 §1). Storage-owned, not the
    contract `Notification`: a read needs the id and the flag, which that shape lacks."""

    id: int
    rule: str
    severity: Severity
    text: str
    ts: datetime
    cycle_id: str | None = None
    suppressed: bool = False


class DeliveryRecord(BaseModel):
    """One channel's durable delivery outcome for one persisted notification
    row (ADR 0010 §1: each channel's delivery outcome is recorded durably —
    this is that record).
    `notification_id` is the `notifications.id` that `write_notification`
    returned for the row this delivery belongs to — a rule fires at most once
    per cycle (`safety.notify.evaluate_notifications` iterates rule labels),
    so that id unambiguously keys every delivery this cycle made for it.
    Mirrors `safety.deliver.ChannelDeliveryResult` field-for-field (`rule`
    excepted — the notification row it's keyed to already carries that),
    plus `ts`/`cycle_id`, neither of which the in-memory dataclass needs."""

    id: int | None = None
    notification_id: int
    channel: str
    transport: NotificationTransport
    ok: bool
    error: str | None = None
    ts: datetime
    cycle_id: str | None = Field(
        default=None,
        description="The run_cycle turn that attempted this delivery, ungated.",
    )

    @field_validator("ts")
    @classmethod
    def _require_utc(cls, dt: datetime) -> datetime:
        return require_utc(dt)  # type: ignore[return-value]


class MeasureSample(BaseModel):
    """One measure's value as persisted on a `CycleRecord`.
    Mirrors `api.reports.ReportValue`'s wire shape — `no_data` the sole
    sentinel discriminant, `value` meaningless (and left `None`) whenever it
    is set (CLAUDE.md "no second sources of truth": the same convention, not
    reinvented) — rather than persisting `safety.measures.NO_DATA`'s own
    identity, which storage must not import at runtime (`storage/backend.py`
    module docstring: "storage never imports safety at import time"). The
    translation from a live `MeasureValue` (which may *be* that sentinel) to
    this shape happens in `core.loop.run_cycle`, the one caller that already
    imports both sides."""

    no_data: bool = False
    value: bool | int | float | str | dict[str, Any] | None = None


class ObjectiveOutcome(BaseModel):
    """One objective's per-cycle outcome on a `CycleRecord`:
    its `ObjectiveStatus` plus the margin to its threshold. `margin` is
    `threshold - value` when `condition` is
    exactly one `m.<name> OP literal` comparison (`OP` one of `<`,`<=`,`>`,
    `>=`) — `storage.margin.compute_margin` — and `None` for every other
    condition shape, including one whose `status` is `no_data` (nothing
    concrete to compare)."""

    status: ObjectiveStatus
    margin: float | None = None


class RevisionRecord(BaseModel):
    """One `bundle.revision`'s definition, stored once however many cycles
    run under it — `revision` is the content hash
    `Bundle._validate_and_derive` already computes (`contracts/bundle.py`).
    `definition` is the redacted view `core.definition.definition_view`
    builds, the same one `GET /definition` serves — never a wholesale
    `bundle.model_dump()`, so a declared
    `secret_ref` can never reach this table (ADR 0005 §8). Storage stores it
    verbatim; it never builds the view itself."""

    revision: str
    definition: dict[str, Any]
    recorded_at: datetime

    @field_validator("recorded_at")
    @classmethod
    def _require_utc(cls, dt: datetime) -> datetime:
        return require_utc(dt)  # type: ignore[return-value]


class SkipRecord(BaseModel):
    """What one cycle skipped for one `(adapter, stream)` it never declared
    (ADR 0005 §6): the count and the first-seen record's id -- sufficient
    statistics, not a row per record. `first_record_id` is a hint for finding
    one example (a tap's record has no declared identity yet, so it is the
    content hash the default `content` identity strategy would have given it),
    and `stream` is `''` when the record named no stream at all. The same shape
    is `run_cycle`'s in-memory tally and what `write_cycle_record` stores
    (`cycle_skips`, ADR 0005 §6), keyed by the cycle it is written under."""

    adapter: str
    stream: str
    count: int = Field(ge=1)
    first_record_id: str


class CycleRecord(BaseModel):
    """One row per `run_cycle` turn (ADR 0005 §5): what it saw (`measures`)
    and what it ran under (`revision`) — `status_history` already carries
    each objective's status alone; this is the numbers a host
    needs beside it ("733.52 of 1,000", not only pass/fail) plus the
    objective's margin and the bundle revision that produced them, none of
    which any existing row carries and none of which is recomputable later
    (measure values are computed in memory and discarded — ADR 0004 doesn't
    preserve them, only sufficient statistics for *recomputing* a measure,
    never a cycle's own observed value). `objectives` replaces a per-cycle
    `status_history` join for this purpose: one row holds everything a host
    needs for that cycle, not a scatter across tables.

    `error` is set only when the cycle
    that produced this row went on to raise after its measures/objectives
    were already final — a `TransportError` mid-reasoning is the case a
    host hits first. The record still gets written (`core.loop.run_cycle`'s
    `finally`) and the exception still propagates unchanged; `error` is the
    one place that fact survives past the raise. `None` on an ordinary
    cycle. A cycle that raises *before* this row's inputs exist (before
    measures are computed) leaves no row at all — nothing to attach the
    error to yet."""

    id: int | None = None
    cycle_id: str
    started_at: datetime
    ended_at: datetime
    revision: str
    measures: dict[str, MeasureSample]
    objectives: dict[str, ObjectiveOutcome]
    error: str | None = None

    @field_validator("started_at", "ended_at")
    @classmethod
    def _require_utc(cls, dt: datetime) -> datetime:
        return require_utc(dt)  # type: ignore[return-value]


class ChildExit(str, Enum):
    """How a child's lineage row came to close (ADR 0007: a closed vocabulary)."""

    ttl = "ttl"  # its time-to-live ran out
    parent_exit = "parent_exit"  # its parent's cycle ended and its policy is `reap`
    orphaned = "orphaned"  # a parent cycle ended without reaping it (a crash): reaped at the next start
    exited = "exited"  # found gone: it ended on its own
    stopped = "stopped"  # reaped on request


class LineageRecord(BaseModel):
    """One child a parent spawned (DESIGN.md §5, `core.children`): identity is the
    `alias` the parent's restrictions attach to plus the per-spawn `instance` its history
    attaches to. `revision` is the child's own `Bundle.revision` and `composed_revision`
    the one it ran under (the parent's restrictions applied). `handle` is the runner's
    opaque handle and `api` the child's Agent API address. A row is open until `reaped_at`
    and `exit_state` are set together; whether an open row's child still lives is asked
    of the runner, never read from here."""

    id: int | None = None
    alias: str
    instance: str
    bundle: str
    revision: str
    composed_revision: str
    handle: str
    api: str | None = None
    store: str | None = None
    depth_remaining: int = Field(ge=0)
    spawned_at: datetime
    reaped_at: datetime | None = None
    exit_state: ChildExit | None = None
    archive: str | None = None

    @field_validator("spawned_at", "reaped_at")
    @classmethod
    def _require_utc(cls, dt: datetime | None) -> datetime | None:
        return require_utc(dt)

    @model_validator(mode="after")
    def _closed_together(self) -> LineageRecord:
        if (self.reaped_at is None) != (self.exit_state is None):
            raise ValueError("reaped_at and exit_state are set together, or neither is")
        return self


class CycleCommandRecord(BaseModel):
    """A keyed run-now command (`core.commands`) and how it ended: the cycle it
    ran under, and `finished_at`/`error`. `finished_at` is `None` while the
    cycle runs, and for good when the process died before ending it; `error` is
    set only with `finished_at` (the table's CHECK), the failure text a cycle
    leaves no record to carry when it raised before measuring. `error_kind`,
    `error_type` and `summary` are the command's own words for it (the closed
    kind, the exception class, the result's JSON), `None` on a row written before
    the store kept them; deleted 30 days after `started_at` (ADR 0005 §2)."""

    key: str
    cycle_id: str
    started_at: datetime
    finished_at: datetime | None = None
    error: str | None = None
    error_kind: str | None = None
    error_type: str | None = None
    summary: dict[str, Any] | None = None

    @field_validator("started_at", "finished_at")
    @classmethod
    def _require_utc(cls, dt: datetime | None) -> datetime | None:
        return require_utc(dt)


class TurnRecord(BaseModel):
    """One turn of a conversation (`core.chat`), in the order the conversation holds it: `seq`
    counts from 1 per conversation and is assigned by the store inside the append's own transaction.
    `role` is `customer`, `agent`, `event` or `operator` (a human who took the conversation over). `text` is what the turn says (an agent turn's reply,
    or its whole validated output as JSON when the output carries no reply); `output` and `actions`
    are the agent turn's validated output and its proposals, `None` otherwise; `error` is set on an agent
    turn that gave no reply, as `"<kind>: <cause>"`: the closed kind of a failed turn (`core.commands.ErrorKind`),
    then the cause `core.loop.failure_text` states. `choice` is set on a customer turn that picked an option the
    conversation offered: `{id, label}`, the label as the offering turn stored it (`text` is that label too)."""

    conversation_id: str
    seq: int
    turn_id: str
    role: str
    text: str
    output: dict[str, Any] | None = None
    actions: list[dict[str, Any]] | None = None
    error: str | None = None
    choice: dict[str, Any] | None = None
    ts: datetime


CONVERSATION_STATES = ("agent", "waiting", "operator")


class ConversationState(BaseModel):
    """Who holds a conversation (`core.chat`): `state` is `agent`, `waiting` or `operator`, and
    `operator` the caller id holding a takeover (else `None`); `closed_at` and `deleted_at` say it ended."""

    state: str
    operator: str | None = None
    closed_at: datetime | None = None
    deleted_at: datetime | None = None

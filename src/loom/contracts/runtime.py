"""Runtime contracts — shapes a *running* loop cycle produces, not what a
bundle declares (contrast `bundle.py`, the config seam). New, additive module;
`bundle.py`/`action.py`/`envelope.py` stay untouched.

Two shapes, both DESIGN.md §12's: the `/status` payload (`AgentStatus` —
lifecycle + per-objective status + liveness) and the delivery-agnostic
notification object (`Notification` — `{rule, severity, text, ts, context}`,
no channel/destination). `core/loop.py` is the one producer; the Agent API
is the intended future reader of both, from stored state.

`ObjectiveStatusValue`/`ObjectiveLifecycleValue` are `Literal` string unions,
not `storage.records.ObjectiveStatus`/`ObjectiveLifecycle`: nothing else in
`contracts/` depends on `storage`/`safety`, and this module keeps that rather
than invert the dependency — the literals share the same wire vocabulary
those enums already serialize to.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .bundle import Severity

ObjectiveStatusValue = Literal["pass", "fail", "no_data"]
ObjectiveLifecycleValue = Literal["active", "met", "expired", "served"]


class ObjectiveStatusView(BaseModel):
    """One objective's per-cycle outcome — the `/status` payload's per-objective
    row. Same fields as `storage.records.StatusRecord` (the stored row this is
    projected from), restated as the wire shape — see module docstring for why
    this module doesn't import that type directly."""

    model_config = ConfigDict(extra="forbid")

    objective: str
    status: ObjectiveStatusValue
    lifecycle: ObjectiveLifecycleValue = "active"
    evaluated_at: datetime


class Liveness(BaseModel):
    """DESIGN.md §12's liveness triple: `last_signal_at`/`last_cycle_at`/`idle`.

    `last_signal_at`/`idle` are this **cycle's local view** (the most recent
    observation *this* cycle's `consume` step actually saw) — a durable,
    cross-restart view over the whole observation log/notification history is
    the Agent API's job, not the loop's. Flagged for review at commit
    point, per the governor's scope ruling.
    """

    model_config = ConfigDict(extra="forbid")

    last_signal_at: datetime | None = None
    last_cycle_at: datetime | None = None
    idle: bool


class AgentStatus(BaseModel):
    """The `/status` payload DESIGN.md §12 names: lifecycle + per-objective
    status + liveness, read off the same stored state the loop last wrote —
    "the agent and the API can never disagree about whether a goal is met"
    (DESIGN.md §12)."""

    model_config = ConfigDict(extra="forbid")

    name: str
    revision: str
    objectives: list[ObjectiveStatusView]
    liveness: Liveness


class Notification(BaseModel):
    """The delivery-agnostic notification object DESIGN.md §12 and
    `Bundle.notifications` define: `{rule, severity, text, ts, context}` — no
    channel/destination (email/SMS/webhook have none).

    Mirrors `safety.notify.FiredNotification` (the pure evaluator's in-memory
    result) as the typed, JSON-Schema-able contract shape — the same
    contract/non-contract split `ActionProposal` already has with
    `safety.gate.GateDecision`/`safety.executor.ExecutionResult`.
    """

    model_config = ConfigDict(extra="forbid")

    rule: str
    severity: Severity
    text: str
    ts: datetime
    context: dict[str, Any] = Field(default_factory=dict)


__all__ = [
    "AgentStatus",
    "Liveness",
    "Notification",
    "ObjectiveLifecycleValue",
    "ObjectiveStatusValue",
    "ObjectiveStatusView",
]

"""The bundle's redacted shape — ``definition_view`` (a
viewer needs to show what an agent *is* before what it *does*). Objectives,
measures, sources, capabilities, inference provider/model.

Lives outside ``loom.api`` so it imports with the server libraries absent
(ADR 0012, like ``core/history.py``): ``api/definition.py`` mounts
``build_router`` over this view, and ``core/loop.py`` builds the same view
for storage's revision definition (storage never calls
``bundle.model_dump()``) — one builder, so a
``bundle_revisions`` row and ``GET /definition`` are always identical.

Never a wholesale ``bundle.model_dump()``: every view copies its fields
explicitly, never reading ``secret_ref`` off the source model (mirrors
``reports.py``/``signals.py``'s "dedicated View, never the contract model
verbatim" convention).
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ..contracts.action import ApprovalMode, RiskTier
from ..contracts.adapter import AdapterConfig, AuthType, Transport, TriggerMode
from ..contracts.bundle import Aggregation, Bundle, Period, Severity
from ..contracts.duration import Duration

__all__ = ["BundleDefinitionView", "NotificationView", "definition_view", "fetch_transport"]


class ObjectiveView(BaseModel):
    """One resolved objective (``Bundle.goal.resolved()`` — the same
    shorthand-normalizing view the engine itself reasons over, never a
    re-derivation of it here)."""

    model_config = ConfigDict(extra="forbid")

    condition: str
    terminal: bool
    deadline: Duration | None = None


class MeasureView(BaseModel):
    """One ``MeasureSpec`` verbatim — it carries no secret of any kind, so
    every field copies straight across."""

    model_config = ConfigDict(extra="forbid")

    aggregation: Aggregation
    field: str | None = None
    filter: str | None = None
    of: str | None = None
    window: Duration | None = None
    period: Period | None = None
    offset: Duration | None = None
    group_by: str | list[str] | None = None
    max_groups: int
    default: float | None = None


class DataSourceView(BaseModel):
    """One adapter, identity + auth *method* only. Deliberately never
    ``AuthSpec.secret_ref`` (adapter.py: "a Vault pointer; credentials are
    never inlined in a bundle") — the pointer string is itself sensitive
    (it names a vault path), so it stays server-side even though it is not
    the credential itself."""

    model_config = ConfigDict(extra="forbid")

    name: str
    transport: Transport | None  # `None`: a push adapter fetches nothing (`fetch_transport`)
    auth_type: AuthType


class CapabilityView(BaseModel):
    """One declared capability: enough for a client to both choose the
    method and format its params (``params_schema``), and to see its safety
    posture (``risk``/``approval``/``condition``) before ever proposing it.
    Never ``handler`` (an internal 'pkg.module:func' binding, meaningless
    off-process) or ``secret_ref``/``reference`` (the former a vault
    pointer, always ``None`` today per ``Capability``'s own docstring —
    refused at load — but never surfaced regardless). ``workspace``
    is only the flag: the folder is Loom's to pick and never shown (ADR 0008 §1)."""

    model_config = ConfigDict(extra="forbid")

    method: str
    risk: RiskTier
    approval: ApprovalMode
    params_schema: dict[str, Any]
    returns: dict[str, Any] | None = None
    condition: str | None = None
    workspace: bool = False


class NotificationView(BaseModel):
    """One notification rule's condition and the bounds on it: ``cooldown`` and
    ``max_per_day`` as the bundle spells them, ``None`` when unset. ``channels``,
    ``message`` and the rule's output reads stay server-side (a delivery detail)."""

    model_config = ConfigDict(extra="forbid")

    name: str
    when: str
    severity: Severity
    cooldown: Duration | None = None
    max_per_day: int | None = None


class ChoiceOptionView(BaseModel):
    """One declared chat option: its id (what the model answers with), the label a client shows, and what a pick runs."""

    model_config = ConfigDict(extra="forbid")

    id: str
    label: str
    capability: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    expires_after: Duration | None = None


class ChoicesView(BaseModel):
    """A chat bundle's declared options and the most one turn may choose (`Bundle.choices`)."""

    model_config = ConfigDict(extra="forbid")

    max_per_turn: int
    options: list[ChoiceOptionView]


class InferenceView(BaseModel):
    """Provider + model only (DESIGN.md §12: inference
    provider and model). No secret to redact here — the API key is never a
    `Bundle` field at all; it is resolved from an env var / explicit kwarg
    at call time (`inference/transport.py`), outside this contract.

    `model` mirrors `InferenceConfig.model`'s own optionality verbatim --
    `provider: host` legitimately omits it (ADR 0012 §4, "the host supplies
    the model"), so a non-optional `str` here
    crashed every host-transport cycle the moment this view left the
    `GET /definition`-only path it was written for."""

    model_config = ConfigDict(extra="forbid")

    provider: str
    model: str | None = None


class BundleDefinitionView(BaseModel):
    """The whole redacted definition `GET /definition` returns, and the
    exact payload `write_cycle_record` persists into `bundle_revisions`
    — one shape, two readers."""

    model_config = ConfigDict(extra="forbid")

    name: str
    revision: str
    objectives: dict[str, ObjectiveView]
    measures: dict[str, MeasureView]
    timezone: str | None = None
    sources: list[DataSourceView]
    capabilities: list[CapabilityView]
    inference: InferenceView
    # Defaults to none so a `bundle_revisions` row stored before this field
    # existed still validates: the stored revision is this same view.
    notifications: list[NotificationView] = Field(default_factory=list)
    # Same reasoning: a stored row from before chat choices existed reads as none declared.
    choices: ChoicesView | None = None


def fetch_transport(adapter: AdapterConfig) -> Transport | None:
    """How `adapter` is fetched, or `None` when nothing is: a `trigger: push` adapter
    sets no transport (its records are handed in), so the default it carries is no answer."""
    return None if adapter.trigger.mode is TriggerMode.push else adapter.transport


def definition_view(bundle: Bundle) -> BundleDefinitionView:
    """`bundle` -> the redacted client-facing view. Field-by-field, never a
    dump of the whole model (module docstring) -- this function is the one
    place secret_ref must never be typed."""
    return BundleDefinitionView(
        name=bundle.name,
        revision=bundle.revision,
        objectives={
            label: ObjectiveView(condition=o.condition, terminal=o.terminal, deadline=o.deadline)
            for label, o in (bundle.goal.resolved() if bundle.goal is not None else {}).items()
        },
        measures={
            name: MeasureView(
                aggregation=m.aggregation,
                field=m.field,
                filter=m.filter,
                of=m.of,
                window=m.window,
                period=m.period,
                offset=m.offset,
                group_by=m.group_by,
                max_groups=m.max_groups,
                default=m.default,
            )
            for name, m in bundle.measures.items()
        },
        timezone=bundle.timezone,
        sources=[
            DataSourceView(name=a.name, transport=fetch_transport(a), auth_type=a.auth.type)
            for a in bundle.adapters
        ],
        capabilities=[
            CapabilityView(
                method=c.method,
                risk=c.risk,
                approval=c.approval,
                params_schema=c.params_schema,
                returns=c.returns,
                condition=c.condition,
                workspace=c.workspace,
            )
            for c in bundle.capabilities
        ],
        inference=InferenceView(provider=bundle.inference.provider, model=bundle.inference.model),
        choices=(
            ChoicesView(
                max_per_turn=bundle.choices.max_per_turn,
                options=[
                    ChoiceOptionView(
                        id=o.id, label=o.label, capability=o.capability, params=o.params, expires_after=o.expires_after
                    )
                    for o in bundle.choices.options
                ],
            )
            if bundle.choices is not None
            else None
        ),
        notifications=[
            NotificationView(
                name=name,
                when=rule.when,
                severity=rule.severity,
                cooldown=rule.cooldown,
                max_per_day=rule.max_per_day,
            )
            for name, rule in bundle.notifications.items()
        ],
    )

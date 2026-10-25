"""Action proposal and its classification.

The output of reasoning and the input to the safety pipeline
(propose -> validate -> approve -> execute). The model emits an ActionProposal
under a constrained/validated schema; it never executes anything itself.

See DESIGN.md §6.
"""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class RiskTier(str, Enum):
    """A capability's load-time classification (ADR 0003 §1): its one effect is the
    approval floor `dangerous` sets; nothing reads it at runtime."""

    read_only = "read_only"  # a label only: loads and runs exactly like `mutating`
    mutating = "mutating"  # a label only: loads and runs exactly like `read_only`
    dangerous = "dangerous"  # may only be `human`- or `deny`-approved; `auto` and `parent` are refused at load


class ApprovalMode(str, Enum):
    """What a capability requires before the executor may run its action.

    The floor is declared per capability (`Capability.approval`); `risk` has
    no runtime reader beyond load, where `dangerous` bars `auto`/`parent`.

    Ordered `auto < parent < human < deny` (declaration order = rank; decided
    2026-07-25). `parent` sits between `auto` and `human`: the
    supervising agent signs off — itself a validated action through the
    parent's own registry, so it is never a rubber stamp — and on a root
    bundle (no parent to ask) it escalates to the human owner. `human` stays
    never satisfiable by an agent. Engine-side routing of `parent` (lineage,
    escalation) is runtime work, not yet built.
    """

    auto = "auto"  # the executor runs it with no one asked
    parent = "parent"  # parks the proposal like `human`: any caller of approve releases it; no parent routing exists yet
    human = "human"  # parks the proposal until a caller approves or rejects it through the release door
    deny = "deny"  # refused: the proposal is rejected and the handler never runs


class ApprovalStatus(str, Enum):
    pending = "pending"
    approved = "approved"
    rejected = "rejected"
    executed = "executed"
    failed = "failed"


class ActionProposal(BaseModel):
    """What the model proposes. `method` must exist in the bundle's registry. A capability
    `condition` reads it as `action` (`action.method`, `.params`, `.rationale`)."""

    method: str = Field(description="Capability name; validated against the registry.")
    params: dict[str, Any] = Field(default_factory=dict)
    rationale: str = Field(description="Why the model is proposing this action.")


class PrincipalKind(str, Enum):
    """Who/what is acting, as a condition reads `actor.kind`. A human is one kind — richer
    human identity (name/prefs/workspace) is out of Loom's scope and lives in a consumer
    app above it. Loom's own entry points build two kinds, `system` and `service`; the
    rest are values a host application or a release request may carry
    (`_ACTOR_FIELDS` in `contracts/bundle.py` is read off `Principal` itself).
    """

    human = "human"  # a person; no Loom entry point builds it, a release request may name it
    service = "service"  # a cycle the Agent API starts (id `api`)
    adapter = "adapter"  # no Loom entry point builds it: no adapter-triggered cycle exists yet (ADR 0003 §3)
    schedule = "schedule"  # no Loom entry point builds it: the CLI heartbeat is `system`
    system = "system"  # the heartbeat: the CLI cycle launchd runs (id `cli-<8 hex>`)
    agent = "agent"  # no Loom entry point builds it: a child answers through the child API as `service`


class Principal(BaseModel):
    """Who/what triggered this cycle — engine-supplied, never model-sourced (unlike
    `ActionProposal`, which the model itself proposes). Bound into the policy-gate CEL as
    the reserved `actor.*` namespace, in the capability-`condition` context only (there is
    no actor in objectives/notifications). Gating on `action.params.<identity>` instead is
    an anti-pattern: that field is model-self-reported, not authenticated. See ADR 0003.
    """

    id: str = Field(
        description="Stable identifier of the actor: `cli-<8 hex>` for a CLI or launchd "
        "cycle, `api` for a cycle the Agent API starts; a release request carries whatever "
        "id its caller gives."
    )
    kind: PrincipalKind = Field(
        description="Who or what is acting; Loom's own entry points supply `system` (the CLI "
        "heartbeat) and `service` (the Agent API)."
    )
    roles: list[str] = Field(
        default_factory=list,
        description="Role names the actor claims, read as `actor.roles`. Loom assigns none: a "
        "cycle it starts carries none, and a release request's roles are its caller's own "
        "claim, since Loom authenticates no one.",
    )
    authenticated: bool = Field(
        default=False,
        description="Whether the actor proved who it is, read as `actor.authenticated`. "
        "Loom performs no authentication: false on every cycle it starts, and a release "
        "request sets it by its own say-so.",
    )


class ValidationResult(BaseModel):
    """Outcome of structural + semantic + policy validation."""

    ok: bool
    errors: list[str] = Field(default_factory=list)

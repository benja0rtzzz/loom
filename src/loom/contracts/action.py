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
    read_only = "read_only"
    mutating = "mutating"
    dangerous = "dangerous"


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

    auto = "auto"
    parent = "parent"
    human = "human"
    deny = "deny"


class ApprovalStatus(str, Enum):
    pending = "pending"
    approved = "approved"
    rejected = "rejected"
    executed = "executed"
    failed = "failed"


class ActionProposal(BaseModel):
    """What the model proposes. `method` must exist in the bundle's registry."""

    method: str = Field(description="Capability name; validated against the registry.")
    params: dict[str, Any] = Field(default_factory=dict)
    rationale: str = Field(description="Why the model is proposing this action.")


class PrincipalKind(str, Enum):
    """Who/what is acting. A human is one kind — richer human identity (name/prefs/
    workspace) is out of Loom's scope and lives in a consumer app above it (e.g. a HUB).

    `agent` is a spawned child Loom instance acting as the triggering
    principal — e.g. a child's own cycle, or the parent signing off an
    `ApprovalMode.parent` decision as a validated action through its own
    registry. `_ACTOR_FIELDS` (`contracts/bundle.py`) is read off `Principal`
    itself, so this addition needs no extra CEL wiring.
    """

    human = "human"
    service = "service"
    adapter = "adapter"
    schedule = "schedule"
    system = "system"
    agent = "agent"


class Principal(BaseModel):
    """Who/what triggered this cycle — engine-supplied, never model-sourced (unlike
    `ActionProposal`, which the model itself proposes). Bound into the policy-gate CEL as
    the reserved `actor.*` namespace, in the capability-`condition` context only (there is
    no actor in objectives/notifications). Gating on `action.params.<identity>` instead is
    an anti-pattern: that field is model-self-reported, not authenticated. See ADR 0003.
    """

    id: str
    kind: PrincipalKind
    roles: list[str] = Field(default_factory=list)
    authenticated: bool = False


class ValidationResult(BaseModel):
    """Outcome of structural + semantic + policy validation."""

    ok: bool
    errors: list[str] = Field(default_factory=list)

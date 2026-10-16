"""Safety — the deterministic seam around the model (DESIGN.md §6, §8).

Two halves. The **eval half**: the measures engine (`measures` — `MeasureSpec` ->
the `m.*` scalar/map, SQL narrows / CEL decides via `pushdown`) and the objective
evaluator (`evaluator` — CEL over `m.*` -> `pass | fail | no_data`). The **gate
half** (propose -> validate -> approve -> execute, DESIGN.md §6): `registry` —
stages 1-2, structural + semantic validation against the per-bundle capability
registry; `gate` — stage 3, a capability's `approval` floor + optional CEL
`condition` -> `auto | parent | human | deny` (`risk` is load-time only); and
`executor` — stage 4, runs only validated + approved actions and
ledger-checkpoints every stage transition. Beside the pipeline: `limits` — the
bundle's rolling-window circuit breaker (an SQL aggregate over the audit
ledger), `notify` — the notification-rule evaluator over the validated `out.*`
namespace, and `deliver` — sends what `notify` fires to the rule's channels,
`stdout`/`webhook` only (ADR 0010). Nothing un-validated executes.
"""

from .deliver import ChannelDeliveryResult, deliver_fired
from .evaluator import ObjectiveEvaluationError, evaluate_condition, evaluate_objectives
from .executor import ExecutionResult, Executor
from .gate import GateDecision, GateEvaluationError, evaluate_gate
from .limits import LimitsDecision, check_limits
from .measures import (
    NO_DATA,
    MeasureCardinalityError,
    MeasureComputationError,
    MeasureValue,
    compute_measure,
    compute_measures,
)
from .notify import FiredNotification, NotificationEvaluationError, evaluate_notifications
from .pushdown import SqlNarrowing, narrow
from .registry import CapabilityRegistrationError, Registry
from .release import (
    PendingProposal,
    ProposalNotReleasable,
    ReleaseResult,
    UnknownProposal,
    approve,
    list_pending,
    reject,
)

__all__ = [
    "NO_DATA",
    "MeasureValue",
    "MeasureComputationError",
    "MeasureCardinalityError",
    "compute_measure",
    "compute_measures",
    "ObjectiveEvaluationError",
    "evaluate_condition",
    "evaluate_objectives",
    "GateDecision",
    "GateEvaluationError",
    "evaluate_gate",
    "Registry",
    "CapabilityRegistrationError",
    "Executor",
    "ExecutionResult",
    "check_limits",
    "LimitsDecision",
    "evaluate_notifications",
    "FiredNotification",
    "NotificationEvaluationError",
    "ChannelDeliveryResult",
    "deliver_fired",
    "SqlNarrowing",
    "narrow",
    "PendingProposal",
    "ReleaseResult",
    "UnknownProposal",
    "ProposalNotReleasable",
    "list_pending",
    "approve",
    "reject",
]

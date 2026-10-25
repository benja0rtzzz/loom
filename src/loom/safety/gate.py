"""Policy gate — DESIGN.md §6 stage 3: ``approval`` floor + ``condition`` -> a mode.

A `Capability` declares an `ApprovalMode` floor (ADR 0003) and an optional CEL
`condition`; `evaluate_gate()` resolves the two against the engine-supplied
`Principal` and the computed `m.*` mapping: no condition or true -> the floor,
false -> deny, a NO_DATA measure -> at least human, never below the floor (a
`deny` floor stays `deny`), an evaluation error -> raise.
`risk` is never read here; its one effect is the load-time `dangerous` floor.

A condition reads `{m, actor, action}` (`contracts/bindings.py`, the table load checks every
condition against, ADR 0003 §2). `actor` is the engine's `Principal`; `action` is the model's own
`ActionProposal`, so `action.params.*` is model-reported (ADR 0003 §3). Load proves every name
resolves, so only `m.*` bookkeeping happens here.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

import celpy
from celpy import celtypes
from celpy.celparser import CELParseError

from ..contracts.action import ActionProposal, ApprovalMode, Principal
from ..contracts.bindings import CAPABILITY_CONDITION
from ..contracts.bundle import Capability
from ..contracts.cel import measure_refs
from ..errors import LoomError
from ..util.cel_lock import CEL_COMPILE_LOCK
from .measures import NO_DATA, MeasureValue

# Shared celpy Environment (same pattern as contracts/cel.py, safety/evaluator.py,
# safety/pushdown.py). Closes the ADR 0003 caveat: every `.compile()`
# this module reaches — `_ENV.compile()` and `measure_refs()`'s call into
# `contracts/cel.py::compile_cel` — takes `CEL_COMPILE_LOCK` (util/cel_lock.py).
_ENV = celpy.Environment()


class GateEvaluationError(LoomError):
    """A capability condition could not be evaluated (malformed CEL, a measure
    reference that was never computed, a non-boolean result). A config/engine
    bug — never mapped to a decision (CLAUDE.md "assert in the interior"). The
    message names the capability `method` and the condition text."""


@dataclass(frozen=True)
class GateDecision:
    """The gate's verdict for one proposal against one capability. Not a
    `contracts/` type — `ApprovalMode` already is one; this only adds the
    `reason` a NO_DATA escalation (and, for symmetry, a condition-false deny)
    must carry so a consumer can show *why* without spelunking."""

    mode: ApprovalMode
    reason: str | None = None


def evaluate_gate(
    capability: Capability,
    actor: Principal,
    values: Mapping[str, MeasureValue],
    proposal: ActionProposal,
) -> GateDecision:
    """One capability's decision for one `proposal` it is being asked to run in the
    current cycle. See module docstring for the full precedence; `values` is the same
    computed `m.*` mapping the objective evaluator binds
    (`safety/measures.py::compute_measures`)."""
    if capability.condition is None:
        return GateDecision(mode=capability.approval)

    condition = capability.condition
    try:
        with CEL_COMPILE_LOCK:
            refs = measure_refs(condition)  # parses the CEL; ValueError on malformed input
    except ValueError as e:
        raise GateEvaluationError(
            f"capability '{capability.method}' condition {condition!r} is malformed: {e}"
        ) from e

    missing = refs - set(values)
    if missing:
        raise GateEvaluationError(
            f"capability '{capability.method}' condition {condition!r} references "
            f"measures that were not computed: {sorted(missing)} (computed: {sorted(values)})"
        )

    no_data = sorted(r for r in refs if values[r] is NO_DATA)
    if no_data:
        # ADR 0003 §4: absent signal raises the mode to at least `human`, but
        # never below the floor — else a `deny` capability turns approvable on a
        # cold start. `ApprovalMode` declaration order is its rank.
        mode = max(capability.approval, ApprovalMode.human, key=list(ApprovalMode).index)
        return GateDecision(
            mode=mode,
            reason=(
                f"capability '{capability.method}' condition {condition!r} reads "
                f"measure(s) {no_data} with no data yet — {mode.value} (at least "
                f"human, never below the declared '{capability.approval.value}' floor)"
            ),
        )

    activation = CAPABILITY_CONDITION.activation(
        m={k: v for k, v in values.items() if v is not NO_DATA},
        actor=actor.model_dump(mode="json"),
        action=proposal.model_dump(mode="json"),
    )
    try:
        with CEL_COMPILE_LOCK:
            ast = _ENV.compile(condition)
        program = _ENV.program(ast)
    except CELParseError as e:
        raise GateEvaluationError(
            f"capability '{capability.method}' condition {condition!r} is invalid CEL: {e}"
        ) from e
    try:
        result = program.evaluate(activation)
    except celpy.CELEvalError as e:
        raise GateEvaluationError(
            f"capability '{capability.method}' condition {condition!r} failed to "
            f"evaluate: {e.args[0] if e.args else e}"
        ) from e
    if not isinstance(result, celtypes.BoolType):
        raise GateEvaluationError(
            f"capability '{capability.method}' condition {condition!r} evaluated to "
            f"{type(result).__name__}, not a boolean — a policy condition must be a predicate"
        )
    if not result:
        return GateDecision(
            mode=ApprovalMode.deny,
            reason=f"capability '{capability.method}' condition {condition!r} evaluated false",
        )
    return GateDecision(mode=capability.approval)

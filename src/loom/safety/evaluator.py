"""Objective evaluator — CEL over the computed `m.*` namespace -> `ObjectiveStatus`.

Runtime half of the "compile before run" pair: `contracts/cel.py` proves at
load time that every `m.<name>` a condition touches resolves to a declared
measure; this module binds the *computed* values and renders
`pass | fail | no_data` per cycle. Reuses the load-time parser's
macro-shadow-aware walk (`measure_refs`, ADR 0004) as the `no_data` gate —
only measures the condition actually reads can force it.

Only `m` is bound (`contracts/bindings.py::OBJECTIVE_CONDITION`, the table load checks
a condition against, so a reference to `now` or `state` is refused at load, ADR 0003 §9).
Errors are loud: an evaluation error
or a non-boolean result raises `ObjectiveEvaluationError`, never a silent
`fail` — a broken condition is a config bug, not an off-target agent.
"""

from __future__ import annotations

from collections.abc import Mapping

import celpy
from celpy import celtypes
from celpy.celparser import CELParseError

from ..contracts.bindings import OBJECTIVE_CONDITION
from ..contracts.bundle import Objective, ObjectiveSpec
from ..contracts.cel import measure_refs
from ..errors import LoomError
from ..storage.records import ObjectiveStatus
from ..util.cel_lock import CEL_COMPILE_LOCK
from .measures import NO_DATA, MeasureValue

# Shared celpy Environment (same pattern as contracts/cel.py and storage/rollup.py).
# Closes the ADR 0003 caveat below: every `.compile()` this module
# reaches — its own `_ENV.compile()` and `measure_refs()`'s call into
# `contracts/cel.py::compile_cel` — takes `CEL_COMPILE_LOCK` (util/cel_lock.py);
# `.program()`/`.evaluate()` stay unlocked.
_ENV = celpy.Environment()


class ObjectiveEvaluationError(LoomError):
    """The condition could not be evaluated (bad CEL, missing binding, non-bool
    result). A config/engine bug — never mapped to `fail` or `no_data`."""


def evaluate_condition(
    condition: str, values: Mapping[str, MeasureValue]
) -> ObjectiveStatus:
    """One CEL condition + the computed measures -> `pass | fail | no_data`.

    `no_data` short-circuits: if any measure the condition statically reads is
    `NO_DATA`, nothing is evaluated (ADR 0004 — "nothing happened" is not
    "nothing succeeded"). `NO_DATA` measures are omitted from the binding, so a
    *dynamic* access to one (`m[somevar]`) fails loudly rather than binding junk.
    """
    try:
        with CEL_COMPILE_LOCK:
            refs = measure_refs(condition)  # parses the CEL; ValueError on malformed input
    except ValueError as e:
        # Without this wrap an unparseable condition leaks a bare ValueError and the
        # CELParseError catch below is unreachable — the module's "errors are loud
        # via ObjectiveEvaluationError" contract would be false for exactly the
        # malformed-condition case it exists for.
        raise ObjectiveEvaluationError(str(e)) from e
    missing = refs - set(values)
    if missing:
        raise ObjectiveEvaluationError(
            f"condition references measures that were not computed: {sorted(missing)} "
            f"(computed: {sorted(values)})"
        )
    if any(values[r] is NO_DATA for r in refs):
        return ObjectiveStatus.no_data
    activation = OBJECTIVE_CONDITION.activation(
        m={k: v for k, v in values.items() if v is not NO_DATA}
    )
    try:
        with CEL_COMPILE_LOCK:
            ast = _ENV.compile(condition)
        program = _ENV.program(ast)
    except CELParseError as e:
        raise ObjectiveEvaluationError(f"invalid CEL condition {condition!r}: {e}") from e
    try:
        result = program.evaluate(activation)
    except celpy.CELEvalError as e:
        raise ObjectiveEvaluationError(
            f"condition {condition!r} failed to evaluate: {e.args[0] if e.args else e}"
        ) from e
    if not isinstance(result, celtypes.BoolType):
        raise ObjectiveEvaluationError(
            f"condition {condition!r} evaluated to {type(result).__name__}, not a "
            "boolean — an objective must be a predicate"
        )
    return ObjectiveStatus.passed if result else ObjectiveStatus.failed


def evaluate_objectives(
    goal: ObjectiveSpec | Mapping[str, Objective], values: Mapping[str, MeasureValue]
) -> dict[str, ObjectiveStatus]:
    """Every objective's per-cycle outcome, keyed by its label. Accepts the raw
    `ObjectiveSpec` (shorthand normalized via `.resolved()`) or an already-resolved
    mapping. Lifecycle (met/expired/served) is the loop's job, not evaluation's."""
    objectives = goal.resolved() if isinstance(goal, ObjectiveSpec) else goal
    return {
        label: evaluate_condition(obj.condition, values)
        for label, obj in objectives.items()
    }

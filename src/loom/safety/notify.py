"""Notification-rule evaluator — DESIGN.md §12, the runtime counterpart of the
policy gate (`safety/gate.py`) and objective evaluator (`safety/evaluator.py`).

Evaluates each `NotificationRule.when` (CEL over `{m, out}`,
`contracts/bindings.py::NOTIFICATION_WHEN`, the table load checks every `when` against)
per cycle and emits the delivery-agnostic `{rule, severity, text, ts,
context}` shape DESIGN.md §12 and `Bundle.notifications` define — persistence/
delivery of a fired notification is a separate, deferred concern.

A statically-referenced `m.*` that is `NO_DATA` skips the rule for this cycle
(nothing to evaluate truthfully yet — mirrors `safety/evaluator.py`'s
no-data short-circuit) rather than firing or raising. A name outside the table
is refused at load, so none reaches here from a loaded bundle; one that does
surfaces celpy's own unbound-reference error, wrapped in `NotificationEvaluationError`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from types import SimpleNamespace

import celpy
from celpy import celtypes
from celpy.celparser import CELParseError

from ..contracts.bindings import NOTIFICATION_MESSAGE, NOTIFICATION_WHEN
from ..contracts.bundle import NotificationRule, Severity
from ..contracts.cel import measure_refs
from ..errors import LoomError
from ..util.cel_lock import CEL_COMPILE_LOCK
from ..util.time import now_utc
from .measures import NO_DATA, MeasureValue

# Shared celpy Environment (same pattern as contracts/cel.py, safety/gate.py,
# safety/evaluator.py). Closes the ADR 0003 caveat: every
# `.compile()` this module reaches — `_ENV.compile()` and both `measure_refs()`
# calls below, which reach `contracts/cel.py::compile_cel` — takes
# `CEL_COMPILE_LOCK` (util/cel_lock.py).
_ENV = celpy.Environment()


class NotificationEvaluationError(LoomError):
    """A notification rule's `when` (or, for a template message, its `out.*`
    interpolation) could not be evaluated — malformed CEL, an `out.*` reference
    the runtime output mapping doesn't carry, or a non-boolean `when` result. A
    config/engine bug — never mapped to "not fired". The message names the rule
    label and the offending text (mirrors `GateEvaluationError` /
    `ObjectiveEvaluationError`)."""


@dataclass(frozen=True)
class FiredNotification:
    """One rule's emission for the current cycle. Fields are exactly
    `Bundle.notifications`' field description's `{rule, severity, text, ts,
    context}` (contracts/bundle.py) — do not add fields here without changing
    that text first; it is the contract, not this module. `rule` is the
    notification's label (the dict key in `Bundle.notifications` — "the label is
    the routable semantic identity"); `context` is the validated output mapping
    that produced the firing, so a consumer can see *why* without a second query."""

    rule: str
    severity: Severity
    text: str
    ts: datetime
    context: Mapping[str, object]


def _default_text(label: str, rule: NotificationRule) -> str:
    # NotificationRule.message: "None -> engine default from rule label + condition."
    return f"{label}: {rule.when}"


def _render_text(label: str, rule: NotificationRule, output: Mapping[str, object]) -> str:
    if rule.message is None:
        return _default_text(label, rule)
    # NotificationRule.message: "Human-readable text template; may reference
    # out.recommendation etc." — a template that *references* fields is
    # interpolation, so `{out.<field>}` placeholders substitute the runtime
    # value. Python's own str.format dotted-attribute lookup does this with no
    # new machinery (reuse over rebuild, CLAUDE.md): `"{out.x}".format(out=ns)`
    # resolves via getattr, so a SimpleNamespace over `output` is sufficient.
    try:
        return rule.message.format(**NOTIFICATION_MESSAGE.values(out=SimpleNamespace(**output)))
    except (AttributeError, KeyError, IndexError) as e:
        raise NotificationEvaluationError(
            f"notification '{label}' message {rule.message!r} references an out.* "
            f"field the output does not carry: {e}"
        ) from e


def evaluate_notifications(
    rules: Mapping[str, NotificationRule],
    output: Mapping[str, object],
    measures: Mapping[str, MeasureValue] | None = None,
) -> list[FiredNotification]:
    """Every rule's per-cycle outcome against the validated `output` mapping
    (the `out.*` namespace) and the computed `measures` (the `m.*` namespace
    — same mapping `safety.evaluator`/`safety.gate` bind, default `{}` so an
    `m.*`-free bundle needn't pass one). Returns only the rules whose `when`
    evaluated `True`, in `rules` iteration order (dict-keyed, so
    caller-declared order); a rule that doesn't fire contributes nothing (no
    "not fired" record — see DESIGN.md §12, the log holds fired
    notifications, not a per-cycle rule roster).

    `cooldown` debounce is not applied here: suppressing a still-firing rule
    needs the *previous* firing's timestamp, which only persistence (out of
    scope for this pure evaluator) can supply. Every cycle's fully-fired set is
    returned; a caller that wires storage applies `cooldown` there.
    """
    measures = measures or {}
    fired: list[FiredNotification] = []
    for label, rule in rules.items():
        condition = rule.when
        try:
            with CEL_COMPILE_LOCK:
                out_refs = measure_refs(condition, root="out")  # parses the CEL; ValueError on malformed input
                m_refs = measure_refs(condition, root="m")
        except ValueError as e:
            raise NotificationEvaluationError(
                f"notification '{label}' condition {condition!r} is malformed: {e}"
            ) from e
        missing_out = out_refs - set(output)
        if missing_out:
            raise NotificationEvaluationError(
                f"notification '{label}' condition {condition!r} references out.* "
                f"field(s) not in the output: {sorted(missing_out)} (output: {sorted(output)})"
            )
        missing_m = m_refs - set(measures)
        if missing_m:
            raise NotificationEvaluationError(
                f"notification '{label}' condition {condition!r} references m.* "
                f"field(s) that were not computed: {sorted(missing_m)} "
                f"(computed: {sorted(measures)})"
            )
        if any(measures[r] is NO_DATA for r in m_refs):
            continue  # nothing to evaluate truthfully yet -- never fire, never raise
        activation = NOTIFICATION_WHEN.activation(
            out=dict(output),
            m={k: v for k, v in measures.items() if v is not NO_DATA},
        )
        try:
            with CEL_COMPILE_LOCK:
                ast = _ENV.compile(condition)
            program = _ENV.program(ast)
        except CELParseError as e:
            raise NotificationEvaluationError(
                f"notification '{label}' condition {condition!r} is invalid CEL: {e}"
            ) from e
        try:
            result = program.evaluate(activation)
        except celpy.CELEvalError as e:
            raise NotificationEvaluationError(
                f"notification '{label}' condition {condition!r} failed to evaluate: "
                f"{e.args[0] if e.args else e}"
            ) from e
        if not isinstance(result, celtypes.BoolType):
            raise NotificationEvaluationError(
                f"notification '{label}' condition {condition!r} evaluated to "
                f"{type(result).__name__}, not a boolean — a notification trigger "
                "must be a predicate"
            )
        if not result:
            continue
        fired.append(
            FiredNotification(
                rule=label,
                severity=rule.severity,
                text=_render_text(label, rule, output),
                ts=now_utc(),
                context=dict(output),
            )
        )
    return fired

"""Notification-rule evaluator (`loom.safety.notify`) — DESIGN.md §12.

Covers the DoD: fired and not-fired paths, severity carried through, the fired
record shape matching `Bundle.notifications`' field description verbatim
(`{rule, severity, text, ts, context}`), the `out.*` binding, evaluation
errors that raise and name the rule, the message-template interpolation, and
(the loop is the "engine wiring" the module's v0 docstring
deferred `m.*` to) the `measures` binding: a real `m.*` reference now fires,
a `NO_DATA` measure skips the rule instead of firing/raising, and a measure
that was never computed still raises.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from loom.contracts.bundle import NotificationRule, Severity
from loom.safety.measures import NO_DATA
from loom.safety.notify import (
    FiredNotification,
    NotificationEvaluationError,
    evaluate_notifications,
)


def _rule(**kwargs) -> NotificationRule:
    kwargs.setdefault("when", "out.recommendation == 'buy'")
    return NotificationRule(**kwargs)


# --- not fired -------------------------------------------------------------


def test_condition_false_does_not_fire():
    rules = {"buy_alert": _rule(when="out.recommendation == 'buy'")}
    fired = evaluate_notifications(rules, {"recommendation": "hold"})
    assert fired == []


# --- fired: record shape matches {rule, severity, text, ts, context} -------


def test_condition_true_fires_default():
    rules = {"buy_alert": _rule(when="out.recommendation == 'buy'", severity=Severity.critical)}
    output = {"recommendation": "buy", "rationale": "strong signal"}
    before = datetime.now(timezone.utc)
    fired = evaluate_notifications(rules, output)
    after = datetime.now(timezone.utc)

    assert len(fired) == 1
    record = fired[0]
    assert isinstance(record, FiredNotification)
    # Exactly {rule, severity, text, ts, context} — no more, no fewer fields.
    assert {f.name for f in record.__dataclass_fields__.values()} == {
        "rule",
        "severity",
        "text",
        "ts",
        "context",
    }
    assert record.rule == "buy_alert"
    assert record.severity is Severity.critical
    assert record.text == "buy_alert: out.recommendation == 'buy'"
    assert before <= record.ts <= after
    assert record.context == output


def test_severity_default_warning():
    rules = {"r": _rule()}
    fired = evaluate_notifications(rules, {"recommendation": "buy"})
    assert fired[0].severity is Severity.warning


# --- message template interpolation over out.* ------------------------------


def test_template_interpolates_out():
    rules = {
        "buy_alert": _rule(
            message="Model recommends {out.recommendation}: {out.rationale}"
        )
    }
    output = {"recommendation": "buy", "rationale": "strong signal"}
    fired = evaluate_notifications(rules, output)
    assert fired[0].text == "Model recommends buy: strong signal"


# A rule that cannot be evaluated raises loudly, naming the rule and what it
# could not resolve. (id, the rule, the measures passed, what the error names)
_UNEVALUABLE = [
    ("template_unknown_out", _rule(message="Model recommends {out.nonexistent}"), {}, []),
    ("malformed_cel", _rule(when="out.recommendation =="), {}, ["out.recommendation =="]),
    ("out_ref_missing", _rule(when="out.ghost == 'buy'"), {}, ["ghost"]),
    # status/state are documented on NotificationRule.when but not bound by this
    # evaluator; m.* is bound only when the caller computed it, so an omitted
    # `measures` (default {}) makes an m.* reference raise like an undeclared one.
    ("m_omitted", _rule(when="m.spend < 100"), None, []),
    ("m_uncomputed", _rule(when="m.spend > 100"), {"other": 1}, ["spend"]),
]


@pytest.mark.parametrize(
    ("rule", "measures", "needles"), [c[1:] for c in _UNEVALUABLE],
    ids=[c[0] for c in _UNEVALUABLE],
)
def test_unevaluable_rule_raises(rule, measures, needles):
    extra = {} if measures is None else {"measures": measures}
    with pytest.raises(NotificationEvaluationError) as exc_info:
        evaluate_notifications({"the_alert": rule}, {"recommendation": "buy"}, **extra)
    for needle in ["the_alert", *needles]:
        assert needle in str(exc_info.value)


# --- multiple rules: only the ones that fire come back, in declared order --


def test_multiple_rules_fired_in_order():
    rules = {
        "sell_alert": _rule(when="out.recommendation == 'sell'"),
        "buy_alert": _rule(when="out.recommendation == 'buy'"),
        "hold_alert": _rule(when="out.recommendation == 'hold'"),
    }
    fired = evaluate_notifications(rules, {"recommendation": "buy"})
    assert [f.rule for f in fired] == ["buy_alert"]


# --- evaluation errors: raise, never silently mapped to "not fired" --------


def test_non_boolean_condition_raises():
    rules = {"buy_alert": _rule(when="out.recommendation")}
    with pytest.raises(NotificationEvaluationError):
        evaluate_notifications(rules, {"recommendation": "buy"})


# --- the `measures` binding (the loop is the deferred "engine
# wiring") — a real m.* reference, a NO_DATA skip, and a missing measure ------


def test_m_ref_fires_when_bound():
    rules = {"spend_alert": _rule(when="m.spend > 100", severity=Severity.critical)}
    fired = evaluate_notifications(
        rules, {"recommendation": "hold"}, measures={"spend": 150}
    )
    assert len(fired) == 1
    assert fired[0].rule == "spend_alert"
    assert fired[0].context == {"recommendation": "hold"}  # context stays out.* only


def test_m_reference_false_does_not_fire():
    rules = {"spend_alert": _rule(when="m.spend > 100")}
    fired = evaluate_notifications(rules, {"recommendation": "hold"}, measures={"spend": 50})
    assert fired == []


def test_m_ref_no_data_skips():
    # A NO_DATA measure can't be evaluated truthfully — never fire, never raise
    # (mirrors safety.evaluator's no_data short-circuit for objectives).
    rules = {"spend_alert": _rule(when="m.spend > 100")}
    fired = evaluate_notifications(rules, {"recommendation": "hold"}, measures={"spend": NO_DATA})
    assert fired == []


def test_m_and_out_refs_combine():
    rules = {"both": _rule(when="m.spend > 100 && out.recommendation == 'sell'")}
    fired = evaluate_notifications(
        rules, {"recommendation": "sell"}, measures={"spend": 150}
    )
    assert [f.rule for f in fired] == ["both"]
    fired_not = evaluate_notifications(
        rules, {"recommendation": "hold"}, measures={"spend": 150}
    )
    assert fired_not == []

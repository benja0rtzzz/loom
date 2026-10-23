"""CEL `matches()` is refused wherever `re2` isn't importable here (ADR 0012 §2).

`google-re2` is now optional (`loom-pin-v2`, `sys_platform != 'ios'`):
`cel-python` imports fine without it, and `matches()` still works wherever
re2 IS present -- only a missing host needs the refusal, keyed on
importability, never the platform name.
Same six call sites as `test_cel_compile_lock.py`: `contracts/cel.py::compile_cel`
is the chokepoint every load-time field reaches (directly, or via
`measure_refs`); `safety/{evaluator,gate,notify}.py` reach it at runtime via
their own `measure_refs()` (one test each); `storage/rollup.py` and
`safety/pushdown.py` bypass it and call `refuse_matches_if_unavailable`
directly (tested explicitly).

`hide_re2` poisons `sys.modules["re2"]`, equivalent to re2 being genuinely
absent (`_re2_importable()` re-imports fresh every call).
"""

from __future__ import annotations

import sys

import pytest

from loom.contracts import (
    Aggregation,
    Capability,
    MeasureSpec,
    NotificationRule,
    ObjectiveSpec,
)
from loom.contracts.action import ActionProposal, ApprovalMode, Principal, PrincipalKind, RiskTier
from loom.contracts.cel import compile_cel
from loom.safety.evaluator import evaluate_condition
from loom.safety.gate import evaluate_gate
from loom.safety.notify import evaluate_notifications
from loom.safety.pushdown import narrow
from loom.storage.rollup import compile_row_predicate

from .test_contracts import _finance_bundle

_REASON = "which needs google-re2"

# `matches` has two grammar spellings -- the method form `<recv>.matches(x)`
# and the free-function form `matches(a, b)`, semantically identical
# (verified: both evaluate `"abc".matches("a.c")` / `matches("abc", "a.c")`
# to the same result with re2 present). The original
# `_calls_matches` only matched the method form, so the free form compiled
# clean with re2 hidden and only raised `CELEvalError` at runtime -- the
# load-then-crash the DoD forbids. Every refusal test below is parametrized
# over both so neither spelling can regress silently.
_METHOD = "method"
_FREE = "free"


def _matches_expr(spelling: str, receiver: str, pattern: str) -> str:
    if spelling == _METHOD:
        return f"{receiver}.matches({pattern})"
    return f"matches({receiver}, {pattern})"


_SPELLINGS = pytest.mark.parametrize("spelling", [_METHOD, _FREE])


@pytest.fixture
def hide_re2(monkeypatch):
    """Forces `import re2` to fail everywhere in this test, regardless of
    whether it is actually installed on this machine."""
    monkeypatch.setitem(sys.modules, "re2", None)


@pytest.fixture
def require_re2():
    try:
        import re2  # noqa: F401
    except ImportError:
        pytest.skip("re2 is not importable in this environment")


# --- contracts/cel.py: the shared implementation, and its own chokepoint -----------


@_SPELLINGS
def test_compile_cel_matches_re2_present(require_re2, spelling):
    compile_cel(_matches_expr(spelling, "'a'", "'a'"))  # does not raise


def _gate(expr: str):
    cap = Capability(
        method="do_thing", risk=RiskTier.mutating, approval=ApprovalMode.auto, condition=expr,
    )
    return evaluate_gate(
        cap, Principal(id="u1", kind=PrincipalKind.human), {}, ActionProposal(method="do_thing", rationale="r")
    )


def _capability_bundle(expr: str):
    cap = Capability(
        method="notify", risk=RiskTier.read_only, approval=ApprovalMode.auto, condition=expr,
    )
    return _finance_bundle(capabilities=[cap])


# ADR 0012's Verify line names these two, so each keeps its own name.
@_SPELLINGS
def test_compile_cel_refuses_matches(hide_re2, spelling):
    with pytest.raises(ValueError, match=_REASON):
        compile_cel(_matches_expr(spelling, "'a'", "'a'"))


@_SPELLINGS
def test_bundle_capability_refuses_matches(hide_re2, spelling):
    with pytest.raises(Exception, match=_REASON):
        _capability_bundle(_matches_expr(spelling, "'a'", "'a'"))


# Every other site that compiles CEL refuses `matches()` when re2 is hidden. (id,
# the site called with the expression, what it raises, the call's receiver and
# pattern)
_SITES = [
    # load time: every Bundle-level CEL field reaches the chokepoint
    ("measure_filter", lambda e: MeasureSpec(aggregation=Aggregation.count, filter=e),
     ValueError, "type", "'x'"),
    ("bundle_objective", lambda e: _finance_bundle(goal=ObjectiveSpec(objectives={"g": e})),
     Exception, "'a'", "'a'"),
    # runtime: the three evaluators that reach compile_cel via measure_refs
    ("evaluate_condition", lambda e: evaluate_condition(e, {}), Exception, "'a'", "'a'"),
    ("evaluate_gate", _gate, Exception, "'a'", "'a'"),
    ("evaluate_notifications", lambda e: evaluate_notifications({"r": NotificationRule(when=e)}, {}),
     Exception, "'a'", "'a'"),
    # runtime: the two compile sites that bypass compile_cel/measure_refs
    ("row_predicate", compile_row_predicate, ValueError, "type", "'x'"),
    ("pushdown_narrow", narrow, ValueError, "type", "'x'"),
]


@_SPELLINGS
@pytest.mark.parametrize(
    ("site", "error", "receiver", "pattern"), [c[1:] for c in _SITES], ids=[c[0] for c in _SITES]
)
def test_site_refuses_matches(hide_re2, spelling, site, error, receiver, pattern):
    with pytest.raises(error, match=_REASON):
        site(_matches_expr(spelling, receiver, pattern))


def test_compile_cel_ignores_non_matches(hide_re2):
    # re2 hidden must never block a condition that doesn't need it -- neither
    # a non-matches free function (also an `ident_arg` node) nor a lookalike.
    compile_cel("1 == 1")
    compile_cel("m.x == 'matches'")  # a string literal named 'matches', not a call
    compile_cel("size('x')")  # a different free function, same `ident_arg` shape
    compile_cel("has(m.x)")


def test_compile_cel_ignores_bare_matches(hide_re2):
    # `matches` the CEL function is only reachable as a call -- `<receiver>.
    # matches(args)` (`member_dot_arg`) or `matches(args)` (`ident_arg`) -- a
    # bound name that merely happens to be called `matches`, uncalled, must
    # not false-positive.
    compile_cel("m.matches == true")


def test_compile_cel_malformed_still_raises(hide_re2):
    with pytest.raises(ValueError, match="invalid CEL"):
        compile_cel("m.n ==")


# --- load time: every Bundle-level CEL field reaches the chokepoint ---------------


def test_measure_of_refuses_matches(hide_re2):
    with pytest.raises(ValueError, match=_REASON):
        MeasureSpec(aggregation=Aggregation.ratio, filter="type == 'a'", of="type.matches('x')")


def test_measure_filter_present(require_re2):
    MeasureSpec(aggregation=Aggregation.count, filter="type.matches('x')")


def test_bundle_without_matches_loads(hide_re2):
    # A bundle that never calls matches() must load fine even
    # when re2 is entirely unavailable -- the refusal is keyed on actual use.
    _finance_bundle()


# --- runtime: the three evaluators that reach compile_cel via measure_refs --------


def test_evaluate_condition_matches_present(require_re2):
    from loom.storage import ObjectiveStatus

    assert evaluate_condition("'ab'.matches('a')", {}) is ObjectiveStatus.passed


# --- runtime: the two compile sites that bypass compile_cel/measure_refs ----------


def test_compile_row_predicate_present(require_re2):
    compile_row_predicate("type.matches('x')")  # does not raise


def test_pushdown_narrow_matches_present(require_re2):
    # `matches()` on a bare column is not a provable superset shape (v0), so
    # this legitimately falls through to `None` -- the point here is only
    # that it does *not* raise when re2 is available.
    narrow("type.matches('x')")


def test_a_leading_dot_call_is_refused_too(hide_re2):
    # `.matches('a', 'a')` is the free-function form with a leading dot (`dot_ident_arg`).
    with pytest.raises(ValueError, match=_REASON):
        compile_cel(".matches('a', 'a')")

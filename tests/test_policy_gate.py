"""Policy gate (`loom.safety.gate`) — DESIGN.md §6 stage 3, capability
`risk`/`approval` + optional CEL `condition` -> `auto | human | deny`.

Covers the DoD: auto, human, deny (declared, no condition), condition-false
(-> deny, overriding a looser declared mode), condition-error (raises, message
carries the capability + condition), NO_DATA escalation (-> at least human, never
below the floor; message carries the capability + empty measure), and an
`actor.roles` membership check.
"""

from __future__ import annotations

import pytest

from loom.contracts.action import ActionProposal, ApprovalMode, Principal, PrincipalKind, RiskTier
from loom.contracts.bundle import Capability
from loom.safety import NO_DATA
from loom.safety.gate import GateEvaluationError
from loom.safety.gate import evaluate_gate as _evaluate_gate

_PROPOSAL = ActionProposal(method="do_thing", rationale="r")


def evaluate_gate(capability, actor, values, proposal=_PROPOSAL):
    """The gate for the one proposal most of these tests gate; a test that reads it passes its own."""
    return _evaluate_gate(capability, actor, values, proposal)


def _cap(**kwargs) -> Capability:
    kwargs.setdefault("method", "do_thing")
    kwargs.setdefault("risk", RiskTier.mutating)
    kwargs.setdefault("approval", ApprovalMode.auto)
    return Capability(**kwargs)


def _actor(**kwargs) -> Principal:
    kwargs.setdefault("id", "u1")
    kwargs.setdefault("kind", PrincipalKind.human)
    return Principal(**kwargs)


# --- no condition: declared ApprovalMode passes through unchanged ------------


def test_no_condition_auto_passes_through():
    decision = evaluate_gate(_cap(approval=ApprovalMode.auto), _actor(), {})
    assert decision.mode is ApprovalMode.auto
    assert decision.reason is None


def test_no_condition_human_passes_through():
    decision = evaluate_gate(_cap(approval=ApprovalMode.human), _actor(), {})
    assert decision.mode is ApprovalMode.human


def test_no_condition_deny_passes_through():
    decision = evaluate_gate(_cap(approval=ApprovalMode.deny), _actor(), {})
    assert decision.mode is ApprovalMode.deny


# --- condition true/false -----------------------------------------------------


def test_condition_true_declared_mode():
    cap = _cap(approval=ApprovalMode.human, condition="m.spend < 100")
    decision = evaluate_gate(cap, _actor(), {"spend": 5})
    assert decision.mode is ApprovalMode.human
    assert decision.reason is None


def test_condition_false_denies():
    # Even an otherwise-auto capability gets denied when its own condition fails.
    cap = _cap(approval=ApprovalMode.auto, condition="m.spend < 100")
    decision = evaluate_gate(cap, _actor(), {"spend": 500})
    assert decision.mode is ApprovalMode.deny
    assert cap.method in decision.reason
    assert "m.spend < 100" in decision.reason


# --- NO_DATA escalation --------------------------------------------------------


def test_no_data_escalates_to_human():
    # Absent signal cannot auto-approve; deny would brick a cold-start bundle.
    cap = _cap(approval=ApprovalMode.auto, condition="m.spend < 100")
    decision = evaluate_gate(cap, _actor(), {"spend": NO_DATA})
    assert decision.mode is ApprovalMode.human
    assert cap.method in decision.reason
    assert "spend" in decision.reason


@pytest.mark.parametrize(
    ("floor", "expected"),
    [
        (ApprovalMode.auto, ApprovalMode.human),
        (ApprovalMode.parent, ApprovalMode.human),
        (ApprovalMode.human, ApprovalMode.human),
        (ApprovalMode.deny, ApprovalMode.deny),
    ],
)
def test_no_data_raises_to_human_floor(floor, expected):
    # ADR 0003 §4: with a `deny` floor, true and false both give deny,
    # so no data must not be the one path to an approvable proposal.
    cap = _cap(approval=floor, condition="m.spend < 100")
    decision = evaluate_gate(cap, _actor(), {"spend": NO_DATA})
    assert decision.mode is expected
    assert cap.method in decision.reason
    assert "spend" in decision.reason
    assert f"'{floor.value}' floor" in decision.reason


def test_no_data_escalation_measures_read():
    # Same macro-shadow-aware gate as the objective evaluator (contracts/cel.py
    # measure_refs): an unrelated NO_DATA measure must not force an escalation.
    cap = _cap(approval=ApprovalMode.auto, condition="m.spend < 100")
    decision = evaluate_gate(cap, _actor(), {"spend": 5, "unrelated": NO_DATA})
    assert decision.mode is ApprovalMode.auto


# --- condition errors: raise, never silently mapped ----------------------------


def test_malformed_cel_names_cap_condition():
    cap = _cap(condition="m.spend <")
    with pytest.raises(GateEvaluationError) as exc_info:
        evaluate_gate(cap, _actor(), {"spend": 5})
    assert cap.method in str(exc_info.value)
    assert "m.spend <" in str(exc_info.value)


def test_uncomputed_measure_reference_raises():
    cap = _cap(condition="m.ghost == 0")
    with pytest.raises(GateEvaluationError) as exc_info:
        evaluate_gate(cap, _actor(), {"spend": 5})
    assert cap.method in str(exc_info.value)


def test_non_boolean_condition_raises():
    cap = _cap(condition="m.spend + 1")
    with pytest.raises(GateEvaluationError):
        evaluate_gate(cap, _actor(), {"spend": 5})


def test_now_is_not_bound_and_raises():
    # Deliberate (same v0 rule as the objective evaluator): binding `now` changes
    # what a condition can express — not decided in this unit.
    cap = _cap(condition="now == now")
    with pytest.raises(GateEvaluationError):
        evaluate_gate(cap, _actor(), {})


# --- actor binding: engine-supplied Principal, never model-sourced (ADR 0003) --


def test_actor_roles_membership_check():
    cap = _cap(
        approval=ApprovalMode.auto,
        condition="actor.roles.exists(r, r == 'treasurer')",
    )
    denied = evaluate_gate(cap, _actor(roles=["viewer"]), {})
    assert denied.mode is ApprovalMode.deny
    approved = evaluate_gate(cap, _actor(roles=["treasurer", "viewer"]), {})
    assert approved.mode is ApprovalMode.auto


def test_actor_authenticated_kind_bound():
    cap = _cap(
        approval=ApprovalMode.auto,
        condition="actor.authenticated && actor.kind == 'human'",
    )
    decision = evaluate_gate(
        cap, _actor(authenticated=True, kind=PrincipalKind.human), {}
    )
    assert decision.mode is ApprovalMode.auto
    decision = evaluate_gate(cap, _actor(authenticated=False), {})
    assert decision.mode is ApprovalMode.deny


def test_actor_and_measures_combine():
    cap = _cap(
        approval=ApprovalMode.auto,
        condition="m.spend < 500 && actor.authenticated && "
        "actor.roles.exists(r, r == 'treasurer')",
    )
    ok = evaluate_gate(
        cap, _actor(authenticated=True, roles=["treasurer"]), {"spend": 10}
    )
    assert ok.mode is ApprovalMode.auto
    over_budget = evaluate_gate(
        cap, _actor(authenticated=True, roles=["treasurer"]), {"spend": 1000}
    )
    assert over_budget.mode is ApprovalMode.deny

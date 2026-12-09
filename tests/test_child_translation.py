"""A parent's `agents:` entry translated into the policy IR `children` block (ADR 0016 §7).

The supervisor fixture is the real bundle file, loaded without its dry-spawn (the test is about
the translation, not the child files). The delegated capability is the fixture's `notify`; the
parent's tool rules are stood in by a bundle-shaped object, since `Capability.tools` lands with
the IR compiler.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from loom.config import load_bundle
from loom.contracts.bundle import ChildApproval, ChildPersistence
from loom.delegated.children import ChildRefused, translate_children

SUPERVISOR = Path(__file__).resolve().parent / "bundles" / "bundle.supervisor.yaml"
CHILD_KEYS = {"description", "tools", "background", "detach", "ttl_seconds", "approval", "instructions", "max_depth"}


def supervisor():
    return load_bundle(SUPERVISOR, check_children=False)


def translatable_supervisor():
    bundle = supervisor()
    bundle.agents.children["audit_child"].persistence = ChildPersistence.ephemeral
    for child in bundle.agents.children.values():
        child.extra_condition = None
    return bundle


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("extra_condition", "m.disk_pct_avg < 90"),
        ("persistence", "persistent"),
    ],
)
def test_untranslatable_child_refused(field, value):
    bundle = translatable_supervisor()
    child = bundle.agents.children["triage_child"]
    if field == "persistence":
        child.persistence = ChildPersistence(value)
    else:
        setattr(child, field, value)
    with pytest.raises(ChildRefused) as refused:
        translate_children(bundle)
    assert refused.value.alias == "triage_child"
    assert refused.value.field == field
    assert field in str(refused.value)


def test_translatable_tree_round_trips():
    bundle = translatable_supervisor()
    block = translate_children(bundle)
    assert json.loads(json.dumps(block)) == block
    assert block["max_depth"] == 2
    assert block["max_children"] == 2
    assert set(block["agents"]) == {"triage_child", "audit_child"}
    for child in block["agents"].values():
        assert child["background"] is True
        assert set(child) == CHILD_KEYS


def test_detach_and_ttl_carry_over():
    block = translate_children(translatable_supervisor())
    triage = block["agents"]["triage_child"]
    audit = block["agents"]["audit_child"]
    assert triage["detach"] is False and triage["ttl_seconds"] == 2 * 3600
    assert audit["detach"] is True and audit["ttl_seconds"] is None


def test_instructions_carried():
    block = translate_children(translatable_supervisor())
    assert block["agents"]["triage_child"]["instructions"] == ["Only triage incidents tagged for this release."]
    assert block["agents"]["audit_child"]["instructions"] == []


@pytest.mark.parametrize(
    ("parent", "child_own", "expected"),
    [
        (None, None, None),
        ("parent", None, "parent"),
        ("human", None, "human"),
        ("parent", "human", "human"),
        ("human", "parent", "human"),
        (None, "parent", "parent"),
        ("human", "deny", "deny"),
    ],
)
def test_approval_floor_is_the_stricter(parent, child_own, expected):
    bundle = translatable_supervisor()
    child = bundle.agents.children["triage_child"]
    child.approval = {} if parent is None else {"notify": ChildApproval(parent)}
    block = translate_children(
        bundle, child_approval={"triage_child": child_own} if child_own else None
    )
    assert block["agents"]["triage_child"]["approval"] == expected


def test_deny_naming_delegated_method_is_approval_deny():
    bundle = translatable_supervisor()
    bundle.agents.children["triage_child"].deny = ["notify"]
    block = translate_children(bundle)
    assert block["agents"]["triage_child"]["approval"] == "deny"
    assert block["agents"]["audit_child"]["approval"] is None


def test_other_denied_method_is_dropped():
    bundle = translatable_supervisor()
    bundle.agents.children["triage_child"].deny = ["restart_host"]
    block = translate_children(bundle)
    assert block["agents"]["triage_child"]["approval"] is None


def test_approval_on_other_method_is_not_the_floor():
    bundle = translatable_supervisor()
    # The fixture's `cordon_host` floor names a method the delegated capability does not have.
    block = translate_children(bundle)
    assert block["agents"]["triage_child"]["approval"] is None


def test_delegated_method_is_required_when_ambiguous():
    bundle = translatable_supervisor()
    bundle.capabilities = [SimpleNamespace(method="a"), SimpleNamespace(method="b")]
    with pytest.raises(ValueError):
        translate_children(bundle)
    assert translate_children(bundle, method="a")["agents"]["triage_child"]["approval"] is None


@pytest.mark.parametrize(("parent_max_depth", "child_max_depth"), [(1, 0), (2, 1), (3, 2)])
def test_depth_caps_carry(parent_max_depth, child_max_depth):
    bundle = translatable_supervisor()
    bundle.agents.max_depth = parent_max_depth
    block = translate_children(bundle)
    assert block["max_depth"] == parent_max_depth
    for child in block["agents"].values():
        assert child["max_depth"] == child_max_depth


def test_rules_only_grow():
    parent_rule = {"when": 'matches(input.command, "^git push")', "then": "deny", "reason": "no pushes"}
    child_rule = {"when": 'matches(input.command, "^rm ")', "then": "human", "reason": "ask first"}
    bundle = translatable_supervisor()
    bundle.capabilities = [SimpleNamespace(method="notify", tools={"bash": [parent_rule]})]

    alone = translate_children(bundle)
    grown = translate_children(bundle, child_rules={"triage_child": {"bash": [child_rule]}})

    for alias in alone["agents"]:
        assert alone["agents"][alias]["tools"]["bash"] == [parent_rule]
    assert grown["agents"]["triage_child"]["tools"]["bash"] == [parent_rule, child_rule]
    assert grown["agents"]["audit_child"]["tools"]["bash"] == [parent_rule]


def test_child_rule_that_loosens_is_refused():
    bundle = translatable_supervisor()
    loosen = {"when": "true", "then": "auto", "reason": "widen"}
    with pytest.raises(ChildRefused) as refused:
        translate_children(bundle, child_rules={"triage_child": {"bash": [loosen]}})
    assert refused.value.field == "tools"

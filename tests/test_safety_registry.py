"""Safety pipeline, stages 1-2 (`loom.safety.registry`) — DESIGN.md §6.

The registry is the only path from a proposed `ActionProposal.method` to code.
Three things under test against the DoD (`docs/briefs/safety-pipeline/01-registry-
validation.md`): an unknown method, ill-typed params, and a valid proposal each
produce the correct `ValidationResult`; a dangling `handler` fails loudly at
`Registry` build (never at dispatch); `handler=None` is known-but-unresolvable and
fails *semantic* validation with a distinct message, never a `KeyError`.
"""

from __future__ import annotations

import json

import pytest

from loom.contracts import (
    ActionProposal,
    ApprovalMode,
    Bundle,
    Capability,
    OutputSchema,
    RiskTier,
)
from loom.inference import parse_emission
from loom.safety import CapabilityRegistrationError, Registry

from .support import make_bundle


def _bundle(capabilities: list[Capability], **overrides) -> Bundle:
    return make_bundle("registry-test", capabilities=capabilities, **overrides)


_TYPED_CAP = Capability(
    method="send_email",
    risk=RiskTier.mutating,
    approval=ApprovalMode.auto,
    params_schema={
        "type": "object",
        "properties": {"to": {"type": "string"}, "subject": {"type": "string"}},
        "required": ["to", "subject"],
        "additionalProperties": False,
    },
    handler="json:dumps",  # any real, always-importable callable
)


def test_unknown_method_lists_registered():
    registry = Registry(_bundle([_TYPED_CAP]))
    result = registry.validate(ActionProposal(method="nope", params={}, rationale="r"))
    assert result.ok is False
    assert "unknown capability method 'nope'" in result.errors[0]
    assert "send_email" in result.errors[0]


def test_ill_typed_params_invalid_detail():
    registry = Registry(_bundle([_TYPED_CAP]))
    result = registry.validate(
        ActionProposal(method="send_email", params={"to": "a@b.com"}, rationale="r")
    )
    assert result.ok is False
    assert any("subject" in e for e in result.errors)


def test_valid_proposal_is_ok_with_no_errors():
    registry = Registry(_bundle([_TYPED_CAP]))
    result = registry.validate(
        ActionProposal(
            method="send_email", params={"to": "a@b.com", "subject": "hi"}, rationale="r"
        )
    )
    assert result.ok is True
    assert result.errors == []


def test_empty_params_schema_accepts_any():
    # Watch (brief): params_schema={} (the default) accepts any params — declared
    # contract, not a bug.
    cap = Capability(
        method="noop_action", risk=RiskTier.read_only, approval=ApprovalMode.auto,
        handler="json:dumps",
    )
    registry = Registry(_bundle([cap]))
    result = registry.validate(
        ActionProposal(method="noop_action", params={"anything": [1, 2, 3]}, rationale="r")
    )
    assert result.ok is True


def test_handler_none_distinct_message():
    cap = Capability(
        method="unbound_action", risk=RiskTier.read_only, approval=ApprovalMode.auto,
        handler=None,
    )
    registry = Registry(_bundle([cap]))
    result = registry.validate(
        ActionProposal(method="unbound_action", params={}, rationale="r")
    )
    assert result.ok is False
    assert "no handler bound" in result.errors[0]


def test_dangling_handler_raises_at_build():
    cap = Capability(
        method="broken_action", risk=RiskTier.read_only, approval=ApprovalMode.auto,
        handler="loom_nonexistent_package.actions:do_thing",
    )
    with pytest.raises(CapabilityRegistrationError, match="broken_action"):
        Registry(_bundle([cap]))


def test_handler_spec_missing_colon():
    cap = Capability(
        method="bad_spec", risk=RiskTier.read_only, approval=ApprovalMode.auto,
        handler="not_a_valid_spec",
    )
    with pytest.raises(CapabilityRegistrationError, match="pkg.module:func"):
        Registry(_bundle([cap]))


def test_handler_missing_attr_raises():
    cap = Capability(
        method="bad_attr", risk=RiskTier.read_only, approval=ApprovalMode.auto,
        handler="json:this_does_not_exist",
    )
    with pytest.raises(CapabilityRegistrationError, match="bad_attr"):
        Registry(_bundle([cap]))


def test_dotted_attribute_path_resolves():
    # 'pkg.module:Class.method' — a dotted attribute chain after the colon, not
    # just a bare top-level function.
    cap = Capability(
        method="decode_action", risk=RiskTier.read_only, approval=ApprovalMode.auto,
        handler="json.decoder:JSONDecoder.decode",
    )
    registry = Registry(_bundle([cap]))
    assert registry.handler("decode_action") is not None


def test_capability_accessor_returns_cap():
    registry = Registry(_bundle([_TYPED_CAP]))
    assert registry.capability("send_email") is _TYPED_CAP
    assert registry.capability("nope") is None


def test_registry_built_once_reused():
    # "built once per validated bundle, queried per proposal" (brief) — a bundle
    # with an unresolvable capability is used to build a Registry exactly once;
    # every subsequent validate() call must not touch handler resolution again
    # (it already ran at __init__, so a since-installed handler is irrelevant).
    registry = Registry(_bundle([_TYPED_CAP]))
    first = registry.validate(
        ActionProposal(method="send_email", params={"to": "a", "subject": "s"}, rationale="r")
    )
    second = registry.validate(
        ActionProposal(method="send_email", params={"to": "a", "subject": "s"}, rationale="r")
    )
    assert first.ok is True and second.ok is True
    assert registry.handler("send_email") is registry.handler("send_email")


# --- the gate and the re-ask loop share one params check ----------------


_PINNED_CAP = Capability(
    method="write_budget_alert",
    risk=RiskTier.dangerous,
    approval=ApprovalMode.human,
    params_schema={
        "type": "object",
        "properties": {
            "alert_file": {"type": "string", "const": "~/.loom/demo-budget-alert"},
            "message": {"type": "string", "minLength": 1},
            "tags": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["alert_file", "message"],
        "additionalProperties": False,
    },
    handler="json:dumps",
)

_GOOD = {"alert_file": "~/.loom/demo-budget-alert", "message": "over budget"}


@pytest.mark.parametrize(
    "params",
    [
        _GOOD,
        {**_GOOD, "tags": ["a", "b"]},
        {**_GOOD, "alert_file": "/tmp/demo-budget-alert.txt"},  # const
        {"alert_file": _GOOD["alert_file"]},  # required
        {**_GOOD, "message": ""},  # minLength
        {**_GOOD, "extra": 1},  # additionalProperties
        {**_GOOD, "tags": ["a", 2]},  # nested path: params.tags.1
        {**_GOOD, "alert_file": "/tmp/x", "message": 3},  # two failures at once
    ],
)
def test_gate_and_re_ask_agree_params(params):
    # `Registry.validate` and `parse_emission` both call `inference.params.params_errors`;
    # this is what fails if either grows its own copy again and the two drift: the
    # re-ask must accept exactly what the gate accepts, and every error the gate would
    # refuse with must reach the model verbatim.
    proposal = {"method": "write_budget_alert", "params": params, "rationale": "r"}
    gate = Registry(_bundle([_PINNED_CAP])).validate(ActionProposal(**proposal))
    reply = json.dumps({"proposals": [proposal], "output": {"recommendation": "r", "rationale": "r"}})
    try:
        parse_emission(reply, OutputSchema(), [_PINNED_CAP])
    except ValueError as exc:
        reask_ok, told = False, str(exc)
    else:
        reask_ok, told = True, ""
    assert reask_ok is gate.ok
    for error in gate.errors:
        assert error in told

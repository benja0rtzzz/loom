"""The emission schema types each proposal by the capability it names.

`emission_json_schema` (the model-facing half; `parse_emission` is the enforcing
one) projects every declared capability's `params_schema` beside its method, so
what a model is told, and what a provider that guides generation can hold it to,
is the shape the gate will accept. ADR 0007 §1 (unspellable), ADR 0003 §1 (params are
bounded by `params_schema`).
"""

from __future__ import annotations

import copy
import json

import jsonschema
import pytest

from loom.contracts.action import ActionProposal, ApprovalMode, RiskTier
from loom.contracts.bundle import Capability, OutputSchema
from loom.inference import emission_json_schema, output_json_schema, parse_emission

_OUTPUT = OutputSchema(fields={})
_EMPTY_OUTPUT = {"recommendation": "r", "rationale": "r"}

_ALERT_PARAMS = {
    "type": "object",
    "properties": {"message": {"type": "string"}},
    "required": ["message"],
    "additionalProperties": False,
}
# The Oka capability: Loom supplies the folder, the model supplies the message.
_ALERT = Capability(
    method="write_budget_alert",
    risk=RiskTier.mutating,
    approval=ApprovalMode.human,
    params_schema=_ALERT_PARAMS,
    handler="oka.actions:write_alert",
    workspace=True,
)
_NOTE_PARAMS = {"type": "object", "properties": {"note": {"type": "string"}}}
_NOTE = Capability(
    method="append_note",
    risk=RiskTier.mutating,
    approval=ApprovalMode.auto,
    params_schema=_NOTE_PARAMS,
)


def _items(*capabilities: Capability) -> dict:
    return emission_json_schema(_OUTPUT, capabilities)["properties"]["proposals"]["items"]


def _proposal_contract() -> dict:
    schema = ActionProposal.model_json_schema()
    schema.pop("title", None)
    return schema


def _reply(*proposals: dict) -> str:
    return json.dumps({"proposals": list(proposals), "output": _EMPTY_OUTPUT})


def test_single_capability_shape_is_exact():
    expected = _proposal_contract()
    expected["properties"]["method"]["const"] = "write_budget_alert"
    expected["properties"]["params"] = _ALERT_PARAMS
    expected["required"] = ["method", "params", "rationale"]

    items = _items(_ALERT)

    assert items == expected
    assert "anyOf" not in items


def test_oka_message_typed_and_required():
    params = _items(_ALERT)["properties"]["params"]
    assert params["properties"]["message"] == {"type": "string"}
    assert params["required"] == ["message"]
    assert "params" in _items(_ALERT)["required"]


def test_descriptions_are_kept():
    properties = _items(_ALERT)["properties"]
    contract = _proposal_contract()["properties"]
    assert properties["method"]["description"] == contract["method"]["description"]
    assert properties["rationale"] == contract["rationale"]
    assert _items(_ALERT)["description"] == _proposal_contract()["description"]


def test_params_keep_their_own_descriptions():
    described = Capability(
        method="m",
        risk=RiskTier.read_only,
        approval=ApprovalMode.auto,
        params_schema={
            "type": "object",
            "description": "what to write",
            "properties": {"text": {"type": "string", "description": "the text"}},
        },
    )
    params = _items(described)["properties"]["params"]
    assert params["description"] == "what to write"
    assert params["properties"]["text"]["description"] == "the text"


def test_several_caps_one_branch_each():
    items = _items(_ALERT, _NOTE)

    assert set(items) == {"description", "anyOf"}
    assert items["description"] == _proposal_contract()["description"]
    branches = items["anyOf"]
    assert [b["properties"]["method"]["const"] for b in branches] == [
        "write_budget_alert",
        "append_note",
    ]
    assert [b["properties"]["params"] for b in branches] == [_ALERT_PARAMS, _NOTE_PARAMS]
    assert all("description" not in b and b["type"] == "object" for b in branches)


def test_each_branch_requires_what_it_needs():
    alert, note = _items(_ALERT, _NOTE)["anyOf"]
    assert alert["required"] == ["method", "params", "rationale"]
    # `{}` satisfies the note schema, so an omitted `params` stays allowed.
    assert note["required"] == ["method", "rationale"]


def test_no_capabilities_byte_identical():
    contract = _proposal_contract()
    expected = {
        "type": "object",
        "properties": {
            "proposals": {
                "type": "array",
                "items": contract,
                "description": "Capability invocations you propose (may be empty). "
                "Each travels a separate validate/approve/execute pipeline.",
            },
            "output": output_json_schema(_OUTPUT),
        },
        "required": ["proposals", "output"],
        "additionalProperties": False,
    }
    for schema in (emission_json_schema(_OUTPUT), emission_json_schema(_OUTPUT, [])):
        assert json.dumps(schema) == json.dumps(expected)


def test_empty_params_schema_stays_free_form():
    bare = Capability(method="noop", risk=RiskTier.read_only, approval=ApprovalMode.auto)
    items = _items(bare)
    contract = _proposal_contract()
    assert items["properties"]["params"] == contract["properties"]["params"]
    assert items["properties"]["method"]["const"] == "noop"
    assert items["required"] == ["method", "rationale"]


@pytest.mark.parametrize(
    "schema",
    [
        pytest.param(
            {"type": "object", "properties": {"a": {"$ref": "#/$defs/A"}}, "$defs": {"A": {"type": "string"}}},
            id="ref",
        ),
        pytest.param({"$id": "https://example.test/p", "type": "object"}, id="id"),
        pytest.param(
            {"type": "object", "properties": {"a": {"$anchor": "x", "type": "string"}}}, id="anchor"
        ),
        # The keyword sits inside a list, behind a clean sibling: only a walk of
        # every list member finds it.
        pytest.param(
            {
                "type": "object",
                "properties": {"a": {"anyOf": [{"type": "null"}, {"$ref": "#/$defs/A"}]}},
                "$defs": {"A": {"type": "string"}},
            },
            id="ref-in-list",
        ),
    ],
)
def test_self_referring_schema_not_embedded(schema):
    # Moved under the emission schema, a `$ref` would point into *its* document.
    cap = Capability(method="m", risk=RiskTier.read_only, approval=ApprovalMode.auto, params_schema=schema)
    items = _items(cap)
    assert items["properties"]["params"] == _proposal_contract()["properties"]["params"]
    assert items["properties"]["method"]["const"] == "m"


def test_projection_copies_the_params_schema():
    before = copy.deepcopy(_ALERT_PARAMS)
    items = _items(_ALERT)
    items["properties"]["params"]["properties"]["message"]["type"] = "integer"
    items["properties"]["params"]["required"].append("x")
    assert _ALERT.params_schema == before


def test_bad_params_still_rejected_by_parse():
    # The projection is decoration: enforcement stays in `parse_emission`, which
    # refuses what the typed schema also forbids, naming the param.
    missing = {"method": "write_budget_alert", "params": {}, "rationale": "r"}
    wrong = {"method": "write_budget_alert", "params": {"message": 7}, "rationale": "r"}
    invented = {"method": "write_budget_alert", "params": {"message": "m", "path": "/x"}, "rationale": "r"}
    for proposal, fragment in [
        (missing, "'message' is a required property"),
        (wrong, "params.message: 7 is not of type 'string'"),
        (invented, "Additional properties are not allowed"),
    ]:
        with pytest.raises(ValueError, match=fragment):
            parse_emission(_reply(proposal), _OUTPUT, [_ALERT])
    good = {"method": "write_budget_alert", "params": {"message": "m"}, "rationale": "r"}
    assert parse_emission(_reply(good), _OUTPUT, [_ALERT]).proposals[0].params == {"message": "m"}


def test_parse_ignores_the_projection():
    # A reply the typed schema would never spell is refused by parse alone: the
    # second capability's params under the first one's method.
    crossed = {"method": "write_budget_alert", "params": {"note": "n"}, "rationale": "r"}
    with pytest.raises(ValueError, match="'message' is a required property"):
        parse_emission(_reply(crossed), _OUTPUT, [_ALERT, _NOTE])


_EITHER_PARAMS = {  # `{}` fails it, though it has no top-level `required`
    "type": "object",
    "anyOf": [{"required": ["a"]}, {"required": ["b"]}],
}
_EITHER = Capability(
    method="either", risk=RiskTier.read_only, approval=ApprovalMode.auto, params_schema=_EITHER_PARAMS
)
_BARE = Capability(method="noop", risk=RiskTier.read_only, approval=ApprovalMode.auto)
# Not embeddable (it refers to itself by `$ref`): the projection leaves its params
# free-form while parse still holds them to the schema.
_REFERRING = Capability(
    method="refers",
    risk=RiskTier.read_only,
    approval=ApprovalMode.auto,
    params_schema={
        "type": "object",
        "properties": {"a": {"$ref": "#/$defs/A"}},
        "$defs": {"A": {"type": "string"}},
    },
)


def _schema_accepts(reply: str, *capabilities: Capability) -> bool:
    schema = emission_json_schema(_OUTPUT, capabilities)
    jsonschema.Draft202012Validator.check_schema(schema)
    return jsonschema.Draft202012Validator(schema).is_valid(json.loads(reply))


def _parse_accepts(reply: str, *capabilities: Capability) -> bool:
    try:
        parse_emission(reply, _OUTPUT, list(capabilities))
    except ValueError:
        return False
    return True


def _proposal(method: str, **params) -> dict:
    return {"method": method, "params": params, "rationale": "r"}


_ACCEPTED = [
    pytest.param((_ALERT,), _reply(), id="no-proposals"),
    pytest.param((_ALERT,), _reply(_proposal("write_budget_alert", message="m")), id="alert"),
    # params omitted (reads as `{}`) is fine where `{}` satisfies the schema: a
    # projection that always required it would refuse what parse accepts.
    pytest.param(
        (_NOTE,), _reply({"method": "append_note", "rationale": "r"}), id="omitted-params"
    ),
    pytest.param((_NOTE,), _reply(_proposal("append_note")), id="empty-params"),
    pytest.param((_NOTE,), _reply(_proposal("append_note", note="n", more=1)), id="open-params"),
    pytest.param(
        (_ALERT, _NOTE),
        _reply(_proposal("write_budget_alert", message="m"), _proposal("append_note", note="n")),
        id="each-branch",
    ),
    pytest.param(
        (_ALERT, _NOTE),
        _reply({"method": "append_note", "rationale": "r"}),
        id="omitted-in-union",
    ),
    pytest.param((_BARE,), _reply(_proposal("noop", anything=[1, 2])), id="free-form"),
    pytest.param((_BARE,), _reply({"method": "noop", "rationale": "r"}), id="free-omitted"),
    pytest.param((_EITHER,), _reply(_proposal("either", b=1)), id="either-given"),
    pytest.param((_REFERRING,), _reply(_proposal("refers", a="x")), id="ref-schema"),
]


@pytest.mark.parametrize(("capabilities", "reply"), _ACCEPTED)
def test_schema_accepts_what_parse_accepts(capabilities, reply):
    # Real replies against the projected schema and against parse: what parse
    # lets through the projection never refuses, or a guided decoder holding to
    # the projection would be told no for a reply the gate wanted.
    assert _parse_accepts(reply, *capabilities)
    assert _schema_accepts(reply, *capabilities)


_REJECTED = [
    pytest.param(
        (_ALERT,), _reply({"method": "write_budget_alert", "rationale": "r"}), id="omitted-required"
    ),
    pytest.param((_ALERT,), _reply(_proposal("write_budget_alert")), id="missing-message"),
    pytest.param((_ALERT,), _reply(_proposal("write_budget_alert", message=7)), id="wrong-type"),
    pytest.param(
        (_ALERT,), _reply(_proposal("write_budget_alert", message="m", path="/x")), id="invented"
    ),
    pytest.param((_ALERT,), _reply(_proposal("delete_everything")), id="undeclared-method"),
    pytest.param((_ALERT, _NOTE), _reply(_proposal("write_budget_alert", note="n")), id="crossed"),
    pytest.param((_EITHER,), _reply({"method": "either", "rationale": "r"}), id="either-omitted"),
]


@pytest.mark.parametrize(("capabilities", "reply"), _REJECTED)
def test_schema_rejects_what_it_types(capabilities, reply):
    # Where the projection speaks (method, required, type, closed keys) it says
    # no to what parse says no to, so the typed schema steers a model off it.
    assert not _parse_accepts(reply, *capabilities)
    assert not _schema_accepts(reply, *capabilities)

"""`_schema.py`'s JSON-Schema -> `FMGenerationSchema` mapper. The pure-Python
`maps_cleanly` tests need no library at all; the `test_native_*` tests call
the real native schema builder (`built_library` fixture) -- pure
data-structure construction, never `SystemLanguageModel`/
`LanguageModelSession`, so they are safe on the Mac under the maintainer's
device-only ruling and skip only for lack of a build, not for lack of a
model. Each native test reads the built schema back
(`FMGenerationSchemaGetJSONString`) and compares its structure -- types,
nesting, `required`, `enum` -- with the input's, after resolving the
builder's `$defs`/`$ref` spelling. The real shape is Loom's own
`emission_json_schema` for one capability with typed params.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError
from loom.contracts.action import ApprovalMode, RiskTier
from loom.contracts.bundle import Capability, OutputField, OutputFieldType, OutputSchema
from loom.inference.schema import emission_json_schema

from loom_apple_fm._schema import build_generation_schema, generation_schema_json, maps_cleanly

_FLAT_SCHEMA = {
    "type": "object",
    "properties": {
        "recommendation": {"type": "string", "description": "what to do"},
        "confidence": {"type": "number", "description": "0-1"},
        "urgent": {"type": "boolean", "description": "needs attention now"},
        "severity": {"type": "string", "description": "how bad", "enum": ["low", "high"]},
    },
    "required": ["recommendation", "confidence"],
    "additionalProperties": False,
}

# An object holding an array of objects, one of them holding an object and an
# array of objects: three levels, every spelling the mapper accepts.
_NESTED_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string", "description": "one line"},
        "tags": {"type": "array", "items": {"type": "string"}, "description": "labels"},
        "levels": {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}},
        "scores": {"type": "array", "items": {"type": "number"}},
        "counts": {"type": "array", "items": {"type": "integer"}},
        "owner": {
            "type": "object",
            "description": "who owns it",
            "properties": {"name": {"type": "string"}, "age": {"type": "integer"}},
            "required": ["name"],
        },
        "items": {
            "type": "array",
            "description": "the work items",
            "items": {
                "type": "object",
                "description": "one work item",
                "properties": {
                    "title": {"type": "string", "description": "short"},
                    "kind": {"type": "string", "enum": ["bug", "chore"]},
                    "steps": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"text": {"type": "string"}},
                            "required": ["text"],
                            "additionalProperties": False,
                        },
                    },
                    "assignee": {
                        "type": "object",
                        "properties": {"login": {"type": "string"}},
                        "required": ["login"],
                    },
                },
                "required": ["title", "steps"],
            },
        },
    },
    "required": ["summary", "items"],
    "additionalProperties": False,
}


def _proposal_item() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {"method": {"type": "string"}, "rationale": {"type": "string"}},
        "required": ["method", "rationale"],
    }


def _wrap(prop: Any) -> dict[str, Any]:
    return {"type": "object", "properties": {"x": prop}, "required": ["x"]}


def _capability(method: str, params_schema: dict[str, Any]) -> Capability:
    return Capability(
        method=method,
        risk=RiskTier.mutating,
        approval=ApprovalMode.human,
        params_schema=params_schema,
    )


# Oka's capability: the model supplies `message`, Loom supplies the folder.
_ALERT = _capability(
    "write_budget_alert",
    {
        "type": "object",
        "properties": {"message": {"type": "string"}},
        "required": ["message"],
        "additionalProperties": False,
    },
)
_NOTE = _capability(
    "append_note",
    {"type": "object", "properties": {"note": {"type": "string"}}, "required": ["note"]},
)


def _real_emission_schema(*capabilities: Capability) -> dict[str, Any]:
    """The wire shape `request_emission` really sends: Loom's own
    `emission_json_schema` for a bundle with these capabilities and three
    output fields, never restated here."""
    output_schema = OutputSchema(
        fields={
            "overdue_loans": OutputField(
                type=OutputFieldType.array,
                item_type=OutputFieldType.string,
                description="Loans overdue and never returned.",
            ),
            "next_action": OutputField(
                type=OutputFieldType.string, description="The single most useful next step."
            ),
        }
    )
    return emission_json_schema(output_schema, capabilities)


# --- pure mapping decisions --------------------------------------------------


def test_flat_scalar_schema_maps_cleanly():
    assert maps_cleanly(_FLAT_SCHEMA) is True


def test_non_object_schema_not_clean():
    assert maps_cleanly({"type": "array", "items": {"type": "string"}}) is False


def test_nested_schema_maps_cleanly():
    assert maps_cleanly(_NESTED_SCHEMA) is True


def test_nested_object_property_maps():
    nested = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}
    assert maps_cleanly(_wrap(nested)) is True


@pytest.mark.parametrize("item_type", ["string", "integer", "number"])
def test_array_of_scalars_maps(item_type):
    assert maps_cleanly(_wrap({"type": "array", "items": {"type": item_type}})) is True


def test_array_of_string_enum_maps():
    items = {"type": "string", "enum": ["a", "b"]}
    assert maps_cleanly(_wrap({"type": "array", "items": items})) is True


def test_array_of_objects_maps():
    assert maps_cleanly(_wrap({"type": "array", "items": _proposal_item()})) is True


def test_string_const_maps():
    assert maps_cleanly(_wrap({"type": "string", "const": "only"})) is True
    assert maps_cleanly(_wrap({"type": "array", "items": {"type": "string", "const": "a"}})) is True


@pytest.mark.parametrize(
    "prop",
    [
        {"type": "integer", "const": 1},
        {"type": "string", "const": 1},
        {"type": "string", "const": "a", "enum": ["a"]},
        {"type": "string", "const": "a\0b"},
        {"const": "a"},
    ],
)
def test_other_const_not_clean(prop):
    assert maps_cleanly(_wrap(prop)) is False


def test_array_of_booleans_not_clean():
    # The builder reads `array<boolean>` as a reference to a schema named
    # "boolean", which never exists: it must fall back, not map.
    assert maps_cleanly(_wrap({"type": "array", "items": {"type": "boolean"}})) is False


def test_array_of_arrays_not_clean():
    inner = {"type": "array", "items": {"type": "string"}}
    assert maps_cleanly(_wrap({"type": "array", "items": inner})) is False


@pytest.mark.parametrize(
    "prop",
    [
        {"type": "array"},
        {"type": "array", "items": [{"type": "string"}]},
        {"type": "array", "items": {"type": "string"}, "minItems": 1},
        {"type": "array", "items": {"type": "integer", "enum": [1, 2]}},
        {"type": "array", "items": {"type": "string", "format": "date"}},
    ],
)
def test_unmappable_array_not_clean(prop):
    assert maps_cleanly(_wrap(prop)) is False


@pytest.mark.parametrize(
    "free_form",
    [
        {"type": "object"},
        {"type": "object", "properties": {}},
        {"type": "object", "additionalProperties": True},
        {"type": "object", "additionalProperties": {"type": "string"}},
        {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": True},
    ],
)
def test_free_form_object_not_clean(free_form):
    # The builder's objects are closed: an object that may hold other keys,
    # or any keys at all, has no exact spelling.
    assert maps_cleanly(_wrap(free_form)) is False
    assert maps_cleanly(_wrap({"type": "array", "items": free_form})) is False
    assert maps_cleanly(free_form) is False


@pytest.mark.parametrize(
    "union",
    [
        {"anyOf": [_proposal_item(), _proposal_item()]},
        {"oneOf": [_proposal_item(), _proposal_item()]},
    ],
)
def test_union_not_clean(union):
    assert maps_cleanly(_wrap(union)) is False
    assert maps_cleanly(_wrap({"type": "array", "items": union})) is False


def test_closed_empty_object_maps():
    empty = {"type": "object", "properties": {}, "additionalProperties": False}
    assert maps_cleanly(_wrap(empty)) is True


def test_object_without_closure_maps():
    # pydantic leaves `additionalProperties` out of a model's schema; the
    # builder's closed object is a subset of it, so it maps.
    assert maps_cleanly(_wrap(_proposal_item())) is True


def test_date_formatted_string_not_clean():
    # Loom's own `OutputFieldType.date` projection (inference/schema.py's
    # `_SCALAR`): `format` is a key the mapper doesn't allow.
    schema = {
        "type": "object",
        "properties": {"deadline": {"type": "string", "format": "date"}},
    }
    assert maps_cleanly(schema) is False


@pytest.mark.parametrize(
    "prop",
    [
        {"$ref": "#/$defs/Other"},
        {"anyOf": [{"type": "string"}, {"type": "integer"}]},
        {"oneOf": [{"type": "string"}, {"type": "integer"}]},
        {"type": ["string", "null"]},
        {"type": "string", "pattern": "^a"},
        {"type": "string", "default": "a"},
        {"type": "integer", "minimum": 0},
        {"type": "string", "enum": []},
        {"type": "string", "enum": ["a", 1]},
        {"type": "integer", "enum": [1, 2]},
        {"type": "string", "description": 5},
        {"enum": ["a"]},
        {},
    ],
)
def test_unsupported_property_not_clean(prop):
    assert maps_cleanly(_wrap(prop)) is False


@pytest.mark.parametrize("key", ["$defs", "$schema", "oneOf", "pattern", "minProperties"])
def test_unknown_object_key_not_clean(key):
    nested = {"type": "object", "properties": {"a": {"type": "string"}}, key: {}}
    assert maps_cleanly(_wrap(nested)) is False
    assert maps_cleanly({**_FLAT_SCHEMA, key: {}}) is False


def test_required_must_name_properties():
    nested = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["b"]}
    assert maps_cleanly(_wrap(nested)) is False
    assert maps_cleanly({**_FLAT_SCHEMA, "required": ["ghost"]}) is False


def test_required_must_be_a_list_of_names():
    assert maps_cleanly({**_FLAT_SCHEMA, "required": "recommendation"}) is False
    assert maps_cleanly({**_FLAT_SCHEMA, "required": [1]}) is False


def test_title_is_ignored():
    schema = {
        "type": "object",
        "title": "Root",
        "properties": {"x": {"type": "string", "title": "X"}},
    }
    assert maps_cleanly(schema) is True


def test_non_text_title_not_clean():
    assert maps_cleanly(_wrap({"type": "string", "title": 5})) is False


def test_nul_in_a_name_not_clean():
    # `c_char_p` would cut it at the NUL.
    assert maps_cleanly({"type": "object", "properties": {"a\0b": {"type": "string"}}}) is False
    assert maps_cleanly(_wrap({"type": "string", "enum": ["a\0b"]})) is False


def test_empty_property_name_not_clean():
    assert maps_cleanly({"type": "object", "properties": {"": {"type": "string"}}}) is False


def test_properties_must_be_a_dict():
    assert maps_cleanly({"type": "object", "properties": [{"type": "string"}]}) is False
    assert maps_cleanly({"type": "object"}) is False


def test_non_dict_schema_not_clean():
    assert maps_cleanly([]) is False  # type: ignore[arg-type]
    assert maps_cleanly(_wrap("string")) is False


def test_nesting_depth_is_capped():
    schema: dict[str, Any] = {"type": "object", "properties": {"leaf": {"type": "string"}}}
    for _ in range(40):
        schema = {"type": "object", "properties": {"deeper": schema}}
    assert maps_cleanly(schema) is False


def test_moderate_depth_still_maps():
    schema: dict[str, Any] = {"type": "object", "properties": {"leaf": {"type": "string"}}}
    for _ in range(5):
        schema = {"type": "object", "properties": {"deeper": schema}}
    assert maps_cleanly(schema) is True


# --- Loom's real emission shape ----------------------------------------------


def test_real_shape_one_typed_cap_maps():
    real = _real_emission_schema(_ALERT)
    proposal = real["properties"]["proposals"]["items"]
    # Precondition, so a regression in the core's projection reads as one:
    assert proposal["properties"]["params"]["required"] == ["message"]
    assert proposal["properties"]["method"]["const"] == "write_budget_alert"
    assert proposal["required"] == ["method", "params", "rationale"]
    assert maps_cleanly(real) is True


def test_real_shape_several_caps_fall_back():
    # Several capabilities are an `anyOf`, which the builder cannot spell.
    real = _real_emission_schema(_ALERT, _NOTE)
    assert "anyOf" in real["properties"]["proposals"]["items"]
    assert maps_cleanly(real) is False


def test_real_shape_free_params_fall_back():
    open_cap = Capability(method="noop", risk=RiskTier.read_only, approval=ApprovalMode.auto)
    assert maps_cleanly(_real_emission_schema(open_cap)) is False


def test_real_shape_no_caps_falls_back():
    assert maps_cleanly(_real_emission_schema()) is False


def _declared(**fields: dict[str, Any]) -> dict[str, Any]:
    """The emission schema for output fields spelled as a bundle spells them
    (`string`, `integer`, `number`, `boolean`, `array`), with the one typed capability."""
    declared = OutputSchema.model_validate({"fields": {n: {"description": "d", **f} for n, f in fields.items()}})
    return emission_json_schema(declared, [_ALERT])


def test_declared_output_types_map():
    real = _declared(
        note={"type": "string"},
        count={"type": "integer"},
        ratio={"type": "number"},
        done={"type": "boolean"},
        names={"type": "array", "item_type": "string"},
        sizes={"type": "array", "item_type": "integer"},
    )
    assert maps_cleanly(real) is True
    output = real["properties"]["output"]["properties"]
    assert output["names"] == {"type": "array", "items": {"type": "string"}, "description": "d"}
    assert [output[n]["type"] for n in ("note", "count", "ratio", "done")] == ["string", "integer", "number", "boolean"]


@pytest.mark.parametrize(
    ("item_type", "clean"),
    [("string", True), ("integer", True), ("number", True), ("boolean", False), ("date", False)],
)
def test_declared_array_items_decide_mapping(item_type, clean):
    # The builder spells `array<string|integer|number>` only; a boolean or a dated element falls back.
    assert maps_cleanly(_declared(xs={"type": "array", "item_type": item_type})) is clean


def test_declared_date_falls_back():
    assert maps_cleanly(_declared(due={"type": "date"})) is False


@pytest.mark.parametrize("old", ["str", "list"])
def test_old_output_spellings_are_refused(old):
    # What a pre-`params_schema` bundle spelled: refused at load, never mapped.
    field = {"type": old, "item_type": "string", "description": "d"}
    with pytest.raises(ValidationError, match="is spelled"):
        OutputSchema.model_validate({"fields": {"xs": field}})


def test_nested_array_of_strings_is_refused():
    # A bundle cannot declare an array of arrays, so the emission schema never holds one.
    with pytest.raises(ValidationError, match="'array' of 'array' is not supported"):
        OutputField(type="array", item_type="array", description="d")
    nested = {"type": "array", "items": {"type": "array", "items": {"type": "string"}}}
    assert maps_cleanly(_wrap(nested)) is False  # and the mapper would fall back if a model sent one


# --- the native builder: schema construction only ----------------------------


def _canon_input(node: dict[str, Any]) -> dict[str, Any]:
    kind = node["type"]
    if kind == "object":
        return {
            "type": "object",
            "properties": {k: _canon_input(v) for k, v in node["properties"].items()},
            "required": sorted(node.get("required", [])),
            "additionalProperties": False,
        }
    if kind == "array":
        return {"type": "array", "items": _canon_input(node["items"])}
    if "const" in node:
        return {"type": kind, "enum": [node["const"]]}
    return {"type": kind, **({"enum": list(node["enum"])} if "enum" in node else {})}


def _canon_native(node: dict[str, Any], defs: dict[str, Any]) -> dict[str, Any]:
    if "$ref" in node:
        node = defs[node["$ref"].rsplit("/", 1)[1]]
    kind = node["type"]
    if kind == "object":
        assert node["additionalProperties"] is False
        return {
            "type": "object",
            "properties": {k: _canon_native(v, defs) for k, v in node["properties"].items()},
            "required": sorted(node["required"]),
            "additionalProperties": False,
        }
    if kind == "array":
        return {"type": "array", "items": _canon_native(node["items"], defs)}
    return {"type": kind, **({"enum": list(node["enum"])} if "enum" in node else {})}


def _assert_round_trips(library, schema: dict[str, Any], name: str = "Emission") -> dict[str, Any]:
    schema_ref = build_generation_schema(library, schema, name=name)
    assert schema_ref
    try:
        native = json.loads(generation_schema_json(library, schema_ref))
    finally:
        library.raw.FMRelease(schema_ref)
    assert _canon_native(native, native.get("$defs", {})) == _canon_input(schema)
    return native


def test_build_schema_none_when_not_clean(built_library):
    assert build_generation_schema(built_library, {"type": "array"}, name="x") is None
    assert build_generation_schema(built_library, {"type": "object"}, name="x") is None
    assert build_generation_schema(built_library, _wrap({"type": "object"}), name="x") is None


def test_native_flat_schema_round_trips(built_library):
    native = _assert_round_trips(built_library, _FLAT_SCHEMA, "Recommendation")
    assert native["properties"]["recommendation"]["description"] == "what to do"
    assert native["properties"]["severity"]["enum"] == ["low", "high"]
    assert sorted(native["required"]) == ["confidence", "recommendation"]


def test_native_nested_schema_round_trips(built_library):
    native = _assert_round_trips(built_library, _NESTED_SCHEMA)
    assert sorted(native["required"]) == ["items", "summary"]
    assert native["properties"]["tags"]["description"] == "labels"
    assert native["properties"]["levels"]["items"]["enum"] == ["a", "b"]
    # Each nested object is a root-level definition, three levels down too.
    assert len(native["$defs"]) == 4
    described = sorted(d["description"] for d in native["$defs"].values() if "description" in d)
    assert described == ["one work item", "who owns it"]


def test_native_required_survives_nesting(built_library):
    native = _assert_round_trips(built_library, _NESTED_SCHEMA)
    item = next(d for d in native["$defs"].values() if "title" in d["properties"])
    assert sorted(item["required"]) == ["steps", "title"]
    assert "assignee" in item["properties"] and "assignee" not in item["required"]
    owner = next(d for d in native["$defs"].values() if "age" in d["properties"])
    assert owner["required"] == ["name"]


def test_native_const_is_an_enum_of_one(built_library):
    native = _assert_round_trips(built_library, _wrap({"type": "string", "const": "only"}))
    assert native["properties"]["x"]["enum"] == ["only"]
    items = {"type": "string", "const": "a"}
    _assert_round_trips(built_library, _wrap({"type": "array", "items": items}))


def test_native_empty_closed_object(built_library):
    empty = {"type": "object", "properties": {}, "additionalProperties": False}
    native = _assert_round_trips(built_library, _wrap(empty))
    (definition,) = native["$defs"].values()
    assert definition["properties"] == {} and definition["required"] == []
    assert definition["additionalProperties"] is False
    _assert_round_trips(built_library, empty)  # as the root too


def test_native_real_shape_round_trips(built_library):
    real = _real_emission_schema(_ALERT)
    native = _assert_round_trips(built_library, real, "LoomEmission")

    proposal = next(d for d in native["$defs"].values() if "method" in d["properties"])
    # What the phone dropped: `rationale` and `params` are required by the
    # guided schema, and so is `message` inside `params`.
    assert sorted(proposal["required"]) == ["method", "params", "rationale"]
    assert sorted(native["required"]) == ["output", "proposals"]
    assert proposal["properties"]["method"]["enum"] == ["write_budget_alert"]
    params = native["$defs"][proposal["properties"]["params"]["$ref"].rsplit("/", 1)[1]]
    assert params["required"] == ["message"]
    assert params["properties"]["message"]["type"] == "string"


def test_native_declared_types_round_trip(built_library):
    real = _declared(
        note={"type": "string"},
        count={"type": "integer"},
        done={"type": "boolean"},
        names={"type": "array", "item_type": "string"},
    )
    native = _assert_round_trips(built_library, real, "Declared")
    assert sorted(native["required"]) == ["output", "proposals"]


def test_native_colliding_names_stay_apart(built_library):
    obj = {"type": "object", "properties": {"v": {"type": "string"}}, "required": ["v"]}
    schema = {
        "type": "object",
        "properties": {"a-b": obj, "a_b": obj, "a b": {"type": "array", "items": obj}},
        "required": ["a-b", "a_b", "a b"],
    }
    native = _assert_round_trips(built_library, schema)
    assert len(native["$defs"]) == 3


def test_native_odd_root_name_keeps_arrays(built_library):
    # An array's element type is read from `array<(\w+)>`: a root name with a
    # hyphen must not leak into the nested names, or the property would fall
    # through to an array of strings.
    schema = _wrap({"type": "array", "items": _proposal_item()})
    _assert_round_trips(built_library, schema, "my-root name")

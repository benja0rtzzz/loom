"""Derive the emission JSON Schema from a bundle's ``OutputSchema``.

The contract (`loom.contracts.bundle.OutputSchema` / `OutputField`) stays the
single source of truth; this module only *projects* it into JSON Schema for the
two consumers of that projection: the format instruction handed to the model and
the mandatory validation of what comes back. Proposals reuse
``ActionProposal.model_json_schema()`` for the same reason — generated off the
contract, never restated.
"""

from __future__ import annotations

import copy
from typing import Any, Sequence

from ..contracts.action import ActionProposal
from ..contracts.bundle import Capability, Choices, OutputField, OutputFieldType, OutputSchema

# Private on purpose in the contract; imported (not restated) so the builtin
# field names cannot drift between contract and projection.
from ..contracts.bundle import _BUILTIN_OUTPUT_FIELDS
from .params import params_errors

_SCALAR: dict[OutputFieldType, dict[str, Any]] = {
    OutputFieldType.string: {"type": "string"},
    OutputFieldType.integer: {"type": "integer"},
    OutputFieldType.number: {"type": "number"},
    OutputFieldType.boolean: {"type": "boolean"},
    OutputFieldType.date: {"type": "string", "format": "date"},
}

_BUILTIN_DESCRIPTIONS = {
    "recommendation": "What you conclude/recommend this cycle, addressed to the reader.",
    "rationale": "Why — the reasoning behind the recommendation.",
}


# A chat turn's own output field; a cycle's are `_BUILTIN_OUTPUT_FIELDS` (govlog 710: chosen by what started it).
REPLY_FIELD = "reply"
_REPLY_DESCRIPTION = "Your answer to the person you are talking with, in plain words."


def _field_schema(field: OutputField) -> dict[str, Any]:
    if field.type is OutputFieldType.enum:
        schema: dict[str, Any] = {"type": "string", "enum": list(field.values or [])}
    elif field.type is OutputFieldType.array:
        assert field.item_type is not None  # contract-validated: array entails item_type
        schema = {"type": "array", "items": dict(_SCALAR[field.item_type])}
    else:
        schema = dict(_SCALAR[field.type])
    schema["description"] = field.description
    return schema


def output_json_schema(output_schema: OutputSchema) -> dict[str, Any]:
    """JSON Schema for the ``output`` half of an emission: the built-in
    ``recommendation``/``rationale`` (always required) plus the declared typed
    fields. Closed world — an undeclared key is a validation failure, never
    silently accepted (the contract's "never coerced" rule)."""
    properties: dict[str, Any] = {
        name: {"type": "string", "description": _BUILTIN_DESCRIPTIONS[name]}
        for name in _BUILTIN_OUTPUT_FIELDS
    }
    required = list(_BUILTIN_OUTPUT_FIELDS)
    for name, field in output_schema.fields.items():
        properties[name] = _field_schema(field)
        if field.required:
            required.append(name)
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def turn_output_json_schema(choices: Choices | None = None) -> dict[str, Any]:
    """JSON Schema for the ``output`` half of a chat turn's emission: ``reply`` alone, required, closed
    world. A bundle's typed fields and ``rationale`` belong to cycles (notification templates read them
    off a cycle's output), so a turn carries none. A bundle that declares ``choices`` adds an optional
    ``choices`` list of its option ids, each named with its label; without the block the schema is
    unchanged."""
    properties: dict[str, Any] = {REPLY_FIELD: {"type": "string", "description": _REPLY_DESCRIPTION}}
    if choices is not None:
        listed = ", ".join(f"{o.id} ({o.label})" for o in choices.options)
        properties["choices"] = {
            "type": "array",
            "items": {"type": "string", "enum": [o.id for o in choices.options]},
            "maxItems": choices.max_per_turn,
            "uniqueItems": True,
            "description": f"Up to {choices.max_per_turn} of these option ids, in the order to offer them, "
            f"or none: {listed}.",
        }
    return {
        "type": "object",
        "properties": properties,
        "required": [REPLY_FIELD],
        "additionalProperties": False,
    }


# Keywords that point at another part of the document they sit in. Moved into the
# emission schema they would point at *its* root, so a params schema that has one
# is not embedded (see `_proposal_branch`).
_REFERENCING = frozenset(
    {"$ref", "$dynamicRef", "$recursiveRef", "$id", "$anchor", "$dynamicAnchor"}
)


def _self_contained(node: Any) -> bool:
    if isinstance(node, dict):
        return not _REFERENCING & node.keys() and all(_self_contained(v) for v in node.values())
    if isinstance(node, list):
        return all(_self_contained(v) for v in node)
    return True


def _proposal_branch(proposal_schema: dict[str, Any], capability: Capability) -> dict[str, Any]:
    """The shape of a proposal for ONE capability: the ``ActionProposal`` schema
    with ``method`` fixed to that capability and ``params`` typed by its
    ``params_schema`` (ADR 0003 §1: ``params_schema`` bounds what a proposal may carry).

    ``params`` joins ``required`` when an omitted one, which reads as ``{}``, would
    fail the schema: a model told only "optional" would leave out what the
    capability needs. An empty ``params_schema`` accepts anything, and one that
    refers to itself by ``$ref`` cannot be moved here, so both keep
    ``ActionProposal``'s own ``params`` (an object, free-form)."""
    branch = copy.deepcopy(proposal_schema)
    properties = branch["properties"]
    properties["method"] = {**properties["method"], "const": capability.method}
    schema = capability.params_schema
    if schema and _self_contained(schema):
        properties["params"] = copy.deepcopy(schema)
        if params_errors(schema, {}):
            wanted = {*branch.get("required", ()), "params"}
            branch["required"] = [name for name in properties if name in wanted]
    return branch


def _proposal_items(
    proposal_schema: dict[str, Any], capabilities: Sequence[Capability]
) -> dict[str, Any]:
    if not capabilities:
        return proposal_schema
    branches = [_proposal_branch(proposal_schema, c) for c in capabilities]
    if len(branches) == 1:
        return branches[0]
    described = (
        {"description": proposal_schema["description"]} if "description" in proposal_schema else {}
    )
    return {
        **described,
        "anyOf": [{k: v for k, v in b.items() if k != "description"} for b in branches],
    }


def emission_json_schema(
    output_schema: OutputSchema,
    capabilities: Sequence[Capability] = (),
    *,
    turn: bool = False,
    choices: Choices | None = None,
) -> dict[str, Any]:
    """JSON Schema for the whole per-cycle emission ``{proposals, output}``.

    Used verbatim in the format instruction; validation of a reply then runs
    piecewise (proposals via ``ActionProposal``, output via
    :func:`output_json_schema`) so errors name the offending part.

    ``capabilities``, when non-empty, makes each proposal one of the declared
    capabilities (illegal method names and params unspellable, ADR 0007 §1):
    ``{method: <its name>, params: <its params_schema>, rationale}``. One
    capability gives that single shape; several give ``anyOf`` over their
    shapes, one branch per method. Built from the
    generated ``ActionProposal`` schema, never forked from it. Schema-dict
    enforcement alone is decoration, not rejection —
    :func:`loom.inference.structured.parse_emission` enforces the same method set
    and the same ``params_schema`` in its own error list; this projection is the
    format-instruction half only. Empty (the default) leaves the schema
    byte-identical to a bundle declaring no capabilities.

    ``turn`` swaps the ``output`` half for a chat turn's (:func:`turn_output_json_schema`), which
    offers the bundle's ``choices`` when it declares them.
    """
    proposal_schema = ActionProposal.model_json_schema()
    proposal_schema.pop("title", None)
    return {
        "type": "object",
        "properties": {
            "proposals": {
                "type": "array",
                "items": _proposal_items(proposal_schema, capabilities),
                "description": "Capability invocations you propose (may be empty). "
                "Each travels a separate validate/approve/execute pipeline.",
            },
            "output": turn_output_json_schema(choices) if turn else output_json_schema(output_schema),
        },
        "required": ["proposals", "output"],
        "additionalProperties": False,
    }

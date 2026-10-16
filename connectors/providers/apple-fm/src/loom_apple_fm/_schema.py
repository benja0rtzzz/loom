"""JSON Schema -> `FMGenerationSchemaRef`, best-effort: `DynamicGenerationSchema`
where Loom's output schema maps cleanly, else `prompt_fallback`. `transport.py`
calls `build_generation_schema` on the
emission schema parsed out of the conversation's format-instruction system
message (`loom.inference.structured.format_instruction`, DESIGN.md §5).
`None` means plain `respond()`: Loom's mandatory validation covers either
path identically, so a wrong "doesn't map" only costs a retry, while a wrong
"maps cleanly" would silently constrain the model to the wrong shape. So only
what the native builder expresses exactly maps (objects, scalars, string
enums and string `const`, arrays of scalars or objects, nested, `required`
honored); the rest falls back: a free-form object (its objects are closed),
`anyOf`/`oneOf` (it has no union), `$ref`, `format`. The emission schema maps
when it has exactly one capability with typed params
(`loom.inference.schema.emission_json_schema`). The evidence is the builder's
source (`FoundationModelsCBindings.swift`, pinned by `native/build.sh`).
"""

from __future__ import annotations

import ctypes
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ._bindings import FoundationModelsLibrary

#: JSON Schema `type` -> Foundation Models' `Generable` type name
#: (`FMGenerationSchemaPropertyCreate`'s `typeName`). Verified against the
#: builder's own switch (`FoundationModelsCBindings.swift`'s
#: `buildDynamicSchemaProperty`, not guessed): anything NOT matching one of
#: its known cases ("string", "number"/"float"/"double", "integer"/"int",
#: "boolean"/"bool", "array<...>") falls through to "assume it's a
#: reference to another schema" -- capitalized Swift type names ("String",
#: "Int", ...) hit exactly that fallback and fail at build time with
#: "contains undefined references" (caught by
#: test_schema_mapping.py's native round-trip test against a real build,
#: not asserted from reading the header alone). JSON Schema's own type
#: words happen to already be valid cases, so this is the identity map.
_SCALAR_TYPE_NAMES = {
    "string": "string",
    "integer": "integer",
    "number": "number",
    "boolean": "boolean",
}

#: Scalars an array can hold: `buildDynamicSchemaProperty` spells exactly
#: `array<string>`, `array<integer>` and `array<number>`. `array<boolean>`
#: lands in its "array of a referenced type" branch instead -- a reference to
#: a schema named "boolean" that never exists ("contains undefined
#: references", probed against a real build) -- so it falls back.
_ARRAY_ITEM_TYPES = ("string", "integer", "number")

#: Keywords that annotate and never constrain: dropping one (the builder
#: keeps a `description` only where `buildDynamicSchemaProperty` passes it
#: on) cannot change which values validate. `title` is pydantic's stamp on
#: every field of `ActionProposal.model_json_schema()`.
_ANNOTATIONS = frozenset({"description", "title"})

#: A node deeper than this is refused, not recursed into: the schema text
#: comes out of a chat message, so its depth is not ours to trust.
_MAX_DEPTH = 16


class _Unmappable(Exception):
    """Internal: this schema node has no exact native spelling."""


def _need(ok: bool) -> None:
    if not ok:
        raise _Unmappable


@dataclass(frozen=True)
class _Scalar:
    json_type: str
    choices: tuple[str, ...] = ()  # a string `enum` -> `...AddAnyOfGuide`


@dataclass(frozen=True)
class _Array:
    item: "_Scalar | _Object"


@dataclass(frozen=True)
class _Property:
    name: str
    description: str | None
    optional: bool
    shape: "_Scalar | _Array | _Object"


@dataclass(frozen=True)
class _Object:
    name: str  # the native schema's name: how a property refers to it
    description: str | None
    properties: tuple[_Property, ...]


def _text(value: Any) -> str:
    # `c_char_p` ends at a NUL, so a string holding one would be silently cut.
    _need(isinstance(value, str) and "\0" not in value)
    return value


def _annotations(node: dict[str, Any]) -> str | None:
    """Checks the annotation keywords are plain text; returns `description`."""
    if "title" in node:
        _text(node["title"])
    return _text(node["description"]) if "description" in node else None


def _schema_name(parent: str, prop_name: str, used: set[str]) -> str:
    """A unique native schema name for the object under `prop_name`. Always
    `\\w+`: `buildDynamicSchemaProperty` reads an array's element type out of
    `array<(\\w+)>`, and a name with any other character would make it fall
    through to an array of strings -- the wrong shape, silently."""
    base = re.sub(r"[^0-9A-Za-z_]", "_", f"{parent}_{prop_name}")
    name, n = base, 1
    while name in used:
        n += 1
        name = f"{base}_{n}"
    used.add(name)
    return name


def _plan_scalar(node: dict[str, Any]) -> _Scalar:
    kind = node.get("type")
    _need(isinstance(kind, str) and kind in _SCALAR_TYPE_NAMES)
    _need(set(node) <= {"type", "enum", "const"} | _ANNOTATIONS)
    _annotations(node)
    if "const" in node:
        # One value is an enum of one: how a capability's `method` is pinned.
        _need("enum" not in node and kind == "string")
        return _Scalar(kind, (_text(node["const"]),))
    if "enum" not in node:
        return _Scalar(kind)
    choices = node["enum"]
    _need(kind == "string" and isinstance(choices, list) and len(choices) > 0)
    return _Scalar(kind, tuple(_text(c) for c in choices))


def _plan_item(
    node: Any, parent: str, prop_name: str, used: set[str], depth: int
) -> "_Scalar | _Object":
    _need(isinstance(node, dict))
    kind = node.get("type")
    if kind == "object":
        return _plan_object(node, _schema_name(parent, prop_name, used), used, depth + 1)
    _need(isinstance(kind, str) and kind in _ARRAY_ITEM_TYPES)
    return _plan_scalar(node)


def _plan_property(
    prop_name: str, node: Any, optional: bool, parent: str, used: set[str], depth: int
) -> _Property:
    _need(_text(prop_name) != "" and isinstance(node, dict))
    kind = node.get("type")
    description = _annotations(node)
    shape: _Scalar | _Array | _Object
    if kind == "array":
        _need(set(node) <= {"type", "items"} | _ANNOTATIONS)
        shape = _Array(_plan_item(node.get("items"), parent, prop_name, used, depth))
    elif kind == "object":
        shape = _plan_object(node, _schema_name(parent, prop_name, used), used, depth + 1)
    else:
        shape = _plan_scalar(node)
    return _Property(prop_name, description, optional, shape)


def _plan_object(
    node: Any, name: str, used: set[str], depth: int, description: str | None = None
) -> _Object:
    _need(depth <= _MAX_DEPTH and isinstance(node, dict) and node.get("type") == "object")
    _need(set(node) <= {"type", "properties", "required", "additionalProperties"} | _ANNOTATIONS)
    properties = node.get("properties")
    _need(isinstance(properties, dict))
    # The builder's objects are closed (`additionalProperties: false` in every
    # schema it emits). A closed guided object is a subset of an object that
    # does not say, so an absent keyword maps; `true` or a schema asks for
    # keys the builder cannot spell, and a bare `{"type": "object"}` is a
    # free-form map that the builder's empty object would force to `{}`.
    if "additionalProperties" in node:
        _need(node["additionalProperties"] is False)
    else:
        _need(len(properties) > 0)
    required = node.get("required", [])
    _need(
        isinstance(required, list)
        and all(isinstance(r, str) and r in properties for r in required)
    )
    planned = tuple(
        _plan_property(prop_name, prop, prop_name not in required, name, used, depth)
        for prop_name, prop in properties.items()
    )
    return _Object(name, description or _annotations(node), planned)


def _plan(schema: Any, name: str, description: str | None = None) -> _Object | None:
    try:
        return _plan_object(schema, name, {name}, 0, description)
    except _Unmappable:
        return None


def maps_cleanly(schema: dict[str, Any]) -> bool:
    """`True` iff `build_generation_schema` can spell `schema` exactly: a
    `type: object` whose properties are scalars (a string with `enum`, or `const`
    as an enum of one, maps to `FMGenerationSchemaPropertyAddAnyOfGuide`),
    arrays of string/integer/number (strings may carry `enum`) or of objects, or
    objects, nested to any depth. `required` and `description` are honored;
    `title` is ignored. `$ref`, `anyOf`/`oneOf`, `format`, an
    `additionalProperties` other than `false` (absent maps), an object that
    declares no property and does not say `additionalProperties: false` (a
    free-form object), an array of arrays or of booleans, and every key not
    named here are "not clean" -- conservative on purpose (module docstring)."""
    return _plan(schema, "Schema") is not None


def _type_name(shape: "_Scalar | _Array | _Object") -> str:
    if isinstance(shape, _Scalar):
        return _SCALAR_TYPE_NAMES[shape.json_type]
    if isinstance(shape, _Array):
        return f"array<{_type_name(shape.item)}>"
    return shape.name


def _fill(
    raw: ctypes.CDLL, schema_ref: int, obj: _Object, root_ref: int, held: list[int]
) -> None:
    """Adds `obj`'s properties to `schema_ref`; each nested object becomes
    its own native schema, registered on `root_ref`. Flat on the root, never
    on its parent: `GenerationSchemaBuilder.buildSchema` takes `dependencies`
    from the root's own list only, so a schema registered anywhere deeper is
    an "undefined reference" at build time (probed against a real build).
    Every ref created here goes onto `held`: whatever adds it keeps its own
    strong reference (a Swift array), so the creator's +1 is released by the
    caller once the tree is built."""
    for prop in obj.properties:
        prop_ref = raw.FMGenerationSchemaPropertyCreate(
            prop.name.encode("utf-8"),
            prop.description.encode("utf-8") if prop.description else None,
            _type_name(prop.shape).encode("utf-8"),
            prop.optional,
        )
        held.append(prop_ref)
        element = prop.shape.item if isinstance(prop.shape, _Array) else prop.shape
        if isinstance(element, _Scalar) and element.choices:
            choices = (ctypes.c_char_p * len(element.choices))(
                *(c.encode("utf-8") for c in element.choices)
            )
            # `wrapped` puts the guide on an array's elements
            # (`PropertyGuide.element`); unwrapped it guides the string itself.
            raw.FMGenerationSchemaPropertyAddAnyOfGuide(
                prop_ref, choices, len(element.choices), isinstance(prop.shape, _Array)
            )
        raw.FMGenerationSchemaAddProperty(schema_ref, prop_ref)
        if isinstance(element, _Object):
            child_ref = raw.FMGenerationSchemaCreate(
                element.name.encode("utf-8"),
                element.description.encode("utf-8") if element.description else None,
            )
            held.append(child_ref)
            _fill(raw, child_ref, element, root_ref, held)
            raw.FMGenerationSchemaAddReferenceSchema(root_ref, child_ref)


def build_generation_schema(
    library: "FoundationModelsLibrary",
    schema: dict[str, Any],
    *,
    name: str,
    description: str | None = None,
) -> int | None:
    """Builds a native `FMGenerationSchemaRef` for `schema` via the real C
    ABI (never a text template) when `maps_cleanly(schema)`; `None`
    otherwise, for the caller to fall back to `prompt_fallback`. The
    returned ref is retained (`Unmanaged.passRetained` on the Swift side,
    per the header's memory-management convention) -- the caller releases
    it with `FMRelease` once done with it; that one release frees the whole
    tree, whose nested schemas and properties it holds.
    """
    root = _plan(schema, name, description)
    if root is None:
        return None

    raw = library.raw
    root_ref = raw.FMGenerationSchemaCreate(
        root.name.encode("utf-8"),
        root.description.encode("utf-8") if root.description else None,
    )
    held: list[int] = []
    try:
        _fill(raw, root_ref, root, root_ref, held)
    except BaseException:
        raw.FMRelease(root_ref)
        raise
    finally:
        for ref in held:
            raw.FMRelease(ref)
    return root_ref


def generation_schema_json(library: "FoundationModelsLibrary", schema_ref: int) -> str:
    """Reads a native schema back as its JSON Schema string
    (`FMGenerationSchemaGetJSONString`) -- used by the Mac-side schema test
    to check `build_generation_schema`'s output against the real native
    builder, not a Python re-implementation of it. Frees the native
    allocation either way (see `_bindings.py`'s `restype` note)."""
    raw = library.raw
    err_code = ctypes.c_int(0)
    err_desc = ctypes.c_char_p()
    ptr = raw.FMGenerationSchemaGetJSONString(
        schema_ref, ctypes.byref(err_code), ctypes.byref(err_desc)
    )
    if not ptr:
        detail = err_desc.value.decode("utf-8") if err_desc.value else f"error code {err_code.value}"
        if err_desc.value:
            raw.FMFreeString(err_desc)
        raise RuntimeError(f"FMGenerationSchemaGetJSONString failed: {detail}")
    text = ctypes.cast(ptr, ctypes.c_char_p).value
    raw.FMFreeString(ptr)
    assert text is not None
    return text.decode("utf-8")

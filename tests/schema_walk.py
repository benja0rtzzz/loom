"""The schema walk the schema tests share: what the Bundle reaches, v1's live surface, and what breaks it.

The models and enums are the ones the schema doc renders (`_collect_all_models` of the render script, loaded here by
path) and the models typing an adapter's `options`, so the doc and the tests agree about what the schema is. `surface`
writes a set of them as plain data: per model, each field a bundle spells with its type and default; per enum, its
members. `refused` reads what the load-time checks reserve (ADR 0007 §7), which v1 does not promise. `breaks` says what
the code did to a recorded floor that a v1 bundle would notice (ADR 0002 rules 2 and 3). `python -m tests.schema_walk`
prints the live surface in the floor's format; it writes nothing, so a floor changes only by an edit someone reads.
"""

from __future__ import annotations

import ast
import dataclasses
import enum
import functools
import importlib.util
import json
import re
import types
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Annotated, Any, Literal, Union, get_args, get_origin

from pydantic import BaseModel, ValidationError
from pydantic_core import to_jsonable_python

from loom.contracts import AdapterConfig, Bundle
from loom.contracts.adapter import NativeOptions, SingerOptions

Surface = tuple[dict[str, dict[str, tuple[str, str]]], dict[str, dict[str, Any]]]
# Bare words in a default's place: a real default is JSON text, so none of them can read like one.
REQUIRED, COMPUTED, UNBUILDABLE = "required", "computed", "unbuildable"
_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "render-schema.py"
_WHOLE_FIELD = re.compile(r"([a-z_]\w*(?:\.[a-z_]\w*)+) has no runtime reader yet")  # ADR 0007 §7's wording for a field


@functools.cache
def render_schema() -> Any:
    """The render script as a module: the walk and the refusal reader the doc uses."""
    spec = importlib.util.spec_from_file_location("render_schema", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# `AdapterConfig.options` is a plain map in the bundle, so the walk never reaches the models that type its keys; their fields
# are still what a v1 bundle spells there (`HONORED_OPTIONS` is built from them).
OPTION_MODELS: dict[str, type] = {"NativeOptions": NativeOptions, "SingerOptions": SingerOptions}


def reached() -> dict[str, type]:
    """Every model and enum the Bundle reaches by name, the adapter side and `Principal` included (what the schema doc
    renders), and the models that type an adapter's `options` keys."""
    walked = {name: cls for name, cls in render_schema()._collect_all_models().items() if isinstance(cls, type)}
    return dict(sorted({**walked, **OPTION_MODELS}.items()))


def is_enum(cls: type) -> bool:
    return issubclass(cls, enum.Enum)


def keys(models: Mapping[str, type]) -> list[str]:
    """`Model.field` (the Python name) for each field and `Enum.member` for each member."""
    return [f"{name}.{part}" for name, cls in sorted(models.items())
            for part in (cls.__members__ if is_enum(cls) else cls.model_fields)]


# --- the surface ----------------------------------------------------------------------------------


def _constraint(meta: Any) -> str:
    func = getattr(meta, "func", None)
    if callable(func):  # a validator: its identity is what a bundle meets
        return f"{type(meta).__name__}:{func.__module__}.{func.__qualname__}"
    if dataclasses.is_dataclass(meta):
        given = ", ".join(f"{f.name}={getattr(meta, f.name)!r}" for f in dataclasses.fields(meta) if getattr(meta, f.name) is not None)
        return f"{type(meta).__name__}({given})"
    return repr(meta)


def _annotated(base: str, constraints: Iterable[str]) -> str:
    kept = sorted(constraints)
    return f"Annotated[{base}, {', '.join(map(repr, kept))}]" if kept else base


def type_text(tp: Any, drop: frozenset[str] = frozenset()) -> str:
    """A type as an expression `ast` reads back: unions and Literal values sorted, a constraint a string inside
    `Annotated`; a model named in `drop` leaves the unions it is in."""
    origin, args = get_origin(tp), get_args(tp)
    if tp is None or tp is type(None):
        return "None"
    if origin is Annotated:
        return _annotated(type_text(args[0], drop), map(_constraint, args[1:]))
    if origin is Literal:
        return f"Literal[{', '.join(sorted(repr(a) for a in args))}]"
    if origin in (Union, types.UnionType):
        kept = [type_text(a, drop) for a in args if getattr(a, "__name__", None) not in drop]
        return " | ".join(sorted(kept, key=lambda text: (text == "None", text)))
    if hasattr(tp, "__value__"):  # a `type X = ...` alias
        return type_text(tp.__value__, drop)
    if origin is not None:
        return f"{origin.__name__}[{', '.join(type_text(a, drop) for a in args)}]"
    return tp.__name__ if isinstance(tp, type) else str(tp).removeprefix("typing.")


def _classes(annotation: Any) -> list[type]:
    """The models an annotation names, through Optional, Annotated, list, dict and union."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return [annotation]
    inner = get_args(annotation)[:1] if get_origin(annotation) is Annotated else get_args(annotation)
    return [cls for arg in inner for cls in _classes(arg)]


def _plain(value: Any) -> Any:
    """A default as JSON data. A model keeps only the fields it was built with, so a field added to it is no change."""
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", exclude_unset=True)
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return to_jsonable_python(value)


def default_text(info: Any) -> str:
    """What a bundle gets when it leaves the field out, as JSON: `required`; `computed` for a factory that wants the
    validated data; `unbuildable` when the model it builds no longer builds from nothing. When the field's type holds
    several models (a union), the default names the class it is."""
    if info.is_required():
        return REQUIRED
    value = info.default
    if info.default_factory is not None:
        try:
            value = info.default_factory()
        except TypeError:
            return COMPUTED
        except ValidationError:  # a field added required to the model it defaults to: no bundle can leave it out
            return UNBUILDABLE
    shown = _plain(value)
    if isinstance(value, BaseModel) and len(_classes(info.annotation)) > 1:
        shown = {"@class": type(value).__name__, **shown}
    return json.dumps(shown, sort_keys=True)


def surface(models: Mapping[str, type], refused: frozenset[str] = frozenset()) -> Surface:
    """({model: {spelling: (type, default)}}, {enum: {member: value}}), without the spellings in `refused`."""
    shapes: dict[str, dict[str, tuple[str, str]]] = {}
    members: dict[str, dict[str, Any]] = {}
    drop = frozenset(name for name in refused if "." not in name)
    for name, cls in sorted(models.items()):
        if name in refused:
            continue
        if is_enum(cls):
            members[name] = {m: v.value for m, v in cls.__members__.items() if f"{name}.{m}" not in refused}
            continue
        shapes[name] = {}
        for field, info in cls.model_fields.items():
            if f"{name}.{field}" in refused:
                continue
            constraints = [*map(_constraint, info.metadata), *([f"discriminator={info.discriminator}"] if info.discriminator else [])]
            shapes[name][info.alias or field] = (_annotated(type_text(info.annotation, drop), constraints), default_text(info))
    return shapes, members


# --- what the load-time checks reserve --------------------------------------------------------------


def _model_at(owner: type, path: list[str]) -> type:
    """The one model a dotted path of field names leads to from `owner`."""
    model = owner
    for part in path:
        if part not in model.model_fields:
            raise RuntimeError(f"a refusal names {part!r}, which is no field of {model.__name__}")
        found = _classes(model.model_fields[part].annotation)
        if len(found) != 1:
            raise RuntimeError(f"a refusal names {part!r} of {model.__name__}, which holds {len(found)} models: it cannot say which")
        model = found[0]
    return model


def refused_by(owner: type, refusals: Iterable[Any]) -> set[str]:
    """What `owner`'s refusals reserve whole, as `Model.field` or a model name. A refusal of some values of a field says
    nothing here: the field is live (the enum members come from `reserved_members`)."""
    found: set[str] = set()
    for refusal in refusals:
        whole = _WHOLE_FIELD.match(refusal.text)
        if whole:  # "audit.archive_after has no runtime reader yet"
            *path, field = whole.group(1).split(".")
            model = _model_at(owner, path)
            if field not in model.model_fields:
                raise RuntimeError(f"{refusal.text!r}: {field!r} is no field of {model.__name__}")
            found.add(f"{model.__name__}.{field}")
        if refusal.unit == "field":  # a guard over the items of a list: the fields it names
            found |= {f"{_model_at(owner, refusal.subject.split('.')).__name__}.{name}" for name in refusal.reserved}
        if refusal.subject.endswith(".policy") and refusal.reserved and refusal.universe:  # whole classes of a union
            *path, field = refusal.subject.split(".")[:-1]
            union = _classes(_model_at(owner, path).model_fields[field].annotation)
            found |= {cls.__name__ for cls in union if render_schema()._policy(cls) in refusal.reserved}
    return found


def refused() -> frozenset[str]:
    """Every spelling the load-time checks of the Bundle and of an adapter reserve: `Model.field`, `Enum.member` or a
    model name. It is the doc's own reading of the validators; a refusal it cannot place raises, never goes missing."""
    render = render_schema()
    found: set[str] = {f"{enum_name}.{member}" for enum_name, members in render.reserved_members().items() for member in members}
    for owner in (Bundle, AdapterConfig):
        found |= refused_by(owner, render._refusals(owner))
    return frozenset(found)


def live_surface() -> Surface:
    """The surface of the code now: everything a v1 bundle may spell."""
    return surface(reached(), refused())


# --- what a change did to a floor -----------------------------------------------------------------------


def _members(node: ast.expr) -> list[ast.expr]:
    return [*_members(node.left), *_members(node.right)] if isinstance(node, ast.BinOp) else [node]


def _unwrap(node: ast.expr) -> tuple[ast.expr, set[str]]:
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id == "Annotated":
        base, *meta = node.slice.elts
        return base, {m.value for m in meta}
    return node, set()


def _newcomer(node: ast.expr, models: set[str]) -> bool:
    """A union member that leaves what a v1 bundle read alone: None, or a model (a new policy)."""
    return (isinstance(node, ast.Constant) and node.value is None) or (isinstance(node, ast.Name) and node.id in models)


def _same_or_wider(floor: ast.expr, now: ast.expr, models: set[str]) -> bool:
    """Whether `now` still reads every value `floor` did, the way a bundle spells it: the same type, a Literal with more
    values, a union with None or a model more, fewer constraints, and any of these inside a list or dict."""
    (base, held), (current, kept) = _unwrap(floor), _unwrap(now)
    if not kept <= held:
        return False
    if ast.dump(base) == ast.dump(current):
        return True
    old, new = _members(base), _members(current)
    if len(old) > 1 or len(new) > 1:
        extra = [m for m in new if not any(_same_or_wider(o, m, models) for o in old)]
        return all(any(_same_or_wider(o, m, models) for m in new) for o in old) and all(_newcomer(m, models) for m in extra)
    if isinstance(base, ast.Subscript) and isinstance(current, ast.Subscript) and ast.dump(base.value) == ast.dump(current.value):
        a, b = ([*n.slice.elts] if isinstance(n.slice, ast.Tuple) else [n.slice] for n in (base, current))
        if isinstance(base.value, ast.Name) and base.value.id == "Literal":
            return {ast.dump(x) for x in a} <= {ast.dump(x) for x in b}
        return len(a) == len(b) and all(_same_or_wider(x, y, models) for x, y in zip(a, b))
    return False


def breaks(floor: Surface, now: Surface) -> list[str]:
    """What `now` did to `floor` that a v1 bundle notices: a field or member removed or renamed, a type narrowed, an
    optional field made required, a default changed, a required field added. An optional field, an enum value, a Literal
    value or a union model added is no change."""
    (old_models, old_enums), (new_models, new_enums) = floor, now
    out = []
    for model, fields in sorted(old_models.items()):
        if model not in new_models:
            out.append(f"{model}: gone (removed, renamed, or no longer reached)")
            continue
        for spelling, (kind, default) in sorted(fields.items()):
            if spelling not in new_models[model]:
                out.append(f"{model}.{spelling}: removed, renamed or now refused at load")
                continue
            new_kind, new_default = new_models[model][spelling]
            if not _same_or_wider(ast.parse(kind, mode="eval").body, ast.parse(new_kind, mode="eval").body, set(new_models)):
                out.append(f"{model}.{spelling}: retyped {kind} -> {new_kind}")
            if default != REQUIRED and new_default == REQUIRED:
                out.append(f"{model}.{spelling}: now required")
            elif default != REQUIRED and new_default != default:
                out.append(f"{model}.{spelling}: default changed {default} -> {new_default}")
        out += [f"{model}.{spelling}: added required (a v1 bundle lacks it)" for spelling, (_, default) in sorted(new_models[model].items())
                if default == REQUIRED and spelling not in fields]
    for name, members in sorted(old_enums.items()):
        if name not in new_enums:
            out.append(f"{name}: gone (removed, renamed, or no longer reached)")
            continue
        for member, value in sorted(members.items()):
            if member not in new_enums[name]:
                out.append(f"{name}.{member}: removed, renamed or now refused at load")
            elif new_enums[name][member] != value:
                out.append(f"{name}.{member}: value {value!r} -> {new_enums[name][member]!r}")
    return out


# --- the floor's text ---------------------------------------------------------------------------------------

HEADER = '''"""v1's live surface: the floor the freeze test holds the contracts to (ADR 0002 rules 2 and 3).

Plain data, kept by hand: each field a v1 bundle may spell with its type and default, and each enum member, minus what a
load-time check refuses. The code may grow past it (an optional field, an enum value) and may not remove, rename, retype
or require anything listed here, or change a default. A breaking change therefore lands only as an edit of this file,
which a reviewer reads. Nothing regenerates it: `python -m tests.schema_walk` prints the live surface in this format, to
copy a newly honored field in. A default is JSON text; `required` and `computed` are bare words.
"""
'''


def floor_text(shape: Surface) -> str:
    """The floor module for a surface: the header and two literals, one line per field or enum."""
    models, enums = shape
    lines = [HEADER, "MODELS = {"]
    for model, fields in models.items():
        lines.append(f"    {model!r}: {{")
        lines += [f"        {spelling!r}: {value!r}," for spelling, value in sorted(fields.items())]
        lines.append("    },")
    lines += ["}", "", "ENUMS = {"]
    lines += [f"    {name!r}: {dict(sorted(members.items()))!r}," for name, members in enums.items()]
    return "\n".join([*lines, "}", ""])


if __name__ == "__main__":
    print(floor_text(live_surface()), end="")

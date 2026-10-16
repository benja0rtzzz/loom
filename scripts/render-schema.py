#!/usr/bin/env python3
"""Render the Bundle schema as human-readable Markdown.

This script generates docs/schema.md from src/loom/contracts/. Every model and enum
the `Bundle` reaches gets a section: the types are found by walking the field
annotations (lists, dicts, unions and `Annotated` included), so a type added to a field
is in the doc with no list to keep. What the runtime does not honor yet is stated once,
up front, from the load-time validators (`_refuse_unhonored`), in their own words.
The output is fully deterministic (sorted, no timestamps) and can be
byte-stable across runs. Each class renders its full docstring; an enum
member renders its source comment -- the trailing `#` comment on the
member's line plus any comment-only lines directly below it. A member with
no trailing comment has none, so a commented-out member is never attached.

Generated doc must be kept in sync via pre-commit hook when contracts change.
"""

import ast
import enum
import inspect
import io
import json
import re
import sys
import tokenize
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, get_args, get_origin

# Add src to path so we can import loom
_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "src"))

from pydantic import BaseModel

from loom.contracts.action import Principal
from loom.contracts import duration as duration_module
from loom.contracts.adapter import HONORED_OPTIONS, NATIVE_FORMATS, AdapterConfig
from loom.contracts.bundle import Bundle
from loom.contracts.duration import Duration


def _type_name(tp: Any) -> str:
    """Convert a type annotation to a readable string."""
    origin = get_origin(tp)
    args = get_args(tp)

    if tp == Duration:
        return "Duration"
    if origin is Annotated:
        return _type_name(args[0])
    if tp is type(None):
        return "None"
    if hasattr(tp, "__name__"):
        name = tp.__name__
    else:
        name = str(tp)

    # Handle Optional (Union[X, None])
    if origin is not None:
        if "Union" in str(origin):
            return " | ".join(_type_name(arg) for arg in args)
        if origin is list:
            if args:
                return f"list[{_type_name(args[0])}]"
            return "list"
        if origin is dict:
            if len(args) >= 2:
                return f"dict[{_type_name(args[0])}, {_type_name(args[1])}]"
            return "dict"

    return name


def _own_doc(obj: Any) -> str:
    """The docstring a loom class itself defines, cleaned; "" otherwise.

    Never an inherited or stdlib/typing docstring (e.g. an `Annotated` alias's),
    whose text varies by Python version and says nothing about the bundle.
    """
    if not (isinstance(obj, type) and obj.__module__.startswith("loom.")):
        return ""
    doc = vars(obj).get("__doc__")
    return inspect.cleandoc(doc) if isinstance(doc, str) else ""


def _escape_markdown(text: str) -> str:
    """Escape special markdown characters in descriptions."""
    # Replace pipes with escaped version to avoid table parsing issues
    return text.replace("|", "\\|")


def _default(field_info: Any) -> str:
    """What a bundle gets when it leaves a field out: `required`, or the default as a bundle would spell it."""
    if field_info.is_required():
        return "required"
    value = field_info.default
    if field_info.default_factory is not None:
        try:
            value = field_info.default_factory()
        except TypeError:  # a factory that wants the validated data: not a plain default
            return "computed"
    if isinstance(value, BaseModel):
        return "all defaults" if not value.model_fields_set else f"{type(value).__name__}()"
    if isinstance(value, enum.Enum):
        value = value.value
    return f"`{json.dumps(value, default=str)}`"


def _document_model(model_class: type) -> tuple[str, dict[str, Any]]:
    """Extract documentation for a Pydantic model: each field under the name a bundle spells it with."""
    summary = _own_doc(model_class)

    fields_info = {}
    if hasattr(model_class, "model_fields"):
        for field_name, field_info in model_class.model_fields.items():
            fields_info[field_info.alias or field_name] = {
                "type": _escape_markdown(_type_name(field_info.annotation)),
                "description": _escape_markdown(field_info.description or ""),
                "default": _escape_markdown(_default(field_info)),
            }

    return summary, fields_info


# Documented though no field of the Bundle holds them: `Principal` is what a condition's
# `actor.*` references read (`_ACTOR_FIELDS` in contracts/bundle.py), and `Duration` is the
# alias the duration fields are spelled with.
_EXTRA_ROOTS = {"Principal": Principal, "Duration": Duration}


def _reach(annotation: Any, found: dict[str, type]) -> None:
    """Add every model and enum an annotation reaches to `found`, by name."""
    origin = get_origin(annotation)
    if origin is Annotated:
        _reach(get_args(annotation)[0], found)
    elif origin is not None:  # list[X], dict[K, V], X | Y, Optional[X], tuple[...]: their arguments
        for arg in get_args(annotation):
            _reach(arg, found)
    elif hasattr(annotation, "__value__"):  # a `type X = ...` alias
        _reach(annotation.__value__, found)
    elif isinstance(annotation, type) and issubclass(annotation, (BaseModel, enum.Enum)):
        known = found.get(annotation.__name__)
        if known is not None and known is not annotation:
            raise RuntimeError(f"two schema types are named {annotation.__name__}: {known} and {annotation}")
        if known is None:
            found[annotation.__name__] = annotation
            if issubclass(annotation, BaseModel):
                for field in annotation.model_fields.values():
                    _reach(field.annotation, found)


def _collect_all_models() -> dict[str, type]:
    """Every model and enum the Bundle reaches (adapter side included), and the extra roots, by name."""
    models: dict[str, type] = {}
    _reach(Bundle, models)
    for name, root in _EXTRA_ROOTS.items():
        _reach(root, models)  # a model or enum brings what it reaches; an alias brings only itself
        models[name] = root
    return dict(sorted(models.items()))


@dataclass(frozen=True)
class Refusal:
    """One reason a load-time check gives, and what its guard says is live or reserved: `subject` is what the
    guard compares (`audit.erasure`), `unit` what it compares (a value, a key, a whole field), `universe` every
    value a union or enum allows."""

    text: str
    subject: str = ""
    unit: str = "value"
    live: tuple[str, ...] = ()
    reserved: tuple[str, ...] = ()
    universe: tuple[str, ...] = ()
    enum: type | None = None


def _value_name(node: ast.AST) -> str:
    """An f-string's value as `<name>`: `self.audit.erasure.value` is `<erasure>`, `'/'.join(unread)` is
    `<unread>`. The stream prefix some reasons carry (`where`) is dropped: the reason holds for any stream."""
    if isinstance(node, ast.Call) and node.args:
        return _value_name(node.args[0])
    if isinstance(node, ast.Attribute) and node.attr == "value" and isinstance(node.value, ast.Attribute):
        return f"<{node.value.attr}>"
    name = node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else "..."
    return "" if name == "where" else f"<{name}>"


def _reason_text(arg: ast.expr) -> str:
    """A reason as its validator words it; anything but a string or an f-string is unreadable, and said so."""
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return arg.value
    if isinstance(arg, ast.JoinedStr):
        return "".join(part.value if isinstance(part, ast.Constant) else _value_name(part.value) for part in arg.values)
    raise RuntimeError(f"a refusal reason is not a string or an f-string: {ast.unparse(arg)}")


def _enum_members(node: ast.expr, ns: dict[str, Any]) -> tuple[type, list[enum.Enum]] | None:
    """The members of one enum that `node` names: `E.m`, or a tuple, list or set of them."""
    found, owner = [], None
    for item in node.elts if isinstance(node, (ast.Tuple, ast.List, ast.Set)) else [node]:
        if not (isinstance(item, ast.Attribute) and isinstance(item.value, ast.Name)):
            return None
        cls = ns.get(item.value.id)
        if not (isinstance(cls, type) and issubclass(cls, enum.Enum) and item.attr in cls.__members__):
            return None
        if owner not in (None, cls):
            return None
        owner = cls
        found.append(cls.__members__[item.attr])
    return (owner, found) if owner else None


def _policy(cls: type) -> str | None:
    """The `policy` literal a union member (a memory class) is selected by."""
    field = getattr(cls, "model_fields", {}).get("policy")
    args = get_args(field.annotation) if field and get_origin(field.annotation) is Literal else ()
    return args[0] if args else None


def _union(annotation: Any) -> list[type]:
    if get_origin(annotation) is Annotated:
        return _union(get_args(annotation)[0])
    return [a for arg in (get_args(annotation) or (annotation,)) for a in ([arg] if isinstance(arg, type) else [])]


def _classify(test: ast.expr, ns: dict[str, Any], assigns: dict[str, ast.expr], owner: type) -> Refusal | None:
    """What a refusing `if` says about its subject, for the guards written as one comparison (or an `and` with
    exactly one enum comparison that reserves members), one `isinstance` or a variable set from a difference or a
    comprehension over names. Any other shape says nothing."""
    if isinstance(test, ast.Name) and test.id in assigns:
        value = assigns[test.id]
        if (isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == "sorted"
                and isinstance(value.args[0], ast.BinOp) and isinstance(value.args[0].op, ast.Sub)
                and isinstance(value.args[0].right, ast.Set)):  # sorted(set(x) - {"path"}): the keys read
            keys = tuple(sorted(k.value for k in value.args[0].right.elts if isinstance(k, ast.Constant)))
            call = value.args[0].left
            return Refusal("", ast.unparse(call.args[0]).removeprefix("self."), "key", live=keys)
        if isinstance(value, ast.ListComp) and isinstance(value.generators[0].iter, ast.Tuple):  # [f for f in (names)]
            names = tuple(e.value for e in value.generators[0].iter.elts if isinstance(e, ast.Constant))
            reads = [c.args[0].id for c in ast.walk(value) if isinstance(c, ast.Call) and getattr(c.func, "id", "") == "getattr"]
            loop = assigns.get(f"for:{reads[0]}") if reads else None
            return Refusal("", ast.unparse(loop).removeprefix("self.") if loop is not None else "", "field", reserved=names)
        return None
    if isinstance(test, ast.Call) and isinstance(test.func, ast.Name) and test.func.id == "isinstance":
        subject, classes = test.args
        chosen, stack = [], [classes]
        while stack:
            node = stack.pop()
            stack += [node.left, node.right] if isinstance(node, ast.BinOp) else node.elts if isinstance(node, ast.Tuple) else []
            chosen += [ns[node.id]] if isinstance(node, ast.Name) and node.id in ns else []
        attr = ast.unparse(subject).removeprefix("self.")
        reserved = tuple(sorted(filter(None, map(_policy, chosen))))
        every = tuple(filter(None, map(_policy, _union(owner.model_fields[attr].annotation))))
        return Refusal("", f"{attr}.policy", "value", reserved=reserved, universe=every) if reserved else None
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):  # members refused when the rest holds: the one enum comparison
        found = [r for r in (_classify(t, ns, assigns, owner) for t in test.values) if r and r.reserved and r.enum]
        return found[0] if len(found) == 1 else None
    if not (isinstance(test, ast.Compare) and len(test.ops) == 1):
        return None
    left, op, right = test.left, test.ops[0], test.comparators[0]
    subject = ast.unparse(left).removeprefix("self.")
    if isinstance(right, ast.Constant) and isinstance(op, (ast.Eq, ast.NotEq)):
        return Refusal("", subject, "value", **{"reserved" if isinstance(op, ast.Eq) else "live": (str(right.value),)})
    members = _enum_members(right, ns)
    if not members:
        return None
    cls, named = members
    values = tuple(m.value for m in named)
    every = tuple(m.value for m in cls)
    refused_ops = (ast.Is, ast.Eq, ast.In)
    return Refusal("", subject, "value", **{"reserved" if isinstance(op, refused_ops) else "live": values},
                   universe=every, enum=cls)


def _walk(stmts: list[ast.stmt], guard: ast.expr | None, out: list, assigns: dict, seen: set) -> None:
    """Every statement that adds to `refused`, with the nearest `if` it sits under. `seen` collects the
    nodes understood, so a use of the list in a form not read is found afterwards."""
    for stmt in stmts:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            assigns[stmt.targets[0].id] = stmt.value
        if isinstance(stmt, ast.If):
            seen.add(id(stmt.test))
            _walk(stmt.body, stmt.test, out, assigns, seen)
            _walk(stmt.orelse, None, out, assigns, seen)
        elif isinstance(stmt, (ast.For, ast.While, ast.With)):
            if isinstance(stmt, ast.For) and isinstance(stmt.target, ast.Name):
                assigns[f"for:{stmt.target.id}"] = stmt.iter  # `for cap in self.capabilities`: cap reads capabilities
            _walk(stmt.body, guard, out, assigns, seen)
        elif isinstance(stmt, ast.Try):
            _walk(stmt.body, guard, out, assigns, seen)
        elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call) and isinstance(stmt.value.func, ast.Attribute) \
                and isinstance(stmt.value.func.value, ast.Name) and stmt.value.func.value.id == "refused" \
                and stmt.value.func.attr in ("append", "extend"):
            seen.add(id(stmt.value.func.value))
            args = stmt.value.args[0]
            reasons = [args] if stmt.value.func.attr == "append" else args.elts if isinstance(args, (ast.List, ast.Tuple)) else None
            if reasons is None:
                raise RuntimeError(f"refused.extend() takes {ast.unparse(args)}: write a list of reasons")
            out += [(_reason_text(r), guard) for r in reasons]
        elif isinstance(stmt, ast.AugAssign) and isinstance(stmt.target, ast.Name) and stmt.target.id == "refused":
            seen.add(id(stmt.target))
            if not (isinstance(stmt.op, ast.Add) and isinstance(stmt.value, (ast.List, ast.Tuple))):
                raise RuntimeError(f"refused {type(stmt.op).__name__}= {ast.unparse(stmt.value)}: write a list of reasons")
            out += [(_reason_text(r), guard) for r in stmt.value.elts]
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.target.id == "refused":
            seen.add(id(stmt.target))


def _parse_refusals(source: str, ns: dict[str, Any], owner: type) -> list[Refusal]:
    """The reasons the `_refuse_unhonored` of the class in `source` lists, as it words them, each with what its
    guard says about live and reserved values. A way of adding to `refused` this does not read raises: a refusal
    the doc cannot show must never go missing silently."""
    (cls,) = [n for n in ast.parse(source).body if isinstance(n, ast.ClassDef)]
    (check,) = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "_refuse_unhonored"]
    sites, assigns, seen = [], {}, set()
    _walk(check.body, None, sites, assigns, seen)
    for node in ast.walk(check):
        if isinstance(node, ast.If) and isinstance(node.test, ast.Name) and node.test.id == "refused":
            seen.add(id(node.test))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "join":
            seen.update(id(a) for a in node.args)
    stray = [n for n in ast.walk(check) if isinstance(n, ast.Name) and n.id == "refused" and id(n) not in seen]
    if stray:
        raise RuntimeError(f"line {stray[0].lineno} uses `refused` in a form scripts/render-schema.py does not read")
    found, texts = [], set()
    for text, guard in sites:
        guessed = _classify(guard, ns, assigns, owner) if guard is not None else None
        if text not in texts:
            texts.add(text)
            found.append(Refusal(text, **({k: getattr(guessed, k) for k in ("subject", "unit", "live", "reserved", "universe", "enum")}
                                         if guessed else {})))
    return found


def _refusals(owner: type) -> list[Refusal]:
    return _parse_refusals(inspect.getsource(owner), vars(sys.modules[owner.__module__]), owner)


def _unbuilt(model: type) -> list[str]:
    """Reasons a model's validators give for a combination not built yet ("... yet", "... is not built"), outside
    `_refuse_unhonored`: a refusal of a want the schema can spell."""
    if not (isinstance(model, type) and issubclass(model, BaseModel) and model.__module__.startswith("loom.")):
        return []
    (cls,) = [n for n in ast.parse(inspect.getsource(model)).body if isinstance(n, ast.ClassDef)]
    found = []
    for fn in (n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name != "_refuse_unhonored"):
        for node in ast.walk(fn):
            if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call) and node.exc.args:
                try:
                    text = _reason_text(node.exc.args[0])
                except RuntimeError:
                    continue
                if re.search(r"\byet\b|\bnot built\b", text):
                    found.append(text)
    return found


def _rows(owner: type, prefix: str) -> list[tuple[str, str, str]]:
    """(where, live, reserved) per subject the guards of `owner` compare, merged: a value one guard refuses is
    reserved whatever another lets through, and when a union or enum lists every value, the rest of them are live
    (or, for a guard that names the live ones, reserved)."""
    merged: dict[str, dict[str, Any]] = {}
    for refusal in _refusals(owner):
        if refusal.live or refusal.reserved:
            row = merged.setdefault(refusal.subject, {"unit": refusal.unit, "live": [], "reserved": [], "universe": ()})
            row["live"] += [v for v in refusal.live if v not in row["live"]]
            row["reserved"] += [v for v in refusal.reserved if v not in row["reserved"]]
            row["universe"] = row["universe"] or refusal.universe
    rows = []
    for subject, row in merged.items():
        where = f"`{prefix}{subject}`"
        if row["unit"] == "field":  # whole fields: nothing of them is live
            rows += [(f"`{prefix}{subject}[].{name}`", "none", "the field itself") for name in row["reserved"]]
            continue
        if row["universe"] and row["live"]:
            row["reserved"] += [v for v in row["universe"] if v not in row["live"] and v not in row["reserved"]]
        live = [v for v in row["universe"] if v not in row["reserved"]] if row["universe"] else row["live"]
        reserved = ", ".join(f"`{v}`" for v in row["reserved"]) or f"any other {row['unit']}"
        rows.append((where, ", ".join(f"`{v}`" for v in live) or "none", reserved))
    return rows


def _option_rows() -> list[tuple[str, str, str]]:
    """The adapter `options` each transport reads, and the formats a native adapter reads: from the contract's
    own declarations, `HONORED_OPTIONS` and `NATIVE_FORMATS`."""
    live = "; ".join(f"{t.value}: " + (", ".join(f"`{k}`" for k in sorted(keys)) or "none")
                     for t, keys in sorted(HONORED_OPTIONS.items(), key=lambda kv: kv[0].value))
    formats = ", ".join(f"`{f}`" for f in sorted(NATIVE_FORMATS))
    return [("`adapters[].options` (keys, by transport)", live, "any other key"),
            ("`adapters[].options.format` (native)", formats, "any other value")]


def reserved_members() -> dict[str, dict[str, str]]:
    """Enum name -> {member name: the subject that refuses it}, from the guards that compare enum members."""
    found: dict[str, dict[str, str]] = {}
    for owner in (Bundle, AdapterConfig):
        for refusal in _refusals(owner):
            if refusal.enum is not None:
                every = {m.value: m.name for m in refusal.enum}
                reserved = refusal.reserved or tuple(v for v in refusal.universe if v not in refusal.live)
                for value in reserved:
                    found.setdefault(refusal.enum.__name__, {})[every[value]] = refusal.subject
    return found


def _refused_section() -> list[str]:
    lines = [
        "## Refused at load",
        "",
        "A field validates only if the runtime honors it (ADR 0007 §7). A bundle that sets a reserved field, or a",
        "reserved value of a live field, is refused when it loads, naming it; what is not listed here is live.",
        "`<name>` stands for the value or name the bundle gave.",
        "",
    ]
    table = ["**Live and reserved values**", "", "| Where | Live | Reserved (refused) |", "|---|---|---|"]
    for owner, prefix in ((Bundle, ""), (AdapterConfig, "adapters[].")):
        lines += [f"**{owner.__name__}**" + (" (each adapter)" if owner is AdapterConfig else ""), ""]
        lines += [f"- {refusal.text}" for refusal in _refusals(owner)]
        lines.append("")
        table += [f"| {where} | {live} | {reserved} |" for where, live, reserved in _rows(owner, prefix)]
    table += [f"| {where} | {live} | {reserved} |" for where, live, reserved in _option_rows()]
    lines += table + [""]
    unbuilt = [(name, text) for name, model in _collect_all_models().items() for text in _unbuilt(model)]
    if unbuilt:
        lines += ["**Combinations not built yet** (each is refused naming what to remove)", ""]
        lines += [f"- `{name}`: {text}" for name, text in unbuilt]
        lines.append("")
    return lines


def _duration_text() -> str:
    """The Duration scalar in the words of its parser: segments, units, what `mo` and `y` mean."""
    units = ", ".join(f"`{u}`" for u in (*duration_module._UNITS, *duration_module._DAYS))
    nominal = " and ".join(f"`{u}` is {d} days" for u, d in duration_module._DAYS.items())
    return (f"**Scalar:** a string of one or more `<int><unit>` segments, such as `24h`, `1d`, `1h30m` or `3mo`. "
            f"Units: {units} (`m` is minutes; {nominal}). It must be greater than zero.")


def _is_enum(model_class: type) -> bool:
    """Check if a class is an Enum."""
    try:
        from enum import Enum
        return isinstance(model_class, type) and issubclass(model_class, Enum)
    except TypeError:
        return False


def _member_comments(enum_class: type) -> dict[str, str]:
    """Map each enum member to its source comment (convention: module docstring)."""
    source = inspect.getsource(enum_class)
    comments: dict[int, str] = {}  # line -> comment text, "#" stripped
    code_lines: set[int] = set()
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type == tokenize.COMMENT:
            comments[tok.start[0]] = tok.string.lstrip("#").strip()
        elif tok.type not in (tokenize.NL, tokenize.NEWLINE, tokenize.INDENT,
                              tokenize.DEDENT, tokenize.ENDMARKER):
            code_lines.add(tok.start[0])
    (class_def,) = ast.parse(source).body
    result: dict[str, str] = {}
    for stmt in class_def.body:
        if not (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)):
            continue
        line = stmt.end_lineno
        if line not in comments:
            continue  # no trailing comment: nothing below attaches either
        parts = [comments[line]]
        line += 1
        while line in comments and line not in code_lines:
            parts.append(comments[line])
            line += 1
        result[stmt.targets[0].id] = " ".join(p for p in parts if p)
    return result


def _document_enum(enum_class: type) -> tuple[str, dict[str, tuple[str, str]]]:
    """Extract documentation for an Enum: full docstring, member -> (value, comment)."""
    summary = _own_doc(enum_class)

    comments = _member_comments(enum_class)
    values = {
        member_name: (member.value, comments.get(member_name, ""))
        for member_name, member in enum_class.__members__.items()
    }
    return summary, values


def render_schema() -> str:
    """Generate the schema documentation."""
    lines = [
        "<!-- AUTO-GENERATED FILE: DO NOT EDIT -->",
        "<!-- Generated from: src/loom/contracts/ -->",
        "<!-- Generation script: scripts/render-schema.py -->",
        "<!-- To update, modify the models and run: python scripts/render-schema.py -->",
        "",
        "# Loom Bundle Schema",
        "",
        "The complete schema for Loom configuration bundles: the `Bundle` Pydantic model in",
        "`src/loom/contracts/bundle.py` and every model and enum it reaches, the adapter side",
        "(`src/loom/contracts/adapter.py`) included.",
        "",
        *_refused_section(),
    ]

    models = _collect_all_models()
    reserved = reserved_members()

    for model_name in sorted(models.keys()):
        model_class = models[model_name]

        lines.append(f"## {model_name}")
        lines.append("")

        if model_class is Duration:
            lines += [_duration_text(), ""]
        elif _is_enum(model_class):
            summary, values = _document_enum(model_class)
            if summary:
                lines.append(f"**Enum:** {summary}")
                lines.append("")

            lines.append("**Values:**")
            lines.append("")
            for value_name in sorted(values.keys()):
                value, comment = values[value_name]
                entry = f"- `{value_name}` = `{value}`"
                if value_name in reserved.get(model_name, {}):
                    comment = f"**reserved**, refused at load; {comment}" if comment else "**reserved**, refused at load"
                lines.append(f"{entry} — {comment}" if comment else entry)
            lines.append("")
        else:
            summary, fields_info = _document_model(model_class)
            if summary:
                lines.append(f"{summary}")
                lines.append("")

            if fields_info:
                lines.append("**Fields:** (named as a bundle spells them)")
                lines.append("")
                lines.append("| Field | Type | Default | Description |")
                lines.append("|-------|------|---------|-------------|")

                for field_name in sorted(fields_info.keys()):
                    field = fields_info[field_name]
                    lines.append(
                        f"| `{field_name}` | `{field['type']}` | {field['default']} | {field['description']} |"
                    )

                lines.append("")
            else:
                lines.append("(No documented fields)")
                lines.append("")

    return "\n".join(lines)


def main(argv: list[str]) -> int:
    """Generate and write the schema; `--stdout` prints it instead (kinds.toml compares it)."""
    schema_md = render_schema()
    if argv == ["--stdout"]:
        sys.stdout.buffer.write(schema_md.encode("utf-8"))
        return 0
    output_path = _ROOT / "docs" / "schema.md"

    output_path.write_text(schema_md, encoding="utf-8")
    print(f"Generated: {output_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

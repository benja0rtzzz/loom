"""The v1 freeze (ADR 0002 rules 2 and 3): the contracts may grow but may not break a v1 bundle.

`tests/schema_v1.py` is the floor, plain data kept by hand. The code must still hold every field, member, type and default
listed there; it may add an optional field or a value. The cases below are small fixture models, so they stay true while
the real contracts change; the last tests hold the real contracts to the real floor.
"""

from __future__ import annotations

import ast
import enum
from pathlib import Path
from typing import Annotated, Any, Literal

import pytest
from pydantic import BaseModel, Field, create_model

from loom.contracts import adapter as adapter_contract
from loom.contracts.adapter import HONORED_OPTIONS

from . import schema_v1
from .schema_v1 import ENUMS, MODELS
from .schema_walk import (OPTION_MODELS, breaks, floor_text, keys, live_surface, reached, refused, refused_by, render_schema,
                          surface)


class Fast(BaseModel):
    policy: Literal["fast"] = "fast"


class Slow(BaseModel):
    policy: Literal["slow"] = "slow"


class Lazy(BaseModel):
    policy: Literal["lazy"] = "lazy"


def shape(**fields: Any) -> tuple:
    """The surface of one model `M` with these fields, each `name=(type, default)` (`...` is required)."""
    return surface({"M": create_model("M", **fields)})


def listed(*names: str) -> type:
    return enum.Enum("E", {name: name for name in names})


def message(floor: tuple, now: tuple) -> str:
    return "\n".join(breaks(floor, now))


_INT = (int, 1)
_BREAKING = [
    pytest.param({"a": _INT, "b": (str, "x")}, {"a": _INT}, "M.b: removed", id="a field removed"),
    pytest.param({"a": (str, "x")}, {"b": (str, "x")}, "M.a: removed, renamed", id="a field renamed"),
    pytest.param({"a": _INT}, {"a": (str, "1")}, "M.a: retyped", id="a field retyped"),
    pytest.param({"a": _INT}, {"a": (int, ...)}, "M.a: now required", id="optional made required"),
    pytest.param({"a": _INT}, {"a": (int, 2)}, "M.a: default changed", id="a default changed"),
    pytest.param({"a": _INT}, {"a": (int, None)}, "M.a: default changed", id="a default dropped to null"),
    pytest.param({"a": _INT}, {"a": _INT, "b": (int, ...)}, "M.b: added required", id="a required field added"),
    pytest.param({"a": (int | None, 1)}, {"a": _INT}, "M.a: retyped", id="null no longer taken"),
    pytest.param({"a": (Literal["x", "y"], "x")}, {"a": (Literal["x"], "x")}, "M.a: retyped", id="a Literal value removed"),
    pytest.param({"a": (list[int], [])}, {"a": (list[str], [])}, "M.a: retyped", id="a list element retyped"),
    pytest.param({"a": (dict[str, int], {})}, {"a": (dict[str, str], {})}, "M.a: retyped", id="a dict value retyped"),
    pytest.param({"a": (dict[str, int], {})}, {"a": (list[int], [])}, "M.a: retyped", id="a dict became a list"),
    pytest.param({"a": (Annotated[int, Field(ge=1)], 1)}, {"a": (Annotated[int, Field(ge=2)], 2)}, "M.a: retyped",
                 id="a constraint tightened"),
    pytest.param({"a": _INT}, {"a": (Annotated[int, Field(ge=1)], 1)}, "M.a: retyped", id="a constraint added"),
    pytest.param({"a": (Annotated[Fast | Slow | Lazy, Field(discriminator="policy")], ...)},
                 {"a": (Annotated[Fast | Slow, Field(discriminator="policy")], ...)}, "M.a: retyped", id="a union member removed"),
]


@pytest.mark.parametrize(("before", "after", "says"), _BREAKING)
def test_a_breaking_change_fails(before: dict, after: dict, says: str) -> None:
    """Each way to break a v1 bundle is named: a field removed or renamed, retyped (its list element, dict value or
    Literal included), made required or added required, a default changed, a constraint tightened."""
    assert says in message(shape(**before), shape(**after))


_ALLOWED = [
    pytest.param({"a": _INT}, {"a": _INT, "b": (str | None, None)}, id="an optional field added"),
    pytest.param({"a": _INT}, {"a": _INT, "b": (int, 0)}, id="a defaulted field added"),
    pytest.param({"a": (int, ...)}, {"a": _INT}, id="required made optional"),
    pytest.param({"a": _INT}, {"a": (int | None, 1)}, id="null now taken"),
    pytest.param({"a": (Literal["x"], "x")}, {"a": (Literal["x", "y"], "x")}, id="a Literal value added"),
    pytest.param({"a": (list[int], [])}, {"a": (list[int | None], [])}, id="a list element takes null"),
    pytest.param({"a": (Annotated[int, Field(ge=1)], 1)}, {"a": _INT}, id="a constraint removed"),
    pytest.param({"a": _INT, "b": (str, "x")}, {"b": (str, "x"), "a": _INT}, id="fields reordered"),
    pytest.param({"a": (Annotated[Fast | Slow, Field(discriminator="policy")], ...)},
                 {"a": (Annotated[Fast | Slow | Lazy, Field(discriminator="policy")], ...)}, id="a union gained a model"),
]


@pytest.mark.parametrize(("before", "after"), _ALLOWED)
def test_an_addition_passes(before: dict, after: dict) -> None:
    """What a v1 bundle cannot notice is no failure: an optional field, a value, null, a looser constraint. A union
    that gains a model passes only when `Lazy` is a model of the surface; the cases hand it in below."""
    models = {"Fast": Fast, "Slow": Slow, "Lazy": Lazy}
    old, new = surface({"M": create_model("M", **before), **models}), surface({"M": create_model("M", **after), **models})
    assert breaks(old, new) == []


def test_a_union_gains_only_models_and_null() -> None:
    """A union that gains a plain type reads a bundle's value differently (a string `"1"` stops being an int), so only a
    model of the surface or None may join it."""
    assert breaks(shape(a=(int, 1)), shape(a=(int | str, 1))) != []
    assert breaks(shape(a=(int, 1)), shape(a=(int | Lazy, 1))) != [], "Lazy is no model of this surface"


def test_a_nested_models_field_is_held() -> None:
    """A field of a model reached through another model is held: removing `Inner.x` breaks the bundle that sets it."""
    def tree(**inner: Any) -> tuple:
        model = create_model("Inner", **inner)
        return surface({"Outer": create_model("Outer", inner=(model, ...)), "Inner": model})

    both, one = tree(x=(int, 1), y=(int, 2)), tree(x=(int, 1))
    assert "Inner.y: removed" in message(both, one) and "Outer" not in message(both, one)
    assert breaks(one, both) == []


def test_a_model_that_is_gone_fails() -> None:
    assert "Inner: gone" in message(surface({"Inner": create_model("Inner", x=_INT)}), surface({}))


def test_a_default_that_cannot_build_fails() -> None:
    """A field added required to the model another field defaults to leaves no bundle able to omit that field."""
    def tree(**inner: Any) -> tuple:
        model = create_model("Inner", **inner)
        return surface({"Outer": create_model("Outer", inner=(model, Field(default_factory=model))), "Inner": model})

    assert "Outer.inner: default changed {} -> unbuildable" in message(tree(x=_INT), tree(x=(int, ...)))


_ENUM = [
    pytest.param(("a", "b"), ("a",), "E.b: removed", id="a member removed"),
    pytest.param(("a", "b"), ("a", "c"), "E.b: removed", id="a member renamed"),
]


@pytest.mark.parametrize(("before", "after", "says"), _ENUM)
def test_a_removed_value_fails(before: tuple, after: tuple, says: str) -> None:
    assert says in message(surface({"E": listed(*before)}), surface({"E": listed(*after)}))


def test_a_value_respelled_fails() -> None:
    now = enum.Enum("E", {"a": "A", "b": "b"})
    assert "E.a: value 'a' -> 'A'" in message(surface({"E": listed("a", "b")}), surface({"E": now}))


def test_a_new_value_and_an_enum_pass() -> None:
    old = surface({"E": listed("a")})
    assert breaks(old, surface({"E": listed("a", "b")})) == []
    assert "E: gone" in message(old, surface({}))


# --- a refused spelling is not v1's ---------------------------------------------------------------------------


def test_a_refused_spelling_may_go() -> None:
    """A field or value a load-time check refuses was never loadable, so it is not in the floor, and taking it out of the
    code changes nothing; a live one taken out fails."""
    both, bare = create_model("M", a=_INT, old=(str | None, None)), create_model("M", a=_INT)
    refusing = frozenset({"M.old", "E.c"})
    floor = surface({"M": both, "E": listed("a", "b", "c")}, refusing)
    assert "old" not in floor[0]["M"] and "c" not in floor[1]["E"]
    assert breaks(floor, surface({"M": bare, "E": listed("a", "b")})) == []
    assert breaks(floor, surface({"M": bare, "E": listed("a")})) != []
    assert "M.a: removed" in message(floor, surface({"M": create_model("M", old=(str | None, None)), "E": listed("a", "b")}))


def test_a_refused_one_honored_is_added() -> None:
    both = create_model("M", a=_INT, old=(str | None, None))
    floor = surface({"M": both}, frozenset({"M.old"}))
    assert breaks(floor, surface({"M": both})) == []


def test_a_live_spelling_now_refused_fails() -> None:
    """The refusal of something v1 loaded is a break whatever the schema looks like: the field is still there."""
    both = create_model("M", a=_INT, b=(str | None, None))
    now = surface({"M": both}, frozenset({"M.b", "E.b"}))
    assert "M.b: removed, renamed or now refused at load" in message(surface({"M": both}), now)
    assert "E.b: removed, renamed or now refused at load" in message(surface({"E": listed("a", "b")}), surface({"E": listed("a", "b")}, frozenset({"E.b"})))


def test_a_refused_model_leaves_its_union() -> None:
    """A model whole classes of a union refuse is in neither the floor nor the union's type."""
    holder = create_model("Holder", m=(Annotated[Fast | Slow, Field(discriminator="policy")], ...))
    models, _ = surface({"Holder": holder, "Fast": Fast, "Slow": Slow}, frozenset({"Slow"}))
    assert "Slow" not in models and models["Holder"]["m"][0] == "Annotated[Fast, 'discriminator=policy']"


class Sub(BaseModel):
    ref: str | None = None
    keep: int = 0


class Owner(BaseModel):
    sub: Sub = Sub()
    items: list[Sub] = []
    memory: Fast | Slow | Lazy = Fast()


_GUARDS = '''
class Owner:
    def _refuse_unhonored(self):
        refused: list[str] = []
        {body}
        if refused:
            raise ValueError("; ".join(refused))
'''


def reserved(*lines: str) -> set[str]:
    source = _GUARDS.format(body="\n        ".join(lines))
    return refused_by(Owner, render_schema()._parse_refusals(source, {"Fast": Fast, "Slow": Slow}, Owner))


def test_a_field_refused_whole_is_read() -> None:
    """ADR 0007 §7's wording for a field no reader honors: its path from the owner names it, through nested models and
    lists, and a refusal of some values of a field reserves nothing."""
    assert reserved("if self.sub.ref is not None:", '    refused.append("sub.ref has no runtime reader yet")') == {"Sub.ref"}
    assert reserved('refused.append("items.keep has no runtime reader yet -- set it nowhere")') == {"Sub.keep"}
    assert reserved("if self.sub.keep == 1:", '    refused.append("sub.keep 1 has no runtime reader yet")') == set()
    assert reserved('refused.append("sub.keep: true has no runtime reader yet")', 'refused.append("sub.keep <x> has no runtime reader yet")') == set()


def test_fields_refused_over_a_list_are_read() -> None:
    lines = ("for cap in self.items:", '    unread = [f for f in ("ref", "keep") if getattr(cap, f) is not None]',
             "    if unread:", '        refused.append(f"item {cap.ref!r} {unread} has no runtime reader yet")')
    assert reserved(*lines) == {"Sub.ref", "Sub.keep"}


def test_classes_of_a_union_refused_are_read() -> None:
    lines = ("if isinstance(self.memory, Fast | Slow):", '    refused.append(f"memory.policy {self.memory.policy!r} has no runtime reader yet")')
    assert reserved(*lines) == {"Fast", "Slow"}


@pytest.mark.parametrize("text", ["sub.nope has no runtime reader yet", "nope.ref has no runtime reader yet",
                                  "memory.policy has no runtime reader yet"])
def test_a_refusal_it_cannot_place_raises(text: str) -> None:
    """A path that names no field, or one through a union, is not guessed at: the floor must know what v1 refuses."""
    with pytest.raises(RuntimeError):
        reserved(f'refused.append("{text}")')


def test_every_check_is_read() -> None:
    """The doc reads the `_refuse_unhonored` of the Bundle and of an adapter; a third elsewhere would reserve what the
    floor never hears of."""
    checks = {name for name, cls in reached().items() if not issubclass(cls, enum.Enum)
              and "_refuse_unhonored" in cls.__pydantic_decorators__.model_validators}
    assert checks == {"Bundle", "AdapterConfig"}


def test_what_is_refused_exists() -> None:
    names = set(keys(reached())) | set(reached())
    assert refused() and refused() <= names, sorted(refused() - names)


def test_every_options_model_is_walked() -> None:
    """No field names the models that type an adapter's `options`, so the walk lists them: each key a transport reads
    (`HONORED_OPTIONS`) is a field of one, and every `*Options` model of the adapter contract is listed."""
    holders = {name for name, cls in vars(adapter_contract).items() if isinstance(cls, type) and issubclass(cls, BaseModel)
               and name.endswith("Options")}
    assert holders == set(OPTION_MODELS)
    keys_read = set().union(*HONORED_OPTIONS.values())
    assert keys_read == {field for model in OPTION_MODELS.values() for field in model.model_fields}
    assert set(OPTION_MODELS) <= set(reached()) and set(OPTION_MODELS) <= set(MODELS)


# --- the real contracts against the real floor ---------------------------------------------------------------------


def test_v1_floor_holds() -> None:
    """Nothing v1 spelled is removed, renamed, retyped or required, and no default changed: the one test ADR 0002's
    Verify names. A failure is a breaking change, which needs a new schema version and a converter (rule 3)."""
    assert breaks((MODELS, ENUMS), live_surface()) == []


def test_the_floor_is_not_empty() -> None:
    """A floor emptied would let the test above pass: it lists the Bundle and most of what it reaches."""
    assert "schema_version" in MODELS["Bundle"] and "poll" in ENUMS["TriggerMode"]
    assert sum(len(fields) for fields in MODELS.values()) > 100 and sum(len(members) for members in ENUMS.values()) > 60


def test_the_floor_is_plain_data() -> None:
    """The floor is written, not computed: a floor that read the code would pass whatever the code did."""
    tree = ast.parse(Path(schema_v1.__file__).read_text(encoding="utf-8"))
    body = [node for node in tree.body if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant))]
    assert [type(node) for node in body] == [ast.Assign, ast.Assign]
    assert [node.targets[0].id for node in body] == ["MODELS", "ENUMS"]
    assert all(ast.literal_eval(node.value) for node in body)


def test_the_printed_floor_loads() -> None:
    """The text `python -m tests.schema_walk` prints is the floor's format: it loads back to the live surface."""
    namespace: dict = {}
    exec(compile(floor_text(live_surface()), "<floor>", "exec"), namespace)
    assert (namespace["MODELS"], namespace["ENUMS"]) == live_surface()

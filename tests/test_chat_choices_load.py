"""A chat option's capability, fixed params and expiry, and a capability's `after` (goal 19): each misuse
is refused at load and names the option id, a valid option loads, and `after: final` is chat-only.
The check runs in `Bundle` (it needs the bundle's capabilities and `handoff`), so each case loads a
whole bundle file, as an operator would."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from loom.core.definition import definition_view

from .test_chat_kind import _chat, _cap, _goal, _load, _refused
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_BOOK_SCHEMA = {
    "type": "object",
    "properties": {"who": {"type": "string"}, "slot": {"type": "string"}},
    "required": ["slot"],
    "additionalProperties": False,
}
_CUSTOMER_SCHEMA = {
    "type": "object",
    "properties": {"customer": {"type": "string"}, "slot": {"type": "string"}},
    "required": ["customer", "slot"],
}


def _option(**over: Any) -> dict[str, Any]:
    opt: dict[str, Any] = {"id": "book", "label": "Reservar"}
    opt.update(over)
    return opt


def _with_option(option: dict[str, Any], *, caps: list[dict[str, Any]] | None = None, **over: Any) -> dict[str, Any]:
    choices = {"max_per_turn": 1, "options": [option]}
    capabilities = caps if caps is not None else [_cap(method="book", approval="auto", params_schema=_BOOK_SCHEMA)]
    return _chat(choices=choices, capabilities=capabilities, **over)


def test_option_with_params_and_expiry_loads(tmp_path: Path) -> None:
    option = _option(capability="book", params={"slot": "10:00"}, expires_after="15m")
    bundle = _load(tmp_path, _with_option(option))
    (loaded,) = bundle.choices.options
    assert (loaded.capability, loaded.params, loaded.expires_after) == ("book", {"slot": "10:00"}, "15m")


def test_expires_after_must_be_a_duration(tmp_path: Path) -> None:
    _refused(tmp_path, _with_option(_option(capability="book", expires_after="soon")), "expires_after", "soon")


def test_option_fields_in_definition_view(tmp_path: Path) -> None:
    bundle = _load(tmp_path, _with_option(_option(capability="book", params={"slot": "10:00"}, expires_after="15m")))
    (shown,) = definition_view(bundle).choices.options
    assert (shown.capability, shown.params, shown.expires_after) == ("book", {"slot": "10:00"}, "15m")


def test_undeclared_method_refused(tmp_path: Path) -> None:
    _refused(tmp_path, _with_option(_option(capability="cancel", params={})), "'book'", "'cancel'", "not declared")
    _refused(tmp_path, _with_option(_option(capability="cancel")), "choice option 'book'")


def test_request_human_needs_operators(tmp_path: Path) -> None:
    option = _option(capability="request_human")
    _refused(tmp_path, _with_option(option), "choice option 'book'", "`handoff.operators`")
    assert _load(tmp_path, _with_option(option, handoff={"operators": ["staff"]})).choices.options[0].capability == (
        "request_human"
    )


def test_request_human_takes_no_params(tmp_path: Path) -> None:
    option = _option(capability="request_human", params={"reason": "x"})
    _refused(tmp_path, _with_option(option, handoff={"operators": ["staff"]}), "choice option 'book'", "no `params`")


@pytest.mark.parametrize(
    "params",
    [{}, {"who": "ana"}, {"who": "ana", "slot": 10}, {"who": "ana", "slot": "10:00", "extra": "x"}],
    ids=["missing_required", "missing_one", "wrong_type", "unknown_key"],
)
def test_params_must_match_schema(tmp_path: Path, params: dict[str, Any]) -> None:
    _refused(tmp_path, _with_option(_option(capability="book", params=params)), "choice option 'book'", "params")


def test_params_without_capability_refused(tmp_path: Path) -> None:
    _refused(tmp_path, _with_option(_option(params={"slot": "10:00"})), "choice option 'book'", "need a `capability`")


def test_customer_property_is_left_to_loom(tmp_path: Path) -> None:
    caps = [_cap(method="book", approval="auto", customer="customer", params_schema=_CUSTOMER_SCHEMA)]
    # Loom fills `customer` from the turn, so an option need not supply it.
    assert _load(tmp_path, _with_option(_option(capability="book", params={"slot": "10:00"}), caps=caps))
    _refused(
        tmp_path,
        _with_option(_option(capability="book", params={"customer": "ana", "slot": "10:00"}), caps=caps),
        "choice option 'book'",
        "'customer'",
    )


def test_after_final_is_chat_only(tmp_path: Path) -> None:
    final = [_cap(method="book", approval="auto", after="final")]
    assert _load(tmp_path, _chat(capabilities=final)).capabilities[0].after.value == "final"
    _refused(tmp_path, _goal(capabilities=final), "after 'final'")
    default = _load(tmp_path, _goal(capabilities=[_cap(method="book", approval="auto")]))
    assert default.capabilities[0].after.value == "answer"

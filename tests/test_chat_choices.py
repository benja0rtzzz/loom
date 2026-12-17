"""A chat turn's declared `choices` (goal 19): the turn's emission schema offers the declared ids, the
format instruction names each with its label, `parse_emission` refuses what the block does not allow
(and an answer re-asks, never coerces), and `GET /definition` shows the options. A bundle without the
block keeps today's turn schema byte for byte."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI

from loom.api.definition import build_router
from loom.config import load_bundle
from loom.contracts.bundle import Choices, OutputSchema
from loom.inference import ChatTransport, Completion, parse_emission, request_emission
from loom.inference.schema import emission_json_schema, turn_output_json_schema
from loom.inference.structured import format_instruction
from loom.inference.types import Message, Role

from .support import SignedInClient
from .test_chat_kind import _CHOICES, _chat, _load
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_BLOCK = Choices.model_validate(_CHOICES)
_OUT = OutputSchema()
_PLAIN_TURN_OUTPUT = {
    "type": "object",
    "properties": {"reply": {"type": "string", "description": "Your answer to the person you are talking with, in plain words."}},
    "required": ["reply"],
    "additionalProperties": False,
}


def _reply(output: dict[str, Any]) -> str:
    return json.dumps({"proposals": [], "output": {"reply": "hola", **output}})


def test_schema_without_block_is_unchanged() -> None:
    assert turn_output_json_schema() == _PLAIN_TURN_OUTPUT
    assert turn_output_json_schema(None) == _PLAIN_TURN_OUTPUT
    assert emission_json_schema(_OUT, turn=True, choices=None) == emission_json_schema(_OUT, turn=True)


def test_schema_offers_declared_ids() -> None:
    prop = turn_output_json_schema(_BLOCK)["properties"]["choices"]
    assert prop["type"] == "array"
    assert prop["items"] == {"type": "string", "enum": ["prices", "hours"]}
    assert prop["maxItems"] == 2 and prop["uniqueItems"] is True
    assert "prices (Precios)" in prop["description"] and "hours (Horarios)" in prop["description"]
    assert "choices" not in turn_output_json_schema(_BLOCK)["required"]


def test_format_shows_id_and_label() -> None:
    text = format_instruction(_OUT, turn=True, choices=_BLOCK)
    assert "prices (Precios)" in text and "hours (Horarios)" in text
    assert "choices" not in format_instruction(_OUT, turn=True)


def test_absent_or_empty_choices_accepted() -> None:
    assert parse_emission(_reply({}), _OUT, turn=True).output == {"reply": "hola"}
    assert parse_emission(_reply({"choices": []}), _OUT, turn=True, choices=_BLOCK).output["choices"] == []
    assert parse_emission(_reply({"choices": ["hours", "prices"]}), _OUT, turn=True, choices=_BLOCK).output[
        "choices"
    ] == ["hours", "prices"]


@pytest.mark.parametrize(
    ("output", "block", "needle"),
    [
        ({"choices": ["refunds"]}, _BLOCK, "'refunds' is not a declared choice"),
        ({"choices": ["prices", "prices"]}, _BLOCK, "repeats ['prices']"),
        ({"choices": ["prices", "hours", "prices"]}, _BLOCK, "at most 2 per turn"),
        ({"choices": "prices"}, _BLOCK, "must be a list"),
        ({"choices": ["prices"]}, None, "declares no `choices`"),
    ],
    ids=["undeclared", "repeat", "too_many", "not_a_list", "key_without_block"],
)
def test_choice_refusals(output: dict[str, Any], block: Choices | None, needle: str) -> None:
    with pytest.raises(ValueError, match=re.escape(needle)):
        parse_emission(_reply(output), _OUT, turn=True, choices=block)


def test_choices_are_checked_on_turns_only() -> None:
    # A cycle's output is its own closed contract; a turn's choices key is not a cycle's field.
    with pytest.raises(ValueError):
        parse_emission(json.dumps({"proposals": [], "output": {"choices": ["prices"]}}), _OUT, choices=_BLOCK)


class _Scripted(ChatTransport):
    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)
        self.calls = 0

    async def complete(self, messages, *, temperature=None, max_tokens=None) -> Completion:
        self.calls += 1
        return Completion(text=self.replies[self.calls - 1])


async def test_undeclared_choice_is_re_asked() -> None:
    transport = _Scripted([_reply({"choices": ["refunds"]}), _reply({"choices": ["prices"]})])
    result = await request_emission(
        transport, [Message(role=Role.user, content="hi")], _OUT, turn=True, choices=_BLOCK,
    )
    assert result.attempts == 2
    assert result.emission.output["choices"] == ["prices"]


def test_definition_shows_declared_options(tmp_path: Path) -> None:
    bundle = _load(tmp_path, _chat(choices=_CHOICES))
    app = FastAPI()
    app.include_router(build_router(bundle))
    body = SignedInClient(app).get("/definition").json()
    assert body["choices"] == {
        "max_per_turn": 2,
        "options": [
            {"id": "prices", "label": "Precios", "capability": None, "params": {}, "expires_after": None},
            {"id": "hours", "label": "Horarios", "capability": None, "params": {}, "expires_after": None},
        ],
    }


def test_definition_without_block_is_none(tmp_path: Path) -> None:
    bundle = load_bundle(Path("tests/bundles/bundle.fleet.yaml"))
    app = FastAPI()
    app.include_router(build_router(bundle))
    assert SignedInClient(app).get("/definition").json()["choices"] is None


def test_label_has_no_length_limit() -> None:
    # A label's length is the client's to limit (the schema says non-empty only).
    long = "x" * 300
    block = Choices.model_validate({"max_per_turn": 1, "options": [{"id": "a", "label": long}]})
    assert block.options[0].label == long

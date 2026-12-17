"""A chat turn's offered `choices` (goal 19) reach the wire as the labels the bundle declared, in the model's
order: the POST answer, the GET read-back and the stream's `turn` event carry the same list, a failed turn and a
turn a person holds carry none, and a label edited in the bundle later does not rewrite the stored history."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from loom.audit import CheckpointStage, LedgerOutcome
from loom.contracts import Capability, InferenceConfig, Locality, SessionMode, StructuredOutputMode
from loom.contracts.action import Principal, PrincipalKind
from loom.core import handoff
from loom.core.chat import TurnLocks, take_turn
from loom.core.history import turn_choices, turn_event
from loom.inference import ChatTransport, Completion, TransportError
from loom.storage.records import TurnRecord

from .support import SignedInClient, make_bundle, wire
from .test_api_chat import _turn_events
from .test_chat_customers import _CHANNELS
from .test_chat_kind import _CHOICES
from .test_chat_takeover import _chat, _World
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
_OFFER = {"id": "hours", "label": "Horarios"}
_PRICES = {"id": "prices", "label": "Precios"}


def _offering(reply: str, choices: list | None = None) -> str:
    output: dict = {"reply": reply}
    if choices is not None:
        output["choices"] = choices
    return json.dumps({"proposals": [], "output": output})


class _Fixed(ChatTransport):
    """Answers every call with the same text, and counts the calls."""

    def __init__(self, text: str | BaseException) -> None:
        self.text = text
        self.calls = 0

    async def complete(self, messages, *, temperature=None, max_tokens=None, session=None) -> Completion:
        self.calls += 1
        if isinstance(self.text, BaseException):
            raise self.text
        return Completion(text=self.text)


class _TakenOverMidCall(ChatTransport):
    """A person takes the conversation over while the model is answering; the answer is never sent."""

    def __init__(self) -> None:
        self.world: _World | None = None
        self.conversation = ""

    async def complete(self, messages, *, temperature=None, max_tokens=None, session=None) -> Completion:
        person = Principal(id="op-a", kind=PrincipalKind.human, roles=["support"], authenticated=True)
        handoff.take_over(self.world.bundle, self.world.storage, self.conversation, person)
        return Completion(text=_offering("hola", ["prices"]))


def _world(tmp_path: Path, transport: ChatTransport, **fields) -> _World:
    return _World(tmp_path, transport, bundle=_chat(choices=_CHOICES, **fields))


def test_post_labels_in_model_order(tmp_path):
    world = _world(tmp_path, _Fixed(_offering("hola", ["hours", "prices"])))
    conversation = world.open()
    body = world.say(conversation).json()
    assert body["choices"] == [_OFFER, _PRICES]


def test_no_block_keeps_turn_schema(tmp_path):
    world = _World(tmp_path, _Fixed(_offering("hola")), bundle=_chat())
    conversation = world.open()
    body = world.say(conversation).json()
    assert body["choices"] == [] and body["reply"] == "hola"
    assert world.storage.read_turns(conversation)[-1].output == {"reply": "hola"}


def test_block_without_choice_stores_empty(tmp_path):
    world = _world(tmp_path, _Fixed(_offering("hola")))
    conversation = world.open()
    assert world.say(conversation).json()["choices"] == []
    assert world.storage.read_turns(conversation)[-1].output["choices"] == []


def _timeout() -> TransportError:
    error = TransportError("slow")
    error.__cause__ = TimeoutError("slow")
    return error


@pytest.mark.parametrize(
    "answer",
    [TransportError("boom"), _timeout(), _offering("hola", ["refunds"])],
    ids=["model_failed", "timeout", "malformed"],
)
def test_failed_turn_offers_none(tmp_path, answer):
    world = _world(tmp_path, _Fixed(answer))
    conversation = world.open()
    resp = world.say(conversation)
    assert resp.status_code >= 500
    assert resp.json()["detail"]["turn"]["choices"] == []
    assert world.storage.read_turns(conversation)[-1].error is not None


def test_held_turn_offers_none(tmp_path):
    transport = _Fixed(_offering("never sent", ["prices"]))
    world = _world(tmp_path, transport)
    conversation = world.open()
    op = world.person("op-a", "support")
    world.act(conversation, "takeover", op)
    body = world.say(conversation, "anyone?").json()
    assert body["choices"] == [] and body["state"] == "operator"
    assert transport.calls == 0


def test_taken_over_mid_call_offers_none(tmp_path):
    transport = _TakenOverMidCall()
    world = _world(tmp_path, transport)
    transport.world = world
    conversation = world.open()
    transport.conversation = conversation
    body = world.say(conversation).json()
    assert body["reply"] is None and body["choices"] == [] and body["state"] == "operator"
    assert turn_choices(world.storage.read_turns(conversation)[-1]) == []


def test_get_and_stream_match_post(tmp_path):
    world = _world(tmp_path, _Fixed(_offering("hola", ["hours", "prices"])))
    conversation = world.open()
    with world.client.websocket_connect("/stream?select=id", headers={"host": "127.0.0.1"}) as ws:
        posted = world.say(conversation).json()["choices"]
        events = _turn_events(ws, 2)
    read = world.client.get(f"/conversations/{conversation}/turns").json()["turns"]
    assert posted == [_OFFER, _PRICES]
    assert read[-1]["choices"] == posted
    assert read[0]["choices"] == []
    assert events[-1]["choices"] == posted
    assert events[0]["choices"] == []


def test_history_survives_label_edit(tmp_path):
    world = _world(tmp_path, _Fixed(_offering("hola", ["prices"])))
    conversation = world.open()
    world.say(conversation)
    relabelled = make_bundle(
        "chat-takeover", goal=None, kind="chat", channels=_CHANNELS,
        choices={"max_per_turn": 2, "options": [
            {"id": "prices", "label": "Prices"}, {"id": "hours", "label": "Horarios"},
        ]},
    )
    later, _, _ = wire(tmp_path, relabelled, shared=True)
    stored = later.read_turns(conversation)[-1]
    assert turn_choices(stored) == [_PRICES]
    assert turn_event(stored)["choices"] == [_PRICES]
    assert [o.label for o in relabelled.choices.options] == ["Prices", "Horarios"]


async def test_kept_session_offers_labels(tmp_path):
    bundle = make_bundle(
        "chat-kept", goal=None, kind="chat", channels=_CHANNELS, choices=_CHOICES,
        inference=_kept_inference(),
    )
    storage, registry, executor = wire(tmp_path, bundle, shared=True)

    class _Kept(_Fixed):
        keeps_sessions = True

        async def complete(self, messages, *, temperature=None, max_tokens=None, session=None) -> Completion:
            self.calls += 1
            return Completion(text=_offering("kept", ["hours"]), session="sess-1")

    person = Principal(id="widget", kind=PrincipalKind.human, roles=[], authenticated=True)
    result = await take_turn(
        bundle, storage, registry, executor, conversation_id="conv-kept", text="hi", actor=person,
        transport=_Kept(""), locks=TurnLocks(), channel="web", customer="cust-a", now=_NOW,
    )
    assert result.choices == [_OFFER]
    assert storage.read_turns("conv-kept")[-1].output["choices"] == [_OFFER]


def _kept_inference() -> InferenceConfig:
    return InferenceConfig(
        provider="claude-cli", model="m", location=Locality.remote, session=SessionMode.keep,
        structured_output=StructuredOutputMode.prompt_fallback,
    )


def test_turn_event_choices_without_block():
    agent = TurnRecord(
        conversation_id="conv-x", seq=2, turn_id="turn-x", role="agent", text="ok",
        output={"reply": "ok"}, ts=_NOW,
    )
    customer = TurnRecord(conversation_id="conv-x", seq=1, turn_id="turn-y", role="customer", text="hi", ts=_NOW)
    assert turn_choices(agent) == [] and turn_choices(customer) == []


_PAY = Capability(
    method="pay", risk="mutating", approval="auto", handler="tests.test_chat_choices_turns:pay_handler",
    params_schema={"type": "object", "properties": {"amount": {"type": "number"}}, "required": ["amount"]},
)
_ONE_PER_TURN = {"max_per_turn": 1, "options": [{"id": "prices", "label": "Precios"}, {"id": "hours", "label": "Horarios"}]}
_PERSON = Principal(id="widget", kind=PrincipalKind.human, roles=[], authenticated=True)


def pay_handler(**kwargs):
    return {"paid": kwargs["amount"]}


class _Replies(ChatTransport):
    """Answers call by call from `replies`; records each call's messages. A kept-session transport says so."""

    keeps_sessions = False

    def __init__(self, *replies: str) -> None:
        self.replies = list(replies)
        self.calls: list[list] = []

    async def complete(self, messages, *, temperature=None, max_tokens=None, session=None) -> Completion:
        self.calls.append(list(messages))
        return Completion(text=self.replies.pop(0), session="sess-1" if self.keeps_sessions else None)


def _proposing(method: str) -> str:
    return json.dumps({"proposals": [{"method": method, "params": {"amount": 5}, "rationale": "asked"}],
                       "output": {"reply": "working"}})


async def _take(bundle, storage, registry, executor, transport) -> object:
    return await take_turn(
        bundle, storage, registry, executor, conversation_id="conv-ch", text="hi", actor=_PERSON,
        transport=transport, locks=TurnLocks(), channel="web", customer="cust-a", now=_NOW,
    )


def _acting(**fields):
    return make_bundle(
        "chat-choice-acts", goal=None, kind="chat", channels=_CHANNELS, choices=_CHOICES,
        capabilities=[_PAY], **fields,
    )


async def test_round_two_names_declared_choice(tmp_path):
    bundle = _acting()
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_proposing("pay"), _offering("paid", ["prices"]))
    result = await _take(bundle, storage, registry, executor, transport)

    assert result.actions[0]["outcome"] == "success"
    assert result.reply == "paid" and result.choices == [_PRICES]
    assert storage.read_turns("conv-ch")[-1].output["choices"] == [_PRICES]
    assert "prices (Precios)" in transport.calls[1][0].content and "hours (Horarios)" in transport.calls[1][0].content


async def test_round_two_undeclared_is_re_asked(tmp_path):
    bundle = _acting()
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_proposing("pay"), _offering("x", ["refunds"]), _offering("y", ["prices"]))
    result = await _take(bundle, storage, registry, executor, transport)

    assert len(transport.calls) == 3
    assert "'refunds' is not a declared choice" in transport.calls[2][-1].content
    assert result.reply == "y" and result.choices == [_PRICES]


@pytest.mark.parametrize(
    ("block", "offered", "needle"),
    [
        (_CHOICES, ["prices", "prices"], "repeats ['prices']"),
        (_ONE_PER_TURN, ["prices", "hours"], "at most 1 per turn"),
    ],
    ids=["repeated", "too_many"],
)
async def test_bad_count_is_re_asked(tmp_path, block, offered, needle):
    bundle = make_bundle("chat-choice-count", goal=None, kind="chat", channels=_CHANNELS, choices=block)
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", offered), _offering("b", ["hours"]))
    result = await _take(bundle, storage, registry, executor, transport)

    assert needle in transport.calls[1][-1].content
    assert result.reply == "b" and result.choices == [_OFFER]


async def test_kept_undeclared_choice_ledgered(tmp_path):
    bundle = make_bundle(
        "chat-kept-choice", goal=None, kind="chat", channels=_CHANNELS, choices=_CHOICES,
        inference=_kept_inference(),
    )
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", ["refunds"]), _offering("b", ["hours"]))
    transport.keeps_sessions = True
    result = await _take(bundle, storage, registry, executor, transport)

    rows = [r for r in storage.query_audit(cycle_id=result.turn_id) if r.checkpoint_stage is CheckpointStage.inferred]
    assert [r.outcome for r in rows] == [LedgerOutcome.invalid, LedgerOutcome.success]
    assert "'refunds' is not a declared choice" in rows[0].validation_result["errors"][0]
    assert result.choices == [_OFFER]

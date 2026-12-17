"""A model's answer that proposes `request_human` hands the conversation to a person and stops there (goal 19's
ruling): its other proposals do not run, no reply is sent, and no further model call follows. The stored turn has no
reply text, and a later turn replays it as what ran, not as an empty answer. A fake transport answers every call.
"""

from __future__ import annotations

import json

from loom.contracts.action import Principal, PrincipalKind
from loom.core import handoff
from loom.core.chat import TurnLocks, take_turn

from .support import make_bundle, wire
from .test_chat_choices_turns import _NOW, _PERSON, _Replies
from .test_chat_customers import _CHANNELS
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_PARAMS = {"type": "object", "properties": {"amount": {"type": "number"}}, "required": ["amount"]}
_CALLS: list[str] = []
_ASK = {"method": "request_human", "params": {"reason": "asked for a person"}, "rationale": "asked"}
_TALLY = {"method": "tally", "params": {"amount": 5}, "rationale": "asked"}


def tally_handler(**kwargs):
    _CALLS.append("tally")
    return {"tallied": kwargs["amount"]}


def _answer(reply: str, proposals: list[dict]) -> str:
    return json.dumps({"proposals": proposals, "output": {"reply": reply}})


def _bundle():
    tally = {
        "method": "tally", "risk": "mutating", "approval": "auto", "params_schema": _PARAMS,
        "handler": "tests.test_chat_handover_stops:tally_handler", "after": "answer",
    }
    return make_bundle(
        "chat-handover", goal=None, kind="chat", channels=_CHANNELS,
        capabilities=[tally], handoff={"operators": ["support"]},
    )


async def _turn(bundle, storage, registry, executor, transport, text: str):
    return await take_turn(
        bundle, storage, registry, executor, conversation_id="conv-hs", text=text, actor=_PERSON,
        transport=transport, locks=TurnLocks(), channel="web", customer="cust-a", now=_NOW,
    )


async def test_handover_stops_other_proposals(tmp_path):
    _CALLS.clear()
    bundle = _bundle()
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_answer("fetching someone", [_TALLY, _ASK]))

    result = await _turn(bundle, storage, registry, executor, transport, "a person, and 5 please")

    assert _CALLS == [] and len(transport.calls) == 1
    assert [(a["method"], a["outcome"]) for a in result.actions] == [("request_human", "success")]
    assert result.reply is None and result.error is None and result.state == "waiting"
    assert storage.conversation_state("conv-hs").state == "waiting"


async def test_handover_alone_sends_no_reply(tmp_path):
    bundle = _bundle()
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_answer("fetching someone", [_ASK]))

    result = await _turn(bundle, storage, registry, executor, transport, "a person please")

    assert len(transport.calls) == 1
    assert result.reply is None and result.error is None and result.state == "waiting"
    assert [a["method"] for a in result.actions] == ["request_human"]
    stored = storage.read_turns("conv-hs")[-1]
    assert stored.role == "agent" and stored.text == "" and stored.actions == result.actions


async def test_later_turn_replays_handover(tmp_path):
    bundle = _bundle()
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_answer("fetching someone", [_ASK]), _answer("back with you", []))
    await _turn(bundle, storage, registry, executor, transport, "a person please")
    operator = Principal(id="op-a", kind=PrincipalKind.human, roles=["support"], authenticated=True)
    handoff.take_over(bundle, storage, "conv-hs", operator)
    handoff.hand_back(bundle, storage, "conv-hs", operator)

    result = await _turn(bundle, storage, registry, executor, transport, "hello again")

    assert result.reply == "back with you"
    sent = [m.content for m in transport.calls[1]]
    assert any("No reply" in text and "request_human" in text for text in sent)
    assert not any("fetching someone" in text for text in sent)

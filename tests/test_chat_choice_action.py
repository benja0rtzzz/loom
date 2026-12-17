"""A pick whose option names a capability (goal 19): the capability runs before any model call, through the gate and
executor a proposal takes, and the turn then answers from its outcome. A `request_human` pick hands the conversation
to a person with no reply; a `final` capability that succeeds ends the turn the same way; any other outcome, or an
`answer` capability, goes to the model. A pick past its option's `expires_after` runs nothing and the model is told.
A pick while a person holds the conversation runs nothing."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta

import pytest

from loom.contracts import InferenceConfig, Locality, SessionMode, StructuredOutputMode
from loom.contracts.action import Principal, PrincipalKind
from loom.core import handoff
from loom.core.chat import TURN_HANDLER_TIMEOUT, TurnLocks, take_turn
from loom.core.commands import ErrorKind
from loom.inference import Completion, TransportError

from .support import make_bundle, wire
from .test_chat_choices_turns import _NOW, _PERSON, _Replies, _offering, _proposing
from .test_chat_customers import _CHANNELS
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_PARAMS = {"type": "object", "properties": {"amount": {"type": "number"}}, "required": ["amount"]}
_CALLS: list[str] = []


def pay_handler(**kwargs):
    _CALLS.append("pay")
    return {"paid": kwargs["amount"]}


def boom_handler(**kwargs):
    _CALLS.append("boom")
    raise RuntimeError("card declined")


async def slow_handler(**kwargs):
    _CALLS.append("slow")
    await asyncio.sleep(5)
    return {"late": True}


def _cap(method: str, handler: str = "pay_handler", *, approval: str = "auto", after: str = "answer") -> dict:
    return {
        "method": method, "risk": "mutating", "approval": approval, "params_schema": _PARAMS,
        "handler": f"tests.test_chat_choice_action:{handler}", "after": after,
    }


def _option(id_: str, capability: str | None, *, params: dict | None = None, expires: str | None = None) -> dict:
    option: dict = {"id": id_, "label": f"Option {id_}"}
    if capability is not None:
        option["capability"] = capability
    if params is not None:
        option["params"] = params
    if expires is not None:
        option["expires_after"] = expires
    return option


_KEEP = InferenceConfig(
    provider="claude-cli", model="m", location=Locality.remote, session=SessionMode.keep,
    structured_output=StructuredOutputMode.prompt_fallback,
)


def _bundle(*, capabilities: list[dict], options: list[dict], **fields):
    return make_bundle(
        "chat-choice-action", goal=None, kind="chat", channels=_CHANNELS,
        choices={"max_per_turn": 2, "options": options}, capabilities=capabilities,
        handoff={"operators": ["support"]}, **fields,
    )


async def _say(bundle, storage, registry, executor, transport, *, text=None, choice=None, now=_NOW, handler_timeout=TURN_HANDLER_TIMEOUT):
    return await take_turn(
        bundle, storage, registry, executor, conversation_id="conv-act", text=text, choice=choice,
        actor=_PERSON, transport=transport, locks=TurnLocks(), channel="web", customer="cust-a", now=now,
        handler_timeout=handler_timeout,
    )


def _operator() -> Principal:
    return Principal(id="op-a", kind=PrincipalKind.human, roles=["support"], authenticated=True)


async def test_capability_pick_runs_before_model(tmp_path):
    _CALLS.clear()
    bundle = _bundle(capabilities=[_cap("pay")], options=[_option("pay", "pay", params={"amount": 5})])
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", ["pay"]), _offering("done"))
    await _say(bundle, storage, registry, executor, transport, text="hi")
    result = await _say(bundle, storage, registry, executor, transport, choice="pay")

    assert _CALLS == ["pay"]
    assert [(a["method"], a["params"], a["outcome"], a["round"]) for a in result.actions] == [
        ("pay", {"amount": 5}, "success", 0),
    ]
    assert result.reply == "done" and result.error is None
    assert len(transport.calls) == 2
    answering = [m.content for m in transport.calls[1]]
    assert answering[-1].startswith("(The customer picked the option pay: Option pay)")
    assert 'pay {"amount": 5}: ran; its result: {"paid": 5}' in answering[-1]


async def test_expired_pick_runs_nothing(tmp_path):
    _CALLS.clear()
    bundle = _bundle(
        capabilities=[_cap("pay")], options=[_option("pay", "pay", params={"amount": 5}, expires="1h")],
    )
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", ["pay"]), _offering("sorry, that offer has lapsed"))
    await _say(bundle, storage, registry, executor, transport, text="hi")
    result = await _say(
        bundle, storage, registry, executor, transport, choice="pay", now=_NOW + timedelta(hours=2),
    )

    assert _CALLS == [] and result.actions == []
    assert result.reply == "sorry, that offer has lapsed"
    assert transport.calls[1][-1].content == "(The customer picked the option pay: Option pay, but it expired: nothing ran)"
    assert storage.read_turns("conv-act")[-2].choice == {"id": "pay", "label": "Option pay", "expired": True}


async def test_pick_within_expiry_still_runs(tmp_path):
    _CALLS.clear()
    bundle = _bundle(
        capabilities=[_cap("pay")], options=[_option("pay", "pay", params={"amount": 5}, expires="1h")],
    )
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", ["pay"]), _offering("done"))
    await _say(bundle, storage, registry, executor, transport, text="hi")
    result = await _say(
        bundle, storage, registry, executor, transport, choice="pay", now=_NOW + timedelta(minutes=59),
    )

    assert _CALLS == ["pay"] and result.actions[0]["outcome"] == "success"


async def test_request_human_pick_hands_over(tmp_path):
    _CALLS.clear()
    bundle = _bundle(
        capabilities=[_cap("pay")],
        options=[_option("human", "request_human")],
    )
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", ["human"]))
    await _say(bundle, storage, registry, executor, transport, text="hi")
    result = await _say(bundle, storage, registry, executor, transport, choice="human")

    assert len(transport.calls) == 1
    assert result.reply is None and result.error is None and result.state == "waiting"
    assert [(a["method"], a["params"], a["outcome"]) for a in result.actions] == [
        ("request_human", {"reason": "Option human"}, "success"),
    ]
    assert storage.conversation_state("conv-act").state == "waiting"
    stored = storage.read_turns("conv-act")[-1]
    assert stored.role == "agent" and stored.text == "" and stored.actions == result.actions


async def test_final_success_ends_turn_no_model(tmp_path):
    _CALLS.clear()
    bundle = _bundle(
        capabilities=[_cap("pay", after="final")], options=[_option("pay", "pay", params={"amount": 5})],
    )
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", ["pay"]), _offering("after the pay turn"))
    await _say(bundle, storage, registry, executor, transport, text="hi")
    result = await _say(bundle, storage, registry, executor, transport, choice="pay")

    assert _CALLS == ["pay"] and len(transport.calls) == 1
    assert result.reply is None and result.error is None and result.state == "agent"
    assert result.actions[0]["outcome"] == "success" and result.actions[0]["result"] == {"paid": 5}
    stored = storage.read_turns("conv-act")[-1]
    assert (stored.role, stored.text, stored.output) == ("agent", "", None)

    replay = await _say(bundle, storage, registry, executor, transport, text="and now?")
    assert replay.reply == "after the pay turn"
    replayed = [m.content for m in transport.calls[1] if m.role.value == "assistant"]
    assert any(c.startswith('(No reply. This turn\'s action ran: pay {"amount": 5}: ran; its result:') for c in replayed)


@pytest.mark.parametrize(
    ("capability", "handler", "outcome", "expected"),
    [
        (dict(approval="auto"), "boom_handler", "handler_error", "card declined"),
        (dict(approval="deny"), "pay_handler", "rejected", "refused by the gate"),
        (dict(approval="human"), "pay_handler", "pending", "waits for a person"),
    ],
    ids=["handler_error", "refused", "held"],
)
async def test_final_failure_lets_the_model_answer(tmp_path, capability, handler, outcome, expected):
    _CALLS.clear()
    bundle = _bundle(
        capabilities=[_cap("pay", handler, after="final", **capability)],
        options=[_option("pay", "pay", params={"amount": 5})],
    )
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", ["pay"]), _offering("I could not complete it"))
    await _say(bundle, storage, registry, executor, transport, text="hi")
    result = await _say(bundle, storage, registry, executor, transport, choice="pay")

    assert result.reply == "I could not complete it" and result.error is None
    assert [a["outcome"] for a in result.actions] == [outcome]
    assert len(transport.calls) == 2
    assert expected in transport.calls[1][-1].content


async def test_final_timeout_lets_the_model_answer(tmp_path):
    _CALLS.clear()
    bundle = _bundle(
        capabilities=[_cap("pay", "slow_handler", after="final")],
        options=[_option("pay", "pay", params={"amount": 5})],
    )
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", ["pay"]), _offering("it did not finish"))
    await _say(bundle, storage, registry, executor, transport, text="hi")
    result = await _say(bundle, storage, registry, executor, transport, choice="pay", handler_timeout=0.05)

    assert _CALLS == ["slow"] and result.reply == "it did not finish"
    assert result.actions[0]["outcome"] == "handler_error"
    assert "did not return within" in transport.calls[1][-1].content


async def test_answer_capability_hands_result(tmp_path):
    _CALLS.clear()
    bundle = _bundle(
        capabilities=[_cap("pay", after="answer")], options=[_option("pay", "pay", params={"amount": 5})],
    )
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", ["pay"]), _offering("paid, thank you"))
    await _say(bundle, storage, registry, executor, transport, text="hi")
    result = await _say(bundle, storage, registry, executor, transport, choice="pay")

    assert _CALLS == ["pay"] and len(transport.calls) == 2
    assert result.reply == "paid, thank you"
    assert 'ran; its result: {"paid": 5}' in transport.calls[1][-1].content


async def test_pick_operator_holds_runs_nothing(tmp_path):
    _CALLS.clear()
    bundle = _bundle(capabilities=[_cap("pay")], options=[_option("pay", "pay", params={"amount": 5})])
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", ["pay"]))
    await _say(bundle, storage, registry, executor, transport, text="hi")
    handoff.take_over(bundle, storage, "conv-act", _operator())

    result = await _say(bundle, storage, registry, executor, transport, choice="pay")

    assert _CALLS == [] and result.actions == []
    assert result.state == "operator" and result.reply is None
    assert len(transport.calls) == 1
    assert storage.read_turns("conv-act")[-1].choice == {"id": "pay", "label": "Option pay"}


_HOOK: dict[str, object] = {}
_OWNERS: list[str] = []


def takeover_handler(**kwargs):
    _CALLS.append("takeover")
    _HOOK["fn"]()
    return {"paid": kwargs["amount"]}


def owner_handler(**kwargs):
    _OWNERS.append(kwargs["owner"])
    return {"paid": kwargs["amount"]}


async def test_held_pick_answer_is_reply_only(tmp_path):
    _CALLS.clear()
    bundle = _bundle(
        capabilities=[_cap("pay", approval="human")], options=[_option("pay", "pay", params={"amount": 5})],
    )
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", ["pay"]), _proposing("pay"), _offering("held: a person will confirm"))
    await _say(bundle, storage, registry, executor, transport, text="hi")
    result = await _say(bundle, storage, registry, executor, transport, choice="pay")

    assert [(a["method"], a["outcome"], a["round"]) for a in result.actions] == [("pay", "pending", 0)]
    assert result.reply == "held: a person will confirm" and result.error is None
    assert len(transport.calls) == 3
    assert 'propose no actions, use "proposals": []' in transport.calls[1][-1].content


async def test_pick_outcome_apart_from_proposals(tmp_path):
    _CALLS.clear()
    bundle = _bundle(capabilities=[_cap("pay")], options=[_option("pay", "pay", params={"amount": 5})])
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", ["pay"]), _proposing("pay"), _offering("done"))
    await _say(bundle, storage, registry, executor, transport, text="hi")
    await _say(bundle, storage, registry, executor, transport, choice="pay")

    outcomes = transport.calls[2][-1].content.splitlines()
    assert outcomes[0] == (
        'The customer\'s pick ran this action (you did not propose it): pay {"amount": 5}: ran; its result: {"paid": 5}'
    )
    header = outcomes.index("The actions you proposed this turn have run. Their recorded outcomes:")
    proposed = [line for line in outcomes[header + 1:] if line.startswith("- ")]
    assert proposed == ['- pay {"amount": 5}: ran; its result: {"paid": 5}']
    assert len(_CALLS) == 2


async def test_pick_taken_over_mid_action_ends(tmp_path):
    _CALLS.clear()
    bundle = _bundle(
        capabilities=[_cap("pay", "takeover_handler", after="answer")],
        options=[_option("pay", "pay", params={"amount": 5})],
    )
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", ["pay"]), _offering("never sent"))
    await _say(bundle, storage, registry, executor, transport, text="hi")
    _HOOK["fn"] = lambda: handoff.take_over(bundle, storage, "conv-act", _operator())
    result = await _say(bundle, storage, registry, executor, transport, choice="pay")

    assert _CALLS == ["takeover"] and len(transport.calls) == 1
    assert result.reply is None and result.error is None and result.state == "operator"
    assert [a["outcome"] for a in result.actions] == ["success"]
    stored = storage.read_turns("conv-act")[-1]
    assert stored.error.startswith("taken_over") and stored.actions[0]["method"] == "pay"


async def test_pick_taken_over_before_final_ends(tmp_path):
    _CALLS.clear()
    bundle = _bundle(
        capabilities=[_cap("pay", "takeover_handler", after="final")],
        options=[_option("pay", "pay", params={"amount": 5})],
    )
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", ["pay"]), _offering("never sent"))
    await _say(bundle, storage, registry, executor, transport, text="hi")
    _HOOK["fn"] = lambda: handoff.take_over(bundle, storage, "conv-act", _operator())
    result = await _say(bundle, storage, registry, executor, transport, choice="pay")

    assert _CALLS == ["takeover"] and len(transport.calls) == 1
    assert result.reply is None and result.error is None and result.state == "operator"
    stored = storage.read_turns("conv-act")[-1]
    assert stored.error.startswith("taken_over") and stored.actions[0]["outcome"] == "success"


async def test_pick_fills_the_customer_param(tmp_path):
    _OWNERS.clear()
    params = {
        "type": "object", "properties": {"amount": {"type": "number"}, "owner": {"type": "string"}},
        "required": ["amount"],
    }
    capability = {**_cap("pay", "owner_handler"), "params_schema": params, "customer": "owner"}
    bundle = _bundle(capabilities=[capability], options=[_option("pay", "pay", params={"amount": 5})])
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", ["pay"]), _offering("done"))
    await _say(bundle, storage, registry, executor, transport, text="hi")
    result = await _say(bundle, storage, registry, executor, transport, choice="pay")

    assert _OWNERS == ["cust-a"] and result.actions[0]["outcome"] == "success"


async def test_model_failure_keeps_pick_action(tmp_path):
    _CALLS.clear()
    bundle = _bundle(
        capabilities=[_cap("pay", after="answer")], options=[_option("pay", "pay", params={"amount": 5})],
    )
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Failing(_offering("a", ["pay"]), TransportError("model down"))
    await _say(bundle, storage, registry, executor, transport, text="hi")
    result = await _say(bundle, storage, registry, executor, transport, choice="pay")

    assert _CALLS == ["pay"] and result.reply is None
    assert result.error is ErrorKind.model_failed
    assert [(a["method"], a["outcome"], a["round"]) for a in result.actions] == [("pay", "success", 0)]
    stored = storage.read_turns("conv-act")[-1]
    assert stored.error.startswith("model_failed") and stored.actions[0]["method"] == "pay"


@pytest.mark.parametrize("after", ["answer", "final"])
async def test_pick_expiry_inclusive_at_bound(tmp_path, after):
    _CALLS.clear()
    bundle = _bundle(
        capabilities=[_cap("pay", after=after)],
        options=[_option("pay", "pay", params={"amount": 5}, expires="1h")],
    )
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", ["pay"]), _offering("done"))
    await _say(bundle, storage, registry, executor, transport, text="hi")
    result = await _say(
        bundle, storage, registry, executor, transport, choice="pay", now=_NOW + timedelta(hours=1),
    )

    assert _CALLS == ["pay"] and result.actions[0]["outcome"] == "success"


async def test_pick_past_expiry_runs_nothing(tmp_path):
    _CALLS.clear()
    bundle = _bundle(
        capabilities=[_cap("pay")], options=[_option("pay", "pay", params={"amount": 5}, expires="1h")],
    )
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", ["pay"]), _offering("lapsed"))
    await _say(bundle, storage, registry, executor, transport, text="hi")
    result = await _say(
        bundle, storage, registry, executor, transport, choice="pay", now=_NOW + timedelta(hours=1, seconds=1),
    )

    assert _CALLS == [] and result.actions == []
    assert transport.calls[1][-1].content == "(The customer picked the option pay: Option pay, but it expired: nothing ran)"


async def test_newest_offer_counts_for_expiry(tmp_path):
    _CALLS.clear()
    bundle = _bundle(
        capabilities=[_cap("pay")], options=[_option("pay", "pay", params={"amount": 5}, expires="1h")],
    )
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", ["pay"]), _offering("b", ["pay"]), _offering("done"))
    await _say(bundle, storage, registry, executor, transport, text="hi")
    await _say(bundle, storage, registry, executor, transport, text="more", now=_NOW + timedelta(minutes=50))
    result = await _say(
        bundle, storage, registry, executor, transport, choice="pay", now=_NOW + timedelta(minutes=90),
    )

    assert _CALLS == ["pay"] and result.actions[0]["outcome"] == "success"


async def test_expired_pick_replays_as_expired(tmp_path):
    _CALLS.clear()
    bundle = _bundle(
        capabilities=[_cap("pay")], options=[_option("pay", "pay", params={"amount": 5}, expires="1h")],
    )
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", ["pay"]), _offering("lapsed"), _offering("ok"))
    await _say(bundle, storage, registry, executor, transport, text="hi")
    await _say(bundle, storage, registry, executor, transport, choice="pay", now=_NOW + timedelta(hours=2))
    await _say(bundle, storage, registry, executor, transport, text="again", now=_NOW + timedelta(hours=3))

    replayed = [m.content for m in transport.calls[2]]
    assert "(The customer picked the option pay: Option pay, but it expired: nothing ran)" in replayed
    assert "(The customer picked the option pay: Option pay)" not in replayed
    assert _CALLS == []


class _Failing(_Replies):
    """Answers call by call; an exception in `replies` is raised instead of answered."""

    async def complete(self, messages, *, temperature=None, max_tokens=None, session=None) -> Completion:
        self.calls.append(list(messages))
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return Completion(text=reply)


class _KeptReplies(_Replies):
    """A kept-session transport: every call answers in the one session, so the test sees a resumed call."""

    keeps_sessions = True


async def test_keep_pick_reaches_resumed_session(tmp_path):
    _CALLS.clear()
    bundle = _bundle(
        capabilities=[_cap("pay")], options=[_option("pay", "pay", params={"amount": 5})],
        inference=_KEEP,
    )
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _KeptReplies(_offering("a", ["pay"]), _offering("done"))
    await _say(bundle, storage, registry, executor, transport, text="hi")
    await _say(bundle, storage, registry, executor, transport, choice="pay", now=_NOW + timedelta(minutes=1))

    resumed = [m.content for m in transport.calls[1]]
    assert "hi" not in resumed
    assert resumed[-1].startswith("(The customer picked the option pay: Option pay)")
    assert 'pay {"amount": 5}: ran; its result: {"paid": 5}' in resumed[-1]


async def test_keep_expired_pick_reaches_session(tmp_path):
    _CALLS.clear()
    bundle = _bundle(
        capabilities=[_cap("pay")], options=[_option("pay", "pay", params={"amount": 5}, expires="1h")],
        inference=_KEEP,
    )
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _KeptReplies(_offering("a", ["pay"]), _offering("lapsed"))
    await _say(bundle, storage, registry, executor, transport, text="hi")
    await _say(bundle, storage, registry, executor, transport, choice="pay", now=_NOW + timedelta(hours=2))

    assert transport.calls[1][-1].content == "(The customer picked the option pay: Option pay, but it expired: nothing ran)"


async def test_keep_final_pick_replays_unseen(tmp_path):
    _CALLS.clear()
    bundle = _bundle(
        capabilities=[_cap("pay", after="final")], options=[_option("pay", "pay", params={"amount": 5})],
        inference=_KEEP,
    )
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _KeptReplies(_offering("a", ["pay"]), _offering("after the pay turn"))
    await _say(bundle, storage, registry, executor, transport, text="hi")
    await _say(bundle, storage, registry, executor, transport, choice="pay", now=_NOW + timedelta(minutes=1))
    await _say(bundle, storage, registry, executor, transport, text="and now?", now=_NOW + timedelta(minutes=2))

    sent = [m.content for m in transport.calls[1]][1:]  # the first message is the format instruction
    assert sent[0] == "(The customer picked the option pay: Option pay)"
    assert sent[1].startswith("(No reply. This turn's action ran: pay")
    assert sent[-1] == "and now?"

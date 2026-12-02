"""`core.chat.take_turn` with proposals: a turn's actions pass the same gate and executor a cycle's do, their
recorded outcomes reach the response and the ledger, and the reply is asked after them and never trusted over
them. A held action answers the turn; a proposal in the reply round is refused and re-asked, never run; a model
error in the reply round keeps the actions' outcomes in the turn."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone

from loom.contracts import (
    BehaviorSpec, Capability, InferenceConfig, Locality, SessionMode, StructuredOutputMode,
)
from loom.contracts.action import Principal, PrincipalKind
from loom.core.chat import TURN_MAX_ROUNDS, TurnLocks, take_turn
from loom.inference import ChatTransport, Completion, TransportError
from loom.safety.release import list_pending

from .support import make_bundle, wire
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
_CUSTOMER = Principal(id="customer-1", kind=PrincipalKind.human, roles=[], authenticated=True)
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


def slow_sync_handler(**kwargs):
    _CALLS.append("slow_sync")
    time.sleep(0.5)
    return {"late": True}


def wrong_shape_handler(**kwargs):
    _CALLS.append("wrong")
    return "not-an-object"


def wipe_handler(**kwargs):
    _CALLS.append("wipe")
    return {"wiped": True}


def _cap(method: str, handler: str, approval: str = "auto", returns=None) -> Capability:
    fields = {
        "method": method, "risk": "mutating", "approval": approval, "params_schema": _PARAMS,
        "handler": f"tests.test_chat_actions:{handler}",
    }
    if returns is not None:
        fields["returns"] = returns
    return Capability(**fields)


def _bundle(*caps: Capability):
    return make_bundle(
        "chat-actions", objectives={"noop": "1 == 1"},
        behavior=BehaviorSpec(directive="a terse test agent"), capabilities=list(caps),
    )


def _proposal(method: str, amount: float = 5) -> dict:
    return {"method": method, "params": {"amount": amount}, "rationale": "the customer asked"}


def _emission(reply: str, proposals: list | None = None) -> str:
    return json.dumps({"proposals": proposals or [], "output": {"reply": reply}})


class _Queue(ChatTransport):
    """Answers call by call from `replies`: a string is the reply text, an exception is raised. Records every call."""

    def __init__(self, *replies) -> None:
        self.replies = list(replies)
        self.calls: list[list] = []

    async def complete(self, messages, *, temperature=None, max_tokens=None, session=None) -> Completion:
        self.calls.append(list(messages))
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return Completion(text=reply)


async def _turn(bundle, storage, registry, executor, transport, text="hello", **kwargs):
    return await take_turn(
        bundle, storage, registry, executor, conversation_id="conv-a", text=text, actor=_CUSTOMER,
        transport=transport, locks=TurnLocks(), now=_NOW, **kwargs,
    )


async def test_turn_action_passes_gate(tmp_path):
    _CALLS.clear()
    bundle = _bundle(_cap("pay", "pay_handler"), _cap("wipe", "wipe_handler", approval="deny"))
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _Queue(
        _emission("working", [_proposal("pay"), _proposal("wipe")]),
        _emission("paid, and the wipe was refused"),
    )
    result = await _turn(bundle, storage, registry, executor, transport)

    assert "wipe" not in _CALLS and _CALLS == ["pay"]
    assert [(a["method"], a["outcome"]) for a in result.actions] == [("pay", "success"), ("wipe", "rejected")]
    assert result.actions[0]["result"] == {"paid": 5}
    assert result.reply == "paid, and the wipe was refused"
    proposal_ids = {a["proposal_id"] for a in result.actions}
    ledger_ids = {r.proposal_id for r in storage.query_audit(cycle_id=result.turn_id)}
    assert proposal_ids <= ledger_ids
    assert storage.read_turns("conv-a")[1].actions == result.actions


async def test_reply_round_states_the_failure(tmp_path):
    _CALLS.clear()
    bundle = _bundle(_cap("pay", "boom_handler"))
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _Queue(_emission("working", [_proposal("pay")]), _emission("Your payment went through!"))
    result = await _turn(bundle, storage, registry, executor, transport)

    assert result.actions[0]["outcome"] == "handler_error"
    assert "card declined" in result.actions[0]["errors"][0]
    reply_prompt = transport.calls[-1][-1].content
    assert "failed" in reply_prompt and "card declined" in reply_prompt


async def test_slow_handler_is_failed_by_bound(tmp_path):
    _CALLS.clear()
    bundle = _bundle(_cap("pay", "slow_handler"))
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _Queue(_emission("working", [_proposal("pay")]), _emission("sorry, it did not finish"))
    result = await _turn(bundle, storage, registry, executor, transport, handler_timeout=0.05)

    assert result.error is None and _CALLS == ["slow"]
    assert result.actions[0]["outcome"] == "handler_error"
    assert "did not return within" in result.actions[0]["errors"][0]
    ledger = storage.query_audit(proposal_id=result.actions[0]["proposal_id"])
    assert ledger[-1].outcome.value == "handler_error"


async def test_slow_sync_handler_is_failed(tmp_path):
    _CALLS.clear()
    bundle = _bundle(_cap("pay", "slow_sync_handler"))
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _Queue(_emission("working", [_proposal("pay")]), _emission("sorry, it did not finish"))
    result = await _turn(bundle, storage, registry, executor, transport, handler_timeout=0.05)

    assert result.error is None and _CALLS == ["slow_sync"]
    assert result.actions[0]["outcome"] == "handler_error"
    assert "did not return within" in result.actions[0]["errors"][0]


async def test_wrong_shape_result_is_invalid(tmp_path):
    _CALLS.clear()
    bundle = _bundle(_cap("pay", "wrong_shape_handler", returns={"type": "object"}))
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _Queue(_emission("working", [_proposal("pay")]), _emission("done"))
    result = await _turn(bundle, storage, registry, executor, transport)

    assert result.actions[0]["outcome"] == "invalid_result"
    assert result.actions[0]["errors"]


async def test_held_action_answers_the_turn(tmp_path):
    _CALLS.clear()
    bundle = _bundle(_cap("pay", "pay_handler", approval="human"))
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _Queue(
        _emission("I will pay", [_proposal("pay")]),
        _emission("Your payment waits for a person to approve it."),
    )
    result = await _turn(bundle, storage, registry, executor, transport)

    assert result.error is None
    assert result.reply == "Your payment waits for a person to approve it."
    assert [a["outcome"] for a in result.actions] == ["pending"]
    assert "waits for a person" in transport.calls[-1][-1].content
    assert _CALLS == []
    assert [p.proposal_id for p in list_pending(storage)] == [result.actions[0]["proposal_id"]]


async def test_reply_round_proposal_refused(tmp_path, monkeypatch):
    monkeypatch.setattr("loom.core.chat.TURN_MAX_ROUNDS", 1)
    _CALLS.clear()
    bundle = _bundle(_cap("pay", "pay_handler"))
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _Queue(
        _emission("working", [_proposal("pay")]),
        _emission("paying again", [_proposal("pay", amount=9)]),
        _emission("paid 5"),
    )
    result = await _turn(bundle, storage, registry, executor, transport)

    assert result.reply == "paid 5"
    assert _CALLS == ["pay"]
    assert [a["params"] for a in result.actions] == [{"amount": 5}]
    assert len(transport.calls) == 3
    outcomes = {r.outcome.value for r in storage.query_audit(cycle_id=result.turn_id) if r.outcome is not None}
    assert "invalid" in outcomes


async def test_reply_round_error_keeps_outcomes(tmp_path):
    _CALLS.clear()
    bundle = _bundle(_cap("pay", "pay_handler"))
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _Queue(_emission("working", [_proposal("pay")]), TransportError("endpoint down"))
    result = await _turn(bundle, storage, registry, executor, transport)

    assert result.reply is None and result.error.value == "model_failed"
    assert [a["outcome"] for a in result.actions] == ["success"]
    assert _CALLS == ["pay"]
    stored = storage.read_turns("conv-a")[1]
    assert stored.error == "model_failed: TransportError: endpoint down" and stored.actions[0]["outcome"] == "success"


async def test_list_then_hold_in_one_turn(tmp_path):
    _CALLS.clear()
    bundle = _bundle(_cap("pay", "pay_handler"), _cap("hold", "wipe_handler", approval="human"))
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _Queue(
        _emission("let me look", [_proposal("pay", 1)]),
        _emission("now reserving", [_proposal("hold", 2)]),
        _emission("it waits for a person"),
    )
    result = await _turn(bundle, storage, registry, executor, transport)

    assert [(a["method"], a["round"], a["outcome"]) for a in result.actions] == [
        ("pay", 1, "success"), ("hold", 2, "pending"),
    ]
    assert result.reply == "it waits for a person" and len(transport.calls) == 3
    assert "paid" in transport.calls[1][-1].content and "propose them" in transport.calls[1][-1].content
    assert storage.read_turns("conv-a")[1].actions == result.actions


async def test_no_proposals_reply_needs_no_round(tmp_path):
    _CALLS.clear()
    bundle = _bundle(_cap("pay", "pay_handler"))
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _Queue(_emission("looking", [_proposal("pay")]), _emission("done, paid 5"))
    result = await _turn(bundle, storage, registry, executor, transport)

    assert result.reply == "done, paid 5" and len(transport.calls) == 2
    assert [a["round"] for a in result.actions] == [1]


async def test_cap_runs_rounds_then_reply(tmp_path):
    _CALLS.clear()
    bundle = _bundle(_cap("pay", "pay_handler"))
    storage, registry, executor = wire(tmp_path, bundle)
    again = _emission("more", [_proposal("pay")])
    transport = _Queue(*[again] * TURN_MAX_ROUNDS, _emission("late proposal", [_proposal("pay", 9)]), _emission("done"))
    result = await _turn(bundle, storage, registry, executor, transport)

    assert result.reply == "done" and result.error is None
    assert _CALLS == ["pay"] * TURN_MAX_ROUNDS
    assert [a["round"] for a in result.actions] == list(range(1, TURN_MAX_ROUNDS + 1))
    assert len(transport.calls) == TURN_MAX_ROUNDS + 2


async def test_gate_refusal_mid_rounds(tmp_path):
    _CALLS.clear()
    bundle = _bundle(_cap("pay", "pay_handler"), _cap("wipe", "wipe_handler", approval="deny"))
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _Queue(
        _emission("wiping", [_proposal("wipe")]),
        _emission("paying instead", [_proposal("pay")]),
        _emission("paid"),
    )
    result = await _turn(bundle, storage, registry, executor, transport)

    assert [(a["method"], a["round"], a["outcome"]) for a in result.actions] == [
        ("wipe", 1, "rejected"), ("pay", 2, "success"),
    ]
    assert _CALLS == ["pay"] and result.reply == "paid"


async def test_held_proposal_stops_rounds(tmp_path):
    _CALLS.clear()
    bundle = _bundle(_cap("pay", "pay_handler", approval="human"))
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _Queue(
        _emission("paying", [_proposal("pay")]),
        _emission("again?", [_proposal("pay", 9)]),
        _emission("it waits for a person"),
    )
    result = await _turn(bundle, storage, registry, executor, transport)

    assert [a["outcome"] for a in result.actions] == ["pending"]
    assert result.reply == "it waits for a person" and _CALLS == []
    assert "propose them" not in transport.calls[1][-1].content


async def test_model_failure_mid_rounds_keeps(tmp_path):
    _CALLS.clear()
    bundle = _bundle(_cap("pay", "pay_handler"))
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _Queue(
        _emission("one", [_proposal("pay")]), _emission("two", [_proposal("pay", 2)]), TransportError("down"),
    )
    result = await _turn(bundle, storage, registry, executor, transport)

    assert result.reply is None and result.error.value == "model_failed"
    assert [a["round"] for a in result.actions] == [1, 2]
    assert storage.read_turns("conv-a")[1].actions == result.actions


class _Kept(_Queue):
    keeps_sessions = True

    def __init__(self, *replies) -> None:
        super().__init__(*replies)
        self.sessions: list[str | None] = []

    async def complete(self, messages, *, temperature=None, max_tokens=None, session=None) -> Completion:
        done = await super().complete(messages, temperature=temperature, max_tokens=max_tokens, session=session)
        self.sessions.append(session.id if session is not None else None)
        return Completion(text=done.text, session="sess-1")


async def test_kept_session_rounds_send_news(tmp_path):
    _CALLS.clear()
    bundle = make_bundle(
        "chat-actions", objectives={"noop": "1 == 1"}, behavior=BehaviorSpec(directive="a terse test agent"),
        capabilities=[_cap("pay", "pay_handler")],
        inference=InferenceConfig(
            provider="claude-cli", model="m", location=Locality.remote, session=SessionMode.keep,
            structured_output=StructuredOutputMode.prompt_fallback,
        ),
    )
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _Kept(
        _emission("one", [_proposal("pay", 1)]), _emission("two", [_proposal("pay", 2)]), _emission("done"),
    )
    result = await _turn(bundle, storage, registry, executor, transport)

    assert result.reply == "done" and [a["round"] for a in result.actions] == [1, 2]
    assert transport.sessions[1:] == ["sess-1", "sess-1"]
    assert '"amount": 1' in transport.calls[1][-1].content
    assert '"amount": 1' not in transport.calls[2][-1].content

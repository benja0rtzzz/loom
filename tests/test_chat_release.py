"""A held action released later lands in its conversation (`api/lifecycle.py`): a chat turn's held action,
approved or rejected through `POST /proposals/{id}/approve|reject`, appends one `event` turn to that
conversation, its text built from the recorded outcome. A cycle's held action appends nothing.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone


from loom.api.tokens import issue, namespace_for
from loom.contracts import BehaviorSpec, Capability
from loom.core.chat import TurnLocks, take_turn
from loom.contracts.action import Principal, PrincipalKind
from loom.inference import ChatTransport, Completion
from loom.safety.executor import Executor
from loom.safety.registry import Registry

from .support import make_bundle, park, transfer_cap, wire, signed_app, SignedInClient
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
_CUSTOMER = Principal(id="customer-1", kind=PrincipalKind.human, roles=[], authenticated=True)
_OPERATOR = {"id": "operator-1", "kind": "human", "authenticated": True}
_PARAMS = {"type": "object", "properties": {"amount": {"type": "number"}}, "required": ["amount"]}
_CALLS: list[str] = []


def pay_handler(**kwargs):
    _CALLS.append("pay")
    return {"paid": kwargs["amount"]}


def boom_handler(**kwargs):
    _CALLS.append("boom")
    raise RuntimeError("card declined")


def _cap(method: str, handler: str) -> Capability:
    return Capability(
        method=method, risk="mutating", approval="human", params_schema=_PARAMS,
        handler=f"tests.test_chat_release:{handler}",
    )


def _bundle(*caps: Capability):
    return make_bundle(
        "chat-release", objectives={"noop": "1 == 1"},
        behavior=BehaviorSpec(directive="a terse test agent"), capabilities=list(caps),
    )


def _proposal(method: str, amount: float = 5) -> dict:
    return {"method": method, "params": {"amount": amount}, "rationale": "the customer asked"}


def _emission(reply: str, proposals: list | None = None) -> str:
    return json.dumps({"proposals": proposals or [], "output": {"reply": reply}})


class _Queue(ChatTransport):
    def __init__(self, *replies) -> None:
        self.replies = list(replies)

    async def complete(self, messages, *, temperature=None, max_tokens=None, session=None) -> Completion:
        return Completion(text=self.replies.pop(0))


async def _turn(bundle, storage, registry, executor, conversation_id, transport, text="hello"):
    return await take_turn(
        bundle, storage, registry, executor, conversation_id=conversation_id, text=text, actor=_CUSTOMER,
        transport=transport, locks=TurnLocks(), now=_NOW,
    )


def _held_pay_turn(bundle, storage, registry, executor, conversation_id="conv-a") -> str:
    """One chat turn proposing a human-approved `pay`; returns the held proposal's id."""
    transport = _Queue(_emission("working", [_proposal("pay")]), _emission("waits for a person"))
    result = asyncio.run(_turn(bundle, storage, registry, executor, conversation_id, transport))
    assert [a["outcome"] for a in result.actions] == ["pending"]
    return result.actions[0]["proposal_id"]


def _events(storage, conversation_id="conv-a"):
    return [t for t in storage.read_turns(conversation_id) if t.role == "event"]


def test_approved_held_action_lands_in_chat(tmp_path):
    _CALLS.clear()
    bundle = _bundle(_cap("pay", "pay_handler"))
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    pid = _held_pay_turn(bundle, storage, registry, executor)
    client = SignedInClient(signed_app(bundle, storage), base_url="http://127.0.0.1")

    resp = client.post(f"/proposals/{pid}/approve")
    assert resp.status_code == 200 and resp.json()["outcome"] == "success"

    turns = storage.read_turns("conv-a")
    assert turns[-1].role == "event"
    event = turns[-1]
    assert "approved" in event.text and "ran" in event.text and '"paid": 5' in event.text
    assert event.actions == [{
        "method": "pay", "proposal_id": pid, "outcome": "success",
        "result": {"paid": 5}, "errors": [],
    }]
    assert _CALLS == ["pay"]


def test_release_event_one_conversation(tmp_path):
    _CALLS.clear()
    bundle = _bundle(_cap("pay", "pay_handler"))
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    pid = _held_pay_turn(bundle, storage, registry, executor, "conv-a")
    other = asyncio.run(_turn(bundle, storage, registry, executor, "conv-b", _Queue(_emission("hi"))))
    assert other.error is None
    before_b = len(storage.read_turns("conv-b"))
    client = SignedInClient(signed_app(bundle, storage), base_url="http://127.0.0.1")

    assert client.post(f"/proposals/{pid}/approve").status_code == 200

    assert len(_events(storage, "conv-a")) == 1
    assert len(storage.read_turns("conv-b")) == before_b
    assert _events(storage, "conv-b") == []


def test_rejected_release_event(tmp_path):
    _CALLS.clear()
    bundle = _bundle(_cap("pay", "pay_handler"))
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    pid = _held_pay_turn(bundle, storage, registry, executor)
    client = SignedInClient(signed_app(bundle, storage), base_url="http://127.0.0.1")

    assert client.post(f"/proposals/{pid}/reject").status_code == 200

    (event,) = _events(storage)
    assert "rejected" in event.text and "did not run" in event.text
    assert event.actions[0]["outcome"] == "rejected" and event.actions[0]["proposal_id"] == pid
    assert _CALLS == []


def test_failed_release_event_carries_error(tmp_path):
    _CALLS.clear()
    bundle = _bundle(_cap("pay", "boom_handler"))
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    pid = _held_pay_turn(bundle, storage, registry, executor)
    client = SignedInClient(signed_app(bundle, storage), base_url="http://127.0.0.1")

    assert client.post(f"/proposals/{pid}/approve").status_code == 200

    (event,) = _events(storage)
    assert "failed" in event.text and "card declined" in event.text
    assert event.actions[0]["outcome"] == "handler_error"
    assert "card declined" in event.actions[0]["errors"][0]


def test_gate_refusal_on_release_is_stated(tmp_path):
    _CALLS.clear()
    cap = Capability(
        method="pay", risk="mutating", approval="human", params_schema=_PARAMS,
        handler="tests.test_chat_release:pay_handler", condition="actor.id == 'tester'",
    )
    bundle = _bundle(cap)
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    tester = Principal(id="tester", kind=PrincipalKind.service, roles=[], authenticated=True)
    transport = _Queue(_emission("working", [_proposal("pay")]), _emission("waits for a person"))
    held = asyncio.run(take_turn(
        bundle, storage, registry, executor, conversation_id="conv-a", text="hello", actor=tester,
        transport=transport, locks=TurnLocks(), now=_NOW,
    ))
    assert [a["outcome"] for a in held.actions] == ["pending"]
    pid = held.actions[0]["proposal_id"]
    app = signed_app(bundle, storage)
    operator = issue(app.state.test_secrets, namespace_for(bundle.name), "operator", kind=PrincipalKind.human)
    client = SignedInClient(app, base_url="http://127.0.0.1")

    resp = client.post(f"/proposals/{pid}/approve", headers={"Authorization": f"Bearer {operator}"})

    assert resp.status_code == 200 and resp.json()["outcome"] == "rejected"
    assert resp.json()["event_error"] is None
    (event,) = _events(storage)
    assert "operator approved the held action pay, but the gate refused it" in event.text
    assert "It did not run." in event.text and _CALLS == []


def test_event_failure_keeps_release_answer(tmp_path, monkeypatch):
    _CALLS.clear()
    bundle = _bundle(_cap("pay", "pay_handler"))
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    pid = _held_pay_turn(bundle, storage, registry, executor)

    def store_full(*args, **kwargs):
        raise RuntimeError("store is full")

    monkeypatch.setattr("loom.api.lifecycle._release_event", store_full)
    client = SignedInClient(signed_app(bundle, storage), base_url="http://127.0.0.1")

    resp = client.post(f"/proposals/{pid}/approve")

    assert resp.status_code == 200
    body = resp.json()
    assert body["outcome"] == "success" and body["result"] == {"paid": 5}
    assert body["event_error"] == "RuntimeError: store is full"
    assert _CALLS == ["pay"] and _events(storage) == []


def test_cycle_held_action_appends_nothing(tmp_path):
    bundle = _bundle(_cap("pay", "pay_handler"), transfer_cap())
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    asyncio.run(_turn(bundle, storage, registry, executor, "conv-a", _Queue(_emission("hi"))))
    before = storage.read_turns("conv-a")
    asyncio.run(park(Executor(Registry(bundle), storage), "prop-cycle", amount=42, cycle_id="cycle-x"))
    client = SignedInClient(signed_app(bundle, storage), base_url="http://127.0.0.1")

    assert client.post("/proposals/prop-cycle/approve").status_code == 200

    assert storage.conversation_of_turn("cycle-x") is None
    assert storage.read_turns("conv-a") == before

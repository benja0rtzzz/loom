"""A `kind: chat` bundle's turns belong to a customer (goal 12): the API opens or resumes the customer's own
conversation, a turn names its channel and customer, Loom (never the model) supplies a capability's
`customer` parameter, and `limits.per_customer` trips for one customer only. A `goal` bundle is unchanged."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from loom.api import create_app
from loom.contracts import BehaviorSpec, Capability
from loom.contracts.action import Principal, PrincipalKind
from loom.core.chat import ConversationNotTheirs, CustomerLimitTripped, TurnLocks, customer_identity, take_turn
from loom.core.commands import Commands
from loom.inference import ChatTransport, Completion

from .support import make_bundle, signin, wire
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
_ACTOR = Principal(id="widget", kind=PrincipalKind.human, roles=[], authenticated=True)
_CHANNELS = [{"name": "web", "identity": "web-widget"}, {"name": "sms", "identity": "+15550100"}]
_BOOK = {
    "type": "object",
    "properties": {"who": {"type": "string"}, "slot": {"type": "string"}},
    "required": ["who", "slot"],
}
_BOOKED: list[dict] = []


def book_handler(**kwargs):
    _BOOKED.append(kwargs)
    return {"booked": kwargs["slot"]}


def _bundle(**fields):
    return make_bundle(
        "chat-customers", goal=None, kind="chat", channels=_CHANNELS,
        behavior=BehaviorSpec(directive="a terse test agent"),
        capabilities=[Capability(
            method="book", risk="mutating", approval="auto", params_schema=_BOOK, customer="who",
            handler="tests.test_chat_customers:book_handler",
        )],
        **fields,
    )


def _emission(reply: str, proposals: list | None = None) -> str:
    return json.dumps({"proposals": proposals or [], "output": {"reply": reply}})


def _book(**params) -> dict:
    return {"method": "book", "params": {"slot": "10:00", **params}, "rationale": "asked"}


class _Queue(ChatTransport):
    def __init__(self, *replies) -> None:
        self.replies = list(replies)
        self.calls: list[list] = []

    async def complete(self, messages, *, temperature=None, max_tokens=None, session=None) -> Completion:
        self.calls.append(list(messages))
        return Completion(text=self.replies.pop(0))


def _app(tmp_path, transport, bundle):
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    commands = Commands(bundle, storage, registry, executor, transport=transport)
    check, headers = signin(bundle)
    app = create_app(bundle, storage, signin=check, commands=commands)
    app.state.test_headers = headers
    return app


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1", headers=app.state.test_headers,
    )


async def _open(client, customer="cust-a", channel="web"):
    return await client.post("/conversations", json={"channel": channel, "customer": customer})


async def _say(client, conversation_id, customer="cust-a", channel="web", text="hi"):
    return await client.post(
        f"/conversations/{conversation_id}/turns", json={"text": text, "channel": channel, "customer": customer},
    )


@pytest.mark.parametrize("body", [
    None, {"channel": "web"}, {"customer": "cust-a"}, {"channel": "fax", "customer": "cust-a"},
    {"channel": "web", "customer": ""}, {"channel": "web", "customer": "a\nb"},
    {"channel": "web", "customer": "x" * 121},
], ids=["none", "no-customer", "no-channel", "bad-channel", "empty", "control", "long"])
async def test_open_refuses_malformed(tmp_path, body):
    app = _app(tmp_path, _Queue(), _bundle())
    async with _client(app) as client:
        response = await client.post("/conversations", json=body) if body is not None else await client.post("/conversations")
    assert response.status_code == 422


async def test_customers_resume_their_own(tmp_path):
    app = _app(tmp_path, _Queue(), _bundle())
    async with _client(app) as client:
        a = (await _open(client)).json()
        again = (await _open(client)).json()
        b = (await _open(client, customer="cust-b")).json()
        a_sms = (await _open(client, channel="sms")).json()
    assert a["resumed"] is False and again == {"id": a["id"], "resumed": True}
    assert b["resumed"] is False and b["id"] != a["id"]
    assert a_sms["id"] not in (a["id"], b["id"])


@pytest.mark.parametrize("extra", [{}, {"channel": "web"}, {"customer": "cust-a"}, {"channel": "fax", "customer": "c"}])
async def test_turn_needs_channel_customer(tmp_path, extra):
    transport = _Queue()
    app = _app(tmp_path, transport, _bundle())
    async with _client(app) as client:
        conversation = (await _open(client)).json()["id"]
        response = await client.post(f"/conversations/{conversation}/turns", json={"text": "hi", **extra})
    assert response.status_code == 422 and transport.calls == []


async def test_turn_of_another_customer_403(tmp_path):
    transport = _Queue()
    app = _app(tmp_path, transport, _bundle())
    async with _client(app) as client:
        conversation = (await _open(client)).json()["id"]
        other = await _say(client, conversation, customer="cust-b")
        wrong_channel = await _say(client, conversation, channel="sms")
        turns = (await client.get(f"/conversations/{conversation}/turns")).json()["turns"]
    assert other.status_code == 403 and wrong_channel.status_code == 403
    assert transport.calls == [] and turns == []


async def test_handler_gets_the_customer(tmp_path):
    _BOOKED.clear()
    transport = _Queue(_emission("booking", [_book()]), _emission("booked"))
    bundle = _bundle()
    storage, registry, executor = wire(tmp_path, bundle)
    result = await take_turn(
        bundle, storage, registry, executor, conversation_id="conv-1", text="book me", actor=_ACTOR,
        transport=transport, locks=TurnLocks(), now=_NOW, channel="web", customer="cust-a",
    )
    assert _BOOKED == [{"who": "cust-a", "slot": "10:00"}]
    assert result.actions[0]["outcome"] == "success"
    shown = transport.calls[0][0].content
    assert '"slot"' in shown and '"who"' not in shown


async def test_proposal_naming_customer_refused(tmp_path):
    _BOOKED.clear()
    transport = _Queue(_emission("booking", [_book(who="cust-b")]), _emission("refused"))
    bundle = _bundle()
    storage, registry, executor = wire(tmp_path, bundle)
    result = await take_turn(
        bundle, storage, registry, executor, conversation_id="conv-1", text="book cust-b", actor=_ACTOR,
        transport=transport, locks=TurnLocks(), now=_NOW, channel="web", customer="cust-a",
    )
    action = result.actions[0]
    assert _BOOKED == [] and action["outcome"] == "rejected"
    assert "supplied by Loom" in action["errors"][0]
    rows = storage.query_audit(proposal_id=action["proposal_id"])
    assert rows and rows[-1].outcome.value == "rejected"
    assert "supplied by Loom" in transport.calls[1][-1].content


async def test_limit_trips_one_customer(tmp_path):
    bundle = _bundle(limits={"per_customer": {"max_turns": 1, "window": "1h"}})
    transport = _Queue(_emission("one"), _emission("two"))
    app = _app(tmp_path, transport, bundle)
    async with _client(app) as client:
        a = (await _open(client)).json()["id"]
        b = (await _open(client, customer="cust-b")).json()["id"]
        first = await _say(client, a)
        second = await _say(client, a)
        other = await _say(client, b, customer="cust-b")
    assert [first.status_code, second.status_code, other.status_code] == [200, 429, 200]
    assert "limits.per_customer" in second.json()["detail"]
    assert len(transport.calls) == 2


async def test_limit_window_rolls_on(tmp_path):
    bundle = _bundle(limits={"per_customer": {"max_turns": 1, "window": "1h"}})
    transport = _Queue(_emission("one"), _emission("two"))
    storage, registry, executor = wire(tmp_path, bundle)

    async def turn(at):
        return await take_turn(
            bundle, storage, registry, executor, conversation_id="conv-1", text="hi", actor=_ACTOR,
            transport=transport, locks=TurnLocks(), now=at, channel="web", customer="cust-a",
        )

    await turn(_NOW)
    with pytest.raises(CustomerLimitTripped):
        await turn(_NOW + timedelta(minutes=30))
    assert (await turn(_NOW + timedelta(hours=2))).reply == "two"


async def test_in_process_turn_needs_customer(tmp_path):
    bundle = _bundle()
    storage, registry, executor = wire(tmp_path, bundle)
    commands = Commands(bundle, storage, registry, executor, transport=_Queue(_emission("ok")))
    with pytest.raises(ValueError, match="customer"):
        await commands.take_turn("conv-1", "hi", actor=_ACTOR, locks=TurnLocks(), channel="web")
    with pytest.raises(ConversationNotTheirs):
        storage.open_conversation("conv-9", opened_at=_NOW, opened_by="x", channel="web", customer="cust-b")
        await commands.take_turn("conv-9", "hi", actor=_ACTOR, locks=TurnLocks(), channel="web", customer="cust-a")


@pytest.mark.parametrize("identity", ["", "x" * 121, "a\x00b", "a‮b", "a\nb"])
def test_identity_refuses_malformed(identity):
    with pytest.raises(ValueError):
        customer_identity(identity)


def test_identity_accepts_a_handle():
    assert customer_identity("+1 555 0100") == "+1 555 0100"


async def test_goal_kind_is_unchanged(tmp_path):
    goal = make_bundle("goal-customers", behavior=BehaviorSpec(directive="a terse test agent"))
    app = _app(tmp_path, _Queue(_emission("hello")), goal)
    async with _client(app) as client:
        opened = await client.post("/conversations")
        conversation = opened.json()["id"]
        refused = await client.post(
            f"/conversations/{conversation}/turns", json={"text": "hi", "channel": "web", "customer": "c"},
        )
        answered = await client.post(f"/conversations/{conversation}/turns", json={"text": "hi"})
    assert opened.status_code == 200 and list(opened.json()) == ["id"]
    assert refused.status_code == 422
    assert answered.status_code == 200 and answered.json()["reply"] == "hello"

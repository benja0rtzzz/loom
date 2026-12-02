"""A chat conversation's life (goal 12): opening one writes no cycle row, `idle_close` closes a conversation and the
customer's next contact opens a new one, `delete_after` deletes the text and keeps the audit rows, and a goal
bundle keeps its opening cycle. Time is passed or patched, never the wall clock."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from loom.contracts import BehaviorSpec
from loom.contracts.action import Principal, PrincipalKind
from loom.contracts.bundle import Conversations
from loom.core.chat import (
    ConversationClosed, SweepResult, TurnLocks, sweep_conversations, take_turn,
)

from .support import make_bundle, wire
from .test_chat_customers import _CHANNELS, _Queue, _app, _client, _emission, _open, _say
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_T0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
_ACTOR = Principal(id="widget", kind=PrincipalKind.human, roles=[], authenticated=True)
_HOUR = timedelta(hours=1)


def _chat(**conversations):
    return make_bundle(
        "chat-life", goal=None, kind="chat", channels=_CHANNELS,
        behavior=BehaviorSpec(directive="a terse test agent"),
        conversations=conversations,
    )


class _Clock:
    def __init__(self) -> None:
        self.at = _T0

    def __call__(self) -> datetime:
        return self.at


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr("loom.api.chat.now_utc", c)
    monkeypatch.setattr("loom.core.chat.now_utc", c)
    return c


async def _turn(bundle, wired, conversation_id, at, transport, *, locks=None):
    storage, registry, executor = wired
    return await take_turn(
        bundle, storage, registry, executor, conversation_id=conversation_id, text="hi", actor=_ACTOR,
        transport=transport, locks=locks or TurnLocks(), now=at, channel="web", customer="cust-a",
    )


async def test_chat_opening_writes_no_cycle(tmp_path):
    bundle = _chat()
    wired = wire(tmp_path, bundle)
    result = await _turn(bundle, wired, "conv-1", _T0, _Queue(_emission("hello")))
    storage = wired[0]
    assert result.reply == "hello" and result.cycle_ran is False
    assert storage.query_cycle_records() == [] and storage.query_cycles(limit=10).cycles == []


async def test_goal_opening_still_cycles(tmp_path):
    bundle = make_bundle("goal-life", behavior=BehaviorSpec(directive="a terse test agent"))
    wired = wire(tmp_path, bundle)
    storage, registry, executor = wired
    result = await take_turn(
        bundle, storage, registry, executor, conversation_id="conv-1", text="hi", actor=_ACTOR,
        transport=_Queue(_emission("hello")), locks=TurnLocks(), now=_T0,
    )
    assert result.cycle_ran is True and len(storage.query_cycle_records()) == 1


async def test_chat_refresh_refused(tmp_path):
    transport = _Queue()
    app = _app(tmp_path, transport, _chat())
    async with _client(app) as client:
        conversation = (await _open(client)).json()["id"]
        response = await client.post(
            f"/conversations/{conversation}/turns",
            json={"text": "hi", "refresh": True, "channel": "web", "customer": "cust-a"},
        )
    assert response.status_code == 422 and "runs no cycle" in response.json()["detail"]
    assert transport.calls == []


async def test_idle_close_opens_a_new_one(tmp_path, clock):
    app = _app(tmp_path, _Queue(_emission("one"), _emission("two")), _chat(idle_close="1h"))
    async with _client(app) as client:
        first = (await _open(client)).json()
        await _say(client, first["id"])
        clock.at = _T0 + timedelta(minutes=30)
        soon = (await _open(client)).json()
        clock.at = _T0 + 2 * _HOUR
        later = (await _open(client)).json()
        second = await _say(client, later["id"])
    assert soon == {"id": first["id"], "resumed": True}
    assert later["resumed"] is False and later["id"] != first["id"]
    assert second.status_code == 200


async def test_turn_past_idle_close_409(tmp_path, clock):
    transport = _Queue(_emission("one"))
    app = _app(tmp_path, transport, _chat(idle_close="1h"))
    async with _client(app) as client:
        conversation = (await _open(client)).json()["id"]
        await _say(client, conversation)
        clock.at = _T0 + 2 * _HOUR
        late = await _say(client, conversation)
        again = await _say(client, conversation)
        turns = (await client.get(f"/conversations/{conversation}/turns")).json()["turns"]
    assert late.status_code == 409 and "ConversationClosed" in late.json()["detail"]
    assert again.status_code == 409 and len(transport.calls) == 1 and len(turns) == 2


async def test_closed_takes_no_turns(tmp_path):
    bundle = _chat()
    wired = wire(tmp_path, bundle)
    await _turn(bundle, wired, "conv-1", _T0, _Queue(_emission("one")))
    wired[0].close_conversation("conv-1", _T0)
    transport = _Queue(_emission("two"))
    with pytest.raises(ConversationClosed):
        await _turn(bundle, wired, "conv-1", _T0, transport)
    assert transport.calls == [] and len(wired[0].read_turns("conv-1")) == 2


async def test_sweep_skips_a_running_turn(tmp_path):
    bundle = _chat(idle_close="1h")
    wired = wire(tmp_path, bundle)
    storage = wired[0]
    await _turn(bundle, wired, "conv-1", _T0, _Queue(_emission("one")))
    locks = TurnLocks()
    later = _T0 + 2 * _HOUR
    with locks.hold("conv-1"):  # a turn is answering this conversation
        held = sweep_conversations(storage, bundle.conversations, now=later, locks=locks)
    assert held == SweepResult(0, 0) and storage.find_open_conversation("web", "cust-a") == "conv-1"
    done = sweep_conversations(storage, bundle.conversations, now=later, locks=locks)
    assert done == SweepResult(1, 0) and storage.find_open_conversation("web", "cust-a") is None


async def test_sweep_leaves_a_fresh_turn(tmp_path):
    bundle = _chat(idle_close="1h")
    wired = wire(tmp_path, bundle)
    await _turn(bundle, wired, "conv-1", _T0, _Queue(_emission("one")))
    result = sweep_conversations(
        wired[0], bundle.conversations, now=_T0 + timedelta(minutes=59), locks=TurnLocks(),
    )
    assert result == SweepResult(0, 0)


async def test_delete_keeps_audit_rows(tmp_path):
    bundle = _chat(idle_close="1h", delete_after="2h")
    wired = wire(tmp_path, bundle)
    storage = wired[0]
    result = await _turn(bundle, wired, "conv-1", _T0, _Queue(_emission("one")))
    before = storage.query_audit(cycle_id=result.turn_id)
    assert before and len(storage.read_turns("conv-1")) == 2
    swept = sweep_conversations(storage, bundle.conversations, now=_T0 + 3 * _HOUR, locks=TurnLocks())
    assert swept.deleted == 1 and storage.read_turns("conv-1") == []
    assert storage.conversation_state("conv-1").deleted_at is not None
    assert [e.id for e in storage.query_audit(cycle_id=result.turn_id)] == [e.id for e in before]


async def test_closed_one_is_deleted_later(tmp_path):
    bundle = _chat(idle_close="1h", delete_after="5h")
    wired = wire(tmp_path, bundle)
    storage = wired[0]
    await _turn(bundle, wired, "conv-1", _T0, _Queue(_emission("one")))
    locks = TurnLocks()
    first = sweep_conversations(storage, bundle.conversations, now=_T0 + 2 * _HOUR, locks=locks)
    assert first == SweepResult(1, 0) and len(storage.read_turns("conv-1")) == 2
    second = sweep_conversations(storage, bundle.conversations, now=_T0 + 6 * _HOUR, locks=locks)
    assert second == SweepResult(0, 1) and storage.read_turns("conv-1") == []


async def test_nothing_set_nothing_swept(tmp_path):
    bundle = _chat()
    wired = wire(tmp_path, bundle)
    storage = wired[0]
    await _turn(bundle, wired, "conv-1", _T0, _Queue(_emission("one")))
    result = sweep_conversations(storage, Conversations(), now=_T0 + timedelta(days=900), locks=TurnLocks())
    assert result == SweepResult(0, 0)
    assert storage.find_open_conversation("web", "cust-a") == "conv-1" and len(storage.read_turns("conv-1")) == 2


async def test_sweep_works_in_batches(tmp_path):
    bundle = _chat(idle_close="1h")
    storage = wire(tmp_path, bundle)[0]
    for n in range(5):
        storage.open_conversation(f"c{n}", opened_at=_T0, opened_by="x", channel="web", customer=f"u{n}")
    result = sweep_conversations(
        storage, bundle.conversations, now=_T0 + 2 * _HOUR, locks=TurnLocks(), batch=2,
    )
    assert result.closed == 5 and storage.idle_conversations(_T0 + 9 * _HOUR) == []

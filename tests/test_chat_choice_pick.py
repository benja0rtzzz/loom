"""A customer picks an offered option (goal 19): `take_turn(choice=<id>)` takes exactly one of `text` or `choice`,
accepts an id any earlier agent turn of the conversation offered and refuses any other before anything is recorded.
The pick is stored with its id and label, the stream and the read-back carry it, the model reads what was offered
and what was picked, a pick while a person holds the conversation is recorded without a model call, and a store
written before the `choice` column reads its old turns with no pick."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from loom.contracts.action import Principal, PrincipalKind
from loom.core import handoff
from loom.core.chat import ChoiceNotOffered, ConversationClosed, ConversationNotTheirs, TurnLocks, take_turn
from loom.core.history import turn_event
from loom.storage import SqliteStorageBackend

from .support import make_bundle, wire
from .test_chat_choices_turns import _NOW, _PERSON, _Replies, _offering
from .test_chat_customers import _CHANNELS
from .test_chat_kind import _CHOICES
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_PRICES = {"id": "prices", "label": "Precios"}
_HOURS = {"id": "hours", "label": "Horarios"}


def _bundle(**fields):
    return make_bundle("chat-pick", goal=None, kind="chat", channels=_CHANNELS, **fields)


async def _send(bundle, storage, registry, executor, transport, *, text=None, choice=None, now=_NOW):
    return await take_turn(
        bundle, storage, registry, executor, conversation_id="conv-pick", text=text, choice=choice,
        actor=_PERSON, transport=transport, locks=TurnLocks(), channel="web", customer="cust-a", now=now,
    )


async def test_text_and_choice_together_refused(tmp_path):
    bundle = _bundle(choices=_CHOICES)
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("never"))
    with pytest.raises(ValueError, match="exactly one"):
        await _send(bundle, storage, registry, executor, transport, text="hi", choice="prices")
    assert transport.calls == [] and not storage.conversation_exists("conv-pick")


async def test_neither_text_nor_choice_refused(tmp_path):
    bundle = _bundle(choices=_CHOICES)
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("never"))
    with pytest.raises(ValueError, match="exactly one"):
        await _send(bundle, storage, registry, executor, transport)
    assert transport.calls == [] and not storage.conversation_exists("conv-pick")


async def test_id_offered_two_turns_ago_accepted(tmp_path):
    bundle = _bundle(choices=_CHOICES)
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(
        _offering("a", ["hours", "prices"]), _offering("b", ["prices"]), _offering("c", ["prices"]),
    )
    await _send(bundle, storage, registry, executor, transport, text="hi")
    await _send(bundle, storage, registry, executor, transport, text="more")
    result = await _send(bundle, storage, registry, executor, transport, choice="hours")

    assert result.reply == "c" and result.error is None
    assert storage.read_turns("conv-pick")[-2].choice == _HOURS


async def test_undeclared_id_refused_unrecorded(tmp_path):
    bundle = _bundle(choices=_CHOICES)
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", ["prices"]), _offering("never"), _offering("never"))
    await _send(bundle, storage, registry, executor, transport, text="hi")
    before = storage.read_turns("conv-pick")

    with pytest.raises(ChoiceNotOffered):
        await _send(bundle, storage, registry, executor, transport, choice="refunds")  # undeclared
    with pytest.raises(ChoiceNotOffered):
        await _send(bundle, storage, registry, executor, transport, choice="hours")  # declared, never offered

    assert storage.read_turns("conv-pick") == before
    assert len(transport.calls) == 1


async def test_pick_new_conversation_refused(tmp_path):
    bundle = _bundle(choices=_CHOICES)
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("never"))
    with pytest.raises(ChoiceNotOffered):
        await _send(bundle, storage, registry, executor, transport, choice="prices")
    assert not storage.conversation_exists("conv-pick") and transport.calls == []


async def test_no_choices_bundle_refuses_pick(tmp_path):
    bundle = _bundle()
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a"))
    await _send(bundle, storage, registry, executor, transport, text="hi")
    with pytest.raises(ChoiceNotOffered):
        await _send(bundle, storage, registry, executor, transport, choice="prices")
    assert len(transport.calls) == 1


async def test_pick_stored_as_id_and_label(tmp_path):
    bundle = _bundle(choices=_CHOICES)
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", ["prices"]), _offering("b"))
    await _send(bundle, storage, registry, executor, transport, text="hi")
    result = await _send(bundle, storage, registry, executor, transport, choice="prices")

    picked = storage.read_turns("conv-pick")[-2]
    assert (picked.role, picked.text, picked.choice) == ("customer", "Precios", _PRICES)
    assert result.reply == "b"
    assert storage.read_turns("conv-pick")[0].choice is None


async def test_stream_and_read_back_carry_the_pick(tmp_path):
    bundle = _bundle(choices=_CHOICES)
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", ["prices"]), _offering("b"))
    await _send(bundle, storage, registry, executor, transport, text="hi")
    await _send(bundle, storage, registry, executor, transport, choice="prices")

    picked, agent = storage.read_turns("conv-pick")[-2], storage.read_turns("conv-pick")[-1]
    assert turn_event(picked)["choice"] == _PRICES
    assert turn_event(agent)["choice"] is None
    assert picked.model_dump(mode="json")["choice"] == _PRICES
    later = storage.turns_after(0, limit=10)
    assert [t.choice for _, t in later if t.role == "customer"] == [None, _PRICES]


async def test_next_call_shows_offer_and_pick(tmp_path):
    bundle = _bundle(choices=_CHOICES)
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", ["hours", "prices"]), _offering("b"), _offering("c"))
    await _send(bundle, storage, registry, executor, transport, text="hi")
    await _send(bundle, storage, registry, executor, transport, choice="hours")
    await _send(bundle, storage, registry, executor, transport, text="thanks")

    answering_pick = [m.content for m in transport.calls[1]]
    assert "a\n(Options offered: hours: Horarios; prices: Precios)" in answering_pick
    assert answering_pick[-1] == "(The customer picked the option hours: Horarios)"
    after_pick = [m.content for m in transport.calls[2]]
    assert "(The customer picked the option hours: Horarios)" in after_pick
    assert "b" in after_pick
    assert any(c.endswith("(Options offered: hours: Horarios; prices: Precios)") for c in after_pick)


async def test_pick_operator_holds_recorded(tmp_path):
    bundle = make_bundle(
        "chat-pick-held", goal=None, kind="chat", channels=_CHANNELS, choices=_CHOICES,
        handoff={"operators": ["support"]},
    )
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", ["prices"]))
    await _send(bundle, storage, registry, executor, transport, text="hi")
    person = Principal(id="op-a", kind=PrincipalKind.human, roles=["support"], authenticated=True)
    handoff.take_over(bundle, storage, "conv-pick", person)

    result = await _send(bundle, storage, registry, executor, transport, choice="prices")

    assert result.state == "operator" and result.reply is None
    assert len(transport.calls) == 1
    picked = storage.read_turns("conv-pick")[-1]
    assert (picked.role, picked.text, picked.choice) == ("customer", "Precios", _PRICES)


def _old_store(tmp_path: Path) -> Path:
    bundle = _bundle(choices=_CHOICES)
    storage, _, _ = wire(tmp_path, bundle, shared=True)
    storage.open_conversation("conv-old", opened_at=_NOW, opened_by="widget", channel="web", customer="cust-a")
    storage.append_turn("conv-old", turn_id="turn-old", role="customer", text="hi", ts=_NOW)
    storage.append_turn("conv-old", turn_id="turn-old-2", role="agent", text="a", ts=_NOW, output={"reply": "a"})
    path = storage.path
    storage.close()
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE turns DROP COLUMN choice")
    conn.execute("PRAGMA user_version = 19")
    conn.commit()
    conn.close()
    return path


def test_old_store_reads_no_pick(tmp_path):
    _old_store(tmp_path)
    bundle = _bundle(choices=_CHOICES)
    reopened = SqliteStorageBackend(bundle, base_dir=tmp_path)
    assert reopened._conn.execute("PRAGMA user_version").fetchone()[0] == 20
    columns = {r[1] for r in reopened._conn.execute("PRAGMA table_info(turns)")}
    assert "choice" in columns
    turns = reopened.read_turns("conv-old")
    assert [(t.role, t.text, t.choice) for t in turns] == [("customer", "hi", None), ("agent", "a", None)]
    reopened.close()


async def _send_as(bundle, storage, registry, executor, transport, *, customer, choice=None, text=None, now=_NOW):
    return await take_turn(
        bundle, storage, registry, executor, conversation_id="conv-pick", text=text, choice=choice,
        actor=_PERSON, transport=transport, locks=TurnLocks(), channel="web", customer=customer, now=now,
    )


async def test_stranger_pick_refused_either_way(tmp_path):
    bundle = _bundle(choices=_CHOICES)
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", ["prices"]))
    await _send(bundle, storage, registry, executor, transport, text="hi")
    before = storage.read_turns("conv-pick")

    for offered_or_not in ("prices", "refunds"):
        with pytest.raises(ConversationNotTheirs):
            await _send_as(bundle, storage, registry, executor, transport, customer="cust-b", choice=offered_or_not)
    assert storage.read_turns("conv-pick") == before and len(transport.calls) == 1


async def test_closed_pick_refused_either_way(tmp_path):
    bundle = _bundle(choices=_CHOICES)
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", ["prices"]))
    await _send(bundle, storage, registry, executor, transport, text="hi")
    storage.close_conversation("conv-pick", _NOW)
    before = storage.read_turns("conv-pick")

    for offered_or_not in ("prices", "refunds"):
        with pytest.raises(ConversationClosed):
            await _send(bundle, storage, registry, executor, transport, choice=offered_or_not)
    assert storage.read_turns("conv-pick") == before and len(transport.calls) == 1


async def test_stored_label_is_the_offered_one(tmp_path):
    bundle = _bundle(choices=_CHOICES)
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", ["hours"]), _offering("b"))
    await _send(bundle, storage, registry, executor, transport, text="hi")
    relabelled = _bundle(choices={
        "max_per_turn": 2, "options": [{"id": "hours", "label": "Nuevo"}, {"id": "prices", "label": "Precios"}],
    })
    result = await _send(relabelled, storage, registry, executor, transport, choice="hours")

    assert storage.read_turns("conv-pick")[-2].choice == _HOURS
    assert result.reply == "b"
    assert transport.calls[1][-1].content == "(The customer picked the option hours: Horarios)"


async def test_pick_of_undeclared_option_recorded(tmp_path):
    bundle = _bundle(choices=_CHOICES)
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    transport = _Replies(_offering("a", ["prices"]), _offering("b"))
    await _send(bundle, storage, registry, executor, transport, text="hi")
    dropped = _bundle(choices={"max_per_turn": 2, "options": [{"id": "hours", "label": "Horarios"}]})
    result = await _send(dropped, storage, registry, executor, transport, choice="prices")

    assert result.reply == "b" and result.error is None and result.actions == []
    assert storage.read_turns("conv-pick")[-2].choice == _PRICES

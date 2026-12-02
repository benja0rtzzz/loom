"""Fixes the second review of the chat path asked for: a strict capability schema still reaches the audited
refusal, the store is touched only on the event loop, a takeover stops a turn's later rounds, release itself
checks `approvers`, a held conversation is never idled closed, a customer's two spellings are one customer, and
the lifecycle sweep runs on a timer. A fake transport answers every test.
"""

from __future__ import annotations

import asyncio
import copy
import unicodedata
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from loom.api import chat as api_chat
from loom.contracts import BehaviorSpec, Capability
from loom.contracts.action import Principal, PrincipalKind
from loom.core.chat import (
    ConversationClosed, CustomerLimitTripped, TurnLocks, customer_identity, sweep_conversations, take_turn,
)
from loom.core.commands import ErrorKind
from loom.core.history import turn_event
from loom.inference.types import TransportError
from loom.safety import release

from .support import make_bundle, wire
from .test_chat_customers import _ACTOR, _BOOK, _CHANNELS, _Queue, _app, _book, _client, _emission, _open, _say
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
_BOOKED: list[dict] = []


def strict_handler(**kwargs):
    _BOOKED.append(kwargs)
    return {"booked": kwargs["slot"]}


def _chat(strict: bool = True, **fields):
    schema = copy.deepcopy(_BOOK)
    if strict:
        schema["additionalProperties"] = False
    fields.setdefault("handoff", {"operators": ["support"]})
    return make_bundle(
        "chat-second", goal=None, kind="chat", channels=_CHANNELS, behavior=BehaviorSpec(directive="a terse test agent"),
        capabilities=[Capability(
            method="book", risk="mutating", approval="auto", params_schema=schema, customer="who",
            handler="tests.test_chat_second_review:strict_handler",
        )],
        **fields,
    )


async def _turn(bundle, wired, transport, *, conversation="conv-1", customer="cust-a", at=_NOW, locks=None):
    storage, registry, executor = wired
    return await take_turn(
        bundle, storage, registry, executor, conversation_id=conversation, text="hi", actor=_ACTOR,
        transport=transport, locks=locks or TurnLocks(), now=at, channel="web", customer=customer,
    )


async def test_strict_schema_refusal_audited(tmp_path):
    _BOOKED.clear()
    bundle = _chat()
    wired = wire(tmp_path, bundle)
    transport = _Queue(_emission("booking", [_book(who="cust-b")]), _emission("refused"))

    result = await _turn(bundle, wired, transport)

    action = result.actions[0]
    assert result.error is None and result.reply == "refused" and _BOOKED == []
    assert action["outcome"] == "rejected" and "supplied by Loom" in action["errors"][0]
    assert wired[0].query_audit(proposal_id=action["proposal_id"])[-1].outcome.value == "rejected"


async def test_strict_schema_fills_customer(tmp_path):
    _BOOKED.clear()
    bundle = _chat()
    transport = _Queue(_emission("booking", [_book()]), _emission("booked"))

    result = await _turn(bundle, wire(tmp_path, bundle), transport)

    assert result.actions[0]["outcome"] == "success" and _BOOKED == [{"who": "cust-a", "slot": "10:00"}]
    assert '"who"' not in transport.calls[0][0].content  # the model is still never shown the customer


async def test_concurrent_opens_make_one(tmp_path):
    app = _app(tmp_path, _Queue(), _chat())
    async with _client(app) as client:
        answers = await asyncio.gather(*(_open(client) for _ in range(12)))

    bodies = [a.json() for a in answers]
    assert len({b["id"] for b in bodies}) == 1 and sorted(b["resumed"] for b in bodies) == [False] + [True] * 11


class _TakesOver(_Queue):
    """Answers in order; a person takes the conversation over from inside the call numbered `at`."""

    def __init__(self, at, *replies, fail=False) -> None:
        super().__init__(*replies)
        self.at, self.fail, self.storage = at, fail, None

    async def complete(self, messages, **kwargs):
        if len(self.calls) + 1 == self.at:
            self.storage.set_conversation_state("conv-1", expect="agent", state="operator", operator="op-a")
            if self.fail:
                raise TransportError("the model went away")
        return await super().complete(messages, **kwargs)


async def test_takeover_stops_later_rounds(tmp_path):
    _BOOKED.clear()
    bundle = _chat(strict=False)
    wired = wire(tmp_path, bundle)
    transport = _TakesOver(2, _emission("one", [_book()]), _emission("two", [_book(slot="11:00")]))
    transport.storage = wired[0]

    result = await _turn(bundle, wired, transport)

    assert [b["slot"] for b in _BOOKED] == ["10:00"] and len(result.actions) == 1  # round 2 ran nothing
    assert result.reply is None and result.state == "operator" and result.error is None
    executed = [r for r in wired[0].query_audit() if r.checkpoint_stage.value == "executed"]
    assert len(executed) == 1
    assert wired[0].read_turns("conv-1")[-1].error.startswith("taken_over: ")


async def test_failure_after_takeover_taken_over(tmp_path):
    bundle = _chat()
    wired = wire(tmp_path, bundle)
    transport = _TakesOver(1, fail=True)
    transport.storage = wired[0]
    wired[0].open_conversation("conv-1", opened_at=_NOW, opened_by="w", channel="web", customer="cust-a")

    result = await _turn(bundle, wired, transport)

    assert result.error is None and result.reply is None and result.state == "operator"
    assert wired[0].read_turns("conv-1")[-1].error.startswith("taken_over: ")


def test_taken_over_on_the_wire(tmp_path):
    from .test_chat_takeover import _TakenOver, _World

    transport = _TakenOver(_emission("too late"))
    world = _World(tmp_path, transport)
    transport.world = world
    world.conversation = world.open()
    world.say(world.conversation)

    read = world.client.get(f"/conversations/{world.conversation}/turns").json()["turns"][1]
    event = turn_event(world.storage.read_turns(world.conversation)[1])

    assert ErrorKind.taken_over.value == "taken_over" and read["error"].startswith("taken_over: operator op-a")
    assert event["error"] == "taken_over" and event["cause"].startswith("operator op-a")


_PAY = {"type": "object", "properties": {"amount": {"type": "number"}}, "required": ["amount"]}
_PAID: list[str] = []


def pay_handler(**kwargs):
    _PAID.append("pay")
    return {"paid": kwargs["amount"]}


async def _held(tmp_path, approvers):
    _PAID.clear()
    bundle = make_bundle(
        "release-direct", objectives={"noop": "1 == 1"}, behavior=BehaviorSpec(directive="a terse test agent"),
        capabilities=[Capability(
            method="pay", risk="mutating", approval="human", params_schema=_PAY,
            handler="tests.test_chat_second_review:pay_handler", approvers=approvers,
        )],
    )
    storage, registry, executor = wire(tmp_path, bundle)
    held = await take_turn(
        bundle, storage, registry, executor, conversation_id="conv-1", text="pay", actor=_ACTOR,
        transport=_Queue(
            _emission("working", [{"method": "pay", "params": {"amount": 5}, "rationale": "asked"}]), _emission("waits"),
        ), locks=TurnLocks(), now=_NOW,
    )
    return bundle, storage, registry, executor, held.actions[0]["proposal_id"]


def _person(*roles):
    return Principal(id="p", kind=PrincipalKind.human, roles=list(roles), authenticated=True)


@pytest.mark.parametrize("verb", ["approve", "reject"])
async def test_release_refuses_outsider(tmp_path, verb):
    bundle, storage, registry, executor, pid = await _held(tmp_path, ["finance"])

    with pytest.raises(release.NotAnApprover):
        if verb == "approve":
            await release.approve(bundle, storage, registry, executor, proposal_id=pid, actor=_person("support"))
        else:
            await release.reject(storage, executor, proposal_id=pid, actor=_person("support"))

    assert _PAID == [] and storage.pending_release() == [pid]


async def test_release_lets_approver_through(tmp_path):
    bundle, storage, registry, executor, pid = await _held(tmp_path, ["finance"])

    await release.approve(bundle, storage, registry, executor, proposal_id=pid, actor=_person("finance"))

    assert _PAID == ["pay"] and storage.pending_release() == []


async def test_release_refuses_no_method(tmp_path):
    _bundle, _storage, registry, _executor, _pid = await _held(tmp_path, ["finance"])

    with pytest.raises(release.NotAnApprover):
        release.require_approver(registry, None, actor=_person("finance"))


@pytest.mark.parametrize("state", ["waiting", "operator"])
async def test_sweep_skips_held_conversations(tmp_path, state):
    bundle = _chat(conversations={"idle_close": "1h"})
    storage, _registry, _executor = wire(tmp_path, bundle)
    for name in ("held", "free"):
        storage.open_conversation(name, opened_at=_NOW, opened_by="w", channel="web", customer=name)
        storage.append_turn(name, turn_id=f"t-{name}", role="customer", text="hi", ts=_NOW)
    storage.set_conversation_state("held", expect="agent", state=state, operator="op-a" if state == "operator" else None)

    done = sweep_conversations(storage, bundle.conversations, now=_NOW + timedelta(hours=2), locks=TurnLocks())

    assert done.closed == 1
    assert storage.conversation_state("held").closed_at is None and storage.conversation_state("free").closed_at


@pytest.mark.parametrize("state", ["waiting", "operator"])
async def test_idle_turn_on_held_is_recorded(tmp_path, state):
    bundle = _chat(conversations={"idle_close": "1h"})
    storage, registry, executor = wire(tmp_path, bundle)
    storage.open_conversation("conv-1", opened_at=_NOW, opened_by="w", channel="web", customer="cust-a")
    storage.append_turn("conv-1", turn_id="t0", role="customer", text="hi", ts=_NOW)
    storage.set_conversation_state("conv-1", expect="agent", state=state, operator="op-a" if state == "operator" else None)

    result = await _turn(bundle, (storage, registry, executor), _Queue(), at=_NOW + timedelta(hours=2))

    assert result.reply is None and result.state == state and storage.conversation_state("conv-1").closed_at is None


async def test_idle_turn_on_agent_still_closes(tmp_path):
    bundle = _chat(conversations={"idle_close": "1h"})
    wired = wire(tmp_path, bundle)
    await _turn(bundle, wired, _Queue(_emission("hello")))

    with pytest.raises(ConversationClosed):
        await _turn(bundle, wired, _Queue(), at=_NOW + timedelta(hours=2))


def test_identity_is_nfc():
    decomposed = unicodedata.normalize("NFD", "José")

    assert decomposed != "José" and customer_identity(decomposed) == "José"
    for bad in ("alice ", " alice", "alice "):
        with pytest.raises(ValueError):
            customer_identity(bad)


async def test_two_spellings_are_one_customer(tmp_path):
    nfc, nfd = "José", unicodedata.normalize("NFD", "José")
    bundle = _chat(limits={"per_customer": {"max_turns": 1, "window": "1h"}})
    transport = _Queue(_emission("one"), _emission("two"))
    app = _app(tmp_path, transport, bundle)
    async with _client(app) as client:
        first = (await _open(client, customer=nfc)).json()
        again = (await _open(client, customer=nfd)).json()
        said = await _say(client, first["id"], customer=nfc)
        limited = await _say(client, first["id"], customer=nfd)

    assert again == {"id": first["id"], "resumed": True}
    assert said.status_code == 200 and limited.status_code == 429


async def test_limit_counts_spellings_once(tmp_path):
    bundle = _chat(limits={"per_customer": {"max_turns": 1, "window": "1h"}})
    wired = wire(tmp_path, bundle)
    await _turn(bundle, wired, _Queue(_emission("one")), customer="José")

    with pytest.raises(CustomerLimitTripped):
        await _turn(bundle, wired, _Queue(), customer=unicodedata.normalize("NFD", "José"))


async def test_padded_identity_is_422(tmp_path):
    app = _app(tmp_path, _Queue(), _chat())
    async with _client(app) as client:
        opened = await _open(client, customer="alice ")
        conversation = (await _open(client)).json()["id"]
        said = await _say(client, conversation, customer="alice ")

    assert opened.status_code == 422 and said.status_code == 422


async def test_timer_deletes_without_an_open(tmp_path):
    bundle = _chat(conversations={"delete_after": "1h"})
    storage, _registry, _executor = wire(tmp_path, bundle)
    storage.open_conversation("conv-1", opened_at=_NOW, opened_by="w", channel="web", customer="cust-a")
    storage.append_turn("conv-1", turn_id="t0", role="customer", text="secret", ts=_NOW)

    done = api_chat.sweep_once(bundle, storage, TurnLocks(), _NOW + timedelta(hours=2))

    assert done.deleted == 1 and storage.conversation_state("conv-1").deleted_at is not None
    assert storage.read_turns("conv-1") == []


async def test_timer_loop_sweeps_each_tick(tmp_path, monkeypatch):
    bundle = _chat(conversations={"delete_after": "1h"})
    storage, _registry, _executor = wire(tmp_path, bundle)
    storage.open_conversation("conv-1", opened_at=_NOW, opened_by="w", channel="web", customer="cust-a")
    monkeypatch.setattr(api_chat, "now_utc", lambda: _NOW + timedelta(hours=2))
    ticks: list[float] = []

    async def tick(every):
        ticks.append(every)
        if len(ticks) == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(api_chat.asyncio, "sleep", tick)

    with pytest.raises(asyncio.CancelledError):
        await api_chat.sweep_forever(bundle, storage, TurnLocks(), every=7.0)

    assert ticks == [7.0, 7.0] and storage.conversation_state("conv-1").deleted_at is not None


async def test_timer_survives_a_failed_sweep(tmp_path, monkeypatch):
    bundle = _chat(conversations={"delete_after": "1h"})
    storage, _registry, _executor = wire(tmp_path, bundle)
    calls: list[int] = []

    def sweep(*args, **kwargs):
        calls.append(1)
        raise RuntimeError("disk")

    async def tick(every):
        if len(calls) == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(api_chat, "sweep_once", sweep)
    monkeypatch.setattr(api_chat.asyncio, "sleep", tick)

    with pytest.raises(asyncio.CancelledError):
        await api_chat.sweep_forever(bundle, storage, TurnLocks(), every=1.0)

    assert len(calls) == 2


def test_app_runs_the_timer(tmp_path, monkeypatch):
    from loom.api import app as api_app
    from .support import SignedInClient

    started: list[str] = []
    stopped: list[str] = []

    async def fake(bundle, storage, locks):
        started.append(bundle.name)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            stopped.append(bundle.name)
            raise

    monkeypatch.setattr(api_app, "sweep_forever", fake)
    for name, bundle in (("on", _chat(conversations={"idle_close": "1h"})), ("off", _chat())):
        app = _app(tmp_path / name, _Queue(), bundle)
        with SignedInClient(app, base_url="http://127.0.0.1"):
            pass

    assert started == ["chat-second"] and stopped == ["chat-second"]

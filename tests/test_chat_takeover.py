"""A person takes a chat conversation over from the model (`core.handoff`, `api/chat.py`): while they hold it the
model is silent and their turns are `operator`, handing back resumes the model with their words in its prompt,
only a human holding a `handoff.operators` role may act, two takeovers at once leave one winner, and a revoked
token is refused. A fake transport answers every test but the real-inference one, which asks the pinned local
model for a person and skips visibly when `loom[mlx]` or its weights are absent.
"""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

import httpx
import pytest

from loom.api.tokens import issue, namespace_for, revoke
from loom.contracts import BehaviorSpec, Capability
from loom.contracts.action import PrincipalKind
from loom.core.commands import Commands

from .support import SignedInClient, make_bundle, signed_app, wire
from .test_chat_customers import _CHANNELS, _Queue, _emission
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_HELP = {"method": "request_human", "params": {"reason": "asked for a person"}, "rationale": "the customer asked"}


def _chat(directive: str = "a terse test agent", **fields):
    fields.setdefault("handoff", {"operators": ["support"]})
    return make_bundle(
        "chat-takeover", goal=None, kind="chat", channels=_CHANNELS,
        behavior=BehaviorSpec(directive=directive), **fields,
    )


_OPEN: list = []


@pytest.fixture(autouse=True)
def _close_stores():
    yield
    while _OPEN:
        _OPEN.pop().close()


class _World:
    """One chat app over a real store and a transport, with tokens issued per test."""

    def __init__(self, tmp_path, transport, bundle=None) -> None:
        self.bundle = bundle if bundle is not None else _chat()
        self.storage, registry, executor = wire(tmp_path, self.bundle, shared=True)
        commands = Commands(self.bundle, self.storage, registry, executor, transport=transport)
        _OPEN.append(self.storage)
        self.app = signed_app(self.bundle, self.storage, commands=commands)
        self.client = SignedInClient(self.app, base_url="http://127.0.0.1")
        self.transport = transport

    def person(self, name: str, *roles: str, kind=PrincipalKind.human) -> dict[str, str]:
        token = issue(self.app.state.test_secrets, namespace_for(self.bundle.name), name, kind=kind, roles=roles)
        return {"Authorization": f"Bearer {token}"}

    def open(self) -> str:
        return self.client.post("/conversations", json={"channel": "web", "customer": "cust-a"}).json()["id"]

    def say(self, conversation: str, text: str = "hi"):
        return self.client.post(
            f"/conversations/{conversation}/turns", json={"text": text, "channel": "web", "customer": "cust-a"},
        )

    def act(self, conversation: str, what: str, headers, **body):
        return self.client.post(f"/conversations/{conversation}/{what}", headers=headers, json=body or None)

    def roles(self, conversation: str) -> list[str]:
        return [t.role for t in self.storage.read_turns(conversation)]


def test_takeover_silences_the_model(tmp_path):
    world = _World(tmp_path, _Queue())
    conversation = world.open()
    op = world.person("op-a", "support")
    assert world.act(conversation, "takeover", op).json()["operator"] == "op-a"

    said = world.say(conversation, "anyone there?")
    posted = world.act(conversation, "operator-turns", op, text="I am here")

    assert said.status_code == 200 and said.json()["reply"] is None and said.json()["state"] == "operator"
    assert posted.status_code == 200
    assert world.transport.calls == []
    assert world.roles(conversation) == ["customer", "operator"]


def test_handback_resumes_the_model(tmp_path):
    world = _World(tmp_path, _Queue(_emission("welcome back")))
    conversation = world.open()
    op = world.person("op-a", "support")
    world.act(conversation, "takeover", op)
    world.act(conversation, "operator-turns", op, text="your refund is booked")
    assert world.act(conversation, "handback", op).json()["state"] == "agent"

    resumed = world.say(conversation, "thanks")

    assert resumed.json()["reply"] == "welcome back"
    prompt = "\n".join(m.content for m in world.transport.calls[0])
    assert "your refund is booked" in prompt and "Not a customer message" in prompt
    assert world.roles(conversation) == ["operator", "customer", "agent"]


@pytest.mark.parametrize("who", ["service-token", "human-no-role", "human-other-role"])
def test_only_operators_act(tmp_path, who):
    world = _World(tmp_path, _Queue())
    conversation = world.open()
    headers = {
        "service-token": lambda: world.person("svc", "support", kind=PrincipalKind.service),
        "human-no-role": lambda: world.person("nobody"),
        "human-other-role": lambda: world.person("billing", "billing"),
    }[who]()
    for what, body in (("takeover", {}), ("handback", {}), ("operator-turns", {"text": "hi"})):
        assert world.act(conversation, what, headers, **body).status_code == 403
    assert world.storage.conversation_state(conversation).state == "agent"


async def test_two_takeovers_one_winner(tmp_path):
    world = _World(tmp_path, _Queue())
    conversation = world.open()
    heads = [world.person("op-a", "support"), world.person("op-b", "support")]
    transport = httpx.ASGITransport(app=world.app)

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        answers = await asyncio.gather(*(client.post(f"/conversations/{conversation}/takeover", headers=h) for h in heads))

    held = world.storage.conversation_state(conversation)
    assert sorted(a.status_code for a in answers) == [200, 409]
    assert held.state == "operator" and held.operator in {"op-a", "op-b"}


def test_only_the_holder_hands_back(tmp_path):
    world = _World(tmp_path, _Queue())
    conversation = world.open()
    a, b = world.person("op-a", "support"), world.person("op-b", "support")
    assert world.act(conversation, "operator-turns", a, text="early").status_code == 409  # the model still holds it
    assert world.act(conversation, "handback", a).status_code == 409
    world.act(conversation, "takeover", a)

    assert world.act(conversation, "takeover", b).status_code == 409
    assert world.act(conversation, "handback", b).status_code == 403
    assert world.act(conversation, "operator-turns", b, text="mine").status_code == 403
    assert world.storage.conversation_state(conversation).operator == "op-a"
    assert world.roles(conversation) == []


def test_revoked_operator_token_refused(tmp_path):
    world = _World(tmp_path, _Queue())
    conversation = world.open()
    a = world.person("op-a", "support")
    world.act(conversation, "takeover", a)
    revoke(world.app.state.test_secrets, namespace_for(world.bundle.name), "op-a")

    for what, body in (("operator-turns", {"text": "hi"}), ("handback", {})):
        assert world.act(conversation, what, a, **body).status_code == 401
    assert world.storage.conversation_state(conversation).state == "operator" and world.roles(conversation) == []


def test_request_human_waits_for_a_person(tmp_path):
    world = _World(tmp_path, _Queue(_emission("fetching someone", [_HELP])))
    conversation = world.open()

    first = world.say(conversation, "let me talk to a person")
    later = world.say(conversation, "hello?")

    body = first.json()
    assert first.status_code == 200 and body["reply"] == "fetching someone" and body["state"] == "waiting"
    assert body["actions"][0]["method"] == "request_human" and body["actions"][0]["outcome"] == "success"
    assert later.json()["reply"] is None and later.json()["state"] == "waiting"
    assert len(world.transport.calls) == 1 and world.roles(conversation) == ["customer", "agent", "customer"]
    rows = world.storage.query_audit(proposal_id=body["actions"][0]["proposal_id"])
    assert [(r.checkpoint_stage.value, r.outcome.value if r.outcome else None) for r in rows] == [
        ("proposed", None), ("executed", "success"),
    ]
    assert world.act(conversation, "takeover", world.person("op-a", "support")).status_code == 200


def test_request_human_needs_operators(tmp_path):
    with_ops = _World(tmp_path / "a", _Queue(_emission("ok")))
    with_ops.say(with_ops.open())
    plain = _World(tmp_path / "b", _Queue(_emission("ok")), _chat(handoff={"operators": []}))
    plain.say(plain.open())

    assert "request_human" in "\n".join(m.content for m in with_ops.transport.calls[0])
    assert "request_human" not in "\n".join(m.content for m in plain.transport.calls[0])


def test_bundle_cannot_declare_request_human():
    with pytest.raises(ValueError, match="request_human"):
        _chat(capabilities=[Capability(method="request_human", risk="read_only", approval="auto")])


@pytest.mark.real_inference
@pytest.mark.skipif(
    importlib.util.find_spec("mlx_lm") is None,
    reason="real-inference tier: requires loom[mlx] (Apple Silicon only); skips visibly when absent",
)
def test_real_model_requests_a_person(tmp_path):
    model_path = Path.home() / "models" / "Qwen3-4B-4bit"
    if not model_path.exists():
        pytest.skip(f"pinned model not found at {model_path}")
    from loom.inference import MlxChatTransport

    world = _World(
        tmp_path, MlxChatTransport(model="~/models/Qwen3-4B-4bit"),
        _chat(directive="You answer customers. When a customer asks to speak to a person, you must propose request_human."),
    )
    conversation = world.open()

    first = world.say(conversation, "I do not want a bot. Get me a real person on the team right now.")

    body = first.json()
    assert first.status_code == 200, body
    assert [a["method"] for a in body["actions"]] == ["request_human"] and body["state"] == "waiting"
    assert world.storage.conversation_state(conversation).state == "waiting"


def test_stale_handback_leaves_new_holder(tmp_path, monkeypatch):
    from loom.core import handoff

    world = _World(tmp_path, _Queue())
    conversation = world.open()
    a = world.person("op-a", "support")
    world.act(conversation, "takeover", a)
    checked = handoff._require_holder

    def check_then_lose_it(bundle, storage, conversation_id, actor):
        checked(bundle, storage, conversation_id, actor)  # op-a passes the check ...
        storage.set_conversation_state(conversation_id, expect="operator", state="agent", operator=None)
        storage.set_conversation_state(conversation_id, expect="agent", state="operator", operator="op-c")

    monkeypatch.setattr(handoff, "_require_holder", check_then_lose_it)  # ... then op-c takes over

    assert world.act(conversation, "handback", a).status_code == 409
    held = world.storage.conversation_state(conversation)
    assert held.state == "operator" and held.operator == "op-c"


class _TakenOver(_Queue):
    """Answers once, but a person takes the conversation over from inside that call."""

    def __init__(self, *replies) -> None:
        super().__init__(*replies)
        self.world = None

    async def complete(self, messages, **kwargs):
        self.world.storage.set_conversation_state(
            self.world.conversation, expect="agent", state="operator", operator="op-a",
        )
        return await super().complete(messages, **kwargs)


def test_reply_in_flight_is_not_sent(tmp_path):
    transport = _TakenOver(_emission("too late"))
    world = _World(tmp_path, transport)
    transport.world = world
    world.conversation = world.open()

    said = world.say(world.conversation, "hello")

    body = said.json()
    assert said.status_code == 200 and body["reply"] is None and body["state"] == "operator"
    turns = world.storage.read_turns(world.conversation)
    assert [t.role for t in turns] == ["customer", "agent"]
    assert turns[1].error.startswith("taken_over: operator op-a") and turns[1].text == ""


def test_request_human_reply_still_sent(tmp_path):
    world = _World(tmp_path, _Queue(_emission("fetching someone", [_HELP])))

    said = world.say(world.open(), "a person please")

    assert said.json()["reply"] == "fetching someone" and said.json()["state"] == "waiting"

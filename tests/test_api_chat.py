"""`/conversations` over HTTP: a turn answers through `Commands.take_turn` (the same function a host calls),
its reply is the validated output's, a conversation reads back by query (`after` pages, `limit` bounds) and
its turns stream as `turn` events. A fake transport answers every test but the real-inference one, which
runs the pinned local model when `loom[mlx]` and its weights are present and skips visibly otherwise.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import queue
import threading
import time
from pathlib import Path

import httpx
import pytest

from loom.api import create_app
from datetime import datetime, timezone

from loom.contracts import BehaviorSpec, Capability
from loom.core.commands import Commands
from loom.core.history import turn_event
from loom.inference import ChatTransport, Completion, TransportError
from loom.storage.records import TurnRecord

from .support import SignedInClient, make_bundle, signin, wire
from .test_api_stream import _receive_n  # noqa: F401  (imported for the stream helper's shape only)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_PARAMS = {"type": "object", "properties": {"amount": {"type": "number"}}, "required": ["amount"]}


def pay_handler(**kwargs):
    return {"paid": kwargs["amount"]}


def boom_handler(**kwargs):
    raise RuntimeError("card declined")


def _bundle(*extra: Capability, objectives: dict[str, str] | None = None):
    return make_bundle(
        "api-chat", objectives=objectives or {"noop": "1 == 1"},
        behavior=BehaviorSpec(directive="a terse test agent"),
        capabilities=[Capability(
            method="pay", risk="mutating", approval="auto", params_schema=_PARAMS,
            handler="tests.test_api_chat:pay_handler",
        ), *extra],
    )


def _emission(reply: str, proposals: list | None = None) -> str:
    return json.dumps({"proposals": proposals or [], "output": {"reply": reply}})


class _Queue(ChatTransport):
    """Answers call by call from `replies`: a string is the reply text, an exception is raised."""

    def __init__(self, *replies) -> None:
        self.replies = list(replies)

    async def complete(self, messages, *, temperature=None, max_tokens=None, session=None) -> Completion:
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return Completion(text=reply)


def _app(tmp_path, transport, bundle=None):
    bundle = bundle if bundle is not None else _bundle()
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    commands = Commands(bundle, storage, registry, executor, transport=transport)
    check, headers = signin(bundle)
    app = create_app(bundle, storage, signin=check, commands=commands)
    app.state.test_headers = headers  # the token `signin` issued for this app's client
    return app


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1", headers=app.state.test_headers,
    )


async def test_turn_answers_with_seq_and_reply(tmp_path):
    app = _app(tmp_path, _Queue(_emission("hello back")))
    async with _client(app) as client:
        conv = (await client.post("/conversations")).json()["id"]
        resp = await client.post(f"/conversations/{conv}/turns", json={"text": "hello"})
    body = resp.json()
    assert resp.status_code == 200
    assert body["reply"] == "hello back" and body["error"] is None
    assert body["seq"] == 2 and body["cycle_ran"] is True and body["actions"] == []


async def test_read_back_pages_in_order(tmp_path):
    transport = _Queue(
        _emission("pay", [{"method": "pay", "params": {"amount": 5}, "rationale": "asked"}]),
        _emission("paid 5"),
        _emission("second reply"),
    )
    app = _app(tmp_path, transport)
    async with _client(app) as client:
        conv = (await client.post("/conversations")).json()["id"]
        await client.post(f"/conversations/{conv}/turns", json={"text": "pay five"})
        await client.post(f"/conversations/{conv}/turns", json={"text": "and again"})

        page = (await client.get(f"/conversations/{conv}/turns", params={"limit": 2})).json()
        rest = (await client.get(f"/conversations/{conv}/turns", params={"after": page["next_after"]})).json()

    assert [t["seq"] for t in page["turns"]] == [1, 2]
    assert page["next_after"] == 2
    assert page["turns"][1]["actions"][0]["method"] == "pay"
    assert page["turns"][1]["actions"][0]["outcome"] == "success"
    assert [t["seq"] for t in rest["turns"]] == [3, 4]
    assert rest["next_after"] is None
    assert [t["text"] for t in rest["turns"]] == ["and again", "second reply"]


def _turn_events(ws, count: int, *, timeout: float = 5.0) -> list[dict]:
    """The first `count` `turn` events the stream sends, bounded by a wall-clock timeout: other kinds
    (a model call, a status) arrive too and are skipped. A daemon thread reads the socket, so a stream
    that never sends the event fails here rather than blocking the suite."""
    inbox: queue.Queue = queue.Queue()

    def pump() -> None:
        try:
            while True:
                inbox.put(ws.receive_json())
        except Exception:  # the test closed the socket (a disconnect, or the transport's own close): done
            return

    threading.Thread(target=pump, daemon=True).start()
    found: list[dict] = []
    deadline = time.monotonic() + timeout
    while len(found) < count:
        event = inbox.get(timeout=max(0.1, deadline - time.monotonic()))
        if event["kind"] == "turn":
            found.append(event["data"])
    return found


def test_stream_delivers_turn_events(tmp_path):
    app = _app(tmp_path, _Queue(_emission("streamed reply")))
    client = SignedInClient(app, base_url="http://127.0.0.1", headers=app.state.test_headers)
    conv = client.post("/conversations").json()["id"]
    with client.websocket_connect("/stream?select=id", headers={"host": "127.0.0.1"}) as ws:
        assert client.post(f"/conversations/{conv}/turns", json={"text": "hi"}).status_code == 200
        events = _turn_events(ws, 2)
    assert [(e["conversation"], e["seq"], e["role"]) for e in events] == [(conv, 1, "customer"), (conv, 2, "agent")]
    assert events[0]["text"] == "hi" and events[1]["text"] == "streamed reply"
    assert events[1]["actions"] == []


async def test_unknown_conversation_is_404(tmp_path):
    app = _app(tmp_path, _Queue())
    async with _client(app) as client:
        turn = await client.post("/conversations/conv-nobody/turns", json={"text": "hello"})
        read = await client.get("/conversations/conv-nobody/turns")
    assert turn.status_code == 404 and read.status_code == 404


async def test_second_turn_at_once_is_409(tmp_path):
    entered = asyncio.Event()
    release = asyncio.Event()

    class _Held(ChatTransport):
        async def complete(self, messages, *, temperature=None, max_tokens=None, session=None) -> Completion:
            entered.set()
            await asyncio.wait_for(release.wait(), 5)
            return Completion(text=_emission("first"))

    app = _app(tmp_path, _Held())
    async with _client(app) as client:
        conv = (await client.post("/conversations")).json()["id"]
        first = asyncio.create_task(client.post(f"/conversations/{conv}/turns", json={"text": "one"}))
        await asyncio.wait_for(entered.wait(), 5)
        refused = await client.post(f"/conversations/{conv}/turns", json={"text": "two"})
        release.set()
        done = await first
    assert refused.status_code == 409 and "TurnRunning" in refused.json()["detail"]
    assert done.status_code == 200 and done.json()["reply"] == "first"


@pytest.mark.parametrize(
    ("failure", "status", "kind"),
    [
        (TransportError("model is down"), 502, "model_failed"),
        (_timeout_error(), 504, "timeout") if False else (None, 504, "timeout"),
        ("not json at all", 502, "malformed_answer"),
    ],
)
async def test_failed_turn_status_and_body(tmp_path, failure, status, kind):
    if failure is None:
        failure = TransportError("the model timed out")
        failure.__cause__ = TimeoutError()
    replies = [failure, failure, failure] if isinstance(failure, str) else [failure]
    app = _app(tmp_path, _Queue(*replies))
    async with _client(app) as client:
        conv = (await client.post("/conversations")).json()["id"]
        resp = await client.post(f"/conversations/{conv}/turns", json={"text": "hello"})
        turns = (await client.get(f"/conversations/{conv}/turns")).json()["turns"]
    assert resp.status_code == status
    assert resp.json()["detail"]["error"] == kind and resp.json()["detail"]["turn"]["error"] == kind
    assert turns[-1]["error"].startswith(f"{kind}: ") and turns[-1]["role"] == "agent"


@pytest.mark.parametrize("raised", ["read_timeout", "wrapped_read_timeout"])
async def test_read_timeout_is_a_504(tmp_path, raised):
    # A model call that ran out of time is a 504, whether the HTTP transport wrapped the httpx timeout or not.
    if raised == "read_timeout":
        failure = httpx.ReadTimeout("read timed out")
    else:
        failure = TransportError("chat request failed: read timed out")
        failure.__cause__ = httpx.ReadTimeout("read timed out")
    app = _app(tmp_path, _Queue(failure))
    async with _client(app) as client:
        conv = (await client.post("/conversations")).json()["id"]
        resp = await client.post(f"/conversations/{conv}/turns", json={"text": "hello"})
    assert resp.status_code == 504 and resp.json()["detail"]["error"] == "timeout"


async def test_failed_action_http_reply(tmp_path):
    # The action's handler fails, and the first round claims success: the body's actions carry the failure and
    # its reply is the reply round's, which states it. Fails if the first round's claim reaches the customer.
    proposal = {"method": "charge", "params": {"amount": 5}, "rationale": "the customer asked"}
    bundle = _bundle(Capability(
        method="charge", risk="mutating", approval="auto", params_schema=_PARAMS,
        handler="tests.test_api_chat:boom_handler",
    ))
    transport = _Queue(_emission("Paid, all done", [proposal]), _emission("The payment failed: card declined."))
    app = _app(tmp_path, transport, bundle)
    async with _client(app) as client:
        conv = (await client.post("/conversations")).json()["id"]
        resp = await client.post(f"/conversations/{conv}/turns", json={"text": "pay 5"})
    body = resp.json()
    assert resp.status_code == 200
    assert body["actions"][0]["outcome"] == "handler_error"
    assert "card declined" in body["actions"][0]["errors"][0]
    assert body["reply"] == "The payment failed: card declined."
    assert transport.replies == []


async def test_opening_cycle_failure_fails_turn(tmp_path):
    # Off target, so the opening cycle calls the model, and the model's transport raises: the turn is stored
    # with its cause, and the route answers 502 with that cause, not a 500.
    app = _app(tmp_path, _Queue(TransportError("model down")), _bundle(objectives={"noop": "1 == 2"}))
    async with _client(app) as client:
        conv = (await client.post("/conversations")).json()["id"]
        resp = await client.post(f"/conversations/{conv}/turns", json={"text": "hello"})
        turns = (await client.get(f"/conversations/{conv}/turns")).json()["turns"]
    detail = resp.json()["detail"]
    assert resp.status_code == 502 and detail["error"] == "model_failed"
    assert "model down" in detail["cause"]
    assert [t["role"] for t in turns] == ["customer", "agent"]
    assert turns[-1]["error"] == f"model_failed: {detail['cause']}"


def test_failed_turn_event_names_cause():
    # The stream's `turn` event names a failed turn's kind and cause, and carries no error on a turn that answered.
    when = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
    failed = TurnRecord(
        conversation_id="conv-x", seq=2, turn_id="turn-x", role="agent", text="", ts=when,
        error="model_failed: TransportError: boom; caused by OSError: no such model",
    )
    answered = TurnRecord(conversation_id="conv-x", seq=3, turn_id="turn-y", role="agent", text="ok", ts=when)
    assert turn_event(failed)["error"] == "model_failed"
    assert turn_event(failed)["cause"] == "TransportError: boom; caused by OSError: no such model"
    assert turn_event(failed)["turn_id"] == "turn-x"
    assert turn_event(answered)["error"] is None and turn_event(answered)["cause"] is None


async def test_failed_turn_body_names_its_cause(tmp_path):
    # The API's body says why the model failed, not only that it did: the cause, its chain included, is
    # named in the error body, in the turn and in the stored turn read back. Fails if the cause is dropped.
    failure = TransportError("boom")
    failure.__cause__ = OSError("no such model")
    app = _app(tmp_path, _Queue(failure))
    async with _client(app) as client:
        conv = (await client.post("/conversations")).json()["id"]
        resp = await client.post(f"/conversations/{conv}/turns", json={"text": "hello"})
        turns = (await client.get(f"/conversations/{conv}/turns")).json()["turns"]
    cause = "TransportError: boom; caused by OSError: no such model"
    detail = resp.json()["detail"]
    assert resp.status_code == 502 and detail["error"] == "model_failed"
    assert detail["cause"] == cause and detail["turn"]["cause"] == cause
    assert turns[-1]["error"] == f"model_failed: {cause}"


@pytest.mark.real_inference
@pytest.mark.skipif(
    importlib.util.find_spec("mlx_lm") is None,
    reason="real-inference tier: requires loom[mlx] (Apple Silicon only); skips visibly when absent",
)
async def test_real_model_turn_over_http(tmp_path):
    # One turn over HTTP against the pinned local model (`tests/test_core_loop.py`'s real-inference test
    # uses the same pin): no fake, so the reply is whatever the model's validated output carries.
    model_path = Path.home() / "models" / "Qwen3-4B-4bit"
    if not model_path.exists():
        pytest.skip(f"pinned model not found at {model_path}")
    from loom.inference import MlxChatTransport

    app = _app(tmp_path, MlxChatTransport(model="~/models/Qwen3-4B-4bit"))
    async with _client(app) as client:
        conv = (await client.post("/conversations")).json()["id"]
        resp = await client.post(
            f"/conversations/{conv}/turns", json={"text": "Reply with the single word: ready"},
        )
    body = resp.json()
    assert resp.status_code == 200, body
    assert isinstance(body["reply"], str) and body["reply"].strip()
    assert body["error"] is None

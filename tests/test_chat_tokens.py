"""A turn's response carries the tokens its model calls reported, and the conversation its running total
(`core.chat`, `api.chat`), summed from the audit rows. A scripted transport reports usage or none."""

from __future__ import annotations

import json

from loom.inference import Completion, TransportError
from loom.inference.types import TokenUsage

from .test_api_chat import _app, _bundle, _client, _emission, _Queue
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_NAMES = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens")
_NONE = dict.fromkeys(_NAMES)
# An opening cycle answers in the cycle's own shape; it reasons only while an objective fails.
_CYCLE = json.dumps({"proposals": [], "output": {"recommendation": "wait", "rationale": "off"}})


class _Metered(_Queue):
    """A reply is `(text, TokenUsage)`, or an exception to raise."""

    async def complete(self, messages, **kwargs) -> Completion:
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return Completion(text=reply[0], usage=reply[1])


def _used(n: int) -> TokenUsage:
    return TokenUsage(
        prompt_tokens=100 * n, completion_tokens=10 * n, cache_read_tokens=3 * n,
        cache_write_tokens=2 * n, reasoning_tokens=n,
    )


def _counts(n: int) -> dict:
    return dict(zip(_NAMES, (100 * n, 10 * n, 3 * n, 2 * n, n)))


async def test_turn_and_total_sum_every_call(tmp_path):
    # The opening cycle (1); then the turn's invalid answer (2), its retry (3) proposing,
    # and the reply round (4). The second turn is one call (5).
    transport = _Metered(
        (_CYCLE, _used(1)),
        ("not json", _used(2)),
        (_emission("pay", [{"method": "pay", "params": {"amount": 5}, "rationale": "asked"}]), _used(3)),
        (_emission("paid"), _used(4)),
        (_emission("again"), _used(5)),
    )
    app = _app(tmp_path, transport, _bundle(objectives={"off": "1 == 0"}))
    async with _client(app) as client:
        conv = (await client.post("/conversations")).json()["id"]
        first = (await client.post(f"/conversations/{conv}/turns", json={"text": "pay five"})).json()
        second = (await client.post(f"/conversations/{conv}/turns", json={"text": "and?"})).json()
        page = (await client.get(f"/conversations/{conv}/turns", params={"limit": 1})).json()
        past = (await client.get(f"/conversations/{conv}/turns", params={"after": 99})).json()
        other = (await client.post("/conversations")).json()["id"]
        empty = (await client.get(f"/conversations/{other}/turns")).json()

    assert transport.replies == [] and first["cycle_ran"]
    assert first["usage"] == first["conversation_usage"] == _counts(10)
    assert second["usage"] == _counts(5)
    assert second["conversation_usage"] == page["conversation_usage"] == past["conversation_usage"] == _counts(15)
    assert empty["conversation_usage"] == _NONE


async def test_unreported_tokens_stay_empty(tmp_path):
    transport = _Metered(
        (_CYCLE, None), (_emission("hi"), None),
        (_emission("partly"), TokenUsage(prompt_tokens=7)),
    )
    app = _app(tmp_path, transport, _bundle(objectives={"off": "1 == 0"}))
    async with _client(app) as client:
        conv = (await client.post("/conversations")).json()["id"]
        silent = (await client.post(f"/conversations/{conv}/turns", json={"text": "hello"})).json()
        partly = (await client.post(f"/conversations/{conv}/turns", json={"text": "more"})).json()

    assert silent["usage"] == silent["conversation_usage"] == _NONE
    assert partly["usage"] == partly["conversation_usage"] == {**_NONE, "input_tokens": 7}


async def test_failed_turn_carries_its_tokens(tmp_path):
    transport = _Metered((_CYCLE, _used(1)), ("not json", _used(2)), TransportError("endpoint down"))
    app = _app(tmp_path, transport, _bundle(objectives={"off": "1 == 0"}))
    async with _client(app) as client:
        conv = (await client.post("/conversations")).json()["id"]
        resp = await client.post(f"/conversations/{conv}/turns", json={"text": "hello"})

    turn = resp.json()["detail"]["turn"]
    assert resp.status_code == 502
    assert turn["usage"] == turn["conversation_usage"] == _counts(3)


async def test_failed_opening_cycle_counts(tmp_path):
    transport = _Metered(("not json", _used(1)), TransportError("endpoint down"))
    app = _app(tmp_path, transport, _bundle(objectives={"off": "1 == 0"}))
    async with _client(app) as client:
        conv = (await client.post("/conversations")).json()["id"]
        resp = await client.post(f"/conversations/{conv}/turns", json={"text": "hello"})
        read = (await client.get(f"/conversations/{conv}/turns")).json()

    turn = resp.json()["detail"]["turn"]
    assert turn["cycle_ran"] is False
    assert turn["usage"] == read["conversation_usage"] == _counts(1)

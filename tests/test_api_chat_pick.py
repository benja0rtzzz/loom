"""A customer picks an offered option over HTTP (goal 19): `POST /conversations/{id}/turns` takes exactly one of
`text` or `choice` (else a 422), an id an earlier agent turn offered is accepted and recorded with its id and label,
an id never offered is refused (422, nothing recorded, no model call), and the pick reads back on `GET` turns and on
the stream's `turn` event. A fake transport answers every call.
"""

from __future__ import annotations

import pytest

from .test_api_chat import _turn_events
from .test_chat_choices_turns import _Fixed, _offering
from .test_chat_kind import _CHOICES
from .test_chat_takeover import _chat, _World
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_PRICES = {"id": "prices", "label": "Precios"}
_HOURS = {"id": "hours", "label": "Horarios"}


def _world(tmp_path, transport, bundle=None) -> _World:
    return _World(tmp_path, transport, bundle=bundle if bundle is not None else _chat(choices=_CHOICES))


def _pick(world: _World, conversation: str, body: dict):
    return world.client.post(
        f"/conversations/{conversation}/turns", json={"channel": "web", "customer": "cust-a", **body},
    )


def test_pick_is_recorded_with_id_and_label(tmp_path):
    world = _world(tmp_path, _Fixed(_offering("hola", ["hours", "prices"])))
    conversation = world.open()
    world.say(conversation)
    resp = _pick(world, conversation, {"choice": "prices"})
    assert resp.status_code == 200
    read = world.client.get(f"/conversations/{conversation}/turns").json()["turns"]
    customer = read[2]
    assert customer["role"] == "customer" and customer["choice"] == _PRICES
    assert customer["text"] == "Precios"
    assert read[0]["choice"] is None and read[1]["choice"] is None


@pytest.mark.parametrize("body", [{"text": "hi", "choice": "prices"}, {}], ids=["both", "neither"])
def test_both_or_neither_is_422(tmp_path, body):
    transport = _Fixed(_offering("hola", ["hours", "prices"]))
    world = _world(tmp_path, transport)
    conversation = world.open()
    world.say(conversation)
    calls, turns = transport.calls, world.roles(conversation)
    resp = _pick(world, conversation, body)
    assert resp.status_code == 422
    assert "exactly one" in resp.json()["detail"][0]["msg"]  # the request model's own refusal, not the core's
    assert transport.calls == calls and world.roles(conversation) == turns


def test_never_offered_is_422_and_unrecorded(tmp_path):
    transport = _Fixed(_offering("hola", ["hours"]))
    world = _world(tmp_path, transport)
    conversation = world.open()
    world.say(conversation)
    calls, turns = transport.calls, world.roles(conversation)
    resp = _pick(world, conversation, {"choice": "prices"})
    assert resp.status_code == 422
    assert resp.json()["detail"].startswith("ChoiceNotOffered")
    assert transport.calls == calls and world.roles(conversation) == turns
    assert world.storage.read_turns(conversation)[-1].choice is None


def test_pick_without_choices_is_422(tmp_path):
    transport = _Fixed(_offering("hola"))
    world = _world(tmp_path, transport, bundle=_chat())
    conversation = world.open()
    world.say(conversation)
    resp = _pick(world, conversation, {"choice": "prices"})
    assert resp.status_code == 422 and resp.json()["detail"].startswith("ChoiceNotOffered")
    assert len(world.roles(conversation)) == 2


def test_stream_event_carries_the_pick(tmp_path):
    world = _world(tmp_path, _Fixed(_offering("hola", ["hours", "prices"])))
    conversation = world.open()
    world.say(conversation)
    with world.client.websocket_connect("/stream?select=id", headers={"host": "127.0.0.1"}) as ws:
        assert _pick(world, conversation, {"choice": "prices"}).status_code == 200
        events = _turn_events(ws, 2)
    assert events[0]["role"] == "customer" and events[0]["choice"] == _PRICES
    assert events[1]["role"] == "agent" and events[1]["choice"] is None

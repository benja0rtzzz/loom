"""A `trigger: push` adapter at load (ADR 0007 §7): push loads and sets no transport, option or
stream (Loom fetches nothing for it, and reads one recipe), and `trigger.route` is gone and says
where records go now. The handed-in write itself is `tests/test_core_intake.py`.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from loom.contracts import Bundle, TriggerSpec

from .test_refusals import _raw


def _push(**overrides: Any) -> dict[str, Any]:
    adapter: dict[str, Any] = {
        "name": "hook",
        "trigger": {"mode": "push"},
        "normalize": {"mode": "passthrough", "type": "note"},
    }
    adapter.update(overrides)
    return adapter


def test_push_loads_and_round_trips():
    bundle = Bundle.model_validate(_raw(adapters=[_push()]))

    [adapter] = bundle.adapters
    assert adapter.trigger.mode.value == "push" and adapter.options == {}
    # The round trip a bundle is held to: a dump carries no transport, so it loads again, as it came.
    for dump in (bundle.model_dump(), bundle.model_dump(mode="json")):
        assert "transport" not in dump["adapters"][0]
        assert Bundle.model_validate(dump) == bundle


def test_a_poll_adapter_dumps_its_transport():
    poll = {"name": "feed", "trigger": {"mode": "poll", "interval": "5m"},
            "normalize": {"mode": "passthrough", "type": "note"}, "options": {"path": "inbox"}}

    bundle = Bundle.model_validate(_raw(adapters=[poll], goal={"objectives": {"quiet": "m.count_x == 0"}, "evaluate_every": "5m"}))

    assert bundle.model_dump(mode="json")["adapters"][0]["transport"] == "native"


@pytest.mark.parametrize("trigger", [{"mode": "push"}, {"mode": "poll", "interval": "5m"}], ids=["push", "poll"])
def test_route_is_removed_with_its_successor(trigger):
    with pytest.raises(ValidationError, match=r"trigger\.route is removed.*POST /observations.*naming the adapter"):
        TriggerSpec(**trigger, route="/hook")
    with pytest.raises(ValidationError, match=r"trigger\.route is removed"):
        Bundle.model_validate(_raw(adapters=[_push(trigger={**trigger, "route": "/hook"})]))


@pytest.mark.parametrize(
    ("overrides", "spelling"),
    [
        ({"transport": "native"}, "transport 'native' cannot be honored: remove transport"),
        ({"transport": "singer", "options": {"command": ["tap-x"]}}, "transport 'singer' cannot be honored: remove transport"),
        ({"transport": "host"}, "transport 'host' cannot be honored: remove transport"),
        ({"options": {"path": "inbox"}}, r"reads no options, so options \['path'\] cannot be honored"),
        ({"options": {"stream_from": "$.kind"}}, r"reads no options, so options \['stream_from'\]"),
        ({"streams": {"note": {"normalize": {"mode": "passthrough", "type": "note"}}}, "normalize": None},
         r"takes one recipe, so streams \['note'\] cannot be honored: remove streams"),
        ({"auth": {"type": "api_token", "secret_ref": "vault://hook/token"}}, "reads no credential"),
        ({"trigger": {"mode": "push", "interval": "5m"}}, "has no cadence"),
    ],
    ids=["transport_native", "transport_singer", "transport_host", "options_path", "options_stream_from",
         "streams", "auth", "interval"],
)
def test_push_refuses_what_nothing_reads(overrides, spelling):
    with pytest.raises(ValidationError, match=spelling):
        Bundle.model_validate(_raw(adapters=[_push(**overrides)]))


def test_stream_mode_stays_refused():
    with pytest.raises(ValidationError, match=r"trigger\.mode 'stream' has no runtime reader yet"):
        Bundle.model_validate(_raw(adapters=[_push(trigger={"mode": "stream"})]))


def _ephemeral(**spec: Any) -> dict[str, Any]:
    return {"mode": "passthrough", "type": "note", "identity": {"strategy": "ephemeral"}, **spec}


def test_push_refuses_ephemeral_identity():
    with pytest.raises(ValidationError, match=r"adapter 'hook': trigger mode 'push' with identity strategy "
                                              r"'ephemeral' cannot make a resend a no-op.*natural_key or content"):
        Bundle.model_validate(_raw(adapters=[_push(normalize=_ephemeral())]))


def test_ephemeral_is_refused_only_on_push():
    poll = {"name": "feed", "trigger": {"mode": "poll", "interval": "5m"}, "normalize": _ephemeral(),
            "options": {"path": "inbox"}}
    keyed = _push(normalize={"mode": "passthrough", "type": "note", "identity": {"strategy": "natural_key", "key": ["$.id"]}})

    Bundle.model_validate(_raw(adapters=[poll, keyed], goal={"objectives": {"quiet": "m.count_x == 0"}, "evaluate_every": "5m"}))

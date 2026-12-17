"""`kind: chat` (goal 12): a bundle that serves customers loads, and every field only the other kind
reads is refused at load, naming the field and the kind (ADR 0007 §7). The chat-only fields, the
secret namespaces and `inference.secret_ref` are proven here, each by a load that is accepted and
one that is refused."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from loom.config import load_bundle
from loom.errors import BundleInvalid

from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_INFERENCE = {"provider": "native", "model": "echo", "endpoint": "http://127.0.0.1:8080/v1"}
_CHANNEL = {"name": "web", "identity": "web-widget"}
_GOAL = {"objectives": {"stay_on": "true"}}
_CHOICES = {"max_per_turn": 2, "options": [{"id": "prices", "label": "Precios"}, {"id": "hours", "label": "Horarios"}]}


def _chat(**over: Any) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "name": "chat-test", "schema_version": "v1", "kind": "chat", "channels": [_CHANNEL],
        "behavior": {"directive": "a terse test agent"}, "inference": _INFERENCE,
    }
    raw.update(over)
    return raw


def _goal(**over: Any) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "name": "goal-test", "schema_version": "v1", "goal": _GOAL,
        "behavior": {"directive": "a terse test agent"}, "inference": _INFERENCE,
    }
    raw.update(over)
    return raw


def _cap(**over: Any) -> dict[str, Any]:
    cap: dict[str, Any] = {
        "method": "book", "risk": "mutating", "approval": "human",
        "params_schema": {"type": "object", "properties": {"who": {"type": "string"}}},
    }
    cap.update(over)
    return cap


def _load(tmp_path: Path, raw: dict[str, Any]):
    path = tmp_path / "bundle.yaml"
    path.write_text(json.dumps(raw))  # JSON is YAML
    return load_bundle(path)


def _refused(tmp_path: Path, raw: dict[str, Any], *needles: str) -> None:
    with pytest.raises(BundleInvalid) as exc_info:
        _load(tmp_path, raw)
    for needle in needles:
        assert needle in str(exc_info.value)


def test_chat_loads_and_goal_is_the_default(tmp_path: Path) -> None:
    chat = _load(tmp_path, _chat())
    assert chat.kind.value == "chat" and chat.goal is None
    assert [c.name for c in chat.channels] == ["web"]
    assert _load(tmp_path, _goal()).kind.value == "goal"


def test_goal_kind_needs_a_goal(tmp_path: Path) -> None:
    _refused(tmp_path, _goal(goal=None), "kind 'goal'", "`goal`")


def test_chat_refuses_goal(tmp_path: Path) -> None:
    _refused(tmp_path, _chat(goal=_GOAL), "kind 'chat'", "`goal`")


@pytest.mark.parametrize(
    "block", ["objectives:\n  stay_on: \"true\"", "evaluate_every: 1h", "terminal: true", "deadline: 1d"],
)
def test_chat_refuses_goal_only_field(tmp_path: Path, block: str) -> None:
    """The goal's own fields have no spelling outside `goal`: a chat bundle that writes one is refused."""
    field = block.split(":", 1)[0]
    _refused(tmp_path, _chat(**{field: True}), field)


def test_chat_needs_a_channel(tmp_path: Path) -> None:
    _refused(tmp_path, _chat(channels=[]), "kind 'chat'", "`channels`")


def test_chat_schedule_is_allowed(tmp_path: Path) -> None:
    assert _load(tmp_path, _chat(schedule={"every": "5m"})).schedule.every == "5m"


@pytest.mark.parametrize(
    ("field", "over"),
    [
        ("channels", {"channels": [_CHANNEL]}),
        ("conversations.idle_close", {"conversations": {"idle_close": "1h"}}),
        ("conversations.delete_after", {"conversations": {"delete_after": "30d"}}),
        ("limits.per_customer", {"limits": {"per_customer": {"max_turns": 5}}}),
        ("handoff.operators", {"handoff": {"operators": ["staff"]}}),
        ("choices", {"choices": _CHOICES}),
        ("capability 'book' customer", {"capabilities": [_cap(customer="who")]}),
    ],
)
def test_goal_refuses_chat_only_field(tmp_path: Path, field: str, over: dict[str, Any]) -> None:
    _refused(tmp_path, _goal(**over), "kind 'goal'", field)


@pytest.mark.parametrize(
    "channels",
    [
        [_CHANNEL, {"name": "web", "identity": "other"}],
        [{"name": "we b", "identity": "x"}],
        [{"name": "", "identity": "x"}],
        [{"name": "web", "identity": ""}],
        [{"name": "web", "identity": "x" * 121}],
        [{"name": "web"}],
        [{"name": "web", "identity": "x", "extra": 1}],
    ],
    ids=["duplicate_name", "bad_charset", "empty_name", "empty_identity", "long_identity", "no_identity", "unknown_key"],
)
def test_channel_shape_refused(tmp_path: Path, channels: list[dict[str, Any]]) -> None:
    _refused(tmp_path, _chat(channels=channels))


def test_channels_accept_several(tmp_path: Path) -> None:
    bundle = _load(tmp_path, _chat(channels=[_CHANNEL, {"name": "sms_2", "identity": "+5215555550100"}]))
    assert [c.name for c in bundle.channels] == ["web", "sms_2"]


def test_customer_names_a_params_property(tmp_path: Path) -> None:
    bundle = _load(tmp_path, _chat(capabilities=[_cap(customer="who")]))
    assert bundle.capabilities[0].customer == "who"


@pytest.mark.parametrize("cap", [_cap(customer="nobody"), _cap(customer="who", params_schema={})])
def test_customer_naming_no_property_refused(tmp_path: Path, cap: dict[str, Any]) -> None:
    _refused(tmp_path, _chat(capabilities=[cap]), "'book'", "`customer`")


def test_approvers_with_human_approval(tmp_path: Path) -> None:
    bundle = _load(tmp_path, _chat(capabilities=[_cap(approvers=["manager"]), _cap(method="look", approval="auto", risk="read_only")]))
    assert bundle.capabilities[0].approvers == ["manager"] and bundle.capabilities[1].approvers == []


@pytest.mark.parametrize("approval", ["auto", "parent", "deny"])
def test_approvers_need_human_approval(tmp_path: Path, approval: str) -> None:
    _refused(tmp_path, _chat(capabilities=[_cap(approval=approval, approvers=["manager"])]), "`approvers`", "human")


@pytest.mark.parametrize("approvers", [["manager", "manager"], [""], ["two words"]])
def test_approvers_shape_refused(tmp_path: Path, approvers: list[str]) -> None:
    _refused(tmp_path, _chat(capabilities=[_cap(approvers=approvers)]))


def test_approvers_load_on_a_goal_kind_too(tmp_path: Path) -> None:
    assert _load(tmp_path, _goal(capabilities=[_cap(approvers=["manager"])])).capabilities[0].approvers == ["manager"]


def test_conversations_off_then_set(tmp_path: Path) -> None:
    off = _load(tmp_path, _chat()).conversations
    assert (off.idle_close, off.delete_after) == (None, None)
    on = _load(tmp_path, _chat(conversations={"idle_close": "2h", "delete_after": "30d"})).conversations
    assert (on.idle_close, on.delete_after) == ("2h", "30d")


@pytest.mark.parametrize("block", [{"idle_close": "soon"}, {"delete_after": "0s"}, {"idle_close": "1h", "keep": 1}])
def test_conversations_malformed_refused(tmp_path: Path, block: dict[str, Any]) -> None:
    _refused(tmp_path, _chat(conversations=block))


def test_per_customer_limit(tmp_path: Path) -> None:
    limits = _load(tmp_path, _chat(limits={"per_customer": {"max_turns": 20}})).limits
    assert (limits.per_customer.max_turns, limits.per_customer.window) == (20, "1h")
    assert _load(tmp_path, _chat(limits={"per_customer": {"max_turns": 3, "window": "1d"}})).limits.per_customer.window == "1d"
    assert _load(tmp_path, _chat()).limits.per_customer is None


@pytest.mark.parametrize("block", [{}, {"max_turns": 0}, {"max_turns": 5, "window": "soon"}, {"max_turns": 5, "cap": 1}])
def test_per_customer_malformed_refused(tmp_path: Path, block: dict[str, Any]) -> None:
    _refused(tmp_path, _chat(limits={"per_customer": block}))


def test_handoff_operators(tmp_path: Path) -> None:
    assert _load(tmp_path, _chat()).handoff.operators == []
    assert _load(tmp_path, _chat(handoff={"operators": ["staff", "owner"]})).handoff.operators == ["staff", "owner"]
    _refused(tmp_path, _chat(handoff={"operators": ["staff", "staff"]}), "`handoff.operators`")
    _refused(tmp_path, _chat(handoff={"operators": [""]}))


def test_choices_declared_load(tmp_path: Path) -> None:
    assert _load(tmp_path, _chat()).choices is None
    block = _load(tmp_path, _chat(choices=_CHOICES)).choices
    assert block is not None and block.max_per_turn == 2
    assert [(o.id, o.label) for o in block.options] == [("prices", "Precios"), ("hours", "Horarios")]


@pytest.mark.parametrize(
    "block",
    [
        {"max_per_turn": 2, "options": [{"id": "a", "label": "A"}, {"id": "a", "label": "B"}]},
        {"max_per_turn": 2, "options": [{"id": "a", "label": ""}]},
        {"max_per_turn": 2, "options": [{"id": "a", "label": "   "}]},
        {"max_per_turn": 0, "options": [{"id": "a", "label": "A"}]},
        {"max_per_turn": 1, "options": [{"id": "we b", "label": "A"}]},
        {"max_per_turn": 1, "options": [{"id": "a", "label": "A"}], "extra": 1},
        {"max_per_turn": 1, "options": []},
        {"max_per_turn": 1},
        {"options": [{"id": "a", "label": "A"}]},
        {"max_per_turn": 1, "options": [{"id": "a"}]},
    ],
    ids=[
        "dup_id", "empty_label", "blank_label", "max_zero", "bad_id", "unknown_key",
        "no_options", "no_max", "no_options_key", "no_label",
    ],
)
def test_choices_shape_refused(tmp_path: Path, block: dict[str, Any]) -> None:
    _refused(tmp_path, _chat(choices=block))


_HOOK = {"transport": "webhook", "target": "https://example.com/hook", "secret_ref": "vault://hooks/token"}
_AUTH = {"name": "feed", "transport": "singer", "trigger": {"mode": "poll"},
         "normalize": {"mode": "passthrough", "type": "obs"}, "options": {"command": ["tap-feed"]},
         "auth": {"type": "api_token", "secret_ref": "vault://feeds/token"}}


@pytest.mark.parametrize("make", [_chat, _goal], ids=["chat", "goal"])
def test_declared_namespaces_load(tmp_path: Path, make: Any) -> None:
    bundle = _load(tmp_path, make(secrets={"namespaces": ["hooks", "feeds"]}, notification_channels={"hook": _HOOK}, adapters=[_AUTH]))
    assert bundle.secrets.namespaces == ["hooks", "feeds"]


@pytest.mark.parametrize("make", [_chat, _goal], ids=["chat", "goal"])
@pytest.mark.parametrize(
    ("over", "field"),
    [
        ({"notification_channels": {"hook": _HOOK}}, "notification_channels.hook.secret_ref"),
        ({"adapters": [_AUTH]}, "adapter 'feed' auth.secret_ref"),
    ],
    ids=["notification_channel", "adapter_auth"],
)
def test_undeclared_namespace_refused(tmp_path: Path, make: Any, over: dict[str, Any], field: str) -> None:
    raw = make(secrets={"namespaces": ["elsewhere"]}, **over)
    _refused(tmp_path, raw, f"kind {raw.get('kind', 'goal')!r}", field, "`secrets.namespaces`")


def test_namespace_covers_only_its_own(tmp_path: Path) -> None:
    _refused(tmp_path, _chat(secrets={"namespaces": ["hooks"]}, notification_channels={"hook": _HOOK}, adapters=[_AUTH]), "feeds")


@pytest.mark.parametrize("namespaces", [["a/b"], ["a b"], [""], ["hooks", "hooks"], ["é"]])
def test_namespaces_shape_refused(tmp_path: Path, namespaces: list[str]) -> None:
    _refused(tmp_path, _chat(secrets={"namespaces": namespaces}))


@pytest.mark.parametrize("ref", ["plain-key", "vault://x", "vault://a/b/c", "vault://../x/y"])
def test_inference_secret_ref_shape(tmp_path: Path, ref: str) -> None:
    _refused(tmp_path, _chat(inference={**_INFERENCE, "secret_ref": ref}), "vault://<namespace>/<name>")


def test_inference_ref_namespace_declared(tmp_path: Path) -> None:
    inference = {**_INFERENCE, "provider": "openai", "secret_ref": "vault://keys/model"}
    _refused(tmp_path, _chat(inference=inference, secrets={"namespaces": ["other"]}), "inference.secret_ref", "keys")


def test_capability_ref_namespace_declared(tmp_path: Path) -> None:
    raw = _chat(capabilities=[_cap(secret_ref="vault://keys/cap")], secrets={"namespaces": ["other"]})
    _refused(tmp_path, raw, "capability 'book' secret_ref", "keys")


@pytest.mark.parametrize("ref", ["keys/x", "keys", "vault://keys/a/b", "vault://keys"])
def test_capability_secret_ref_shape(tmp_path: Path, ref: str) -> None:
    _refused(tmp_path, _chat(capabilities=[_cap(secret_ref=ref)], secrets={"namespaces": ["keys"]}), "vault://<namespace>/<name>")


def test_token_namespace_not_declarable(tmp_path: Path) -> None:
    from loom.api.tokens import namespace_for

    tokens = namespace_for("chat-test")
    _refused(tmp_path, _chat(secrets={"namespaces": [tokens]}), "API caller tokens")

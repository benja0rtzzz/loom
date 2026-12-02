"""`core.chat` after the second review: a retry keeps every round's outcomes, a turn's cycle gets the host's
wiring, and every model call of a turn is asked and ledgered in the turn's own contract."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx

from loom.audit import CheckpointStage, LedgerOutcome
from loom.contracts import (
    BehaviorSpec, Capability, InferenceConfig, Locality, SessionMode, StructuredOutputMode,
)
from loom.contracts.action import Principal, PrincipalKind
from loom.contracts.bundle import NotificationChannel, NotificationRule, NotificationTransport
from loom.core.chat import TurnLocks, take_turn
from loom.core.commands import Commands
from loom.inference import ChatTransport, Completion, SessionLost
from loom.safety.executor import Executor
from loom.secrets import SecretBackend

from .support import make_bundle, wire
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
_CUSTOMER = Principal(id="customer-1", kind=PrincipalKind.human, roles=[], authenticated=True)
_PARAMS = {"type": "object", "properties": {"amount": {"type": "number"}}, "required": ["amount"]}
_CYCLE_SHAPED = json.dumps({"proposals": [], "output": {"recommendation": "hi", "rationale": "r"}})


def pay_handler(**kwargs):
    return {"paid": kwargs["amount"]}


def _cap() -> Capability:
    return Capability(
        method="pay", risk="mutating", approval="auto", params_schema=_PARAMS,
        handler="tests.test_chat_review:pay_handler",
    )


def _bundle(*, keep: bool = False, **fields):
    inference = (
        {"inference": InferenceConfig(
            provider="claude-cli", model="m", location=Locality.remote, session=SessionMode.keep,
            structured_output=StructuredOutputMode.prompt_fallback,
        )} if keep else {}
    )
    return make_bundle(
        "chat-review", objectives={"noop": "1 == 1"}, behavior=BehaviorSpec(directive="a terse test agent"),
        capabilities=[_cap()], **inference, **fields,
    )


def _emission(reply: str, amounts: tuple[float, ...] = ()) -> str:
    proposals = [{"method": "pay", "params": {"amount": a}, "rationale": "asked"} for a in amounts]
    return json.dumps({"proposals": proposals, "output": {"reply": reply}})


class _Script(ChatTransport):
    """Answers call by call: a string, or (text, session) for a kept session, or `SessionLost`. Records every call."""

    keeps_sessions = True

    def __init__(self, *replies) -> None:
        self.replies = list(replies)
        self.calls: list[list] = []

    async def complete(self, messages, *, temperature=None, max_tokens=None, session=None) -> Completion:
        self.calls.append(list(messages))
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        text, sid = reply if isinstance(reply, tuple) else (reply, None)
        return Completion(text=text, session=sid)


async def _turn(bundle, storage, registry, executor, transport, conversation_id="conv-a", **kwargs):
    return await take_turn(
        bundle, storage, registry, executor, conversation_id=conversation_id, text="hello", actor=_CUSTOMER,
        transport=transport, locks=TurnLocks(), now=_NOW, **kwargs,
    )


def _rows(storage, result):
    return [r for r in storage.query_audit(cycle_id=result.turn_id) if r.checkpoint_stage is CheckpointStage.inferred]


async def test_kept_retry_keeps_all_rounds(tmp_path):
    bundle = _bundle(keep=True)
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _Script(
        (_emission("one", (1,)), "s1"), (_emission("two", (2,)), "s1"),
        ("not json", None), (_emission("done"), None),
    )
    result = await _turn(bundle, storage, registry, executor, transport)

    assert result.reply == "done" and len(transport.calls) == 4
    retry = "\n".join(m.content for m in transport.calls[3])
    assert '"amount": 1' in retry and '"amount": 2' in retry


async def test_unkept_round_three_has_round_one(tmp_path):
    bundle = _bundle()
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _Script(_emission("a", (1,)), _emission("b", (2,)), _emission("done"))
    await _turn(bundle, storage, registry, executor, transport)

    assert '"amount": 1' in transport.calls[2][-1].content and '"amount": 2' in transport.calls[2][-1].content


async def test_later_round_asks_turn_contract(tmp_path):
    bundle = _bundle()
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _Script(_emission("a", (1,)), _emission("done"))
    await _turn(bundle, storage, registry, executor, transport)

    system = transport.calls[1][0].content
    assert '"reply"' in system and "recommendation" not in system


async def test_first_call_row_uses_turn_contract(tmp_path):
    bundle = _bundle()
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _Script(_CYCLE_SHAPED, _emission("done"))
    result = await _turn(bundle, storage, registry, executor, transport)

    assert [r.outcome for r in _rows(storage, result)] == [LedgerOutcome.invalid, LedgerOutcome.success]


async def test_round_call_row_uses_turn_contract(tmp_path):
    bundle = _bundle()
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _Script(_emission("a", (1,)), _CYCLE_SHAPED, _emission("done"))
    result = await _turn(bundle, storage, registry, executor, transport)

    assert [r.outcome for r in _rows(storage, result)] == [
        LedgerOutcome.success, LedgerOutcome.invalid, LedgerOutcome.success,
    ]


async def test_replaced_session_row_uses_turn(tmp_path):
    bundle = _bundle(keep=True)
    storage, registry, executor = wire(tmp_path, bundle)
    await _turn(bundle, storage, registry, executor, _Script((_emission("first"), "s1")))
    transport = _Script(SessionLost("gone", session="s1"), (_CYCLE_SHAPED, "s2"), (_emission("again"), "s2"))
    result = await _turn(bundle, storage, registry, executor, transport)

    assert result.reply == "again"
    replaced = [r for r in _rows(storage, result) if (r.validation_result or {}).get("replaces_session")]
    assert [r.outcome for r in replaced] == [LedgerOutcome.invalid, LedgerOutcome.success]


def _webhook_bundle(**channel):
    return _bundle(
        secrets={"namespaces": ["webhook"]},
        notification_channels={
            "ops": NotificationChannel(transport=NotificationTransport.webhook, target="https://hooks.example/ops", **channel),
        },
        notifications={"always": NotificationRule(when="1 == 1", channels=["ops"])},
    )


class _Backend(SecretBackend):
    def __init__(self) -> None:
        self.asked: list[str] = []

    def resolve(self, ref: str) -> str:
        self.asked.append(ref)
        return "s3cr3t"


def _mock_client(seen: list):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_host_http_client_reaches_cycle(tmp_path):
    bundle = _webhook_bundle()
    storage, registry, executor = wire(tmp_path, bundle)
    seen: list = []
    commands = Commands(
        bundle, storage, registry, executor, transport=_Script(_emission("hi")), http_client=_mock_client(seen),
    )
    result = await commands.take_turn("conv-a", "hello", actor=_CUSTOMER, locks=TurnLocks())

    assert result.cycle_ran and result.reply == "hi"
    assert [str(r.url) for r in seen] == ["https://hooks.example/ops"]


async def test_secrets_reach_turn_cycle(tmp_path):
    bundle = _webhook_bundle(secret_ref="vault://webhook/token")
    storage, registry, executor = wire(tmp_path, bundle)
    backend, seen = _Backend(), []
    result = await _turn(
        bundle, storage, registry, executor, _Script(_emission("hi")),
        secrets=backend, http_client=_mock_client(seen),
    )

    assert result.cycle_ran and backend.asked == ["vault://webhook/token"]
    assert seen[0].headers["authorization"] == "Bearer s3cr3t"

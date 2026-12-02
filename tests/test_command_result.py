"""What `Commands.run_now` hands back (`CycleCommandResult`) and how long its key lives: the
outcome, proposals, pending count, observations per source, held fields per closed reason, model
usage and error kind, over the real loop and a real SQLite store with `tests/bundles/bundle.finance.yaml`
(only the model seam is a fake). `tests/test_api_commands.py` shows the same result over HTTP."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import timedelta

import httpx
import pytest

from loom.adapters import FilesystemPollAdapter
from loom.contracts import ApprovalMode, Capability, RiskTier
from loom.core import Commands, CycleOutcome, CycleRunning, ErrorKind, LazyCommands, SetAsideReason, error_kind_of
from loom.core import commands as commands_module
from loom.core.commands import KEY_KEPT
from loom.errors import BundleInvalid
from loom.inference import ChatTransport, Completion, TransportError
from loom.inference.embeddings import Embedder, EmbeddingsUnavailable
from loom.inference.structured import EmissionInvalid, UnsupportedStructuredOutputMode
from loom.inference import MlxTransportUnavailable
from loom.inference.types import InferenceError, SessionLost, TokenUsage
from loom.safety.evaluator import ObjectiveEvaluationError
from loom.safety.measures import MeasureCardinalityError, MeasureComputationError
from loom.safety.notify import NotificationEvaluationError
from loom.safety.registry import CapabilityRegistrationError
from loom.secrets import SecretResolutionError
from loom.storage.backend import ObservationQueryError, StorageFull
from loom.storage.rollup import RollupStateCorruption
from loom.tools.claude_cli import ClaudeCliTimeout
from loom.tools.codex_cli import CodexCliTimeout
from loom.util.time import now_utc

from .support import wire
from .test_core_commands import ACTOR, PROPOSES, _Down, emission, _Gated, _Revoked, _rig, commands_over, finance_bundle
from .test_core_loop import _NOW, _extraction_adapter_config, _pending_envelope, _PendingExtractionAdapter, _ScriptedTransport

PRIVATE = "purchase of $45.00 at Acme Corp, receipt sent to jo@example.com"


class _Metered(ChatTransport):
    """Answers with the same reply every call, reporting `usage` for it."""

    def __init__(self, reply: str) -> None:
        self.reply = reply

    async def complete(self, messages, *, temperature=None, max_tokens=None) -> Completion:
        return Completion(text=self.reply, usage=TokenUsage(prompt_tokens=11, completion_tokens=7))


class _Raises(ChatTransport):
    """Fails every call with `error`, as its transport would raise it."""

    def __init__(self, error: BaseException) -> None:
        self.error = error

    async def complete(self, messages, *, temperature=None, max_tokens=None) -> Completion:
        raise self.error


def _wrapped(cause: BaseException) -> TransportError:
    try:
        raise cause
    except Exception as exc:
        try:
            raise TransportError(f"model call failed: {PRIVATE}") from exc
        except TransportError as wrapped:
            return wrapped


class _BrokenEmbedder(Embedder):
    def embed_one(self, text: str) -> list[float]:
        raise RuntimeError(PRIVATE)


async def test_result_names_what_the_cycle_did(tmp_path):
    commands, storage, _ = _rig(tmp_path, _Metered(PROPOSES))

    result = await commands.run_now("k1", actor=ACTOR)

    assert result.outcome is CycleOutcome.reasoned and result.error is None and result.error_kind is None
    [proposal] = result.proposals
    assert proposal.method == "write_budget_alert" and proposal.outcome == "pending"
    assert result.pending == 1
    assert result.observations == {"transaction-inbox": 1} and result.set_aside == {}
    assert (result.usage.calls, result.usage.input_tokens, result.usage.output_tokens) == (1, 11, 7)
    assert result.usage.seconds >= 0 and result.exception is None


async def test_quiet_cycle_asks_no_model(tmp_path):
    transport = _Down()
    bundle = finance_bundle(tmp_path / "inbox", amount=100)  # under the 1000 budget
    commands, _ = commands_over(bundle, tmp_path / "store", transport)

    result = await commands.run_now("k1", actor=ACTOR)

    assert result.outcome is CycleOutcome.quiet and result.proposals == [] and result.pending == 0
    assert result.observations == {"transaction-inbox": 1}
    assert result.usage.calls == 0 and result.usage.input_tokens is None and transport.calls == 0


async def test_tripped_breaker_is_its_own_outcome(tmp_path):
    bundle = finance_bundle(tmp_path / "inbox")
    bundle = bundle.model_copy(update={"limits": bundle.limits.model_copy(update={"max_calls": 1})})
    commands, storage = commands_over(bundle, tmp_path / "store", _Down())
    await commands.run_now("k1", actor=ACTOR)  # spends the one call the window allows

    result = await commands.run_now("k2", actor=ACTOR)

    assert result.outcome is CycleOutcome.limits_tripped and result.usage.calls == 0 and result.error is None
    assert storage.query_limit_trips()


async def test_held_fields_are_counted_by_reason(tmp_path):
    bundle = finance_bundle(tmp_path / "inbox", amount=100)
    config = _extraction_adapter_config(amount="number", merchant="string")
    adapter = _PendingExtractionAdapter(config, [_pending_envelope("o1", "Paid $45.00 to Acme Corp.", "amount", "merchant")])
    reply = _ScriptedTransport(['{"amount": 45.0, "merchant": "Globex Corp"}'])
    storage, registry, executor = wire(tmp_path / "store", bundle, shared=True)
    commands = Commands(bundle, storage, registry, executor, transport=reply, adapters=[adapter])

    result = await commands.run_now("k1", actor=ACTOR)

    assert result.outcome is CycleOutcome.quiet and result.observations == {"bank": 1}
    assert result.set_aside == {SetAsideReason.not_in_text: 1}
    assert result.usage.calls == 1  # the extraction call, ledgered like any model call


async def test_timeout_has_its_kind(tmp_path):
    reads = _wrapped(httpx.ReadTimeout("timed out"))
    commands, storage, _ = _rig(tmp_path, _Raises(reads))

    result = await commands.run_now("k1", actor=ACTOR)

    assert result.outcome is CycleOutcome.failed and result.error_kind is ErrorKind.timeout
    assert result.error_type == "TransportError" and result.exception is reads
    assert result.usage.calls == 1 and result.observations == {"transaction-inbox": 1}  # what ran before it failed
    wire_form = result.to_wire()
    assert wire_form["error_kind"] == "timeout" and wire_form["error_type"] == "TransportError"
    json.dumps(wire_form)  # the exception object is not on the wire
    assert storage.get_cycle_command("k1").error_kind == "timeout"


async def test_malformed_answer_has_its_kind(tmp_path):
    commands, storage, bundle = _rig(tmp_path, _Down(reply="I think you spent too much."))

    result = await commands.run_now("k1", actor=ACTOR)

    attempts = 1 + bundle.output_schema.max_retries
    assert result.outcome is CycleOutcome.failed and result.error_kind is ErrorKind.malformed_answer
    assert isinstance(result.exception, EmissionInvalid) and result.exception.attempts == attempts
    assert result.error_type == "EmissionInvalid" and result.usage.calls == attempts
    assert result.proposals == [] and result.pending == 0
    assert storage.get_cycle_command("k1").error_kind == "malformed_answer"


async def test_failure_midway_keeps_what_ran(tmp_path):
    bundle = finance_bundle(tmp_path / "inbox")
    storage, registry, executor = wire(tmp_path / "store", bundle, shared=True)
    commands = Commands(
        bundle, storage, registry, executor, transport=_Down(reply=PROPOSES), embedder=_BrokenEmbedder(),
        adapters=[FilesystemPollAdapter(bundle.adapters[0])],
    )

    result = await commands.run_now("k1", actor=ACTOR)

    assert result.outcome is CycleOutcome.failed and result.error_kind is ErrorKind.other
    assert result.error_type == "RuntimeError" and isinstance(result.exception, RuntimeError)
    assert result.pending == 1 and [p.method for p in result.proposals] == ["write_budget_alert"]  # parked before it failed
    assert result.observations == {"transaction-inbox": 1} and result.usage.calls == 1
    resent = await commands.run_now("k1", actor=ACTOR)
    assert resent == result and resent.exception is None


async def test_failure_before_measuring_has_a_kind(tmp_path):
    commands, storage, _ = _rig(tmp_path, _Down(), adapter_type=_Revoked)

    result = await commands.run_now("k1", actor=ACTOR)

    assert result.error_kind is ErrorKind.other and result.error_type == "PermissionError"
    assert isinstance(result.exception, PermissionError) and result.observations == {}
    assert result.error == "PermissionError: token revoked"  # the text is as it was, beside the kind


async def test_interrupted_and_cancelled_kinds(tmp_path):
    transport = _Gated()
    commands, storage, _ = _rig(tmp_path, transport)
    storage.claim_cycle_command("dead", "cycle-dead", started_at=now_utc())
    task = asyncio.create_task(commands.run_now("k1", actor=ACTOR))
    await asyncio.wait_for(transport.entered.wait(), timeout=20)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    interrupted = await commands.run_now("dead", actor=ACTOR)

    assert interrupted.outcome is CycleOutcome.failed and interrupted.error_kind is ErrorKind.interrupted
    assert interrupted.error_type is None and interrupted.exception is None
    assert storage.get_cycle_command("k1").error_kind == "cancelled"
    transport.release.set()


async def test_resend_is_the_first_result(tmp_path):
    commands, _, _ = _rig(tmp_path, _Raises(_wrapped(httpx.ReadTimeout("timed out"))))
    first = await commands.run_now("k1", actor=ACTOR)

    resent = await commands.run_now("k1", actor=ACTOR)

    assert resent == first and resent.to_wire() == first.to_wire()
    assert first.exception is not None and resent.exception is None  # only the call that ran the cycle has it


async def test_older_loom_row_reads_unrecorded(tmp_path):
    commands, storage, _ = _rig(tmp_path, _Down())
    storage.claim_cycle_command("ok", "cycle-1", started_at=now_utc())
    storage.finish_cycle_command("ok", finished_at=now_utc())  # no summary: all an older Loom kept
    storage.claim_cycle_command("bad", "cycle-2", started_at=now_utc())
    storage.finish_cycle_command("bad", finished_at=now_utc(), error="Boom: x")

    ok, bad = await commands.run_now("ok", actor=ACTOR), await commands.run_now("bad", actor=ACTOR)

    assert (ok.outcome, ok.error_kind, ok.error) == (CycleOutcome.unrecorded, None, None)
    assert (bad.outcome, bad.error_kind, bad.error) == (CycleOutcome.failed, ErrorKind.other, "Boom: x")


_KINDS = [
    (TransportError(PRIVATE), ErrorKind.model_failed),
    (SessionLost(PRIVATE), ErrorKind.model_failed),
    (_wrapped(httpx.ConnectTimeout("t")), ErrorKind.timeout),
    (_wrapped(ClaudeCliTimeout("exceeded", returncode=None)), ErrorKind.timeout),
    (TimeoutError(PRIVATE), ErrorKind.timeout),
    (EmissionInvalid([PRIVATE], attempts=2), ErrorKind.malformed_answer),
    (sqlite3.OperationalError(PRIVATE), ErrorKind.store),
    (StorageFull(PRIVATE), ErrorKind.store),
    (ValueError(PRIVATE), ErrorKind.configuration),
    (BundleInvalid(PRIVATE), ErrorKind.configuration),
    (EmbeddingsUnavailable(PRIVATE), ErrorKind.configuration),
    (UnsupportedStructuredOutputMode(PRIVATE), ErrorKind.configuration),
    (asyncio.CancelledError(), ErrorKind.cancelled),
    (RuntimeError("timeout reading the store"), ErrorKind.other),  # the words in a message decide nothing
    (json.JSONDecodeError(PRIVATE, "x", 0), ErrorKind.other),  # a ValueError subclass is not the wiring check
    (PermissionError(PRIVATE), ErrorKind.other),
]


@pytest.mark.parametrize(("exc", "kind"), _KINDS, ids=lambda v: type(v).__name__ if isinstance(v, BaseException) else v.value)
def test_error_kind_follows_the_type(exc, kind):
    assert error_kind_of(exc) is kind


def test_every_error_kind_is_reachable():
    reached = {kind for _, kind in _KINDS} | {ErrorKind.interrupted, ErrorKind.taken_over}  # no exception: a dead process; a person's takeover of a turn

    assert reached == set(ErrorKind)


T0 = _NOW


@pytest.mark.parametrize(("age", "again"), [(29, False), (30, False), (31, True)], ids=["day29", "day30", "day31"])
async def test_key_lives_thirty_days(tmp_path, age, again):
    transport = _Down()
    commands, storage, _ = _rig(tmp_path, transport)
    first = await commands.run_now("k1", actor=ACTOR, now=T0)

    resent = await commands.run_now("k1", actor=ACTOR, now=T0 + timedelta(days=age))

    assert (resent.cycle_id != first.cycle_id) is again
    assert len(storage.query_cycle_records()) == (2 if again else 1)
    assert storage.get_cycle_command("k1").cycle_id == resent.cycle_id  # one row for the key, old or new
    assert KEY_KEPT == timedelta(days=30)


async def test_a_second_past_thirty_days_is_new(tmp_path):
    commands, _, _ = _rig(tmp_path, _Down())
    first = await commands.run_now("k1", actor=ACTOR, now=T0)

    kept = await commands.run_now("k1", actor=ACTOR, now=T0 + KEY_KEPT)
    gone = await commands.run_now("k1", actor=ACTOR, now=T0 + KEY_KEPT + timedelta(seconds=1))

    assert kept == first and gone.cycle_id != first.cycle_id


async def test_expired_keys_go_at_next_claim(tmp_path):
    commands, storage, _ = _rig(tmp_path, _Down())
    await commands.run_now("old", actor=ACTOR, now=T0)
    await commands.run_now("recent", actor=ACTOR, now=T0 + timedelta(days=20))

    await commands.run_now("new", actor=ACTOR, now=T0 + timedelta(days=31))

    assert storage.get_cycle_command("old") is None
    assert storage.get_cycle_command("recent") is not None and storage.get_cycle_command("new") is not None
    assert len(storage.query_cycle_records()) == 3  # the cycles a pruned key ran stay


async def test_now_is_the_cycles_clock(tmp_path):
    commands, storage, _ = _rig(tmp_path, _Down())

    result = await commands.run_now("k1", actor=ACTOR, now=T0)

    [record] = storage.query_cycle_records()
    assert record.cycle_id == result.cycle_id and record.started_at == T0
    command = storage.get_cycle_command("k1")
    assert command.started_at == T0 and T0 <= command.finished_at < T0 + timedelta(minutes=1)


async def test_expired_resend_meets_running(tmp_path):
    transport = _Gated()
    commands, _, _ = _rig(tmp_path, transport)
    transport.release.set()
    await commands.run_now("k1", actor=ACTOR)  # on the wall clock, where the inbox's transaction is fresh
    transport.release.clear()
    transport.entered.clear()
    running = asyncio.create_task(commands.run_now("k2", actor=ACTOR))
    await asyncio.wait_for(transport.entered.wait(), timeout=20)

    with pytest.raises(CycleRunning):  # past 30 days a resend is a new command, so a running cycle refuses it
        await commands.run_now("k1", actor=ACTOR, now=now_utc() + timedelta(days=31))

    transport.release.set()
    await asyncio.wait_for(running, timeout=20)


async def test_naive_now_is_refused_first(tmp_path):
    commands, storage, _ = _rig(tmp_path, _Down())
    await commands.run_now("old", actor=ACTOR, now=T0 - timedelta(days=40))  # a key the prune would delete
    rows = lambda: storage._conn.execute("SELECT key, cycle_id FROM cycle_commands ORDER BY key").fetchall()  # noqa: E731
    before = [tuple(r) for r in rows()]

    with pytest.raises(ValueError, match="`now` must be timezone-aware"):
        await commands.run_now("k1", actor=ACTOR, now=T0.replace(tzinfo=None))

    assert [tuple(r) for r in rows()] == before and storage.get_cycle_command("k1") is None
    assert error_kind_of(ValueError("`now`")) is ErrorKind.configuration


class _Slow(ChatTransport):
    """Takes `delay` seconds to answer, so its call has a duration."""

    def __init__(self, delay: float, reply: str) -> None:
        self.delay, self.reply = delay, reply

    async def complete(self, messages, *, temperature=None, max_tokens=None) -> Completion:
        await asyncio.sleep(self.delay)
        return Completion(text=self.reply)


async def test_lazy_commands_forward_now(tmp_path):
    commands, storage, _ = _rig(tmp_path, _Down())

    result = await LazyCommands(lambda: commands).run_now("k1", actor=ACTOR, now=T0)

    [record] = storage.query_cycle_records()
    assert record.cycle_id == result.cycle_id and record.started_at == T0
    assert storage.get_cycle_command("k1").started_at == T0


async def test_usage_seconds_is_the_calls_time(tmp_path):
    commands, _, _ = _rig(tmp_path, _Slow(0.05, emission()))

    result = await commands.run_now("k1", actor=ACTOR)

    assert result.usage.calls == 1 and 0.04 <= result.usage.seconds < 5


async def test_pending_counts_only_parked_ones(tmp_path):
    bundle = finance_bundle(tmp_path / "inbox")
    refused = Capability(
        method="write_note", risk=RiskTier.mutating, approval=ApprovalMode.deny, handler="tests.support:echo_handler",
        params_schema={"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"],
                       "additionalProperties": False},
    )
    bundle = bundle.model_copy(update={"capabilities": [*bundle.capabilities, refused]})
    reply = emission([
        {"method": "write_budget_alert", "params": {"message": "over"}, "rationale": "spend is over"},
        {"method": "write_note", "params": {"text": "x"}, "rationale": "note it"},
    ])
    commands, _ = commands_over(bundle, tmp_path / "store", _Down(reply=reply))

    result = await commands.run_now("k1", actor=ACTOR)

    assert [(p.method, p.outcome) for p in result.proposals] == [("write_budget_alert", "pending"), ("write_note", "rejected")]
    assert result.pending == 1


async def test_day_30_resend_beats_running(tmp_path):
    transport = _Gated()
    commands, _, _ = _rig(tmp_path, transport)
    transport.release.set()
    base = now_utc()
    first = await commands.run_now("k1", actor=ACTOR, now=base)  # claimed at `base`, on the wall clock's cycle
    transport.release.clear()
    transport.entered.clear()
    running = asyncio.create_task(commands.run_now("k2", actor=ACTOR))
    await asyncio.wait_for(transport.entered.wait(), timeout=20)

    resent = await commands.run_now("k1", actor=ACTOR, now=base + KEY_KEPT)  # day 30: still the first command's

    assert resent == first
    transport.release.set()
    await asyncio.wait_for(running, timeout=20)


_FACTORIES = {
    TimeoutError: lambda: TimeoutError("t"),
    httpx.TimeoutException: lambda: httpx.TimeoutException("t"),
    ClaudeCliTimeout: lambda: ClaudeCliTimeout("t"),
    CodexCliTimeout: lambda: CodexCliTimeout("t"),
    BundleInvalid: lambda: BundleInvalid("x"),
    EmbeddingsUnavailable: lambda: EmbeddingsUnavailable("x"),
    UnsupportedStructuredOutputMode: lambda: UnsupportedStructuredOutputMode("x"),
    SecretResolutionError: lambda: SecretResolutionError("x"),
    CapabilityRegistrationError: lambda: CapabilityRegistrationError("x"),
    MeasureComputationError: lambda: MeasureComputationError("x"),
    MeasureCardinalityError: lambda: MeasureCardinalityError("x"),
    ObjectiveEvaluationError: lambda: ObjectiveEvaluationError("x"),
    NotificationEvaluationError: lambda: NotificationEvaluationError("x"),
    sqlite3.Error: lambda: sqlite3.Error("x"),
    StorageFull: lambda: StorageFull("x"),
    RollupStateCorruption: lambda: RollupStateCorruption("x"),
    ObservationQueryError: lambda: ObservationQueryError("x"),
    TransportError: lambda: TransportError("x"),
    MlxTransportUnavailable: lambda: MlxTransportUnavailable("x"),
    InferenceError: lambda: InferenceError("x"),
    EmissionInvalid: lambda: EmissionInvalid(["x"], attempts=1),
}
_KIND_OF = {
    **dict.fromkeys((TimeoutError, httpx.TimeoutException, ClaudeCliTimeout, CodexCliTimeout), ErrorKind.timeout),
    **dict.fromkeys((
        BundleInvalid, EmbeddingsUnavailable, UnsupportedStructuredOutputMode, SecretResolutionError,
        CapabilityRegistrationError, MeasureComputationError, MeasureCardinalityError, ObjectiveEvaluationError,
        NotificationEvaluationError), ErrorKind.configuration),
    **dict.fromkeys((sqlite3.Error, StorageFull, RollupStateCorruption, ObservationQueryError), ErrorKind.store),
    **dict.fromkeys((TransportError, MlxTransportUnavailable, InferenceError), ErrorKind.model_failed),
    EmissionInvalid: ErrorKind.malformed_answer,
}


@pytest.mark.parametrize("cls", list(_KIND_OF), ids=lambda c: c.__name__)
def test_each_mapped_class_has_its_kind(cls):
    assert error_kind_of(_FACTORIES[cls]()) is _KIND_OF[cls]


def test_every_class_in_the_tuples_is_tested():
    mapped = (*commands_module._TIMEOUTS, *commands_module._CONFIGURATION, *commands_module._STORE)

    assert set(mapped) <= set(_KIND_OF)

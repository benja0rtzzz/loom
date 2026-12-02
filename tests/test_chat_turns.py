"""`core.chat.take_turn`: conversations never share a prompt, two turns on one conversation are refused,
a conversation's first turn runs one cycle and later ones none (unless asked), a model that fails or
answers invalid past its retries leaves an agent turn with an error and no reply, earlier turns beyond
the context budget are left out oldest first with a marker, and a proposal held for a person answers its turn."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

import pytest

from loom.contracts import (
    BehaviorSpec,
    Limits,
    TieredMemory,
)
from loom.contracts.action import Principal, PrincipalKind
from loom.core import chat
from loom.core.chat import TurnLocks, TurnRunning, take_turn
from loom.inference import ChatTransport, Completion, TransportError
from loom.inference.structured import format_instruction
from loom.storage.backend import CycleRunning

from .support import make_bundle, transfer_cap, wire
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
_CUSTOMER = Principal(id="customer-1", kind=PrincipalKind.human, roles=[], authenticated=True)


def _bundle(**fields):
    return make_bundle(
        "chat-test", objectives={"noop": "1 == 1"},
        behavior=BehaviorSpec(directive="a terse test agent"),
        **fields,
    )


def _reply(answer: str, proposals: list | None = None) -> str:
    return json.dumps({
        "proposals": proposals or [],
        "output": {"reply": answer},
    })


class _Scripted(ChatTransport):
    """Answers each call with `answer(messages)`; records the messages of every call."""

    def __init__(self, answer) -> None:
        self.answer = answer
        self.calls: list[list] = []

    async def complete(self, messages, *, temperature=None, max_tokens=None, session=None) -> Completion:
        self.calls.append(list(messages))
        return Completion(text=self.answer(list(messages)))


def _echo_question(messages) -> str:
    """The reply names the customer's own latest message, so a crossed prompt shows in the answer too."""
    question = messages[-1].content
    return _reply(f"answer to {question}")


async def _turn(bundle, storage, registry, executor, transport, locks, conversation_id, text, **kwargs):
    return await take_turn(
        bundle, storage, registry, executor,
        conversation_id=conversation_id, text=text, actor=_CUSTOMER,
        transport=transport, locks=locks, now=_NOW, **kwargs,
    )


async def test_concurrent_turns_keep_prompts_apart(tmp_path):
    # Both turns are in flight at once: each model call waits until the other has made its call too,
    # so each prompt is built before either conversation has answered. A history shared between
    # conversations would put the other's question into the prompt.
    bundle = _bundle()
    storage, registry, executor = wire(tmp_path, bundle)
    arrived = asyncio.Event()
    calls: list[list] = []

    class _Barrier(_Scripted):
        async def complete(self, messages, *, temperature=None, max_tokens=None, session=None):
            calls.append(list(messages))
            if len(calls) == 2:
                arrived.set()
            await asyncio.wait_for(arrived.wait(), 5)
            return Completion(text=_echo_question(messages))

    transport = _Barrier(_echo_question)
    locks = TurnLocks()
    alpha, beta = await asyncio.gather(
        _turn(bundle, storage, registry, executor, transport, locks, "conv-alpha", "alpha-question"),
        _turn(bundle, storage, registry, executor, transport, locks, "conv-beta", "beta-question"),
    )

    assert len(calls) == 2
    prompt_of = {m[-1].content: m for m in calls}
    alpha_prompt = prompt_of["alpha-question"]
    beta_prompt = prompt_of["beta-question"]
    assert not any("beta-question" in m.content for m in alpha_prompt)
    assert not any("alpha-question" in m.content for m in beta_prompt)
    assert alpha.reply == "answer to alpha-question"
    assert beta.reply == "answer to beta-question"
    assert [t.text for t in storage.read_turns("conv-alpha")] == ["alpha-question", "answer to alpha-question"]
    assert [t.text for t in storage.read_turns("conv-beta")] == ["beta-question", "answer to beta-question"]


async def test_second_turn_refused_same_conv(tmp_path):
    bundle = _bundle()
    storage, registry, executor = wire(tmp_path, bundle)
    entered = asyncio.Event()
    release = asyncio.Event()

    class _Held(_Scripted):
        async def complete(self, messages, *, temperature=None, max_tokens=None, session=None):
            entered.set()
            await asyncio.wait_for(release.wait(), 5)
            return Completion(text=_reply("first answer"))

    transport = _Held(_echo_question)
    locks = TurnLocks()
    first = asyncio.create_task(_turn(bundle, storage, registry, executor, transport, locks, "conv-x", "one"))
    await asyncio.wait_for(entered.wait(), 5)
    with pytest.raises(TurnRunning):
        await _turn(bundle, storage, registry, executor, transport, locks, "conv-x", "two")
    release.set()
    done = await first
    assert done.reply == "first answer"
    assert [t.text for t in storage.read_turns("conv-x")] == ["one", "first answer"]


async def test_cycle_runs_on_first_turn_only(tmp_path, monkeypatch):
    bundle = _bundle()
    storage, registry, executor = wire(tmp_path, bundle)
    cycles: list[str] = []
    real_run_cycle = chat.run_cycle

    async def counting(*args, **kwargs):
        cycles.append("cycle")
        return await real_run_cycle(*args, **kwargs)

    monkeypatch.setattr(chat, "run_cycle", counting)
    transport = _Scripted(_echo_question)
    locks = TurnLocks()
    first = await _turn(bundle, storage, registry, executor, transport, locks, "conv-c", "q1")
    second = await _turn(bundle, storage, registry, executor, transport, locks, "conv-c", "q2")
    third = await _turn(bundle, storage, registry, executor, transport, locks, "conv-c", "q3", refresh=True)

    assert (first.cycle_ran, second.cycle_ran, third.cycle_ran) == (True, False, True)
    assert len(cycles) == 2


async def test_busy_cycle_serves_the_turn(tmp_path, monkeypatch):
    bundle = _bundle()
    storage, registry, executor = wire(tmp_path, bundle)

    async def busy(*args, **kwargs):
        raise CycleRunning("some-other-cycle")

    monkeypatch.setattr(chat, "run_cycle", busy)
    result = await _turn(
        bundle, storage, registry, executor, _Scripted(_echo_question), TurnLocks(), "conv-busy", "hello"
    )
    assert result.cycle_ran is False and result.reply == "answer to hello"
    assert storage.conversation_exists("conv-busy")


@pytest.mark.parametrize("failure, kind", [
    ("unreachable", "model_failed"),
    ("timed_out", "timeout"),
    ("malformed", "malformed_answer"),
])
async def test_model_failure_leaves_an_error_turn(tmp_path, failure, kind):
    bundle = _bundle()
    storage, registry, executor = wire(tmp_path, bundle)

    class _Failing(_Scripted):
        async def complete(self, messages, *, temperature=None, max_tokens=None, session=None):
            self.calls.append(list(messages))
            if failure == "unreachable":
                raise TransportError("endpoint down")
            if failure == "timed_out":
                try:
                    raise TimeoutError("took too long")
                except TimeoutError as exc:
                    raise TransportError("endpoint timed out") from exc
            return Completion(text="not json at all")

    transport = _Failing(_echo_question)
    result = await _turn(bundle, storage, registry, executor, transport, TurnLocks(), "conv-f", "hello")

    assert result.reply is None and result.error is not None and result.error.value == kind
    turns = storage.read_turns("conv-f")
    assert [t.role for t in turns] == ["customer", "agent"]
    assert turns[1].error.startswith(f"{kind}: ") and turns[1].text == "" and turns[1].output is None
    if failure == "malformed":
        assert len(transport.calls) == 1 + bundle.output_schema.max_retries


async def test_turn_after_failure_runs(tmp_path):
    # The failed turn releases its conversation's lock: the next turn on the same TurnLocks runs and answers.
    bundle = _bundle()
    storage, registry, executor = wire(tmp_path, bundle)

    class _DownOnce(_Scripted):
        failed = False

        async def complete(self, messages, *, temperature=None, max_tokens=None, session=None):
            if not self.failed:
                self.failed = True
                self.calls.append(list(messages))
                raise TransportError("endpoint down")
            return await super().complete(messages, temperature=temperature, max_tokens=max_tokens, session=session)

    locks = TurnLocks()
    transport = _DownOnce(_echo_question)
    first = await _turn(bundle, storage, registry, executor, transport, locks, "conv-l", "one")
    second = await _turn(bundle, storage, registry, executor, transport, locks, "conv-l", "two")

    assert first.error is not None and first.reply is None
    assert second.error is None and second.reply == "answer to two"


async def test_tripped_breaker_fails_the_turn(tmp_path):
    # The breaker's one call is spent on the first turn, so the second stops before its model call: an agent
    # turn with the breaker's kind and cause, no ledger row for the call, and the conversation goes on.
    bundle = _bundle(limits=Limits(max_calls=1, window="1d"))
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _Scripted(_echo_question)
    locks = TurnLocks()
    first = await _turn(bundle, storage, registry, executor, transport, locks, "conv-k", "one")
    second = await _turn(bundle, storage, registry, executor, transport, locks, "conv-k", "two")

    assert first.error is None and first.reply == "answer to one"
    assert second.reply is None and second.error.value == "model_failed"
    assert "no model call was made, so no ledger row" in second.cause
    assert len(transport.calls) == 1
    assert [t.role for t in storage.read_turns("conv-k")] == ["customer", "agent", "customer", "agent"]


async def test_over_budget_drops_oldest_turns(tmp_path):
    bundle = _bundle(memory=TieredMemory(token_budget=120))
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _Scripted(lambda messages: _reply("ok"))
    locks = TurnLocks()
    padding = "x" * 200
    for i in range(6):
        await _turn(bundle, storage, registry, executor, transport, locks, "conv-long", f"msg{i:02d} {padding}")

    last_prompt = transport.calls[-1]
    text = "\n".join(m.content for m in last_prompt)
    assert "msg00" not in text
    assert "msg05" in text and "msg04" in text
    assert "earlier turn(s) of this conversation are left out" in text


async def test_proposals_are_held_for_a_person(tmp_path):
    # A `human` capability parks its proposal at the gate: the turn is answered, its action held.
    bundle = _bundle(capabilities=[transfer_cap()])
    storage, registry, executor = wire(tmp_path, bundle)
    proposal = {"method": "transfer", "params": {"amount": 5}, "rationale": "pay the fee"}
    transport = _Scripted(lambda messages: _reply(
        "waits for a person", [] if "recorded outcomes" in messages[-1].content else [proposal],
    ))
    result = await _turn(bundle, storage, registry, executor, transport, TurnLocks(), "conv-p", "pay")

    assert [(a["method"], a["params"], a["outcome"]) for a in result.actions] == [
        ("transfer", {"amount": 5}, "pending"),
    ]
    assert result.reply == "waits for a person"
    assert storage.read_turns("conv-p")[1].actions == result.actions


async def test_failed_turn_names_its_cause(tmp_path):
    # The model's transport raised, and the cause under it: the turn, its stored error and the ledger row
    # the call wrote all name both, so a broken model reads as one. Fails if the cause is dropped on the way.
    from loom.audit import CheckpointStage

    bundle = _bundle()
    storage, registry, executor = wire(tmp_path, bundle)

    class _Down(_Scripted):
        async def complete(self, messages, *, temperature=None, max_tokens=None, session=None):
            self.calls.append(list(messages))
            failure = TransportError("boom")
            failure.__cause__ = OSError("no such model")
            raise failure

    result = await _turn(bundle, storage, registry, executor, _Down(_echo_question), TurnLocks(), "conv-c", "hi")

    assert result.error.value == "model_failed"
    assert result.cause == "TransportError: boom; caused by OSError: no such model"
    [row] = [r for r in storage.query_audit(cycle_id=result.turn_id) if r.checkpoint_stage is CheckpointStage.inferred]
    assert row.validation_result == {"error": result.cause}
    assert storage.read_turns("conv-c")[1].error == f"model_failed: {result.cause}"


def test_failure_text_bare_and_chained():
    # A bare failure reads as it always did; a chain adds its causes, at most two more links.
    from loom.core.loop import failure_text

    assert failure_text(TransportError("boom")) == "TransportError: boom"
    assert failure_text(RuntimeError()) == "RuntimeError"
    first = TransportError("a")
    first.__cause__ = OSError("b")
    first.__cause__.__cause__ = ValueError("c")
    first.__cause__.__cause__.__cause__ = KeyError("d")
    assert failure_text(first) == "TransportError: a; caused by OSError: b; caused by ValueError: c"



async def test_cycle_answer_is_not_a_reply(tmp_path):
    bundle = _bundle()
    storage, registry, executor = wire(tmp_path, bundle)
    cycle_shaped = json.dumps({"proposals": [], "output": {"recommendation": "hi", "rationale": "r"}})
    transport = _Scripted(lambda messages: cycle_shaped)
    result = await _turn(bundle, storage, registry, executor, transport, TurnLocks(), "conv-x", "hello")

    assert result.reply is None and result.error is chat.ErrorKind.malformed_answer
    assert len(transport.calls) == 1 + bundle.output_schema.max_retries
    assert "reply" in result.cause


async def test_turn_names_reply_not_cycle_field(tmp_path):
    bundle = _bundle()
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _Scripted(_echo_question)
    await _turn(bundle, storage, registry, executor, transport, TurnLocks(), "conv-y", "hello")

    instruction = transport.calls[0][0].content
    assert '"reply"' in instruction and "recommendation" not in instruction


def test_cycle_instruction_keeps_its_field():
    bundle = _bundle()
    instruction = format_instruction(bundle.output_schema, bundle.capabilities)
    assert '"recommendation"' in instruction and '"reply"' not in instruction

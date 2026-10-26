"""`Commands.run_now` — the in-process command entry point, over the real loop, a
real SQLite store and `tests/bundles/bundle.finance.yaml` with its real
filesystem adapter; only the model seam is a fake (no weights needed: the
transports below answer, fail or hold a call on the test's cue).

The concurrency tests never sleep to order events: `_Gated` holds a cycle inside
its model call until the test releases it, the one point a second command can
land deterministically. `tests/test_api_commands.py` drives the same entry point
over HTTP, importing this file's rig.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from loom.adapters import FilesystemPollAdapter
from loom.config import load_bundle
from loom.contracts import Bundle, Principal, PrincipalKind
from loom.core import history
from loom.core.commands import MAX_KEY_LENGTH, Commands, CycleRunning
from loom.inference import ChatTransport, Completion, TransportError
from loom.storage import SqliteStorageBackend
from loom.util.time import now_utc

from .support import wire
from .test_core_loop import _FakeEmbedder
from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

FINANCE = Path(__file__).resolve().parent / "bundles" / "bundle.finance.yaml"
ACTOR = Principal(id="host", kind=PrincipalKind.service)



def emission(proposals=()) -> str:
    return json.dumps({
        "proposals": list(proposals),
        "output": {
            "recommendation": "alert", "rationale": "over budget",
            "budget_status": "exceeded", "recommended_action": "tell the owner",
        },
    })


# Off-target (the inbox holds 1500 against a 1000 budget), so every cycle reasons once.
_EMISSION = emission()
PROPOSES = emission([
    {"method": "write_budget_alert", "params": {"message": "over budget"}, "rationale": "spend is over"}
])


class _Down(ChatTransport):
    """Answers every call with `reply`, after failing the first `failures` of them."""

    def __init__(self, failures: int = 0, reply: str = _EMISSION) -> None:
        self.failures, self.reply, self.calls = failures, reply, 0

    async def complete(self, messages, *, temperature=None, max_tokens=None) -> Completion:
        self.calls += 1
        if self.calls <= self.failures:
            raise TransportError("model unreachable")
        return Completion(text=self.reply)


class _Gated(ChatTransport):
    """Holds a cycle inside its model call until `release` is set, and fails any
    second cycle that reaches the model meanwhile."""

    def __init__(self) -> None:
        self.entered, self.release, self.calls, self.inside = asyncio.Event(), asyncio.Event(), 0, 0

    async def complete(self, messages, *, temperature=None, max_tokens=None) -> Completion:
        self.calls += 1
        self.inside += 1
        try:
            assert self.inside == 1, "a second cycle reached the model while one ran"
            self.entered.set()
            await self.release.wait()
        finally:
            self.inside -= 1
        return Completion(text=_EMISSION)


class _Revoked(FilesystemPollAdapter):
    """A source whose token is revoked mid-fetch, once: the first cycle raises before it measures."""

    revoked = True

    async def fetch(self):
        if self.revoked:
            self.revoked = False
            raise PermissionError("token revoked")
        async for item in super().fetch():
            yield item


def finance_bundle(inbox: Path, amount: float = 1500, *, stats: bool = True) -> Bundle:
    """The finance bundle, its adapter pointed at `inbox`, holding one transaction stamped now:
    a command runs on the wall clock, and the fixtures' own 2026-08 dates sit outside its 24h window."""
    inbox.mkdir(parents=True, exist_ok=True)
    stamp = now_utc().strftime("%Y-%m-%dT%H:%M:%SZ")
    (inbox / "txn-1.json").write_text(json.dumps({
        "id": "txn-1", "type": "transaction", "merchant": "hotel", "amount": amount, "timestamp": stamp,
    }))
    bundle = load_bundle(str(FINANCE))
    cfg = bundle.adapters[0].model_copy(update={"options": {**bundle.adapters[0].options, "path": str(inbox)}})
    bundle = bundle.model_copy(update={"adapters": [cfg]})
    if not stats:  # a bundle served without an embedder to hand it
        bundle = bundle.model_copy(update={"observability": bundle.observability.model_copy(update={"stats": False})})
    return bundle


def commands_over(bundle: Bundle, base: Path, transport, adapter_type=FilesystemPollAdapter):
    """(Commands, its store): a new store connection and registry, as a restarted process has."""
    storage, registry, executor = wire(base, bundle, shared=True)  # the app's sync routes read from a thread
    commands = Commands(
        bundle, storage, registry, executor, transport=transport,
        adapters=[adapter_type(bundle.adapters[0])], embedder=_FakeEmbedder(),
    )
    return commands, storage


def _rig(tmp_path, transport, **kwargs):
    bundle = finance_bundle(tmp_path / "inbox")
    commands, storage = commands_over(bundle, tmp_path / "store", transport, **kwargs)
    return commands, storage, bundle


async def test_run_now_runs_one_cycle(tmp_path):
    transport = _Down()
    commands, storage, _ = _rig(tmp_path, transport)

    result = await commands.run_now("k1", actor=ACTOR)

    assert result.error is None and result.key == "k1" and transport.calls == 1
    [record] = storage.query_cycle_records()
    assert record.cycle_id == result.cycle_id and record.error is None
    [summary] = history.list_cycles(storage, limit=10).cycles
    assert summary.cycle_id == result.cycle_id and summary.reasoned
    assert summary.objective_status == {"stay_under_budget": "fail"}
    command = storage.get_cycle_command("k1")
    assert command.cycle_id == result.cycle_id and command.finished_at is not None and command.error is None


async def test_command_during_cycle_is_refused(tmp_path):
    transport = _Gated()
    commands, storage, _ = _rig(tmp_path, transport)
    first = asyncio.create_task(commands.run_now("k1", actor=ACTOR))
    await transport.entered.wait()  # the cycle is inside its model call

    with pytest.raises(CycleRunning) as other:
        await commands.run_now("k2", actor=ACTOR)
    with pytest.raises(CycleRunning) as resend:
        await commands.run_now("k1", actor=ACTOR)
    assert storage.get_cycle_command("k2") is None  # a refusal spends no key
    assert storage.query_cycle_records() == []

    transport.release.set()
    done = await first
    assert other.value.cycle_id == resend.value.cycle_id == done.cycle_id
    assert done.cycle_id in str(other.value)
    # Refused, never queued: the cycle for k2 exists only once k2 is sent again.
    assert [r.cycle_id for r in storage.query_cycle_records()] == [done.cycle_id]
    again = await commands.run_now("k2", actor=ACTOR)
    assert again.error is None and again.cycle_id != done.cycle_id
    assert len(storage.query_cycle_records()) == 2


async def test_finished_key_replays_during_a_cycle(tmp_path):
    transport = _Gated()
    commands, storage, _ = _rig(tmp_path, transport)
    transport.release.set()
    first = await commands.run_now("k1", actor=ACTOR)
    transport.release.clear()
    transport.entered.clear()
    running = asyncio.create_task(commands.run_now("k2", actor=ACTOR))
    await transport.entered.wait()

    assert await commands.run_now("k1", actor=ACTOR) == first  # a resend starts nothing, so nothing refuses it

    transport.release.set()
    assert (await running).cycle_id != first.cycle_id
    assert transport.calls == 2 and len(storage.query_cycle_records()) == 2


async def test_failed_cycle_frees_the_next(tmp_path):
    transport = _Down(failures=1)
    commands, storage, _ = _rig(tmp_path, transport)

    failed = await commands.run_now("k1", actor=ACTOR)

    assert failed.error == "TransportError: model unreachable"
    [record] = storage.query_cycle_records()
    assert record.error == failed.error
    assert storage.get_cycle_command("k1").error == failed.error
    next_one = await commands.run_now("k2", actor=ACTOR)
    assert next_one.error is None and next_one.cycle_id != failed.cycle_id
    # The failure is the command's result for good: a resend reports it, and spends no model call.
    assert await commands.run_now("k1", actor=ACTOR) == failed
    assert transport.calls == 2


async def test_failure_before_measuring_is_kept(tmp_path):
    commands, storage, _ = _rig(tmp_path, _Down(), adapter_type=_Revoked)

    failed = await commands.run_now("k1", actor=ACTOR)

    assert failed.error == "PermissionError: token revoked"
    assert storage.query_cycle_records() == []  # it raised before it measured: no record to carry the error
    assert storage.get_cycle_command("k1").error == failed.error
    assert (await commands.run_now("k2", actor=ACTOR)).error is None  # the next command is free
    assert await commands.run_now("k1", actor=ACTOR) == failed


async def test_resend_returns_first_result(tmp_path):
    transport = _Gated()
    commands, storage, _ = _rig(tmp_path, transport)
    first = asyncio.create_task(commands.run_now("k1", actor=ACTOR))
    await transport.entered.wait()
    # The caller timed out and resends while the cycle runs: told which cycle it is, not given a second.
    with pytest.raises(CycleRunning) as running:
        await commands.run_now("k1", actor=ACTOR)
    transport.release.set()
    done = await first  # the caller never saw this

    resent = await commands.run_now("k1", actor=ACTOR)

    assert resent == done and resent.cycle_id == running.value.cycle_id
    assert transport.calls == 1 and len(storage.query_cycle_records()) == 1


async def test_resend_survives_a_restart(tmp_path):
    transport = _Down()
    commands, storage, bundle = _rig(tmp_path, transport)
    first = await commands.run_now("k1", actor=ACTOR)
    storage.close()

    restarted, reopened = commands_over(bundle, tmp_path / "store", transport)  # nothing in memory

    assert await restarted.run_now("k1", actor=ACTOR) == first
    assert transport.calls == 1 and len(reopened.query_cycle_records()) == 1
    reopened.close()


async def test_interrupted_command_is_reported(tmp_path):
    transport = _Down()
    commands, storage, _ = _rig(tmp_path, transport)
    storage.claim_cycle_command("k1", "cycle-dead", started_at=now_utc())  # its process died mid-cycle

    result = await commands.run_now("k1", actor=ACTOR)

    assert result.cycle_id == "cycle-dead"
    assert result.error.startswith("interrupted")
    assert transport.calls == 0 and storage.query_cycle_records() == []  # never run a second time
    assert (await commands.run_now("k2", actor=ACTOR)).error is None  # and it blocks nothing


async def test_cancelled_cycle_ends_its_command(tmp_path):
    transport = _Gated()
    commands, storage, _ = _rig(tmp_path, transport)
    task = asyncio.create_task(commands.run_now("k1", actor=ACTOR))
    await transport.entered.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    command = storage.get_cycle_command("k1")
    assert command.finished_at is not None and command.error.startswith("CancelledError")
    transport.release.set()
    assert (await commands.run_now("k2", actor=ACTOR)).error is None


@pytest.mark.parametrize("key", ["", "k" * (MAX_KEY_LENGTH + 1)])
async def test_key_length_is_bounded(tmp_path, key):
    transport = _Down()
    commands, storage, _ = _rig(tmp_path, transport)

    with pytest.raises(ValueError, match="command key"):
        await commands.run_now(key, actor=ACTOR)

    assert transport.calls == 0 and storage.get_cycle_command(key) is None


def _peer_in_the_window(monkeypatch, storage, act) -> None:
    """Have `act` happen after `run_now` has read its key and before it takes the lock: the one
    window another process can act in, reached through the lock call itself (no sleeps)."""
    real = storage.hold_cycle

    def hold(cycle_id):
        act()
        return real(cycle_id)

    monkeypatch.setattr(storage, "hold_cycle", hold)


async def test_key_claimed_in_the_window_replays(tmp_path, monkeypatch):
    transport = _Down()
    commands, storage, bundle = _rig(tmp_path, transport)
    peer = SqliteStorageBackend(bundle, base_dir=tmp_path / "store")  # a second process's connection

    def act():  # it claims the key, finishes its cycle and lets go, all after our first read of None
        peer.claim_cycle_command("k1", "cycle-peer", started_at=now_utc())
        peer.finish_cycle_command("k1", finished_at=now_utc())

    _peer_in_the_window(monkeypatch, storage, act)

    result = await commands.run_now("k1", actor=ACTOR)

    assert (result.key, result.cycle_id, result.error) == ("k1", "cycle-peer", None)  # not a failed claim
    assert transport.calls == 0 and storage.query_cycle_records() == []
    peer.close()


async def test_key_finished_in_the_window_replays(tmp_path, monkeypatch):
    transport = _Down()
    commands, storage, bundle = _rig(tmp_path, transport)
    peer = SqliteStorageBackend(bundle, base_dir=tmp_path / "store")
    peer.claim_cycle_command("k1", "cycle-peer", started_at=now_utc())  # running when we first read it
    _peer_in_the_window(
        monkeypatch, storage, lambda: peer.finish_cycle_command("k1", finished_at=now_utc())
    )

    result = await commands.run_now("k1", actor=ACTOR)

    assert (result.key, result.cycle_id, result.error) == ("k1", "cycle-peer", None)  # not "interrupted"
    assert transport.calls == 0
    peer.close()

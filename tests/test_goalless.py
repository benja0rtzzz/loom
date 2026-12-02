"""A bundle with no goal: it loads, one on-demand cycle runs and asks no model,
and the heartbeat refuses it. A field only the goal's evaluation reads is refused at load, naming the
field (ADR 0007 §7): it cannot be spelled outside a goal, so it is never ignored."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from loom.config import load_bundle
from loom.config.launchd import render_core_plist, start_interval_seconds
from loom.config.loader import describe_agent, load_config
from loom.contracts import Envelope
from loom.contracts.action import Principal, PrincipalKind
from loom.core import Commands
from loom.core.chat import TurnLocks, take_turn
from loom.core.loop import run_cycle
from loom.core.run import Stop, drive
from loom.errors import BundleInvalid
from loom.inference.transport import ChatTransport
from loom.inference.types import Completion

from .test_core_loop import _FixtureAdapter

from .support import wire
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_YAML = """
name: goalless-test
schema_version: v1
kind: chat
channels:
  - {name: web, identity: web-widget}
behavior:
  directive: a terse test agent
inference:
  provider: native
  model: echo
  endpoint: http://127.0.0.1:8080/v1
"""

_NOW = datetime(2026, 7, 26, 12, 0, 0, tzinfo=timezone.utc)
_ACTOR = Principal(id="cli-goalless", kind=PrincipalKind.system, roles=[], authenticated=True)


class _NoModel(ChatTransport):
    """Fails the test if a cycle asks the model: a goal-less agent has nothing to reason toward."""

    async def complete(self, messages, *, temperature=None, max_tokens=None, session=None):
        raise AssertionError("a goal-less cycle asked the model")


def _write(tmp_path: Path, text: str = _YAML) -> Path:
    path = tmp_path / "goalless.yaml"
    path.write_text(text)
    return path


def test_goalless_loads(tmp_path: Path) -> None:
    bundle = load_bundle(_write(tmp_path))
    assert bundle.goal is None
    assert bundle.name == "goalless-test"


async def test_goalless_cycle_asks_no_model(tmp_path: Path) -> None:
    bundle = load_bundle(_write(tmp_path))
    storage, registry, executor = wire(tmp_path, bundle)
    try:
        result = await run_cycle(
            bundle, storage, registry, executor, actor=_ACTOR, transport=_NoModel(), now=_NOW
        )
        records = storage.query_cycle_records()
    finally:
        storage.close()
    assert result.reasoned is False
    assert result.objective_status == {}
    assert result.served is True
    assert result.status.name == "goalless-test"
    assert result.status.objectives == []
    assert len(records) == 1


def test_goalless_heartbeat_refused(tmp_path: Path) -> None:
    bundle = load_bundle(_write(tmp_path))
    with pytest.raises(ValueError, match="no goal"):
        start_interval_seconds(bundle)
    with pytest.raises(ValueError, match="no goal"):
        render_core_plist(bundle, tmp_path / "goalless.yaml")


@pytest.mark.parametrize(
    "field_line",
    ["objectives:\n  stay_on: \"true\"", "evaluate_every: 1h", "terminal: true", "deadline: 1d"],
    ids=["objectives", "evaluate_every", "terminal", "deadline"],
)
def test_goalless_refuses_goal_field(tmp_path: Path, field_line: str) -> None:
    field = field_line.split(":", 1)[0]
    text = _YAML.replace("behavior:", f"{field_line}\nbehavior:", 1)
    with pytest.raises(BundleInvalid) as exc_info:
        load_bundle(_write(tmp_path, text))
    assert field in str(exc_info.value)


async def test_goalless_turn_answers(tmp_path: Path) -> None:
    """A goal-less chat conversation's first turn runs no cycle, and the turn's own model call returns a
    validated reply: the chat half of the heartbeat-less line."""
    bundle = load_bundle(_write(tmp_path))
    storage, registry, executor = wire(tmp_path, bundle)
    calls: list[list] = []

    class _OneReply(ChatTransport):
        async def complete(self, messages, *, temperature=None, max_tokens=None, session=None):
            calls.append(list(messages))
            return Completion(text=json.dumps({
                "proposals": [],
                "output": {"reply": "hello back"},
            }))

    try:
        turn = await take_turn(
            bundle, storage, registry, executor, conversation_id="conv-goalless", text="hello",
            actor=_ACTOR, transport=_OneReply(), locks=TurnLocks(), now=_NOW,
            channel="web", customer="cust-1",
        )
        turns = storage.read_turns("conv-goalless")
    finally:
        storage.close()
    assert turn.cycle_ran is False
    assert turn.error is None
    assert turn.reply == "hello back"
    assert len(calls) == 1
    assert [t.text for t in turns] == ["hello", "hello back"]


_INBOX = """
adapters:
  - name: inbox
    trigger:
      mode: push
    normalize:
      mode: passthrough
      type_from: "$.kind"
"""


def test_describe_goalless_says_no_goal(tmp_path: Path) -> None:
    text = describe_agent(load_config(_write(tmp_path)))
    assert "goal: none" in text
    assert "re-evaluated" not in text
    assert "measures:" in text


def test_launchd_goalless_exit_and_stderr(tmp_path: Path) -> None:
    path = _write(tmp_path)
    done = subprocess.run(
        [sys.executable, "-m", "loom.config", "--launchd", str(path)],
        capture_output=True, text=True, cwd=tmp_path, check=False,
    )
    assert done.returncode == 1
    assert done.stdout == ""
    assert "goalless-test" in done.stderr and "has no goal" in done.stderr


async def test_goalless_drive_stops_no_goal(tmp_path: Path) -> None:
    """A drive over a goal-less bundle runs its one cycle and stops as `no_goal`: not served, not reached."""
    bundle = load_bundle(_write(tmp_path, _YAML + _INBOX))
    work = tmp_path / "work"
    work.mkdir()
    driven = await drive(
        bundle, store=tmp_path / "store", workspace=work, adapter="inbox",
        records=[{"kind": "note"}], transport=_NoModel(), max_cycles=2,
    )
    assert (driven.stop, driven.cycles, driven.reached) == (Stop.no_goal, 1, False)
    assert driven.reason.startswith("this bundle has no goal")


class _Answers(ChatTransport):
    async def complete(self, messages, *, temperature=None, max_tokens=None, session=None):
        return Completion(text=json.dumps({"proposals": [], "output": {"recommendation": "ok", "rationale": "x"}}))


async def test_chat_turn_pulls_nothing(tmp_path: Path) -> None:
    """A chat turn runs no cycle, so the host's pull adapters are not consumed
    (`core.chat.take_turn`, `Commands.take_turn`): no observation lands in the store."""
    bundle = load_bundle(_write(tmp_path))
    storage, registry, executor = wire(tmp_path, bundle)
    tap = _FixtureAdapter([Envelope(id="tap-1", source="fixture", type="x", timestamp=_NOW, ingested_at=_NOW)])
    commands = Commands(
        bundle, storage, registry, executor, transport=_Answers(), adapters=[tap],
    )
    try:
        await commands.take_turn(
            "conv-pull", "hello", actor=_ACTOR, locks=TurnLocks(), channel="web", customer="cust-1",
        )
        ids = {r["id"] for r in storage.query_observations(select=["id"], limit=10).rows}
    finally:
        storage.close()
    assert ids == set()


_SCHEDULE = "schedule:\n  every: 5m\n"
_GOAL = "goal:\n  objectives:\n    stay_on: \"true\"\n"


def _with(text: str) -> str:
    return _YAML.replace("behavior:", f"{text}behavior:", 1)


def test_schedule_renders_plist(tmp_path: Path) -> None:
    path = _write(tmp_path, _with(_SCHEDULE))
    bundle = load_bundle(path)
    assert start_interval_seconds(bundle) == 300
    plist = render_core_plist(bundle, path)
    assert "<integer>300</integer>" in plist
    assert "schedule.every (5m)" in plist


def test_launchd_schedule_cli_exit_zero(tmp_path: Path) -> None:
    """The CLI renders a goal-less bundle's `schedule` timer: exit 0, an empty stderr, StartInterval 300."""
    path = _write(tmp_path, _with(_SCHEDULE))
    done = subprocess.run(
        [sys.executable, "-m", "loom.config", "--launchd", str(path)],
        capture_output=True, text=True, cwd=tmp_path, check=False,
    )
    assert done.returncode == 0, done.stderr
    assert done.stderr == ""
    assert re.search(r"<key>StartInterval</key>\s*<integer>300</integer>", done.stdout)


def test_schedule_describe_shows_timer(tmp_path: Path) -> None:
    text = describe_agent(load_config(_write(tmp_path, _with(_SCHEDULE))))
    assert "every 5m" in text


def test_goal_and_schedule_refused(tmp_path: Path) -> None:
    with pytest.raises(BundleInvalid) as exc_info:
        load_bundle(_write(tmp_path, _with(_GOAL + _SCHEDULE)))
    assert "`goal`" in str(exc_info.value) and "`schedule`" in str(exc_info.value)


@pytest.mark.parametrize(
    "block", ["schedule:\n  every: 5m\n  cron: x\n", "schedule: {}\n", "schedule:\n  every: soon\n"],
    ids=["unknown_key", "no_every", "bad_duration"],
)
def test_schedule_malformed_refused(tmp_path: Path, block: str) -> None:
    with pytest.raises(BundleInvalid):
        load_bundle(_write(tmp_path, _with(block)))


async def test_scheduled_cycle_notifies_once(tmp_path: Path) -> None:
    """Under a schedule a cycle pulls its adapter and fires a notification without the model; a second
    cycle inside the cooldown does not fire again."""
    text = _with(_SCHEDULE) + (
        "measures:\n  seen:\n    aggregation: count\n    window: 1d\n    default: 0\n"
        "notifications:\n  got_one:\n    when: \"m.seen >= 1\"\n    cooldown: 1h\n"
    )
    bundle = load_bundle(_write(tmp_path, text))
    storage, registry, executor = wire(tmp_path, bundle)
    tap = _FixtureAdapter([Envelope(id="tap-1", source="fixture", type="x", timestamp=_NOW, ingested_at=_NOW)])
    try:
        first = await run_cycle(
            bundle, storage, registry, executor, actor=_ACTOR, transport=_NoModel(), adapters=[tap], now=_NOW
        )
        second = await run_cycle(
            bundle, storage, registry, executor, actor=_ACTOR, transport=_NoModel(), adapters=[tap],
            now=_NOW + timedelta(minutes=5),
        )
        ids = {r["id"] for r in storage.query_observations(select=["id"], limit=10).rows}
    finally:
        storage.close()
    assert ids == {"tap-1"}
    assert first.reasoned is False and second.reasoned is False
    assert [n.rule for n in first.notifications] == ["got_one"]
    assert second.notifications == []

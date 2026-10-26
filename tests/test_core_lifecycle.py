"""The terminal-objective lifecycle (DESIGN.md §5): met after a window, expired past a pinned
deadline, served when nothing is active, re-armed only by a new bundle revision. Every test
drives `run_cycle` over a real SQLite store with a pinned `now`; the only fake is the model,
and a test that must never reach it hands in a transport that fails the test if asked.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from loom.contracts import (
    Aggregation, MeasureSpec, Objective, ObjectiveSpec, OnConflict, Principal, PrincipalKind,
)
from loom.core import run_cycle
from loom.core.lifecycle import is_served, resolve_objective
from loom.inference import ChatTransport, Completion
from loom.storage import ObjectiveLifecycle, ObjectiveStatus, StatusRecord, TerminalState

from .children_support import QUIET
from .support import envelope, make_bundle, wire
from .test_core_loop import _ScriptedTransport
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

ACTOR = Principal(id="test", kind=PrincipalKind.service)
T0 = datetime(2026, 3, 1, 9, 0, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)
MEASURES = {"open_lines": MeasureSpec(aggregation=Aggregation.latest, field="fields.open")}


class _Quiet(ChatTransport):
    """A model with nothing to propose, however often it is asked."""

    async def complete(self, messages, *, temperature=None, max_tokens=None) -> Completion:
        return Completion(text=json.dumps(QUIET))


def _bundle(directive: str = "v1", extra: dict | None = None, **terminal):
    objectives = {"done": Objective(condition="m.open_lines == 0", terminal=True, **terminal), **(extra or {})}
    return make_bundle(
        "lifecycle", directive=directive, measures=MEASURES,
        goal=ObjectiveSpec(objectives=objectives, evaluate_every="1h"),
    )


class Rig:
    def __init__(self, tmp_path, bundle):
        self.bundle = bundle
        self.storage, self.registry, self.executor = wire(tmp_path, bundle)

    async def cycle(self, at: datetime, open_lines: int, transport=None, bundle=None):
        self.storage.write_envelope(
            envelope(f"s-{at.isoformat()}", ts=at, type="state", fields={"open": open_lines}), OnConflict.update
        )
        return await run_cycle(
            bundle or self.bundle, self.storage, self.registry, self.executor,
            actor=ACTOR, transport=transport or _Quiet(), now=at,
        )

    def lifecycle(self, label: str = "done") -> ObjectiveLifecycle:
        return self.storage.get_status(label).lifecycle


@pytest.fixture
def rig(tmp_path):
    made = []

    def build(bundle) -> Rig:
        made.append(Rig(tmp_path, bundle))
        return made[-1]

    yield build
    for r in made:
        r.storage.close()


async def test_met_only_after_the_window(rig):
    r = rig(_bundle())
    await r.cycle(T0, 0)
    await r.cycle(T0 + HOUR // 2, 0)
    assert r.lifecycle() is ObjectiveLifecycle.active  # two passes, but not yet an hour apart
    await r.cycle(T0 + HOUR, 0)
    assert r.lifecycle() is ObjectiveLifecycle.met


async def test_one_passing_cycle_is_not_met(rig):
    r = rig(_bundle())
    await r.cycle(T0 + 5 * HOUR, 0)  # the first sight, however late: nothing was held yet
    assert r.lifecycle() is ObjectiveLifecycle.active
    await r.cycle(T0 + 9 * HOUR, 0)  # held across far more than a window
    assert r.lifecycle() is ObjectiveLifecycle.met


async def test_flapping_never_meets(rig):
    r = rig(_bundle())
    await r.cycle(T0, 0)
    await r.cycle(T0 + HOUR // 2, 1)  # unmet inside the window restarts the run
    await r.cycle(T0 + HOUR, 0)
    assert r.lifecycle() is ObjectiveLifecycle.active
    assert r.storage.get_status("done").terminal.streak_count == 1
    await r.cycle(T0 + 2 * HOUR, 0)
    assert r.lifecycle() is ObjectiveLifecycle.met


async def test_expired_past_the_deadline_unmet(rig):
    r = rig(_bundle(deadline="2h"))
    await r.cycle(T0, 1)
    await r.cycle(T0 + HOUR, 1)
    assert r.lifecycle() is ObjectiveLifecycle.active
    result = await r.cycle(T0 + 3 * HOUR, 1)
    row = r.storage.get_status("done")
    assert row.lifecycle is ObjectiveLifecycle.expired
    assert row.status is ObjectiveStatus.failed  # a reported failure, not a silent retire
    assert result.status.objectives[0].lifecycle == "expired"


async def test_passing_at_the_deadline_finishes(rig):
    r = rig(_bundle(deadline="2h"))
    await r.cycle(T0, 1)  # activates: the deadline is T0 + 2h
    await r.cycle(T0 + HOUR + HOUR // 2, 0)
    await r.cycle(T0 + 2 * HOUR + HOUR // 2, 0)  # past the deadline, passing, one hour held
    assert r.storage.get_status("done").terminal.deadline_at == T0 + 2 * HOUR
    assert r.lifecycle() is ObjectiveLifecycle.met


async def test_a_passing_cycle_never_expires(rig):
    r = rig(_bundle(deadline="2h"))
    await r.cycle(T0, 1)
    await r.cycle(T0 + 2 * HOUR + HOUR // 2, 0)  # past the deadline, but passing: a run just begun is not over
    row = r.storage.get_status("done")
    assert r.lifecycle() is ObjectiveLifecycle.active and row.terminal.streak_count == 1
    await r.cycle(T0 + 3 * HOUR + HOUR // 2, 0)
    assert r.lifecycle() is ObjectiveLifecycle.met  # and it finishes once held for the window


async def test_the_deadline_itself_expires(rig):
    r = rig(_bundle(deadline="2h"))
    await r.cycle(T0, 1)
    await r.cycle(T0 + 2 * HOUR - timedelta(seconds=1), 1)
    assert r.lifecycle() is ObjectiveLifecycle.active
    await r.cycle(T0 + 2 * HOUR, 1)  # the deadline itself: time is up, not "after" it
    assert r.lifecycle() is ObjectiveLifecycle.expired


async def test_a_longer_deadline_keeps_the_pin(rig):
    r = rig(_bundle(deadline="2h"))
    await r.cycle(T0, 1)
    await r.cycle(T0 + HOUR, 1, bundle=_bundle("v2", deadline="10h"))  # the same condition, a longer deadline
    assert r.storage.get_status("done").terminal.deadline_at == T0 + 2 * HOUR
    await r.cycle(T0 + 3 * HOUR, 1, bundle=_bundle("v2", deadline="10h"))
    assert r.lifecycle() is ObjectiveLifecycle.expired  # editing the bundle is no way to dodge an expiry


def test_a_late_deadline_is_pinned_once():
    first = resolve_objective(
        "g", Objective(condition="m.a == 0", terminal=True), ObjectiveStatus.failed, None,
        now=T0, revision="r1", window=HOUR,
    )
    assert first.terminal.deadline_at is None
    declared = resolve_objective(
        "g", Objective(condition="m.a == 0", terminal=True, deadline="2h"), ObjectiveStatus.failed, first,
        now=T0 + HOUR, revision="r2", window=HOUR,
    )
    assert declared.terminal.deadline_at == T0 + 2 * HOUR  # from its activation, resolved the first time it is declared
    longer = resolve_objective(
        "g", Objective(condition="m.a == 0", terminal=True, deadline="9h"), ObjectiveStatus.failed, declared,
        now=T0 + HOUR + HOUR // 2, revision="r3", window=HOUR,
    )
    assert longer.terminal.deadline_at == T0 + 2 * HOUR


def test_no_data_restarts_the_streak():
    held = StatusRecord(
        objective="g", status=ObjectiveStatus.passed, evaluated_at=T0, activated_at=T0,
        terminal=TerminalState(condition="m.a == 0", streak_since=T0, streak_count=1),
    )
    objective = Objective(condition="m.a == 0", terminal=True)
    blind = resolve_objective(
        "g", objective, ObjectiveStatus.no_data, held, now=T0 + HOUR // 2, revision="r", window=HOUR
    )
    assert blind.terminal.streak_since is None and blind.terminal.streak_count == 0  # unknown is not held
    after = resolve_objective(
        "g", objective, ObjectiveStatus.passed, blind, now=T0 + HOUR, revision="r", window=HOUR
    )
    assert after.lifecycle is ObjectiveLifecycle.active  # an hour since the first pass, but not an hour held
    assert after.terminal.streak_since == T0 + HOUR


async def test_a_rearm_starts_a_fresh_streak(rig):
    r = rig(_bundle())
    await r.cycle(T0, 0)
    await r.cycle(T0 + HOUR, 0)
    assert r.lifecycle() is ObjectiveLifecycle.met

    await r.cycle(T0 + 2 * HOUR, 0, bundle=_bundle("v2"))  # re-armed, and the measure still passes

    row = r.storage.get_status("done")
    assert row.lifecycle is ObjectiveLifecycle.active  # the old run is not this one
    assert (row.terminal.streak_since, row.terminal.streak_count) == (T0 + 2 * HOUR, 1)
    await r.cycle(T0 + 3 * HOUR, 0, bundle=_bundle("v2"))
    assert r.lifecycle() is ObjectiveLifecycle.met


async def test_the_deadline_is_pinned(rig):
    r = rig(_bundle(deadline="2h"))
    await r.cycle(T0, 1)
    pinned = r.storage.get_status("done").terminal.deadline_at
    assert pinned == T0 + 2 * HOUR

    # An unrelated revision (the directive) must not reset the clock.
    await r.cycle(T0 + HOUR, 1, bundle=_bundle("v2", deadline="2h"))
    assert r.storage.get_status("done").terminal.deadline_at == pinned

    # A different condition is a new goal: a new activation, a new clock.
    other = make_bundle(
        "lifecycle", measures=MEASURES,
        goal=ObjectiveSpec(
            objectives={"done": Objective(condition="m.open_lines <= 0", terminal=True, deadline="2h")},
            evaluate_every="1h",
        ),
    )
    await r.cycle(T0 + HOUR + HOUR // 2, 1, bundle=other)
    assert r.storage.get_status("done").terminal.deadline_at == T0 + HOUR + HOUR // 2 + 2 * HOUR


async def test_met_and_expired_serve(rig):
    bundle = _bundle(
        extra={"early": Objective(condition="m.open_lines <= 0", terminal=True, deadline="1h")},
    )
    # `early` expires unmet at +2h, but `done` (no deadline) stays active until it holds.
    r = rig(bundle)
    await r.cycle(T0, 1)
    await r.cycle(T0 + 2 * HOUR, 1)
    assert r.lifecycle("early") is ObjectiveLifecycle.expired and r.lifecycle("done") is ObjectiveLifecycle.active

    await r.cycle(T0 + 3 * HOUR, 0)
    result = await r.cycle(T0 + 4 * HOUR, 0)
    assert r.lifecycle("done") is ObjectiveLifecycle.met and r.lifecycle("early") is ObjectiveLifecycle.expired
    assert result.served and not result.reasoned
    assert is_served(r.storage.list_status())


async def test_a_served_agent_reasons_no_more(rig):
    r = rig(_bundle())
    await r.cycle(T0, 0)
    await r.cycle(T0 + HOUR, 0)
    assert r.lifecycle() is ObjectiveLifecycle.met
    for n in range(2, 5):  # the measure drifts away: the objective is retired, nothing reasons
        result = await r.cycle(T0 + n * HOUR, 7)
        assert result.served and not result.reasoned
    row = r.storage.get_status("done")
    assert row.lifecycle is ObjectiveLifecycle.met and row.status is ObjectiveStatus.failed


async def test_met_does_not_rearm_alone(rig):
    r = rig(_bundle())
    await r.cycle(T0, 0)
    await r.cycle(T0 + HOUR, 0)
    for n in range(2, 6):
        await r.cycle(T0 + n * HOUR, 3)
    assert r.lifecycle() is ObjectiveLifecycle.met


async def test_a_new_revision_rearms(rig):
    r = rig(_bundle())
    await r.cycle(T0, 0)
    await r.cycle(T0 + HOUR, 0)
    activated = r.storage.get_status("done").activated_at
    assert r.lifecycle() is ObjectiveLifecycle.met

    transport = _ScriptedTransport([json.dumps(QUIET)])
    result = await r.cycle(T0 + 2 * HOUR, 3, bundle=_bundle("v2"), transport=transport)

    assert r.lifecycle() is ObjectiveLifecycle.active and not result.served
    assert result.reasoned and len(transport.calls) == 1  # unmet and active again: the agent works
    assert r.storage.get_status("done").activated_at == activated  # the same goal, not a new one


async def test_retired_is_not_in_the_prompt(rig):
    bundle = _bundle(extra={"steady": "m.open_lines < 5"})
    r = rig(bundle)
    await r.cycle(T0, 0)
    await r.cycle(T0 + HOUR, 0)
    assert r.lifecycle() is ObjectiveLifecycle.met
    transport = _ScriptedTransport([json.dumps(QUIET)])

    result = await r.cycle(T0 + 2 * HOUR, 9, transport=transport)  # `steady` fails; `done` is retired

    assert result.reasoned and not result.served
    prompt = "\n".join(m.content for m in transport.calls[0])
    assert "steady" in prompt and "done" not in prompt


async def test_an_invariant_keeps_it_running(rig):
    r = rig(_bundle(extra={"steady": "m.open_lines < 5"}))
    await r.cycle(T0, 0)
    result = await r.cycle(T0 + HOUR, 0)
    assert r.lifecycle() is ObjectiveLifecycle.met
    assert not result.served and not is_served(r.storage.list_status())


def test_a_new_condition_reactivates():
    old = StatusRecord(
        objective="g", status=ObjectiveStatus.passed, lifecycle=ObjectiveLifecycle.met, evaluated_at=T0,
        activated_at=T0, terminal=TerminalState(condition="m.a == 0", streak_count=5, resolved_revision="r1"),
    )
    edited = resolve_objective(
        "g", Objective(condition="m.b == 0", terminal=True), ObjectiveStatus.failed, old,
        now=T0 + HOUR, revision="r2", window=HOUR,
    )
    assert edited.lifecycle is ObjectiveLifecycle.active and edited.activated_at == T0 + HOUR
    assert edited.terminal.streak_count == 0 and edited.terminal.resolved_revision is None


def test_an_invariant_never_resolves():
    row = resolve_objective(
        "g", Objective(condition="m.a == 0"), ObjectiveStatus.passed, None, now=T0, revision="r", window=HOUR
    )
    again = resolve_objective(
        "g", Objective(condition="m.a == 0"), ObjectiveStatus.passed, row, now=T0 + 99 * HOUR, revision="r", window=HOUR
    )
    assert again.lifecycle is ObjectiveLifecycle.active and again.terminal is None

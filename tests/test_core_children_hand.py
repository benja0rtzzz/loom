"""Handing a task to a live child (`hand_to_child`, the engine's second child handler; DESIGN.md §5).

The dev loop's bounce hands findings to the worker that is still up: one engine handler beside
`spawn_child`, bound by the same `SupervisedRegistry`, which reaches a child by the tag its spawn
named and starts a cycle there. Real stores and the real child app (the in-process runner), a model
endpoint with canned replies; liveness in the refusal cases is a runner double that starts nothing.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from loom.audit import LedgerOutcome
from loom.core.children import ChildBusy, ChildNotDeclared, ChildNotLive, ChildRefused, SupervisedRegistry
from loom.core.runner import InProcessRunner
from loom.safety.registry import Registry
from loom.tools.children import ChildrenUnwired, hand_to_child, spawn_child

from .children_support import QUIET, child_bundle, children_settled, model_app, serving, spawn_capability  # noqa: F401  (a fixture)
from .test_core_children import Rig, rig  # noqa: F401  (the fixture is this file's too)
from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .one_certificate import one_certificate  # noqa: F401  (a fixture)

pytestmark = pytest.mark.usefixtures("children_settled")  # every child these tests start is gone, with its work, when each ends
KEEPER = {"keeper": {"bundle": "worker.json", "persistence": "persistent", "on_parent_exit": "detach"}}


def hand_capability(**over):
    cap = {
        "method": "bounce", "risk": "mutating", "approval": "auto",
        "params_schema": {
            "type": "object",
            "properties": {"child": {"type": "string"}, "tag": {"type": "string"}, "task": {"type": "array", "items": {"type": "object"}}},
            "required": ["child", "tag", "task"], "additionalProperties": False,
        },
        "handler": "loom.tools.children:hand_to_child",
    }
    cap.update(over)
    return cap


def parent_with_hand(**over):
    return {"capabilities": [spawn_capability(), hand_capability()], "agents": {"max_children": 3, "children": KEEPER}, **over}


def bounce_reply(tag: str, task: list) -> str:
    return json.dumps({
        "proposals": [{"method": "bounce", "params": {"child": "keeper", "tag": tag, "task": task}, "rationale": "r"}],
        "output": {"recommendation": "bounce", "rationale": "r"},
    })


async def child_tasks(r: Rig, instance: str) -> list[dict]:
    row = next(row for row in r.open_rows() if row.instance == instance)
    async with r.runner.client(row.handle, "http://127.0.0.1", r.supervisor._child_token(instance)) as child:
        return (await child.get("/observations", params={"select": ["type", "fields.job"], "limit": 50})).json()["rows"]


async def test_a_hand_reaches_the_same_live_child(rig):  # noqa: F811
    calls: list = []
    with serving(model_app([QUIET], calls)) as model_url:
        r = rig(KEEPER, child_files={"worker.json": child_bundle(model_url)}, runner=InProcessRunner(), parent_over=parent_with_hand())
        started = await r.supervisor.request_spawn("keeper", task=[{"job": "first"}], tag="unit-a")
        try:
            handed = await r.supervisor.request_hand("keeper", "unit-a", [{"job": "bounce"}])

            assert handed["instance"] == started["instance"]  # the one child, not a second
            assert handed["task"] == {"stored": 1} and handed["cycle"]["finished"] is True and handed["cycle"]["error"] is None
            assert handed["cycle"]["key"] != started["cycle"]["key"]  # a resent key would have started nothing
            assert len(calls) == 2  # a cycle for the spawn, and one for the hand: it reasoned again over both
            assert sorted(row["fields.job"] for row in await child_tasks(r, started["instance"])) == ["bounce", "first"]
            assert len(r.open_rows()) == 1
        finally:
            await r.supervisor.reap(started["instance"])


async def test_a_model_proposal_hands_a_task(rig):  # noqa: F811
    with serving(model_app([QUIET])) as model_url:
        r = rig(KEEPER, child_files={"worker.json": child_bundle(model_url)}, runner=InProcessRunner(), parent_over=parent_with_hand())
        started = await r.supervisor.request_spawn("keeper", task=[{"job": "first"}], tag="unit-a")
        try:
            result = await r.cycle(reply=bounce_reply("unit-a", [{"job": "again"}]))

            [execution] = result.executions
            assert execution.outcome is LedgerOutcome.success and execution.result["instance"] == started["instance"]
            assert [row["fields.job"] for row in await child_tasks(r, started["instance"])].count("again") == 1
        finally:
            await r.supervisor.reap(started["instance"])


def test_it_binds_only_in_the_supervised_one(rig):  # noqa: F811
    r = rig(KEEPER, parent_over=parent_with_hand())
    plain = Registry(r.bundle)
    assert plain.handler("bounce") is hand_to_child and plain.handler("spawn_worker") is spawn_child
    with pytest.raises(ChildrenUnwired, match="supervised registry"):
        hand_to_child("keeper", "unit-a", [{"job": "x"}])
    bound = SupervisedRegistry(r.bundle, r.supervisor)
    assert bound.handler("bounce") == r.supervisor.request_hand
    assert bound.handler("spawn_worker") == r.supervisor.request_spawn


async def test_a_plain_registry_cannot_run_it(rig):  # noqa: F811
    from loom.safety.executor import Executor

    r = rig(KEEPER, parent_over=parent_with_hand())
    plain = Registry(r.bundle)
    result = await r.cycle(reply=bounce_reply("unit-a", [{"job": "x"}]))  # the supervised one reaches the gate: nothing is live
    assert result.executions[0].outcome is LedgerOutcome.handler_error
    r.executor = Executor(plain, r.storage)
    r.registry = plain
    again = await r.cycle(reply=bounce_reply("unit-a", [{"job": "x"}]))
    assert "supervised registry" in again.executions[0].errors[0]


async def test_an_untagged_child_is_refused(rig):  # noqa: F811
    r = rig(KEEPER, parent_over=parent_with_hand())
    spawned = await r.supervisor.spawn("keeper")  # no tag: its folder is named by its instance
    for tag in (spawned.instance, "", "../keeper/" + spawned.instance, "no-such-tag"):
        with pytest.raises(ChildNotLive, match="is tagged"):
            await r.supervisor.request_hand("keeper", tag, [{"job": "x"}])
    tagged = await r.supervisor.spawn("keeper", tag="unit-a")
    assert r.runner.running and (await r.runner.alive(tagged.handle))
    with pytest.raises(ChildNotLive, match="is tagged"):
        await r.supervisor.request_hand("keeper", "unit-b", [{"job": "x"}])  # a tag nobody holds


async def test_a_dead_child_is_refused(rig):  # noqa: F811
    r = rig(KEEPER, parent_over=parent_with_hand())
    await r.supervisor.spawn("keeper", tag="unit-a")
    r.runner.running.clear()  # it ended on its own; its lineage row is still open
    assert len(r.open_rows()) == 1
    with pytest.raises(ChildNotLive, match="no longer running"):
        await r.supervisor.request_hand("keeper", "unit-a", [{"job": "x"}])
    reaped = await r.supervisor.spawn("keeper", tag="unit-a")  # the next spawn closes the dead row and takes its place
    await r.supervisor.reap(reaped.instance)
    with pytest.raises(ChildNotLive, match="is tagged"):
        await r.supervisor.request_hand("keeper", "unit-a", [{"job": "x"}])  # and a reaped child is no child


async def test_an_undeclared_child_is_refused(rig):  # noqa: F811
    r = rig(KEEPER, parent_over=parent_with_hand())
    with pytest.raises(ChildNotDeclared, match="no child 'ghost'"):
        await r.supervisor.request_hand("ghost", "unit-a", [{"job": "x"}])


async def test_a_refused_task_fails_the_hand(rig):  # noqa: F811
    with serving(model_app([QUIET])) as model_url:
        r = rig(KEEPER, child_files={"worker.json": child_bundle(model_url)}, runner=InProcessRunner(), parent_over=parent_with_hand())
        started = await r.supervisor.request_spawn("keeper", task=[{"job": "first"}], tag="unit-a")
        try:
            with pytest.raises(ChildRefused, match=r"refused 1 of 1 task record\(s\)"):
                await r.supervisor.request_hand("keeper", "unit-a", ["not a record"])  # the parent must not believe it was heard
        finally:
            await r.supervisor.reap(started["instance"])


async def test_a_busy_child_is_not_handed_to(rig):  # noqa: F811
    """The child is mid-cycle (its store is held), so the cycle a hand asks for starts nothing: the task is stored there, but the parent
    is told the child is busy, never that it is on the task. Once the child is idle a hand works again."""
    calls: list = []
    with serving(model_app([QUIET], calls, delay=1.0)) as model_url:
        r = rig(KEEPER, child_files={"worker.json": child_bundle(model_url)}, runner=InProcessRunner(), parent_over=parent_with_hand())
        spawned = await r.supervisor.spawn("keeper", tag="unit-a")
        try:
            await r.supervisor.hand_task(spawned.instance, "inbox", [{"job": "first"}])
            first = asyncio.ensure_future(r.supervisor.start_cycle(spawned.instance, "k1", wait=30))
            for _ in range(400):  # the child's first cycle is reasoning, so it holds the child's store
                if calls:
                    break
                await asyncio.sleep(0.05)
            assert calls

            with pytest.raises(ChildBusy, match="busy with another cycle.*no cycle started"):
                await r.supervisor.request_hand("keeper", "unit-a", [{"job": "second"}])
            assert (await first)["finished"] is True

            handed = await r.supervisor.request_hand("keeper", "unit-a", [{"job": "third"}])  # idle now
            assert handed["cycle"]["finished"] is True
            assert sorted(row["fields.job"] for row in await child_tasks(r, spawned.instance)) == ["first", "second", "third"]
        finally:
            await r.supervisor.reap(spawned.instance)

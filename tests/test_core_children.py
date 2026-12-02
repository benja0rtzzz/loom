"""A parent's children: what the supervisor allows, composes and reaps (DESIGN.md §5).

The real SQLite store, the real bundle files read from disk, the real executor and `run_cycle`;
only the runner is a double that starts nothing and answers liveness from a set the test holds,
so these tests are about policy (caps, depth, composition, dry-spawn, ttl, parent exit, archive),
and about the in-process runner and the restart of the children it ran. The children as they run by
default are `tests/test_core_children_e2e.py`'s; what only processes prove (a crash, an orphan after
a restart) is in `tests/test_core_runner_e2e.py`.
"""

from __future__ import annotations

import asyncio
import fcntl
import inspect
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path

import pytest

from loom.config import load_bundle
from loom.contracts import ApprovalMode, Bundle, OutputSchema, Principal, PrincipalKind
from loom.contracts.action import ActionProposal
from loom.inference import parse_emission
from loom.core import Supervision, Supervisor, run_cycle
from loom.core.__main__ import _run, build_wiring
from loom.core.children import (
    Boundary, ChildCapReached, ChildNotDeclared, ChildRefused, ChildTagBusy, DepthExceeded, ParentedRegistry, SupervisedRegistry,
)
from loom.core import compose
from loom.core.compose import ChildBundleInvalid, compose_child, dry_spawn
from loom.core import child as child_module
from loom.core.runner import (
    IN_PROCESS, LOCK_NAME, ForeignChild, InProcessRunner, Launch, ProcessRunner, Runner, RunnerError, Started,
)
from loom.safety.executor import Executor
from loom.safety.registry import Registry
from loom.storage import ChildExit, LineageRecord, SqliteStorageBackend, workspace_dir
from loom.audit import AuditEntry, CheckpointStage, LedgerOutcome
from loom.tools.children import Parent, ParentUnreachable

from .children_support import (  # noqa: F401  (a fixture)
    QUIET, child_bundle, children_settled, left_running, model_app, open_store, parent_bundle, push_adapter, serving, write_json,
)

from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .test_core_loop import _ScriptedTransport
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)
from .one_certificate import one_certificate  # noqa: F401  (a fixture)

pytestmark = pytest.mark.usefixtures("children_settled")  # every child these tests start is gone, with its work, when each ends
ACTOR = Principal(id="test", kind=PrincipalKind.service)
T0 = datetime(2026, 3, 1, 9, 0, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)


class RecordingRunner(Runner):
    """Starts nothing: records each `Launch`, and says a child lives while the test says so."""

    def __init__(self) -> None:
        self.launches: list[Launch] = []
        self.running: set[str] = set()
        self.stopped: list[str] = []

    async def start(self, launch, *, workdir):
        handle = json.dumps({"n": len(self.launches)})
        self.launches.append(launch)
        self.running.add(handle)
        return Started(handle=handle, api="http://127.0.0.1")

    async def alive(self, handle):
        return handle in self.running

    async def stop(self, handle):
        self.running.discard(handle)
        self.stopped.append(handle)
        return 0

    def client(self, handle, api, token):
        raise NotImplementedError("a recording runner has no Agent API")


def spawn_reply(child: str = "worker") -> str:
    return json.dumps({
        "proposals": [{"method": "spawn_worker", "params": {"child": child}, "rationale": "r"}],
        "output": {"recommendation": "spawn", "rationale": "r"},
    })


def worker(**over):
    """The default worker plus a `wipe` capability, and a condition on `report` to compose with."""
    data = child_bundle(None, **over)
    data["capabilities"] = [
        {**data["capabilities"][0], "condition": "m.tasks < 10"},
        {"method": "wipe", "risk": "mutating", "approval": "human", "handler": "loom.tools.children:report_to_parent",
         "params_schema": {"type": "object", "properties": {"records": {"type": "array"}}, "required": ["records"]}},
    ]
    return data


class Rig:
    def __init__(self, tmp_path, children, *, runner=None, child_files=None, parent_over=None, supervision=None, clock=None):
        self.conf = tmp_path / "conf"
        (tmp_path / "store").mkdir(exist_ok=True)
        for name, data in (child_files if child_files is not None else {"worker.json": worker()}).items():
            write_json(self.conf / name, data)
        data = parent_bundle(tmp_path / "store", children, **(parent_over or {}))
        write_json(self.conf / "boss.json", data)
        self.bundle = Bundle.model_validate(data)
        self.storage = open_store(self.bundle)
        self.runner = runner if runner is not None else RecordingRunner()
        self.clock = clock if clock is not None else (lambda: T0)
        self.supervisor = Supervisor(
            self.bundle, self.storage, supervision or Supervision(base_dir=self.conf, runner=self.runner), clock=self.clock
        )
        self.registry = SupervisedRegistry(self.bundle, self.supervisor)
        self.executor = Executor(
            self.registry, self.storage, audit=self.bundle.audit, workspace_for=partial(workspace_dir, self.bundle)
        )

    async def cycle(self, at: datetime = T0, reply: str | None = None):
        return await run_cycle(
            self.bundle, self.storage, self.registry, self.executor, actor=ACTOR,
            transport=_ScriptedTransport([reply if reply is not None else spawn_reply()]), now=at, supervisor=self.supervisor,
        )

    def open_rows(self):
        return self.storage.query_lineage(open_only=True)


@pytest.fixture
def rig(tmp_path):
    made = []

    def build(children=None, **kw) -> Rig:
        made.append(Rig(tmp_path, children if children is not None else {"worker": {"bundle": "worker.json"}}, **kw))
        return made[-1]

    yield build
    for r in made:
        r.storage.close()


# --- rule 1: declared children, the width cap, the depth cap ---------------------------


async def test_only_declared_children_spawn(rig):
    r = rig()
    with pytest.raises(ChildNotDeclared, match="no child 'ghost'"):
        await r.supervisor.spawn("ghost")
    assert r.runner.launches == []


async def test_a_stranger_request_fails(rig):
    r = rig()
    result = await r.cycle(reply=spawn_reply("ghost"))  # the model asks; the same restriction holds
    [execution] = result.executions
    assert execution.outcome is LedgerOutcome.handler_error and "no child 'ghost'" in execution.errors[0]
    assert r.runner.launches == []


async def test_max_children_bounds_live_children(rig):
    r = rig(parent_over={"agents": {"max_children": 1, "children": {"worker": {"bundle": "worker.json"}}}})
    await r.supervisor.spawn("worker")
    with pytest.raises(ChildCapReached, match="1 of 1 children are live"):
        await r.supervisor.spawn("worker")
    assert len(r.runner.launches) == 1  # the refused one never started
    await r.supervisor.reap(r.open_rows()[0].instance)
    await r.supervisor.spawn("worker")  # a place frees when a child is reaped


async def test_max_children_is_the_declared_cap(rig):
    r = rig(parent_over={"agents": {"max_children": 3, "children": {"worker": {"bundle": "worker.json"}}}})
    for _ in range(3):
        await r.supervisor.spawn("worker")
    with pytest.raises(ChildCapReached, match="3 of 3 children are live"):
        await r.supervisor.spawn("worker")
    assert len(r.runner.launches) == 3


async def test_a_cap_over_a_capability_request(rig):
    r = rig({"worker": {"bundle": "worker.json", "on_parent_exit": "detach"}})
    first = await r.cycle()
    second = await r.cycle(T0 + HOUR)
    assert first.executions[0].outcome is LedgerOutcome.success
    assert second.executions[0].outcome is LedgerOutcome.handler_error
    assert "children are live" in second.executions[0].errors[0]


async def test_a_dead_child_stops_counting(rig):
    r = rig()
    first = await r.supervisor.spawn("worker")
    r.runner.running.clear()  # it ended on its own; its row is still open
    assert len(r.open_rows()) == 1
    await r.supervisor.spawn("worker")  # liveness is the runner's, never the table's
    assert r.storage.get_lineage(first.instance).exit_state is ChildExit.exited
    assert [row.instance for row in r.open_rows()] != [first.instance]


def _lineage_files(tmp_path):
    chain = {
        "worker.json": worker(agents={"max_depth": 5, "children": {"helper": {"bundle": "helper.json"}}}),
        "helper.json": worker(name="helper", agents={"max_depth": 5, "children": {"leaf": {"bundle": "leaf.json"}}}),
        "leaf.json": worker(name="leaf"),
    }
    return chain


async def test_depth_min_composes_down_the_lineage(rig, tmp_path):
    root = rig(
        parent_over={"agents": {"max_depth": 2, "children": {"worker": {"bundle": "worker.json"}}}},
        child_files=_lineage_files(tmp_path),
    )
    assert root.supervisor.remaining == 2
    await root.supervisor.spawn("worker")
    assert root.runner.launches[0].depth_remaining == 1  # min(2 - 1, the worker's own 5)

    # The worker's own supervisor: handed 1, its own max_depth 5 does not widen it.
    worker_bundle = Bundle.model_validate(root.runner.launches[0].bundle)
    runner = RecordingRunner()
    store = SqliteStorageBackend(worker_bundle.model_copy(update={"storage": worker_bundle.storage.model_copy(update={"options": {"path": str(tmp_path / "w.sqlite3")}})}))
    middle = Supervisor(worker_bundle, store, Supervision(base_dir=root.conf, handed_depth=1, runner=runner), clock=lambda: T0)
    assert middle.remaining == 1
    await middle.spawn("helper")
    assert runner.launches[0].depth_remaining == 0

    # The helper is handed 0: it may spawn nothing, whatever it declares.
    helper_bundle = Bundle.model_validate(runner.launches[0].bundle)
    helper = Supervisor(
        helper_bundle, store, Supervision(base_dir=root.conf, handed_depth=0, runner=runner), clock=lambda: T0
    )
    with pytest.raises(DepthExceeded):
        await helper.spawn("leaf")
    store.close()


async def test_a_childs_own_smaller_depth_wins(rig):
    r = rig(child_files={"worker.json": worker(agents={"max_depth": 1})})
    inner = Supervisor(
        Bundle.model_validate(json.loads((r.conf / "worker.json").read_text())), r.storage,
        Supervision(base_dir=r.conf, handed_depth=9, runner=RecordingRunner()),
    )
    assert inner.remaining == 1  # min(handed 9, own 1)


# --- rule 5: the registry is composed once, at spawn --------------------------------------


async def test_the_registry_is_composed(rig):
    r = rig({"worker": {
        "bundle": "worker.json", "deny": ["wipe"], "approval": {"report": "human"},
        "extra_condition": "m.tasks < 5", "instructions": ["be brief"],
    }})
    await r.supervisor.spawn("worker")
    spawned = Bundle.model_validate(r.runner.launches[0].bundle)
    own = Bundle.model_validate(json.loads((r.conf / "worker.json").read_text()))

    assert [c.method for c in spawned.capabilities] == ["report"]  # the denied method is absent
    assert spawned.capabilities[0].approval is ApprovalMode.human  # raised from auto
    assert spawned.capabilities[0].condition == "(m.tasks < 10) && (m.tasks < 5)"  # AND, never replaced
    assert spawned.behavior.principles == [*own.behavior.principles, "be brief"]
    assert spawned.revision != own.revision
    assert spawned.storage.options["path"].endswith("worker.sqlite3")  # its own store, placed by the parent
    assert [c.method for c in own.capabilities] == ["report", "wipe"]  # the file is untouched


async def test_a_floor_is_never_loosened(rig):
    r = rig({"worker": {"bundle": "worker.json", "approval": {"wipe": "parent", "report": "deny"}}})
    await r.supervisor.spawn("worker")
    spawned = {c.method: c for c in Bundle.model_validate(r.runner.launches[0].bundle).capabilities}
    assert spawned["wipe"].approval is ApprovalMode.human  # `parent` would loosen the child's own `human`
    assert spawned["report"].approval is ApprovalMode.deny


async def test_a_parent_floor_raises_auto(rig):
    r = rig({"worker": {"bundle": "worker.json", "approval": {"report": "parent", "wipe": "human"}}})
    await r.supervisor.spawn("worker")
    spawned = {c.method: c for c in Bundle.model_validate(r.runner.launches[0].bundle).capabilities}
    assert spawned["report"].approval is ApprovalMode.parent  # raised from the child's own `auto`, and not to `human`
    assert spawned["wipe"].approval is ApprovalMode.human


async def test_extra_condition_when_none_own(rig):
    r = rig({"worker": {"bundle": "worker.json", "extra_condition": "m.tasks < 5"}})
    await r.supervisor.spawn("worker")
    spawned = {c.method: c for c in Bundle.model_validate(r.runner.launches[0].bundle).capabilities}
    assert spawned["wipe"].condition == "m.tasks < 5"


# --- rule 7: a child is dry-spawned when the parent loads ---------------------------------

_BAD_CHILDREN = [
    ("missing_file", {"bundle": "nowhere.json"}, None, "does not load"),
    ("outside_the_folder", {"bundle": "../worker.json"}, None, "leaves the folder"),
    ("absolute_path", {"bundle": "/etc/hosts"}, None, "leaves the folder"),
    ("pin_mismatch", {"bundle": "worker.json", "revision": "0123456789abcdef"}, None, "pinned to revision"),
    ("deny_unknown_method", {"bundle": "worker.json", "deny": ["nuke"]}, None, "restricts capabilities ['nuke']"),
    ("approval_unknown_method", {"bundle": "worker.json", "approval": {"nuke": "human"}}, None, "['nuke']"),
    ("extra_condition_unknown_measure", {"bundle": "worker.json", "extra_condition": "m.nope < 1"}, None, "undeclared measures"),
    ("instructions_overflow", {"bundle": "worker.json", "instructions": ["x"] * 25}, {"behavior": {"directive": "d", "principles": ["p"]}}, "not a valid bundle"),
    ("child_not_a_bundle", {"bundle": "worker.json"}, {"schema_version": "v99"}, "does not load"),
]


@pytest.mark.parametrize(
    ("ref", "override", "reason"), [c[1:] for c in _BAD_CHILDREN], ids=[c[0] for c in _BAD_CHILDREN]
)
def test_a_bad_child_refuses_the_parent(rig, tmp_path, ref, override, reason):
    files = {"worker.json": worker(**(override or {}))}
    with pytest.raises(ChildBundleInvalid, match=re.escape(reason)) as refused:
        rig({"worker": ref}, child_files=files)
    assert "'worker'" in str(refused.value)  # it names the child that cannot spawn


def test_the_revision_pin_that_matches_loads(rig):
    pinned = Bundle.model_validate(worker()).revision
    r = rig({"worker": {"bundle": "worker.json", "revision": pinned}})
    assert r.supervisor.remaining == 1


def test_dry_spawn_reaches_grandchildren(rig, tmp_path):
    files = {
        "worker.json": worker(agents={"children": {"helper": {"bundle": "helper.json", "deny": ["nuke"]}}}),
        "helper.json": worker(name="helper"),
    }
    deep = {"agents": {"max_depth": 2, "children": {"worker": {"bundle": "worker.json"}}}}
    with pytest.raises(ChildBundleInvalid, match="helper"):
        rig(parent_over=deep, child_files=files)
    # With one generation only, the worker could never spawn the helper, so its ref is never proved.
    shallow = {"agents": {"max_depth": 1, "children": {"worker": {"bundle": "worker.json"}}}}
    rig(parent_over=shallow, child_files=files)


async def test_a_changed_child_is_refused(rig):
    r = rig({"worker": {"bundle": "worker.json", "revision": Bundle.model_validate(worker()).revision}})
    write_json(r.conf / "worker.json", worker(behavior={"directive": "edited since the parent loaded"}))
    with pytest.raises(ChildBundleInvalid, match="pinned to revision"):
        await r.supervisor.spawn("worker")  # composed anew at every spawn, never cached from load
    assert r.runner.launches == []


async def test_the_cli_refuses_before_a_store(tmp_path):
    conf = tmp_path / "conf"
    write_json(conf / "worker.json", worker())
    data = parent_bundle(tmp_path / "store", {"worker": {"bundle": "worker.json", "deny": ["nuke"]}})
    write_json(conf / "boss.json", data)
    (tmp_path / "store").mkdir()

    with pytest.raises(ChildBundleInvalid, match=re.escape("restricts capabilities ['nuke']")):
        await _run(str(conf / "boss.json"))  # `load_bundle` is the one call site, so the CLI is refused by it

    assert not (tmp_path / "store" / "boss.sqlite3").exists()


def test_load_bundle_dry_spawns_the_children(rig, tmp_path):
    r = rig()
    assert load_bundle(r.conf / "boss.json").name == "boss"  # a parent whose children can spawn loads
    write_json(r.conf / "boss.json", parent_bundle(
        tmp_path / "store", {"worker": {"bundle": "worker.json", "revision": "0123456789abcdef"}}
    ))
    with pytest.raises(ChildBundleInvalid, match="pinned to revision"):
        load_bundle(r.conf / "boss.json")


def test_a_ring_of_children_loads(tmp_path):
    # Dry-spawn walks the lineage itself and stops at the depth allowed; a child's own load must not
    # dry-spawn its children in turn, or two bundles naming each other would never finish loading.
    write_json(tmp_path / "a.json", child_bundle(None, name="a", agents={
        "max_depth": 3, "children": {"other": {"bundle": "b.json"}}}))
    write_json(tmp_path / "b.json", child_bundle(None, name="b", agents={
        "max_depth": 3, "children": {"other": {"bundle": "a.json"}}}))
    assert load_bundle(tmp_path / "a.json").name == "a"


def test_dry_spawn_walks_each_file_once(tmp_path, monkeypatch):
    # n0 declares two aliases of n1, which declares two of n2, and so on: without memory every
    # path through the tree is walked again (2 + 4 + 8 + 16 + 32 composes), with it each file once.
    for n in range(5):
        write_json(tmp_path / f"n{n}.json", child_bundle(None, name=f"n{n}", agents={
            "max_depth": 6, "children": {"x": {"bundle": f"n{n + 1}.json"}, "y": {"bundle": f"n{n + 1}.json"}}}))
    write_json(tmp_path / "n5.json", child_bundle(None, name="n5"))
    real, composed = compose.compose_child, []

    def spy(alias, ref, base_dir):
        composed.append((alias, ref.bundle))
        return real(alias, ref, base_dir)

    monkeypatch.setattr(compose, "compose_child", spy)
    assert load_bundle(tmp_path / "n0.json").name == "n0"
    assert len(composed) == 10  # two refs at each of five levels, each level's children walked once


def test_a_lineage_too_deep_to_prove_says_so(tmp_path):
    # Two bundles naming each other under a huge max_depth: not a child that fails to load.
    for name, other in (("a", "b"), ("b", "a")):
        write_json(tmp_path / f"{name}.json", child_bundle(None, name=name, agents={
            "max_depth": 5000, "children": {"other": {"bundle": f"{other}.json"}}}))

    with pytest.raises(ChildBundleInvalid) as refused:
        load_bundle(tmp_path / "a.json")

    message = str(refused.value)
    assert f"generation {compose.MAX_LINEAGE_DEPTH + 1}" in message and "agents.max_depth" in message
    assert "does not load" not in message and "recursion" not in message  # and no child is blamed for loading badly


def test_the_deepest_lineage_loads(tmp_path):
    depth = compose.MAX_LINEAGE_DEPTH
    for n in range(depth):
        write_json(tmp_path / f"c{n}.json", child_bundle(None, name=f"c{n}", agents={
            "max_depth": depth, "children": {"next": {"bundle": f"c{n + 1}.json"}}}))
    write_json(tmp_path / f"c{depth}.json", child_bundle(None, name=f"c{depth}"))
    assert load_bundle(tmp_path / "c0.json").name == "c0"  # c0 has `depth` generations below it: the limit itself is fine


def test_wiring_needs_supervision(rig, tmp_path):
    r = rig()
    with pytest.raises(ValueError, match="no `supervision` was given"):
        build_wiring(r.bundle, r.storage)
    wiring = build_wiring(r.bundle, r.storage, supervision=Supervision(base_dir=r.conf, runner=RecordingRunner()))
    assert isinstance(wiring.registry, SupervisedRegistry) and wiring.supervisor is not None


async def test_cycle_refuses_bad_supervisor(rig):
    r = rig()
    kwargs = dict(actor=ACTOR, transport=_ScriptedTransport([json.dumps(QUIET)]), now=T0)
    with pytest.raises(ValueError, match="no `supervisor` was given"):
        await run_cycle(r.bundle, r.storage, r.registry, r.executor, **kwargs)
    plain = Bundle.model_validate(parent_bundle(r.conf.parent / "store", {}, name="plain"))
    with pytest.raises(ValueError, match="declares no agents.children"):
        await run_cycle(plain, r.storage, Registry(plain), r.executor, supervisor=r.supervisor, **kwargs)


# --- rule 6: reaping at boundaries and spawn attempts -----------------------------------------


async def test_ttl_reaps_at_a_boundary(rig):
    r = rig({"worker": {"bundle": "worker.json", "ttl": "2h", "on_parent_exit": "detach"}})
    spawned = await r.supervisor.spawn("worker")

    assert await r.supervisor.reap_boundary(Boundary.start, T0 + HOUR) == []
    assert await r.supervisor.reap_boundary(Boundary.end, T0 + 3 * HOUR) == [spawned.instance]

    row = r.storage.get_lineage(spawned.instance)
    assert row.exit_state is ChildExit.ttl and row.reaped_at == T0 + 3 * HOUR
    assert r.runner.stopped == [spawned.handle]


async def test_ttl_applies_at_a_spawn_attempt_too(rig):
    later = [T0, T0 + 3 * HOUR]
    r = rig(
        {"worker": {"bundle": "worker.json", "ttl": "2h", "on_parent_exit": "detach"}},
        parent_over={"agents": {"max_children": 1, "children": {"worker": {"bundle": "worker.json", "ttl": "2h", "on_parent_exit": "detach"}}}},
        clock=lambda: later[0],
    )
    first = await r.supervisor.spawn("worker")
    later[0] = T0 + 3 * HOUR  # the cap is full, but the first child's time is up
    await r.supervisor.spawn("worker")
    assert r.storage.get_lineage(first.instance).exit_state is ChildExit.ttl


async def test_cycle_end_reaps_or_detaches(rig):
    r = rig(
        {"reaper": {"bundle": "worker.json"}, "keeper": {"bundle": "worker.json", "on_parent_exit": "detach"}},
        parent_over={"agents": {"max_children": 2, "children": {
            "reaper": {"bundle": "worker.json"}, "keeper": {"bundle": "worker.json", "on_parent_exit": "detach"}}}},
    )
    await r.cycle(reply=spawn_reply("reaper"))
    result = await r.cycle(T0 + HOUR, reply=spawn_reply("keeper"))
    assert result.reaped == ()  # the first cycle already took its reaper with it
    rows = {row.alias: row for row in r.storage.query_lineage()}
    assert rows["reaper"].exit_state is ChildExit.parent_exit
    assert rows["keeper"].reaped_at is None  # detached: it outlives the cycle that spawned it
    await r.supervisor.reap_boundary(Boundary.end, T0 + 2 * HOUR)
    assert r.storage.get_lineage(rows["keeper"].instance).reaped_at is None


async def test_start_keeps_a_detached_child(rig):
    r = rig({"worker": {"bundle": "worker.json", "on_parent_exit": "detach", "ttl": "2h"}})
    kept = await r.supervisor.spawn("worker")
    result = await r.cycle(T0 + HOUR, reply=json.dumps(QUIET))  # a later cycle, a restarted parent's included
    assert result.reaped == () and r.storage.get_lineage(kept.instance).reaped_at is None
    assert r.runner.running == {kept.handle}


async def test_a_cycle_reports_what_it_reaped(rig):
    r = rig()
    result = await r.cycle()
    [row] = r.storage.query_lineage()
    assert result.reaped == (row.instance,) and row.exit_state is ChildExit.parent_exit


async def test_a_left_child_is_orphaned(rig):
    r = rig()
    left = await r.supervisor.spawn("worker")  # spawned, and its parent's cycle never reaped it
    result = await r.cycle(T0 + HOUR, reply=json.dumps(QUIET))
    assert result.reaped == (left.instance,)
    assert r.storage.get_lineage(left.instance).exit_state is ChildExit.orphaned


async def test_a_removed_alias_is_not_kept(rig):
    r = rig({"worker": {"bundle": "worker.json", "on_parent_exit": "detach"}})
    left = await r.supervisor.spawn("worker")
    fewer = Bundle.model_validate(parent_bundle(r.conf.parent / "store", {}))
    again = Supervisor(fewer, r.storage, Supervision(base_dir=r.conf, runner=r.runner))
    assert await again.reap_boundary(Boundary.start, T0) == [left.instance]  # its policy is gone: reap


# --- the request is a governed action ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("approval", "spawns", "stage", "outcome"),
    [
        ("auto", 1, CheckpointStage.executed, LedgerOutcome.success),
        ("human", 0, CheckpointStage.validated, LedgerOutcome.pending),
        ("deny", 0, CheckpointStage.failed, LedgerOutcome.rejected),
    ],
)
async def test_a_spawn_request_passes_the_gate(rig, approval, spawns, stage, outcome):
    from .children_support import spawn_capability

    r = rig(parent_over={"capabilities": [spawn_capability(approval=approval)]})

    result = await r.cycle()

    [execution] = result.executions
    assert (execution.checkpoint_stage, execution.outcome) == (stage, outcome)
    assert len(r.storage.query_lineage()) == spawns  # a parked or denied request spawns nothing
    stages = [e.checkpoint_stage for e in r.storage.query_audit(proposal_id=execution.proposal_id)]
    assert stages[0] is CheckpointStage.proposed  # and every request is a ledger row, spawned or not


async def test_a_plain_registry_cannot_spawn(rig):
    r = rig()
    plain = Registry(r.bundle)
    executor = Executor(plain, r.storage, workspace_for=partial(workspace_dir, r.bundle))
    result = await run_cycle(
        r.bundle, r.storage, plain, executor, actor=ACTOR, transport=_ScriptedTransport([spawn_reply()]),
        now=T0, supervisor=r.supervisor,
    )
    [execution] = result.executions
    assert execution.outcome is LedgerOutcome.handler_error and "supervised registry" in execution.errors[0]
    assert r.runner.launches == []


# --- persistence and tags -----------------------------------------------------------------------------


async def test_a_tag_belongs_to_a_persistent_child(rig):
    r = rig({"worker": {"bundle": "worker.json"}, "keeper": {"bundle": "worker.json", "persistence": "persistent"}},
            parent_over={"agents": {"max_children": 3, "children": {
                "worker": {"bundle": "worker.json"}, "keeper": {"bundle": "worker.json", "persistence": "persistent"}}}})
    with pytest.raises(ValueError, match="only a `persistent` child takes"):
        await r.supervisor.spawn("worker", tag="t")
    with pytest.raises(ValueError, match="plain name"):
        await r.supervisor.spawn("keeper", tag="../escape")
    first = await r.supervisor.spawn("keeper", tag="t")
    assert first.store.name == "t"
    with pytest.raises(ChildTagBusy):
        await r.supervisor.spawn("keeper", tag="t")  # one store, one live holder
    await r.supervisor.reap(first.instance)
    again = await r.supervisor.spawn("keeper", tag="t")
    assert again.store == first.store and again.instance != first.instance  # the same identity resumes the same store


# --- reap keeps the audit record, never deleting it ---------------------------------------------------


def _child_store(launch: Launch, entries: int = 2) -> SqliteStorageBackend:
    from loom.audit import AuditEntry

    bundle = Bundle.model_validate(launch.bundle)
    Path(bundle.storage.options["path"]).parent.mkdir(parents=True, exist_ok=True)  # as the runner makes it
    store = SqliteStorageBackend(bundle)
    for n in range(entries):
        store.write_audit(AuditEntry(proposal_id=f"p{n}", checkpoint_stage=CheckpointStage.proposed))
    return store


async def test_reap_archives_and_drops_state(rig):
    r = rig()
    spawned = await r.supervisor.spawn("worker")
    _child_store(r.runner.launches[0], entries=3).close()
    assert (spawned.store / "worker.sqlite3").exists()

    await r.supervisor.reap(spawned.instance)

    row = r.storage.get_lineage(spawned.instance)
    assert row.archive and row.archive.endswith(f"worker.{spawned.instance}.audit-archive.jsonl.gz")
    import gzip

    with gzip.open(row.archive, "rt") as handle:
        assert len(handle.readlines()) == 3  # every row of the stopped child's ledger
    assert not spawned.store.exists()  # an ephemeral child's working state does not outlive it


async def test_persistent_store_survives(rig):
    r = rig({"keeper": {"bundle": "worker.json", "persistence": "persistent"}})
    spawned = await r.supervisor.spawn("keeper", tag="t")
    _child_store(r.runner.launches[0]).close()
    await r.supervisor.reap(spawned.instance)
    assert (spawned.store / "worker.sqlite3").exists()
    assert r.storage.get_lineage(spawned.instance).archive  # archived all the same


async def test_persistence_keeps_or_drops_state(rig):
    declared = {"temp": {"bundle": "worker.json"}, "keeper": {"bundle": "worker.json", "persistence": "persistent"}}
    r = rig(declared, parent_over={"agents": {"max_children": 2, "children": declared}})
    temp = await r.supervisor.spawn("temp")
    keeper = await r.supervisor.spawn("keeper", tag="t")
    for launch in r.runner.launches:
        _child_store(launch).close()
    await r.supervisor.reap(temp.instance)
    await r.supervisor.reap(keeper.instance)
    assert not temp.store.exists()  # `ephemeral` (the default): its working state goes with it
    assert (keeper.store / "worker.sqlite3").exists()  # `persistent`: it stays


async def test_a_bad_archive_does_not_block(rig):
    r = rig()
    spawned = await r.supervisor.spawn("worker")
    spawned.store.mkdir(parents=True, exist_ok=True)
    (spawned.store / "worker.sqlite3").write_bytes(b"not a database")

    await r.supervisor.reap(spawned.instance)

    row = r.storage.get_lineage(spawned.instance)
    assert row.reaped_at is not None and row.archive is None
    assert (spawned.store / "worker.sqlite3").exists()  # nothing was removed that was not kept


# --- the in-process runner is a real engine ---------------------------------------------------------------


async def test_in_process_runner_serves_a_child(rig):
    replies = []
    with serving(model_app([QUIET], replies)) as model_url:
        files = {"worker.json": child_bundle(model_url)}
        r = rig(child_files=files, runner=InProcessRunner())
        spawned = await r.supervisor.spawn("worker")
        try:
            handed = await r.supervisor.hand_task(spawned.instance, "inbox", [{"job": "j1"}])
            assert [o["status"] for o in handed["records"]] == ["stored"]
            cycle = await r.supervisor.start_cycle(spawned.instance, "k1", wait=20)
            assert cycle["finished"] and cycle["error"] is None  # the child's own cycle, over its own store
            async with r.runner.client(r.open_rows()[0].handle, "http://127.0.0.1", r.supervisor._child_token(spawned.instance)) as child:
                seen = (await child.get("/observations", params={"select": ["type"]})).json()
            assert [row["type"] for row in seen["rows"]] == ["task"]
            assert len(replies) == 1  # the unmet `idle` made the child reason
        finally:
            await r.supervisor.reap(spawned.instance)
    assert not await r.runner.alive(spawned.handle)
    assert not spawned.store.exists()


def test_compose_leaves_the_file_alone(rig):
    r = rig({"worker": {"bundle": "worker.json", "deny": ["wipe"]}})
    before = (r.conf / "worker.json").read_text()
    composed = compose_child("worker", r.bundle.agents.children["worker"], r.conf)
    assert [c.method for c in composed.bundle.capabilities] == ["report"]
    assert [c.method for c in composed.own.capabilities] == ["report", "wipe"]
    assert (r.conf / "worker.json").read_text() == before
    dry_spawn(r.bundle, r.conf, 1)  # and proving it spawns nothing
    assert r.runner.launches == []


# --- the lineage row comes before the child ---------------------------------------------------------------


class ProbingRunner(RecordingRunner):
    """Records what the parent's store holds for a child at the instant the runner is asked to start it."""

    def __init__(self) -> None:
        super().__init__()
        self.store = None
        self.seen = []

    async def start(self, launch, *, workdir):
        self.seen.append((self.store.get_lineage(launch.instance), self.locate(workdir)))
        return await super().start(launch, workdir=workdir)


async def test_the_row_precedes_the_child(rig):
    runner = ProbingRunner()
    r = rig(runner=runner)
    runner.store = r.storage

    spawned = await r.supervisor.spawn("worker")

    [(before, located)] = runner.seen
    assert before is not None and before.reaped_at is None and before.api is None  # open, and no address yet
    assert before.handle == located  # named by what the runner knows before the child exists
    after = r.storage.get_lineage(spawned.instance)
    assert (after.handle, after.api) == (spawned.handle, spawned.api)  # and filled in once it is up


async def test_an_unrecorded_spawn_starts_nothing(rig, monkeypatch):
    r = rig()

    def refuse(record):
        raise OSError("disk full")

    monkeypatch.setattr(r.storage, "record_spawn", refuse)
    with pytest.raises(OSError, match="disk full"):
        await r.supervisor.spawn("worker")
    assert r.runner.launches == []  # a child with no row could never be reaped


async def test_a_failed_start_closes_its_row(rig, monkeypatch):
    r = rig()

    async def fail(launch, *, workdir):
        raise RunnerError("child exited with code 1 before it answered /health")

    monkeypatch.setattr(r.runner, "start", fail)
    with pytest.raises(RunnerError, match="before it answered"):
        await r.supervisor.spawn("worker")
    [row] = r.storage.query_lineage()
    assert row.exit_state is ChildExit.exited and r.open_rows() == []  # it never came up: the row is closed, the place free


async def test_an_unfilled_row_stops_the_child(rig, monkeypatch):
    r = rig()

    def refuse(instance, *, handle, api):
        raise OSError("disk full")

    monkeypatch.setattr(r.storage, "update_lineage_endpoint", refuse)
    with pytest.raises(OSError, match="disk full"):
        await r.supervisor.spawn("worker")
    assert r.runner.stopped == [json.dumps({"n": 0})] and r.runner.running == set()  # not left running unfindably
    assert r.open_rows() == []


# --- a reap takes what the child spawned, and deletes only inside Loom's own folder ------------------------


def _lineage(alias: str, instance: str, folder: Path, handle: str | None = None) -> LineageRecord:
    return LineageRecord(
        alias=alias, instance=instance, bundle="x.json", revision="r", composed_revision="r",
        handle=handle if handle is not None else json.dumps({"n": instance}), store=str(folder), depth_remaining=0,
        spawned_at=T0,
    )


def _store_in(folder: Path, *, spawned: LineageRecord | None = None) -> None:
    """A child's own store in `folder`, with an audit row, and a lineage row when it spawned one."""
    folder.mkdir(parents=True, exist_ok=True)
    store = SqliteStorageBackend(Bundle.model_validate(child_bundle(None, storage={"options": {"path": str(folder / "worker.sqlite3")}})))
    store.write_audit(AuditEntry(proposal_id=f"in-{folder.name}", checkpoint_stage=CheckpointStage.proposed))
    if spawned is not None:
        store.record_spawn(spawned)
    store.close()


def _archived(r: Rig, stem: str) -> Path:
    return r.supervisor._children_dir / ".archive" / f"{stem}.audit-archive.jsonl.gz"


async def test_a_reap_takes_what_it_spawned(rig):
    r = rig()
    spawned = await r.supervisor.spawn("worker")
    grand = spawned.store / "children" / "helper" / "g1"
    great = grand / "children" / "leaf" / "g2"
    _store_in(spawned.store, spawned=_lineage("helper", "g1", grand))  # the child spawned g1, which spawned g2
    _store_in(grand, spawned=_lineage("leaf", "g2", great))
    _store_in(great)
    r.runner.running |= {json.dumps({"n": "g1"}), json.dumps({"n": "g2"})}  # their parent was stopped, not they

    await r.supervisor.reap(spawned.instance)

    # Each is stopped before the children it left are read, so none can spawn another meanwhile.
    assert r.runner.stopped == [spawned.handle, json.dumps({"n": "g1"}), json.dumps({"n": "g2"})]
    assert r.runner.running == set()
    assert _archived(r, "helper.g1").exists() and _archived(r, "leaf.g2").exists()  # their records outlive the folder
    assert not spawned.store.exists() and r.open_rows() == []


async def test_a_reap_stays_in_the_childs_folder(rig, tmp_path):
    r = rig()
    spawned = await r.supervisor.spawn("worker")
    stranger = tmp_path / "elsewhere" / "s1"
    _store_in(spawned.store, spawned=_lineage("helper", "s1", stranger))  # a row that points at someone else's folder
    r.runner.running.add(json.dumps({"n": "s1"}))

    await r.supervisor.reap(spawned.instance)

    assert json.dumps({"n": "s1"}) in r.runner.running  # not Loom's to stop
    assert r.runner.stopped == [spawned.handle]


# --- the request to spawn: what it returns, and what makes it fail -------------------------------------------


def _task_request(task) -> str:
    return json.dumps({
        "proposals": [{"method": "spawn_worker", "params": {"child": "worker", "task": task}, "rationale": "r"}],
        "output": {"recommendation": "spawn", "rationale": "r"},
    })


async def test_a_refused_task_fails_the_spawn(rig):
    from .children_support import spawn_capability

    loose = {"type": "object", "properties": {"child": {"type": "string"}, "task": {"type": "array"}}, "required": ["child"]}
    r = rig(runner=InProcessRunner(), parent_over={"capabilities": [spawn_capability(params_schema=loose)]})

    result = await r.cycle(reply=_task_request(["not a record"]))  # the parent's schema lets it by; the child's gate does not

    [execution] = result.executions
    assert execution.outcome is LedgerOutcome.handler_error  # the parent must not believe a worker has work it never got
    assert "refused 1 of 1 task record(s)" in execution.errors[0] and "was spawned and is still open" in execution.errors[0]
    assert [row.alias for row in r.storage.query_lineage()] == ["worker"]  # and the child it spawned is there to reap


async def test_a_spawn_reports_task_and_cycle(rig):
    with serving(model_app([QUIET])) as model_url:
        r = rig(child_files={"worker.json": child_bundle(model_url)}, runner=InProcessRunner())

        bare = await r.supervisor.request_spawn("worker")
        assert set(bare) == {"alias", "instance", "api"}  # no task, so no cycle was started
        await r.supervisor.reap(bare["instance"])

        result = await r.supervisor.request_spawn("worker", task=[{"job": "a"}, {"job": "b"}])
        try:
            assert result["alias"] == "worker" and result["task"] == {"stored": 2}
            assert result["cycle"]["key"] == f"spawn-{result['instance']}" and result["cycle"]["finished"] is True
            assert result["cycle"]["error"] is None
        finally:
            await r.supervisor.reap(result["instance"])


@pytest.mark.parametrize(
    ("adapters", "named"),
    [([], "0 push adapters []"), ([push_adapter("a", "task"), push_adapter("b", "task")], "2 push adapters ['a', 'b']")],
    ids=["none", "several"],
)
async def test_a_task_needs_exactly_one_adapter(rig, adapters, named):
    r = rig(child_files={"worker.json": worker(adapters=adapters)})

    with pytest.raises(ChildRefused, match="a task needs exactly one") as refused:
        await r.supervisor.request_spawn("worker", task=[{"job": "a"}])

    assert named in str(refused.value) and "was spawned and is still open" in str(refused.value)
    assert len(r.open_rows()) == 1  # the child is there, and the failure says which to reap


async def test_several_push_adapters_need_a_name(rig, tmp_path):
    runner = RecordingRunner()
    two = [push_adapter("results", "result"), push_adapter("alerts", "alert")]
    r = rig(
        runner=runner, parent_over={"adapters": two},
        supervision=Supervision(base_dir=tmp_path / "conf", runner=runner, self_api="http://127.0.0.1:9"),
    )
    with pytest.raises(ValueError, match=r"several push adapters \['results', 'alerts'\]"):
        await r.supervisor.spawn("worker")
    with pytest.raises(ValueError, match="'nope' is not a push adapter"):
        await r.supervisor.spawn("worker", report_adapter="nope")
    assert runner.launches == []  # a refused request starts nothing

    await r.supervisor.spawn("worker", report_adapter="alerts")
    assert runner.launches[0].parent.model_dump(exclude={"token"}) == {"api": "http://127.0.0.1:9", "adapter": "alerts"}


async def test_one_push_adapter_is_the_default(rig, tmp_path):
    runner = RecordingRunner()
    r = rig(runner=runner, supervision=Supervision(base_dir=tmp_path / "conf", runner=runner, self_api="http://127.0.0.1:9"))
    await r.supervisor.spawn("worker")
    assert runner.launches[0].parent.model_dump(exclude={"token"}) == {"api": "http://127.0.0.1:9", "adapter": "results"}


async def test_a_busy_child_defers_a_second_cycle(rig):
    calls: list = []
    with serving(model_app([QUIET], calls, delay=1.0)) as model_url:
        r = rig(child_files={"worker.json": child_bundle(model_url)}, runner=InProcessRunner())
        spawned = await r.supervisor.spawn("worker")
        try:
            await r.supervisor.hand_task(spawned.instance, "inbox", [{"job": "a"}])
            first = asyncio.ensure_future(r.supervisor.start_cycle(spawned.instance, "k1", wait=30))
            for _ in range(400):  # the child's first cycle is reasoning, so it holds the child's store
                if calls:
                    break
                await asyncio.sleep(0.05)
            assert calls

            second = await r.supervisor.start_cycle(spawned.instance, "k2", wait=5)

            assert second == {"key": "k2", "finished": False}  # the child said it is busy: not started, not an error
            assert (await first)["finished"] is True and len(calls) == 1  # and the first ran on untouched
        finally:
            await r.supervisor.reap(spawned.instance)


async def test_the_row_keeps_the_handed_depth(rig):
    r = rig(parent_over={"agents": {"max_depth": 3, "children": {"worker": {"bundle": "worker.json"}}}})
    await r.supervisor.spawn("worker")
    assert r.open_rows()[0].depth_remaining == 2 == r.runner.launches[0].depth_remaining  # the lineage records what it handed


# --- a failing reap at a cycle's end does not lose the cycle ---------------------------------------------------


def _reap_fails_at_the_end(r: Rig) -> None:
    real = r.supervisor.reap_boundary

    async def reap_boundary(boundary, now):
        if boundary is Boundary.end:
            raise RuntimeError("the runner would not stop it")
        return await real(boundary, now)

    r.supervisor.reap_boundary = reap_boundary


async def test_a_reap_failure_keeps_the_record(rig):
    r = rig()
    _reap_fails_at_the_end(r)

    with pytest.raises(RuntimeError, match="would not stop it"):
        await r.cycle(reply=json.dumps(QUIET))  # the cycle itself was fine

    [(cycle_id, _)] = r.storage.query_cycles(limit=5).cycles
    assert cycle_id  # its record was written first: the failure is the reap's, and the cycle is not lost with it


async def test_a_reap_failure_adds_a_note(rig):
    r = rig()
    _reap_fails_at_the_end(r)

    with pytest.raises(Exception) as failed:  # the parent is off-target and has no model: the cycle raises
        await run_cycle(r.bundle, r.storage, r.registry, r.executor, actor=ACTOR, now=T0, supervisor=r.supervisor)

    assert "no `transport` was given" in str(failed.value)  # the cycle's own error is the one the caller gets
    assert any("reaping children also failed" in n and "would not stop it" in n for n in failed.value.__notes__)
    assert len(r.storage.query_cycles(limit=5).cycles) == 1  # and its record, with the error, was written all the same


# --- what a reap deletes, and what it keeps --------------------------------------------------------------------


@pytest.mark.parametrize("where", ["outside", "dotdot", "the_children_folder_itself"])
async def test_a_reap_deletes_only_in_its_folder(rig, tmp_path, where):
    r = rig()
    children = r.supervisor._children_dir
    folder = {
        "outside": tmp_path / "elsewhere",
        "dotdot": children / "worker" / ".." / ".." / ".." / ".." / "elsewhere",  # inside by its spelling, outside by its meaning
        "the_children_folder_itself": children,
    }[where]
    _store_in(folder)  # a store a lineage row (this table is the parent's own, but not beyond doubt) claims is a child's
    precious = folder / "notes.txt"
    precious.write_text("not Loom's")
    r.storage.record_spawn(_lineage("worker", "i-out", folder))  # the declared, `ephemeral` alias: its state is dropped, normally

    await r.supervisor.reap("i-out")

    row = r.storage.get_lineage("i-out")
    assert row.exit_state is ChildExit.stopped and row.archive and Path(row.archive).exists()  # the record was kept all the same
    assert precious.read_text() == "not Loom's" and (folder / "worker.sqlite3").exists()  # and nothing was deleted


async def test_an_undeclared_alias_keeps_state(rig):
    r = rig()
    folder = r.supervisor._children_dir / "ghost" / "i-ghost"
    _store_in(folder)
    r.storage.record_spawn(_lineage("ghost", "i-ghost", folder))
    r.runner.running.add(json.dumps({"n": "i-ghost"}))

    assert await r.supervisor.reap_boundary(Boundary.start, T0) == ["i-ghost"]  # no policy left to keep it alive: it is reaped

    row = r.storage.get_lineage("i-ghost")
    assert row.exit_state is ChildExit.orphaned and Path(row.archive).exists()
    assert (folder / "worker.sqlite3").exists()  # but what persistence it had is unknown, so its state is not dropped


async def test_ephemeral_state_follows_its_record(rig):
    r = rig()
    folder = r.supervisor._children_dir / "worker" / "i-eph"
    _store_in(folder)
    r.storage.record_spawn(_lineage("worker", "i-eph", folder))

    await r.supervisor.reap("i-eph")

    assert Path(r.storage.get_lineage("i-eph").archive).exists() and not folder.exists()


# --- the default runner, and what a child is passed ------------------------------------------------------------------------------------


def test_the_default_runner_is_in_process(rig):
    r = rig()
    named = Supervisor(r.bundle, r.storage, Supervision(base_dir=r.conf))  # no runner named
    assert isinstance(named._runner, InProcessRunner) and named._runner.survives_parent is False
    assert ProcessRunner.survives_parent is True  # a child process outlives the parent that started it, and is found again by its lock


def _bundle_with(*capabilities: dict) -> Bundle:
    return Bundle.model_validate(child_bundle(None, capabilities=list(capabilities)))


def _handler(method: str, name: str, **schema) -> dict:
    properties = schema or {"records": {"type": "array"}}
    return {"method": method, "risk": "mutating", "approval": "auto", "handler": f"tests.children_support:{name}",
            "params_schema": {"type": "object", "properties": properties}}


def test_a_handler_is_passed_its_parent():
    bundle = _bundle_with(_handler("mine", "with_parent"), _handler("theirs", "model_parent", parent={"type": "string"}))
    first, second = Parent("http://one", "results"), Parent("http://two", "alerts")

    assert ParentedRegistry(bundle, first).handler("mine")(records=[]) is first
    assert ParentedRegistry(bundle, second).handler("mine")(records=[]) is second  # one registry, one child: nothing is shared between them
    assert ParentedRegistry(bundle, None).handler("mine")(records=[]) is None  # a child with no parent is passed none
    assert Registry(bundle).handler("mine")(records=[]) is None  # and a plain registry passes nothing
    assert ParentedRegistry(bundle, first).handler("theirs")(parent="from the model") == "from the model"  # the model's own `parent` is its own
    assert ParentedRegistry(bundle, first).handler("absent") is None


def test_a_proposed_parent_is_refused():
    """`parent` is Loom's keyword, as `workspace` is (ADR 0008 §1): an open schema does not let a model name it, the gate and the
    re-ask say so alike, and a call that still carried one is passed Loom's."""
    bundle = _bundle_with(_handler("mine", "with_parent"), _handler("theirs", "model_parent", parent={"type": "string"}))
    first = Parent("http://one", "results")
    registry = ParentedRegistry(bundle, first)
    proposal = {"method": "mine", "params": {"records": [], "parent": "http://elsewhere"}, "rationale": "r"}

    gate = registry.validate(ActionProposal(**proposal))
    reply = json.dumps({"proposals": [proposal], "output": {"recommendation": "r", "rationale": "r"}})
    with pytest.raises(ValueError) as reask:
        parse_emission(reply, OutputSchema(), bundle.capabilities)

    assert gate.ok is False and gate.errors == ["params.parent: the parent this agent reports to is supplied by Loom, never proposed"]
    assert gate.errors[0] in str(reask.value)  # the model is told exactly what the gate refuses
    assert registry.handler("mine")(records=[], parent="http://elsewhere") is first  # and were one to reach the call, Loom's value wins
    assert registry.validate(ActionProposal(method="theirs", params={"parent": "its own"}, rationale="r")).ok  # a declared `parent` is the model's
    assert inspect.iscoroutinefunction(ParentedRegistry(Bundle.model_validate(worker()), first).handler("wipe"))  # the executor awaits what it must


async def test_no_parent_nothing_to_report_to():
    registry = ParentedRegistry(Bundle.model_validate(worker()), None)  # a child spawned where its parent had no address to give
    with pytest.raises(ParentUnreachable, match="no parent to report to"):
        await registry.handler("wipe")(records=[{"a": 1}])


def _launch_of(tmp_path: Path, name: str = "w", **more) -> Launch:
    bundle = Bundle.model_validate(child_bundle(None, storage={"options": {"path": str(tmp_path / name / "w.sqlite3")}}))
    return Launch(alias="worker", instance=name, bundle=bundle.model_dump(mode="json"), source_dir=str(tmp_path), depth_remaining=0, **more)


async def test_a_child_is_found_by_its_lock(tmp_path):
    runner = InProcessRunner()
    workdir = tmp_path / "w"
    started = await runner.start(_launch_of(tmp_path), workdir=workdir)
    try:
        assert await runner.alive(started.handle) and json.loads(runner.locate(workdir)) == {"lock": str(workdir / LOCK_NAME)}
        assert (workdir / LOCK_NAME).read_text() == IN_PROCESS  # never this process's pid: no runner may signal what a lock names
        with pytest.raises(RunnerError, match="already runs"):  # one folder, one child
            await runner.start(_launch_of(tmp_path, "w2"), workdir=workdir)
        assert await runner.alive(started.handle)  # and the refusal touched nothing of the first

        assert await InProcessRunner().alive(started.handle)  # another runner in this process sees the lock: the child is not its own
        with pytest.raises(RunnerError, match="another process"):
            await InProcessRunner().stop(started.handle)
        with pytest.raises(RunnerError, match="not running here"):
            InProcessRunner().client(started.handle, started.api, "parent.token")
    finally:
        assert await runner.stop(started.handle) == 0
    assert not await runner.alive(started.handle) and await runner.stop(started.handle) is None  # stopped once, and as often as asked
    assert not await InProcessRunner().alive(runner.locate(workdir))  # and no child holds the folder: another can start there


async def test_a_leftover_child_is_named(tmp_path):
    """The teardown of these files fails a test that leaves a child (`children_settled`): this is how it sees one."""
    runner = InProcessRunner()
    started = await runner.start(_launch_of(tmp_path), workdir=tmp_path / "w")
    entry = runner._running[started.handle]
    entry.calls.add(asyncio.ensure_future(asyncio.sleep(60)))  # a request the child is serving

    assert await left_running(runner) == [f"child {started.handle}", f"request of {started.handle}"]

    assert not await runner.alive(started.handle) and runner._running == {} and all(c.done() for c in entry.calls)  # and all of it ended
    assert await left_running(runner) == []


async def test_a_failed_start_leaves_nothing(tmp_path):
    runner = InProcessRunner()
    workdir = tmp_path / "w"
    launch = Launch(alias="worker", instance="i1", bundle={"name": "not a bundle"}, source_dir=str(tmp_path), depth_remaining=0)
    with pytest.raises(RunnerError, match="did not come up.*ValidationError"):
        await runner.start(launch, workdir=workdir)
    fd = os.open(workdir / LOCK_NAME, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # nothing holds the folder's lock
    finally:
        os.close(fd)
    started = await runner.start(_launch_of(tmp_path), workdir=workdir)  # and a good child can take the place
    await runner.stop(started.handle)


async def test_a_parent_is_reached_by_runner(tmp_path):
    """A parent that is itself one of the runner's children is reached in this process; any other over the network."""
    runner = InProcessRunner()
    started = await runner.start(_launch_of(tmp_path), workdir=tmp_path / "w")
    try:
        async with runner.parent_client(started.api, "parent.token") as client:
            assert (await client.get("/health")).status_code == 200  # the child's own Agent API, with no socket
        async with runner.parent_client("http://127.0.0.1:9", "parent.token") as client:
            assert client.base_url.host == "127.0.0.1" and client.base_url.port == 9  # an address no child holds is just an address
    finally:
        await runner.stop(started.handle)


# --- a parent that starts again starts its children again ----------------------------------------------------------------------------------


def _kept(**over) -> dict:
    return {"bundle": "worker.json", "persistence": "persistent", "on_parent_exit": "detach", **over}


async def _restarted(r: Rig, *, clock=None) -> Supervisor:
    """The process ends: whatever its runner ran is gone, the store and the rows are not. A parent that starts again has a runner of its own."""
    for row in r.open_rows():
        await r.runner.stop(row.handle)
    return Supervisor(r.bundle, r.storage, Supervision(base_dir=r.conf, runner=InProcessRunner(), self_api="http://127.0.0.1:9"),
                      clock=clock or r.clock)


async def test_a_detached_child_starts_again(rig):
    r = rig({"keeper": _kept()}, runner=InProcessRunner(), child_files={"worker.json": child_bundle(None)})
    kept = await r.supervisor.spawn("keeper", tag="desk")
    before = r.storage.get_lineage(kept.instance)

    again = await _restarted(r)
    assert await again.reap_boundary(Boundary.start, T0) == []  # started again, so reaped by no one

    row = r.storage.get_lineage(kept.instance)
    assert row.reaped_at is None and (row.instance, row.store, row.spawned_at) == (before.instance, before.store, before.spawned_at)
    assert (row.handle, row.api) != (before.handle, before.api) and await again._runner.alive(row.handle)
    await again.reap(kept.instance)


@pytest.mark.parametrize("ref", [
    {"bundle": "worker.json", "persistence": "persistent"},  # it was to go with its parent's cycle
    {"bundle": "worker.json", "persistence": "persistent", "on_parent_exit": "detach", "ttl": "2h"},  # its time was up
], ids=["goes-with-its-cycle", "ttl"])
async def test_a_child_not_to_outlive_is_closed(rig, ref):
    r = rig({"keeper": ref}, runner=InProcessRunner(), child_files={"worker.json": child_bundle(None)})
    left = await r.supervisor.spawn("keeper", tag="desk")
    again = await _restarted(r, clock=lambda: T0 + 3 * HOUR)

    assert await again.reap_boundary(Boundary.start, T0 + 3 * HOUR) == [left.instance]

    assert r.storage.get_lineage(left.instance).exit_state in (ChildExit.exited, ChildExit.ttl) and r.open_rows() == []
    assert again._runner._running == {}


async def test_an_undeclared_child_is_closed(rig):
    r = rig({"keeper": _kept()}, runner=InProcessRunner(), child_files={"worker.json": child_bundle(None)})
    left = await r.supervisor.spawn("keeper", tag="desk")
    for row in r.open_rows():
        await r.runner.stop(row.handle)
    fewer = Bundle.model_validate(parent_bundle(r.conf.parent / "store", {}))
    again = Supervisor(fewer, r.storage, Supervision(base_dir=r.conf, runner=InProcessRunner()), clock=r.clock)

    assert await again.reap_boundary(Boundary.start, T0) == [left.instance]  # its declaration is gone, and so is the reason to keep it

    assert r.storage.get_lineage(left.instance).exit_state is ChildExit.exited


async def test_a_stale_child_is_closed(rig, caplog):
    keeper = child_bundle(None)
    r = rig({"keeper": _kept(revision=Bundle.model_validate(keeper).revision)}, runner=InProcessRunner(), child_files={"worker.json": keeper})
    left = await r.supervisor.spawn("keeper", tag="desk")
    again = await _restarted(r)  # (a parent that loads with the pin broken is refused: the file changes after it loaded)
    write_json(r.conf / "worker.json", child_bundle(None, behavior={"directive": "edited since it was spawned"}))  # the pin no longer holds

    assert await again.reap_boundary(Boundary.start, T0) == [left.instance]

    assert r.storage.get_lineage(left.instance).exit_state is ChildExit.exited and r.open_rows() == []
    assert "could not be started again" in caplog.text and "pinned to revision" in caplog.text  # and says why, once


async def test_an_ambiguous_parent_is_closed(rig, tmp_path):
    two = [push_adapter("results", "result"), push_adapter("alerts", "alert")]
    runner = InProcessRunner()
    r = rig({"keeper": _kept()}, runner=runner, child_files={"worker.json": child_bundle(None)}, parent_over={"adapters": two},
            supervision=Supervision(base_dir=tmp_path / "conf", runner=runner, self_api="http://127.0.0.1:9"))
    left = await r.supervisor.spawn("keeper", tag="desk", report_adapter="alerts")  # the row does not keep which adapter it was told
    again = await _restarted(r)

    assert await again.reap_boundary(Boundary.start, T0) == [left.instance]  # it would report to the wrong one, or none: it is not started

    assert r.storage.get_lineage(left.instance).exit_state is ChildExit.exited


async def test_another_process_child_is_left(rig):
    """Two processes serving one store: the child the other runs holds its lock, so this one finds it alive and starts no second."""
    r = rig({"keeper": _kept()}, runner=InProcessRunner(), child_files={"worker.json": child_bundle(None)})
    kept = await r.supervisor.spawn("keeper", tag="desk")
    again = Supervisor(r.bundle, r.storage, Supervision(base_dir=r.conf, runner=InProcessRunner()), clock=r.clock)  # (this runner has none)

    assert await again.reap_boundary(Boundary.start, T0) == []  # the lock is held, not by it: the child runs, elsewhere

    assert r.storage.get_lineage(kept.instance).handle == kept.handle and r.runner._running  # nothing moved
    await r.supervisor.reap(kept.instance)


# --- a lock and a handle say whose child it is ---------------------------------------------------------------------------------------


def _held(path: Path, text: str) -> int:
    """The lock a child of that folder would hold, saying `text`: flocked, and written as a runner writes it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)
    os.pwrite(fd, text.encode(), 0)
    return fd


async def test_the_lock_replaces_a_longer_pid(tmp_path):
    """A persistent child's folder still holds its predecessor's pid, longer than what is written over it: the file is cut first, so no
    digit of it is left to be read as a pid, and what it says is not a pid at all."""
    workdir = tmp_path / "w"
    workdir.mkdir()
    (workdir / LOCK_NAME).write_text("987654321987")
    runner = InProcessRunner()
    started = await runner.start(_launch_of(tmp_path), workdir=workdir)
    try:
        assert (workdir / LOCK_NAME).read_text() == IN_PROCESS
    finally:
        await runner.stop(started.handle)


async def test_process_runner_spares_a_loom(tmp_path, monkeypatch):
    """A restarted parent that names a process runner meets an in-process child's lock (held by the Loom that runs it, here the same
    process): refused at once, whichever handle it holds, and nothing is signalled, the host's own group least of all."""
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "killpg", lambda pid, sig: sent.append((pid, sig)))
    runner = InProcessRunner()
    workdir = tmp_path / "w"
    started = await runner.start(_launch_of(tmp_path), workdir=workdir)
    mine = ProcessRunner(grace=0.1)
    try:
        for handle in (started.handle, runner.locate(workdir)):  # the handle the child gave, and the lock alone
            with pytest.raises(ForeignChild, match="another Loom process"):
                await asyncio.wait_for(mine.stop(handle), 2)  # (not after waiting for a pid that will never be written)
        assert await mine.alive(started.handle) and await runner.alive(started.handle)  # asking is fine
        assert sent == []

        lock = _held(tmp_path / "other" / LOCK_NAME, str(os.getpgrp()))  # a lock that names this very process group
        try:
            with pytest.raises(ForeignChild, match="own group"):
                await mine.stop(json.dumps({"lock": str(tmp_path / "other" / LOCK_NAME)}))
        finally:
            os.close(lock)
        assert sent == []
    finally:
        await runner.stop(started.handle)


async def test_a_loom_spares_a_child_process(tmp_path):
    lock = _held(tmp_path / "w" / LOCK_NAME, "4242")  # what a child process holds, pid and all
    handle = json.dumps({"pid": 4242, "lock": str(tmp_path / "w" / LOCK_NAME)})
    try:
        runner = InProcessRunner()
        with pytest.raises(ForeignChild, match="another process"):
            await runner.stop(handle)
        assert await runner.alive(handle) and (tmp_path / "w" / LOCK_NAME).read_text() == "4242"  # and the lock is still its holder's
    finally:
        os.close(lock)
    assert await runner.stop(handle) is None  # with the holder gone there is nothing to refuse


async def test_a_failed_start_closes_its_store(tmp_path, monkeypatch):
    """A bundle that validates but whose registry cannot be built fails after its store is open: the store is closed, the lock freed."""
    closed: list[object] = []

    class Watched(child_module.SqliteStorageBackend):
        def close(self) -> None:
            closed.append(self)
            super().close()

    monkeypatch.setattr(child_module, "SqliteStorageBackend", Watched)
    bad = child_bundle(None, capabilities=[{"method": "x", "risk": "mutating", "approval": "auto", "handler": "no.such.module:nothing"}],
                       storage={"options": {"path": str(tmp_path / "w" / "w.sqlite3")}})
    launch = Launch(alias="worker", instance="i1", bundle=bad, source_dir=str(tmp_path), depth_remaining=0)
    runner = InProcessRunner()

    with pytest.raises(RunnerError, match="did not come up.*CapabilityRegistrationError"):
        await runner.start(launch, workdir=tmp_path / "w")

    assert len(closed) == 1 and runner._running == {}
    fd = os.open(tmp_path / "w" / LOCK_NAME, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # nothing holds the folder
    finally:
        os.close(fd)


# --- two processes on one store ------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("ref, at, boundary", [
    ({"bundle": "worker.json"}, T0, Boundary.start),  # left by a cycle that ended without reaping it: this one finds it at its start
    ({"bundle": "worker.json"}, T0, Boundary.end),  # its policy is to go with the cycle
    ({"bundle": "worker.json", "on_parent_exit": "detach", "ttl": "2h"}, T0 + 3 * HOUR, Boundary.start),  # its time is up
], ids=["default-at-start", "default-at-end", "ttl"])
async def test_a_child_held_elsewhere_is_left(rig, caplog, ref, at, boundary):
    """The rule: a child whose lock another process holds is that process's to stop. This one leaves its row open, says so in its log,
    and goes on; the process that runs the child reaps it at its own boundary. Nothing it asks of the child raises."""
    r = rig({"keeper": ref}, runner=InProcessRunner(), child_files={"worker.json": child_bundle(None)})
    kept = await r.supervisor.spawn("keeper")
    other = Supervisor(r.bundle, r.storage, Supervision(base_dir=r.conf, runner=InProcessRunner()), clock=lambda: at)  # (its runner has none)

    assert await other.reap_boundary(boundary, at) == []

    row = r.storage.get_lineage(kept.instance)
    assert row.reaped_at is None and await r.runner.alive(row.handle) and kept.instance in caplog.text
    assert "runs elsewhere" in caplog.text
    registry = SupervisedRegistry(r.bundle, other)  # and a whole cycle of the other process, whose boundaries these are, completes
    executor = Executor(registry, r.storage, audit=r.bundle.audit, workspace_for=partial(workspace_dir, r.bundle))
    result = await run_cycle(r.bundle, r.storage, registry, executor, actor=ACTOR, transport=_ScriptedTransport([json.dumps(QUIET)]),
                             now=at, supervisor=other)
    assert result.reaped == () and [o.instance for o in r.open_rows()] == [kept.instance]
    await r.supervisor.reap(kept.instance)  # the process that runs it still can


# --- a child that starts again -----------------------------------------------------------------------------------------------------------


class _Launches(InProcessRunner):
    """An in-process runner that keeps each `Launch` it was handed."""

    def __init__(self) -> None:
        super().__init__()
        self.launches: list[Launch] = []

    async def start(self, launch, *, workdir):
        self.launches.append(launch)
        return await super().start(launch, workdir=workdir)


def _keeper_parent(tmp_path: Path, rig, runner: Runner, api: str):
    children = {"keeper": _kept()}
    return rig(children, runner=runner, child_files={"worker.json": child_bundle(None)},
               parent_over={"agents": {"max_depth": 3, "children": children}},
               supervision=Supervision(base_dir=tmp_path / "conf", runner=runner, self_api=api))


async def test_a_restart_keeps_parent_and_depth(rig, tmp_path):
    first = _Launches()
    r = _keeper_parent(tmp_path, rig, first, "http://127.0.0.1:9")
    kept = await r.supervisor.spawn("keeper", tag="desk")
    [original] = first.launches
    assert original.depth_remaining == 2 and original.parent.model_dump(exclude={"token"}) == {"api": "http://127.0.0.1:9", "adapter": "results"}
    for row in r.open_rows():
        await first.stop(row.handle)  # the process ends
    second = _Launches()
    again = Supervisor(r.bundle, r.storage, Supervision(base_dir=r.conf, runner=second, self_api="http://127.0.0.1:19"), clock=r.clock)

    assert await again.reap_boundary(Boundary.start, T0) == []

    [restarted] = second.launches
    assert (restarted.instance, restarted.alias) == (kept.instance, "keeper")
    assert restarted.depth_remaining == 2  # the generations it may still spawn are not reset
    assert restarted.parent.model_dump(exclude={"token"}) == {"api": "http://127.0.0.1:19", "adapter": "results"}  # and it reports to the parent that runs now
    await again.reap(kept.instance)


@pytest.mark.parametrize("stopping_fails", [False, True], ids=["stopped", "stop-fails-too"])
async def test_a_restart_not_recorded_is_stopped(rig, tmp_path, monkeypatch, caplog, stopping_fails):
    """The child came up again but its row could not be told: it is stopped (or, if that fails too, that is logged), the row is closed
    as ended, and the boundary goes on."""
    first = _Launches()
    r = _keeper_parent(tmp_path, rig, first, "http://127.0.0.1:9")
    kept = await r.supervisor.spawn("keeper", tag="desk")
    for row in r.open_rows():
        await first.stop(row.handle)
    second = _Launches()
    old, real = r.storage.get_lineage(kept.instance).handle, second.stop
    if stopping_fails:
        async def refuse(handle):  # (the child that came up again will not stop; the row's old handle is stopped as ever)
            if handle == old:
                return await real(handle)
            raise RunnerError("it will not stop")

        monkeypatch.setattr(second, "stop", refuse)
    again = Supervisor(r.bundle, r.storage, Supervision(base_dir=r.conf, runner=second, self_api="http://127.0.0.1:19"), clock=r.clock)

    def refused(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(r.storage, "update_lineage_endpoint", refused)
    reaped = await again.reap_boundary(Boundary.start, T0)

    assert "could not be started again" in caplog.text
    if stopping_fails:
        # Still running, and holding the folder's lock: the row stays open to find it, and the boundary goes on rather than raise.
        assert "could not be stopped after its row was not updated" in caplog.text and reaped == []
        assert r.storage.get_lineage(kept.instance).reaped_at is None
        [handle] = second._running
        await real(handle)  # (the test ends it)
    else:
        assert reaped == [kept.instance] and r.storage.get_lineage(kept.instance).exit_state is ChildExit.exited
        assert second._running == {}  # the child that came up again was stopped

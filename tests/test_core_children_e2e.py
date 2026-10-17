"""A parent and its children as real OS processes over real stores (DESIGN.md §5, §10).

The parent here is this test process: a real SQLite store, its Agent API served over a real
loopback socket (so a child's report lands where a child's report really would), and its
`run_cycle` driven through `Commands`. Each child is `python -m loom.core.child` started by the
`ProcessRunner`, serving its own API over its own store, with a real HTTP model endpoint at
the end of its `inference` (canned replies). `tests/test_core_children.py` holds the policy
(caps, depth, composition) against a runner double; this file is what only processes prove.
Every wait is bounded, and every child a test leaves is stopped and checked gone at teardown.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path

import pytest

from loom.api import create_app
from loom.audit import CheckpointStage
from loom.contracts import Bundle, Principal, PrincipalKind
from loom.core import Commands, Supervision, Supervisor, run_cycle
from loom.core.children import Boundary, ChildCapReached, SupervisedRegistry
from loom.core.runner import LOCK_NAME, Launch, ProcessRunner, RunnerError, _lock_held
from loom.safety.executor import Executor
from loom.safety.registry import Registry
from loom.storage import ChildExit, SqliteStorageBackend, workspace_dir

from .children_support import (
    CRASH, QUIET, REPORT, child_bundle, free_port, model_app, parent_bundle, serving, until, write_json,
)
from .test_core_loop import _ScriptedTransport

ACTOR = Principal(id="test", kind=PrincipalKind.service)
T0 = datetime(2026, 3, 1, 9, 0, tzinfo=timezone.utc)
SPAWN = {
    "proposals": [{
        "method": "spawn_worker", "params": {"child": "worker", "task": [{"job": "t1"}]}, "rationale": "r",
    }],
    "output": {"recommendation": "spawn", "rationale": "r"},
}
DETACHED = {"on_parent_exit": "detach"}


@dataclass
class Rig:
    bundle: Bundle
    storage: SqliteStorageBackend
    supervisor: Supervisor
    commands: Commands
    registry: SupervisedRegistry
    executor: Executor
    parent_url: str
    folder: Path
    api_app: object

    def results(self) -> list[dict]:
        return self.storage.query_observations(select=["source", "fields"], filter="type == 'result'", limit=50).rows

    async def cycle(self, reply: dict, at: datetime | None = None):
        return await run_cycle(
            self.bundle, self.storage, self.registry, self.executor, actor=ACTOR,
            transport=_ScriptedTransport([json.dumps(reply)]), now=at, supervisor=self.supervisor,
        )

    def pid_of(self, row) -> int:
        return json.loads(row.handle)["pid"]


def gone(pid: int) -> bool:
    """Whether `pid` no longer exists. A child this test process started stays a zombie until its
    starter waits for it (a crashed parent's would be init's): so wait first, as the runner does."""
    try:
        os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


@pytest.fixture
def rig_factory(tmp_path):
    """Builds a parent over real processes; stops whatever it left running and checks it is gone."""
    cleanups = []
    pids = set()

    def build(refs: dict[str, dict], *, parent_reply: dict | None = SPAWN, model_replies=None, model_delay: float = 0.0,
              child_over=None, api: str = "up", clock=None, max_children: int = 1, parent_model: bool = False) -> Rig:
        folder = tmp_path / "conf"
        (tmp_path / "store").mkdir(exist_ok=True)
        model_url = None
        if model_replies is not None:
            model_ctx = serving(model_app(model_replies, delay=model_delay))
            model_url = model_ctx.__enter__()
            cleanups.append(lambda: model_ctx.__exit__(None, None, None))
        write_json(folder / "worker.json", child_bundle(model_url, **(child_over or {})))
        parent_url_for_model = None
        if parent_model:
            quiet_ctx = serving(model_app([QUIET]))
            parent_url_for_model = quiet_ctx.__enter__()
            cleanups.append(lambda: quiet_ctx.__exit__(None, None, None))
        children = {alias: {"bundle": "worker.json", **ref} for alias, ref in refs.items()}
        data = parent_bundle(
            tmp_path / "store", children, parent_url_for_model, agents={"max_children": max_children, "children": children}
        )
        write_json(folder / "boss.json", data)
        bundle = Bundle.model_validate(data)
        storage = SqliteStorageBackend(bundle, shared_across_threads=True)
        cleanups.append(storage.close)
        plain = Registry(bundle)
        api_commands = Commands(
            bundle, storage, plain, Executor(plain, storage, workspace_for=partial(workspace_dir, bundle))
        )
        api_app = create_app(bundle, storage, commands=api_commands)
        port = free_port()
        parent_url = f"http://127.0.0.1:{port}"  # nobody listens until (and unless) the API is served
        if api == "up":
            api_ctx = serving(api_app, port)
            api_ctx.__enter__()
            cleanups.append(lambda: api_ctx.__exit__(None, None, None))
        supervisor = Supervisor(
            bundle, storage,
            Supervision(base_dir=folder, self_api=parent_url, runner=ProcessRunner(start_timeout=30, grace=3.0), cycle_wait=30.0),
            **({"clock": clock} if clock is not None else {}),
        )
        registry = SupervisedRegistry(bundle, supervisor)
        executor = Executor(registry, storage, audit=bundle.audit, workspace_for=partial(workspace_dir, bundle))
        commands = Commands(
            bundle, storage, registry, executor,
            transport=_ScriptedTransport([json.dumps(parent_reply)] if parent_reply else []), supervisor=supervisor,
        )

        async def stop_all():
            for row in storage.query_lineage():
                pids.add(json.loads(row.handle)["pid"])
            for row in storage.query_lineage(open_only=True):
                await supervisor._runner.stop(row.handle)

        cleanups.append(stop_all)
        return Rig(bundle, storage, supervisor, commands, registry, executor, parent_url, folder, api_app)

    yield build
    for cleanup in reversed(cleanups):
        result = cleanup()
        if asyncio.iscoroutine(result):
            asyncio.run(result)
    leaked = []
    for pid in pids:
        deadline = time.monotonic() + 5
        while not gone(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        if not gone(pid):
            leaked.append(pid)
    assert not leaked, f"children left running: {leaked}"


async def test_spawn_task_and_report_back(rig_factory):
    rig = rig_factory({"worker": DETACHED}, model_replies=[REPORT])

    result = await rig.commands.run_now("k1", actor=ACTOR)

    assert result.error is None
    [row] = rig.storage.query_lineage()
    pid = rig.pid_of(row)
    assert pid != os.getpid() and row.alias == "worker" and row.reaped_at is None
    until(lambda: rig.results(), what="the child's result as an observation on the parent's push adapter")
    [observation] = rig.results()
    assert observation["source"] == "results"
    assert observation["fields"] == {"task": "t1", "result": "done"}
    assert await rig.supervisor._runner.alive(row.handle)
    os.kill(pid, 0)  # a process of its own, still there after the parent's cycle ended

    # The task and the reply travelled the two Agent APIs, and each store is its own file.
    async with rig.supervisor._runner.client(row.handle, row.api) as child:
        seen = (await child.get("/observations", params={"select": ["type", "fields"]})).json()["rows"]
    assert [(r["type"], r["fields"]) for r in seen] == [("task", {"job": "t1"})]
    assert (Path(row.store) / "worker.sqlite3").exists() and Path(row.store).parent.parent.name == "boss"

    # While it lives it holds the one place max_children allows, and a refused spawn starts nothing.
    with pytest.raises(ChildCapReached):
        await rig.supervisor.spawn("worker")
    assert [r.instance for r in rig.storage.query_lineage()] == [row.instance]


async def test_a_crashed_child_spares_the_parent(rig_factory):
    crash = {"method": "crash", "risk": "mutating", "approval": "auto", "handler": "tests.children_support:crash"}
    rig = rig_factory(
        {"worker": DETACHED}, model_replies=[CRASH],
        child_over={"capabilities": [*child_bundle()["capabilities"], crash]},
    )

    result = await rig.cycle(SPAWN)  # the child falls over inside the cycle it was asked to run

    [execution] = result.executions  # the parent's cycle finished; it was never taken down with it
    assert execution.outcome.value == "handler_error" and "did not answer POST /cycles" in execution.errors[0]
    [row] = rig.storage.query_lineage()
    assert gone(rig.pid_of(row)) and row.exit_state is ChildExit.exited  # the boundary found it gone and closed it
    with gzip.open(row.archive, "rt") as handle:  # its audit record, up to the moment it fell over, is kept
        stages = [json.loads(line)["checkpoint_stage"] for line in handle]
    assert CheckpointStage.proposed.value in stages and CheckpointStage.approved.value in stages
    assert not rig.results()


async def test_a_dead_parent_is_retried(rig_factory):
    rig = rig_factory({"worker": DETACHED}, model_replies=[REPORT], api="later")

    result = await rig.cycle(SPAWN)  # the parent's API is down: the child's report cannot land

    assert result.executions[0].outcome.value == "success"  # the spawn itself worked
    [row] = rig.storage.query_lineage()
    assert not rig.results() and await rig.supervisor._runner.alive(row.handle)  # up, and nothing was lost to the dead parent
    async with rig.supervisor._runner.client(row.handle, row.api) as child:
        cycles = (await child.get("/cycles")).json()["cycles"]
        detail = (await child.get(f"/cycles/{cycles[0]['cycle_id']}")).json()
    outcomes = [s["data"].get("outcome") for s in detail["stages"]]
    assert "handler_error" in outcomes  # the child's own ledger says the report failed

    with serving(rig.api_app, int(rig.parent_url.rsplit(":", 1)[1])):  # the parent comes back at the same address
        again = await rig.supervisor.start_cycle(row.instance, "again", wait=30)
        assert again["finished"] and again["error"] is None
        until(lambda: rig.results(), what="the child's retried report")
    assert rig.results()[0]["fields"] == {"task": "t1", "result": "done"}


async def test_a_slow_cycle_runs_on(rig_factory):
    calls = []
    model_ctx = serving(model_app([REPORT], calls, delay=1.5))
    model_url = model_ctx.__enter__()
    try:
        rig = rig_factory({"worker": DETACHED}, parent_reply=None)
        write_json(rig.folder / "worker.json", child_bundle(model_url))
        spawned = await rig.supervisor.spawn("worker")
        await rig.supervisor.hand_task(spawned.instance, "inbox", [{"job": "t1"}])

        started = await rig.supervisor.start_cycle(spawned.instance, "slow", wait=0.3)
        assert started == {"key": "slow", "finished": False}  # still running there; the parent moved on

        until(lambda: rig.results(), what="the report of a cycle its starter stopped waiting for")
        read = await rig.supervisor.start_cycle(spawned.instance, "slow", wait=30)
        assert read["finished"] and read["error"] is None
        assert len(calls) == 1  # the resend read the first command's result and started no second cycle
    finally:
        model_ctx.__exit__(None, None, None)


async def test_a_restart_reaps_the_orphans(rig_factory):
    rig = rig_factory({"worker": {}}, model_replies=[QUIET], parent_reply=None, parent_model=True)
    left = await rig.supervisor.spawn("worker")
    pid = rig.pid_of(rig.storage.get_lineage(left.instance))
    assert not gone(pid)

    # The parent "crashes": nothing reaps the child. A new process, with no memory, runs a cycle.
    restarted = subprocess.run(
        [sys.executable, "-m", "loom.core", str(rig.folder / "boss.json")],
        capture_output=True, text=True, timeout=120, cwd=Path(__file__).resolve().parent.parent,
    )

    assert restarted.returncode == 0, restarted.stderr
    assert f"reaped child {left.instance}" in restarted.stdout
    assert gone(pid)
    row = rig.storage.get_lineage(left.instance)
    assert row.exit_state is ChildExit.orphaned and Path(row.archive).exists()


async def test_ttl_reaps_a_real_process(rig_factory):
    rig = rig_factory({"worker": {**DETACHED, "ttl": "2h"}}, model_replies=[QUIET], parent_reply=None, clock=lambda: T0)
    spawned = await rig.supervisor.spawn("worker")
    pid = rig.pid_of(rig.storage.get_lineage(spawned.instance))

    assert await rig.supervisor.reap_boundary(Boundary.start, T0 + timedelta(hours=1)) == []
    assert not gone(pid)
    assert await rig.supervisor.reap_boundary(Boundary.start, T0 + timedelta(hours=3)) == [spawned.instance]

    assert gone(pid) and not await rig.supervisor._runner.alive(rig.storage.get_lineage(spawned.instance).handle)
    assert rig.storage.get_lineage(spawned.instance).exit_state is ChildExit.ttl


async def test_cycle_end_reaps_the_child(rig_factory):
    rig = rig_factory({"worker": {}}, model_replies=[REPORT])

    result = await rig.cycle(SPAWN)

    [row] = rig.storage.query_lineage()
    assert result.reaped == (row.instance,) and row.exit_state is ChildExit.parent_exit
    assert gone(rig.pid_of(row))
    assert len(rig.results()) == 1  # the report landed before its parent's cycle ended and took the child with it
    assert Path(row.archive).exists() and not Path(row.store).exists()


def _launch(tmp_path, bundle: dict) -> Launch:
    return Launch(alias="worker", instance="i1", bundle=bundle, source_dir=str(tmp_path), depth_remaining=0)


async def test_a_child_that_dies_at_start_says_why(tmp_path):
    with pytest.raises(RunnerError, match="exited with code") as failed:
        await ProcessRunner(start_timeout=30).start(_launch(tmp_path, {"name": "not a bundle"}), workdir=tmp_path / "w")
    assert "ValidationError" in str(failed.value)  # the child's own log, not a bare timeout


async def test_a_child_too_slow_to_start_is_killed(tmp_path):
    store = tmp_path / "s" / "w.sqlite3"
    bundle = Bundle.model_validate(child_bundle(None, storage={"options": {"path": str(store)}}))
    with pytest.raises(RunnerError, match="did not answer /health"):
        await ProcessRunner(start_timeout=0.05).start(_launch(tmp_path, bundle.model_dump(mode="json")), workdir=tmp_path / "w")

    # A child left running would finish starting and take its lock within a second or two.
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        assert not _lock_held(str(tmp_path / "w" / LOCK_NAME)), "the child that never answered is still starting up"
        time.sleep(0.1)

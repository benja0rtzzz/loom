"""A parent and its children as they run by default: each child an agent of its own inside the parent's process, over a real store
and behind its own Agent API (DESIGN.md §5, §10).

The parent here is this test process: a real SQLite store, its Agent API served over a real loopback socket (the file's one Loom
server, so a child's report lands where a child's report really would), and its `run_cycle` driven through `Commands`. Each child is
started by the supervisor's default runner, with a real HTTP model endpoint at the end of its `inference` (canned replies).
`tests/test_core_children.py` holds the policy (caps, depth, composition) against a runner double; the processes a runner can start
instead (a crash, a restart that finds its children) are `tests/test_core_runner_e2e.py`'s. Every wait is bounded, and every child a
test leaves is stopped and checked gone at teardown.
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path

import httpx
import pytest

from loom.contracts import Bundle, Principal, PrincipalKind
from loom.core import Commands, Supervision, Supervisor, run_cycle
from loom.core.children import Boundary, ChildCapReached, ChildNotLive, SupervisedRegistry
from loom.core.runner import InProcessRunner, Launch, RunnerError
from loom.safety.executor import Executor
from loom.safety.registry import Registry
from loom.storage import ChildExit, SqliteStorageBackend, workspace_dir

from .children_support import (
    QUIET, REPORT, Host, child_bundle, child_client, children_settled, eventually, free_port, model_app, parent_bundle, serving, write_json,  # noqa: F401  (a fixture)
)
from .test_core_loop import _ScriptedTransport
from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .one_certificate import one_certificate  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

pytestmark = pytest.mark.usefixtures("children_settled")  # every child these tests start is gone, with its work, when each ends
from .support import signed_app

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

    async def alive(self, row) -> bool:
        return await self.supervisor._runner.alive(row.handle)


@pytest.fixture(scope="module")
def host():
    with Host() as served:  # the file's one Loom server: each test serves its own parent from it
        yield served


@pytest.fixture
async def rig_factory(tmp_path, host):
    """Builds a parent over the default runner; stops whatever it left running and checks it is gone (in the loop the children ran in)."""
    cleanups = []
    rigs: list[Rig] = []

    def build(refs: dict[str, dict], *, parent_reply: dict | None = SPAWN, model_replies=None, model_delay: float = 0.0,
              child_over=None, api: str = "up", clock=None, max_children: int = 1, parent_model: bool = False, home: str = ".") -> Rig:
        """`api`: "up" serves the parent on the file's server, "own" on a server of its own (a second parent beside the first), "later"
        gives it an address nobody listens at yet."""
        root = tmp_path / home
        folder = root / "conf"
        (root / "store").mkdir(parents=True, exist_ok=True)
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
            root / "store", children, parent_url_for_model, agents={"max_children": max_children, "children": children}
        )
        write_json(folder / "boss.json", data)
        bundle = Bundle.model_validate(data)
        storage = SqliteStorageBackend(bundle, shared_across_threads=True)
        cleanups.append(storage.close)
        plain = Registry(bundle)
        api_commands = Commands(
            bundle, storage, plain, Executor(plain, storage, workspace_for=partial(workspace_dir, bundle))
        )
        api_app = signed_app(bundle, storage, commands=api_commands)
        if api == "own":
            own_ctx = serving(api_app)
            parent_url = own_ctx.__enter__()
            cleanups.append(lambda: own_ctx.__exit__(None, None, None))
        else:  # nobody listens at a "later" address until (and unless) the API is served there
            parent_url = host.use(api_app) if api == "up" else f"http://127.0.0.1:{free_port()}"
        supervisor = Supervisor(
            bundle, storage, Supervision(base_dir=folder, self_api=parent_url, cycle_wait=30.0, secrets=api_app.state.test_secrets),  # (the default runner)
            **({"clock": clock} if clock is not None else {}),
        )
        registry = SupervisedRegistry(bundle, supervisor)
        executor = Executor(registry, storage, audit=bundle.audit, workspace_for=partial(workspace_dir, bundle))
        commands = Commands(
            bundle, storage, registry, executor,
            transport=_ScriptedTransport([json.dumps(parent_reply)] if parent_reply else []), supervisor=supervisor,
        )

        rigs.append(Rig(bundle, storage, supervisor, commands, registry, executor, parent_url, folder, api_app))
        return rigs[-1]

    yield build
    host.use(None)
    leaked = []
    for rig in rigs:
        for row in rig.storage.query_lineage(open_only=True):  # (a detached child is left running on purpose: stopped here)
            await rig.supervisor._runner.stop(row.handle)
            if await rig.supervisor._runner.alive(row.handle):
                leaked.append(row.instance)
    for cleanup in reversed(cleanups):
        cleanup()
    assert not leaked, f"children left running: {leaked}"


async def test_spawn_task_and_report_back(rig_factory):
    rig = rig_factory({"worker": DETACHED}, model_replies=[REPORT])

    result = await rig.commands.run_now("k1", actor=ACTOR)

    assert result.error is None
    [row] = rig.storage.query_lineage()
    assert isinstance(rig.supervisor._runner, InProcessRunner)  # the default: no runner was named
    assert row.alias == "worker" and row.reaped_at is None
    await eventually(lambda: rig.results(), what="the child's result as an observation on the parent's push adapter")
    [observation] = rig.results()
    assert observation["source"] == "results"
    assert observation["fields"] == {"task": "t1", "result": "done"}
    assert await rig.alive(row)  # still running after the parent's cycle ended

    # The task and the reply travelled the two Agent APIs, and each store is its own file: the parent's log holds the result
    # and not the task, the child's the task and not the result.
    async with child_client(rig.supervisor, row) as child:
        seen = (await child.get("/observations", params={"select": ["type", "fields"]})).json()["rows"]
    assert [(r["type"], r["fields"]) for r in seen] == [("task", {"job": "t1"})]
    assert [r["type"] for r in rig.storage.query_observations(select=["type"], filter="true", limit=50).rows] == ["result"]
    assert (Path(row.store) / "worker.sqlite3").exists() and Path(row.store).parent.parent.name == "boss"

    # While it lives it holds the one place max_children allows, and a refused spawn starts nothing.
    with pytest.raises(ChildCapReached):
        await rig.supervisor.spawn("worker")
    assert [r.instance for r in rig.storage.query_lineage()] == [row.instance]


async def test_a_dead_parent_is_retried(rig_factory):
    rig = rig_factory({"worker": DETACHED}, model_replies=[REPORT], api="later")

    result = await rig.cycle(SPAWN)  # the parent's API is down: the child's report cannot land

    assert result.executions[0].outcome.value == "success"  # the spawn itself worked
    [row] = rig.storage.query_lineage()
    assert not rig.results() and await rig.alive(row)  # up, and nothing was lost to the dead parent
    async with child_client(rig.supervisor, row) as child:
        cycles = (await child.get("/cycles")).json()["cycles"]
        detail = (await child.get(f"/cycles/{cycles[0]['cycle_id']}")).json()
    outcomes = [s["data"].get("outcome") for s in detail["stages"]]
    assert "handler_error" in outcomes  # the child's own ledger says the report failed

    with serving(rig.api_app, int(rig.parent_url.rsplit(":", 1)[1])):  # the parent comes back at the same address
        again = await rig.supervisor.start_cycle(row.instance, "again", wait=30)
        assert again["finished"] and again["error"] is None
        await eventually(lambda: rig.results(), what="the child's retried report")
    assert rig.results()[0]["fields"] == {"task": "t1", "result": "done"}


async def test_a_slow_cycle_runs_on(rig_factory):
    calls = []
    model_ctx = serving(model_app([REPORT], calls, delay=1.0))
    model_url = model_ctx.__enter__()
    try:
        rig = rig_factory({"worker": DETACHED}, parent_reply=None)
        write_json(rig.folder / "worker.json", child_bundle(model_url))
        spawned = await rig.supervisor.spawn("worker")
        await rig.supervisor.hand_task(spawned.instance, "inbox", [{"job": "t1"}])

        started = await rig.supervisor.start_cycle(spawned.instance, "slow", wait=0.2)
        assert started == {"key": "slow", "finished": False}  # still running there; the parent moved on

        await eventually(lambda: rig.results(), what="the report of a cycle its starter stopped waiting for")
        for _ in range(100):  # (the cycle ends a moment after its report landed: the resend reads its result once it has)
            read = await rig.supervisor.start_cycle(spawned.instance, "slow", wait=30)
            if read["finished"]:
                break
            await asyncio.sleep(0.05)
        assert read["finished"] and read["error"] is None
        assert len(calls) == 1  # the resend read the first command's result and started no second cycle
    finally:
        model_ctx.__exit__(None, None, None)


async def test_ttl_reaps_a_running_child(rig_factory):
    rig = rig_factory({"worker": {**DETACHED, "ttl": "2h"}}, model_replies=[QUIET], parent_reply=None, clock=lambda: T0)
    spawned = await rig.supervisor.spawn("worker")
    row = rig.storage.get_lineage(spawned.instance)

    assert await rig.supervisor.reap_boundary(Boundary.start, T0 + timedelta(hours=1)) == []
    assert await rig.alive(row)
    assert await rig.supervisor.reap_boundary(Boundary.start, T0 + timedelta(hours=3)) == [spawned.instance]

    assert not await rig.alive(row)
    assert rig.storage.get_lineage(spawned.instance).exit_state is ChildExit.ttl


async def test_cycle_end_reaps_the_child(rig_factory):
    rig = rig_factory({"worker": {}}, model_replies=[REPORT])

    result = await rig.cycle(SPAWN)

    [row] = rig.storage.query_lineage()
    assert result.reaped == (row.instance,) and row.exit_state is ChildExit.parent_exit
    assert not await rig.alive(row)
    assert len(rig.results()) == 1  # the report landed before its parent's cycle ended and took the child with it
    assert Path(row.archive).exists() and not Path(row.store).exists()


def _report_of(who: str) -> dict:
    return {
        "proposals": [{"method": "report", "params": {"records": [{"task": who, "result": "done"}]}, "rationale": "r"}],
        "output": {"recommendation": "report back", "rationale": "r"},
    }


async def test_each_child_reports_to_its_parent(rig_factory):
    """The link a child reports through is its own, not the process's: the children of two parents in one process each reach theirs."""
    mine = rig_factory({"worker": DETACHED}, model_replies=[_report_of("mine")], parent_reply=None, home="a")
    yours = rig_factory({"worker": DETACHED}, model_replies=[_report_of("yours")], parent_reply=None, api="own", home="b")
    one, two = await mine.supervisor.spawn("worker"), await yours.supervisor.spawn("worker")
    for rig, child in ((mine, one), (yours, two)):
        await rig.supervisor.hand_task(child.instance, "inbox", [{"job": "go"}])
        assert (await rig.supervisor.start_cycle(child.instance, "go", wait=30))["finished"]

    await eventually(lambda: mine.results() and yours.results(), what="both parents to hear their child")

    assert [r["fields"] for r in mine.results()] == [{"task": "mine", "result": "done"}]
    assert [r["fields"] for r in yours.results()] == [{"task": "yours", "result": "done"}]  # and nothing crossed over


async def test_stopping_a_child_ends_its_cycle(rig_factory):
    """A reap stops a child that is mid-cycle: what it was doing is cancelled, its lock is dropped, and nothing of it answers."""
    calls = []
    model_ctx = serving(model_app([REPORT], calls, delay=2.0))
    model_url = model_ctx.__enter__()
    try:
        rig = rig_factory({"worker": DETACHED}, parent_reply=None)
        write_json(rig.folder / "worker.json", child_bundle(model_url))
        spawned = await rig.supervisor.spawn("worker")
        await rig.supervisor.hand_task(spawned.instance, "inbox", [{"job": "t1"}])
        row = rig.storage.get_lineage(spawned.instance)
        token = rig.supervisor._child_token(spawned.instance)  # (kept until the reap revokes it)
        assert (await rig.supervisor.start_cycle(spawned.instance, "stuck", wait=0.2))["finished"] is False
        await eventually(lambda: calls, what="the child to be at its model")

        await asyncio.wait_for(rig.supervisor.reap(spawned.instance), 10)

        assert not await rig.alive(row) and rig.storage.get_lineage(spawned.instance).exit_state is ChildExit.stopped
        with pytest.raises(RunnerError, match="not running here"):
            rig.supervisor._runner.client(row.handle, row.api, token)
    finally:
        model_ctx.__exit__(None, None, None)


async def test_a_restart_starts_children_again(rig_factory, tmp_path):
    """Children stop with their parent's process. A parent that starts again finds each detached child's row open, its runner gone,
    and starts the child from the row: the same instance in the same folder, so a persistent one finds its state by its tag."""
    rig = rig_factory({"keeper": {"persistence": "persistent", **DETACHED}, "reaper": {}}, model_replies=[QUIET], parent_reply=None,
                      max_children=2)
    kept = await rig.supervisor.spawn("keeper", tag="desk")
    await rig.supervisor.hand_task(kept.instance, "inbox", [{"job": "remember me"}])
    left = await rig.supervisor.spawn("reaper")
    before = rig.storage.get_lineage(kept.instance)

    # The process ends (what ended it is the test's to say): its runner and everything in it are gone, the store and the rows are not.
    for row in rig.storage.query_lineage(open_only=True):
        await rig.supervisor._runner.stop(row.handle)
    assert not await rig.alive(before)
    again = Supervisor(rig.bundle, rig.storage, Supervision(
        base_dir=rig.folder, self_api=rig.parent_url, cycle_wait=30.0, secrets=rig.api_app.state.test_secrets,
    ))

    reaped = await again.reap_boundary(Boundary.start, T0)

    assert reaped == [left.instance]  # a child that was to go with its cycle is not started again: its row closes
    assert rig.storage.get_lineage(left.instance).exit_state is ChildExit.exited
    row = rig.storage.get_lineage(kept.instance)
    assert row.reaped_at is None and row.instance == before.instance and row.store == before.store
    assert row.handle != before.handle and await again._runner.alive(row.handle)  # running again, found by a lock of this process
    async with child_client(again, row) as child:
        seen = (await child.get("/observations", params={"select": ["type", "fields"]})).json()["rows"]
    assert [(r["type"], r["fields"]) for r in seen] == [("task", {"job": "remember me"})]  # its own state, kept
    handed = await again.hand_task(kept.instance, "inbox", [{"job": "and this"}])  # and it takes a task
    assert [o["status"] for o in handed["records"]] == ["stored"]
    await again.reap(kept.instance)


RUN_PROGRAM = {
    "method": "run_program", "risk": "mutating", "approval": "auto", "handler": "tests.children_support:run_program",
    "params_schema": {"type": "object", "properties": {"binary": {"type": "string"}, "argument": {"type": "string"}}, "required": ["binary", "argument"]},
}


async def test_a_reap_ends_cycle_and_program(rig_factory, tmp_path):
    """A reap stops the child's work, not only its store: the cycle it was in the middle of ends, and so does the program a harness
    call of that cycle started."""
    program, pidfile = tmp_path / "program", tmp_path / "pid"
    program.write_text(f'#!/bin/sh\necho $$ > "{pidfile}"\nexec sleep 120\n')
    program.chmod(0o755)
    run = {
        "proposals": [{"method": "run_program", "params": {"binary": str(program), "argument": "x"}, "rationale": "r"}],
        "output": {"recommendation": "run it", "rationale": "r"},
    }
    rig = rig_factory({"worker": DETACHED}, model_replies=[run], parent_reply=None, child_over={"capabilities": [*child_bundle()["capabilities"], RUN_PROGRAM]})
    spawned = await rig.supervisor.spawn("worker")
    await rig.supervisor.hand_task(spawned.instance, "inbox", [{"job": "t1"}])
    cycle = await rig.supervisor.start_cycle(spawned.instance, "k1", wait=0.2)
    assert cycle["finished"] is False  # in flight: the program is running
    await eventually(lambda: pidfile.exists() and pidfile.read_text().strip(), what="the program started")
    pid = int(pidfile.read_text())
    os.kill(pid, 0)
    runner = rig.supervisor._runner
    [entry] = runner._running.values()
    in_flight = [c for c in entry.calls if not c.done()]
    assert in_flight  # the child's cycle is a request it is serving

    await asyncio.wait_for(rig.supervisor.reap(spawned.instance), 20)  # (the cycle is ended, not waited for: it would run two minutes)

    assert all(c.done() for c in in_flight) and runner._running == {}  # its cycle ended with it
    await eventually(lambda: _gone(pid), timeout=5, what="the program the cycle called to end")


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def _spy_launches(supervisor) -> list[Launch]:
    """Every `Launch` the supervisor's runner is handed from here on: the child's reply token is in it, and nowhere else."""
    launches: list[Launch] = []
    start = supervisor._runner.start

    async def spy(launch: Launch, *, workdir: Path):
        launches.append(launch)
        return await start(launch, workdir=workdir)

    supervisor._runner.start = spy
    return launches


async def test_a_child_signs_in_to_its_parent(rig_factory):
    """Parent and child each sign in to the other with its own token: the parent's reaches the child, and the child's reply
    token reaches the parent, but neither is taken for the other's, and a request with no token is refused."""
    rig = rig_factory({"worker": DETACHED}, parent_reply=None)
    launches = _spy_launches(rig.supervisor)
    spawned = await rig.supervisor.spawn("worker")
    row = rig.storage.get_lineage(spawned.instance)
    reply = launches[0].parent.token
    try:
        async with child_client(rig.supervisor, row) as child:
            assert (await child.get("/status")).status_code == 200
        async with rig.supervisor._runner.client(row.handle, row.api, "") as anonymous:
            assert (await anonymous.get("/status")).status_code == 401
        async with rig.supervisor._runner.client(row.handle, row.api, reply) as replied:
            assert (await replied.get("/status")).status_code == 401  # the child's own reply token is not a caller of the child
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=rig.api_app), base_url="http://127.0.0.1",
            headers={"Authorization": f"Bearer {reply}"},
        ) as parent:
            assert (await parent.get("/status")).status_code == 200
    finally:
        await rig.supervisor.reap(spawned.instance)


async def test_a_reaped_child_token_is_refused(rig_factory):
    """Reaping a child revokes the token it reports with and drops the copy the parent sent it with: the parent refuses
    the reply from then on, and no token is kept for the child."""
    rig = rig_factory({"worker": DETACHED}, parent_reply=None)
    launches = _spy_launches(rig.supervisor)
    spawned = await rig.supervisor.spawn("worker")
    reply = launches[0].parent.token
    await rig.supervisor.reap(spawned.instance)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rig.api_app), base_url="http://127.0.0.1",
        headers={"Authorization": f"Bearer {reply}"},
    ) as parent:
        assert (await parent.get("/status")).status_code == 401
    with pytest.raises(ChildNotLive, match="did not spawn it"):
        rig.supervisor._child_token(spawned.instance)

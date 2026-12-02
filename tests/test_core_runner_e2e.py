"""`ProcessRunner`, the runner a parent names to run its children as processes of their own (for a day they run on other machines):
the only tests of this suite that start a child as a process. A child that falls over takes nothing of its parent's down, a
restarted parent finds its children again by their locks and stops them, and a child that cannot come up says why. The rest of
what a runner does (how a child is found before and after it is up, and stopped when it will not go) is shown without a process,
by holding the lock a child would hold. Every wait is bounded, and each test stops what it started and fails if a process is left.
"""

from __future__ import annotations

import asyncio
import fcntl
import gzip
import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

import pytest

from loom.audit import CheckpointStage
from loom.contracts import Bundle, Principal, PrincipalKind
from loom.core import Commands
from loom.core import Supervision, Supervisor, run_cycle
from loom.core import runner as runner_module
from loom.core.children import Boundary, SupervisedRegistry
from loom.core.runner import LOCK_NAME, Launch, ProcessRunner, RunnerError, _lock_held
from loom.safety.executor import Executor
from loom.safety.registry import Registry
from loom.storage import ChildExit, SqliteStorageBackend, workspace_dir

from .children_support import CRASH, REPORT, child_bundle, model_app, parent_bundle, serving, write_json, until
from .test_core_loop import _ScriptedTransport
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)
from .one_certificate import one_certificate  # noqa: F401  (a fixture)

from .support import signed_app

ACTOR = Principal(id="test", kind=PrincipalKind.service)
T0 = datetime(2026, 3, 1, 9, 0, tzinfo=timezone.utc)
SPAWN = {
    "proposals": [{"method": "spawn_worker", "params": {"child": "worker", "task": [{"job": "t1"}]}, "rationale": "r"}],
    "output": {"recommendation": "spawn", "rationale": "r"},
}
CRASHING = {"method": "crash", "risk": "mutating", "approval": "auto", "handler": "tests.children_support:crash"}


def _gone(pid: int) -> bool:
    try:
        os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


class Parent:
    """A parent whose children are processes: a store of its own, `ProcessRunner` named for it, and a child bundle in a folder beside."""

    def __init__(self, tmp_path: Path, model_url: str | None, *, runner: ProcessRunner, ref: dict, over: dict | None = None,
                 api: str | None = None) -> None:
        self.folder = tmp_path / "conf"
        (tmp_path / "store").mkdir()
        write_json(self.folder / "worker.json", child_bundle(model_url, **(over or {})))
        children = {"worker": {"bundle": "worker.json", **ref}}
        data = parent_bundle(tmp_path / "store", children, agents={"children": children})
        write_json(self.folder / "boss.json", data)
        self.bundle = Bundle.model_validate(data)
        self.storage = SqliteStorageBackend(self.bundle, shared_across_threads=True)
        self.runner, self.api = runner, api
        self.secrets = None  # the store its served API checks callers in, once one serves it (`supervise`)
        self.supervisor = self.supervise(runner)
        self.pids: set[int] = set()

    def supervise(self, runner: ProcessRunner) -> Supervisor:
        return Supervisor(self.bundle, self.storage, Supervision(
            base_dir=self.folder, runner=runner, self_api=self.api, cycle_wait=30.0, secrets=self.secrets,
        ))

    def results(self) -> list[dict]:
        return self.storage.query_observations(select=["source", "fields"], filter="type == 'result'", limit=50).rows

    def note(self) -> None:
        self.pids |= {json.loads(row.handle)["pid"] for row in self.storage.query_lineage() if "pid" in json.loads(row.handle)}


@pytest.fixture
def parents(tmp_path):
    """Parents over processes; whatever they left running is stopped at teardown and checked gone."""
    made: list[Parent] = []

    def build(model_url=None, *, runner=None, ref=None, over=None, api: str | None = None) -> Parent:
        made.append(Parent(tmp_path, model_url, runner=runner or ProcessRunner(start_timeout=30, grace=3.0), ref=ref or {}, over=over, api=api))
        return made[-1]

    yield build
    leaked: list[int] = []
    for parent in made:
        parent.note()
        for row in parent.storage.query_lineage(open_only=True):
            asyncio.run(ProcessRunner(grace=3.0).stop(row.handle))
        parent.storage.close()
        for pid in parent.pids:
            deadline = time.monotonic() + 5
            while not _gone(pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            if not _gone(pid):
                leaked.append(pid)
    assert not leaked, f"children left running: {leaked}"


async def test_a_crashed_child_spares_the_parent(parents):
    with serving(model_app([CRASH])) as model_url:
        parent = parents(model_url, ref={"on_parent_exit": "detach"}, over={"capabilities": [*child_bundle()["capabilities"], CRASHING]})
        registry = SupervisedRegistry(parent.bundle, parent.supervisor)
        executor = Executor(registry, parent.storage, audit=parent.bundle.audit, workspace_for=partial(workspace_dir, parent.bundle))

        result = await run_cycle(  # the child falls over inside the cycle it was asked to run
            parent.bundle, parent.storage, registry, executor, actor=ACTOR,
            transport=_ScriptedTransport([json.dumps(SPAWN)]), supervisor=parent.supervisor,
        )

    [execution] = result.executions  # the parent's cycle finished; it was never taken down with it
    assert execution.outcome.value == "handler_error" and "did not answer POST /cycles" in execution.errors[0]
    [row] = parent.storage.query_lineage()
    assert _gone(json.loads(row.handle)["pid"]) and row.exit_state is ChildExit.exited  # the boundary found it gone and closed it
    with gzip.open(row.archive, "rt") as handle:  # its audit record, up to the moment it fell over, is kept
        stages = [json.loads(line)["checkpoint_stage"] for line in handle]
    assert CheckpointStage.proposed.value in stages and CheckpointStage.approved.value in stages
    assert not parent.storage.query_observations(select=["source"], filter="type == 'result'", limit=5).rows


class _WatchedStart(ProcessRunner):
    """Asks, at the first instant the start can look (the child has only just been forked and is still importing), whether the child is
    already alive to its lock."""

    held_at_birth: bool | None = None
    recorded_at_birth: str | None = None

    async def _await_health(self, proc, api, log_path):
        lock = log_path.parent / LOCK_NAME
        self.held_at_birth, self.recorded_at_birth = _lock_held(str(lock)), lock.read_text()
        await super()._await_health(proc, api, log_path)


async def test_a_restart_finds_its_children(parents, tmp_path):
    """A child is alive to its lock from the instant it exists, and so findable by a parent that was killed there and restarted with
    no memory: that parent stops it through the handle it has (the lock alone), once, and keeps its audit record. Before that, the
    child did its task and reported to its parent's API over the network, as a child on another machine would."""
    watched = _WatchedStart(start_timeout=60, grace=3.0)
    with serving(model_app([REPORT])) as model_url:
        parent = parents(model_url, runner=watched)
        plain = Registry(parent.bundle)
        app = signed_app(parent.bundle, parent.storage, commands=Commands(
            parent.bundle, parent.storage, plain, Executor(plain, parent.storage, workspace_for=partial(workspace_dir, parent.bundle))))
        with serving(app) as api:
            parent.api, parent.secrets = api, app.state.test_secrets
            parent.supervisor = parent.supervise(watched)
            result = await parent.supervisor.request_spawn("worker", task=[{"job": "t1"}])
            assert result["cycle"]["finished"] and result["cycle"]["error"] is None
            until(parent.results, what="the process child's report as an observation on the parent's API")
    assert parent.results()[0]["fields"] == {"task": "t1", "result": "done"}
    spawned_row = parent.storage.get_lineage(result["instance"])
    pid, lock = json.loads(spawned_row.handle)["pid"], Path(spawned_row.store) / LOCK_NAME
    parent.note()

    # No moment, however early, at which the child runs and its lock is not held; and it names its pid already.
    assert watched.held_at_birth is True and watched.recorded_at_birth == str(pid) and lock.read_text() == str(pid)
    assert spawned_row.handle == json.dumps({"pid": pid, "lock": str(lock)}) and json.loads(watched.locate(lock.parent)) == {"lock": str(lock)}
    with pytest.raises(RunnerError, match="already runs"):  # one folder, one child
        await watched.start(Launch(alias="worker", instance="i2", bundle={}, source_dir=str(parent.folder), depth_remaining=0), workdir=lock.parent)
    assert await watched.alive(spawned_row.handle)  # and the refusal touched nothing of the first

    # The parent is killed after the child came up and before its row was filled in: the row names the child by its lock alone.
    parent.storage.update_lineage_endpoint(result["instance"], handle=watched.locate(lock.parent), api=None)
    again = parent.supervise(ProcessRunner(grace=3.0))  # a new parent: no runner, no handle, nothing remembered

    reaped = await again.reap_boundary(Boundary.start, T0)

    assert reaped == [result["instance"]] and _gone(pid) and not _lock_held(str(lock))
    row = parent.storage.get_lineage(result["instance"])
    assert row.exit_state is ChildExit.orphaned and Path(row.archive).exists()


_POPEN = subprocess.Popen


def _child_is(monkeypatch, program: str) -> None:
    """What the runner starts is this program: how a runner reports a child that will not come up does not depend on what the child is."""
    monkeypatch.setattr(runner_module.subprocess, "Popen", lambda argv, **kw: _POPEN([sys.executable, "-c", program], **kw))


async def test_a_child_that_cannot_start_says_why(tmp_path, monkeypatch):
    launch = Launch(alias="worker", instance="i1", bundle={}, source_dir=str(tmp_path), depth_remaining=0)

    _child_is(monkeypatch, "print('ValidationError: the launch is not a bundle'); raise SystemExit(3)")
    with pytest.raises(RunnerError, match="exited with code 3") as failed:
        await ProcessRunner(start_timeout=30).start(launch, workdir=tmp_path / "w")
    assert "ValidationError" in str(failed.value)  # the child's own log, not a bare timeout

    _child_is(monkeypatch, "import time; time.sleep(120)")  # one that never answers
    with pytest.raises(RunnerError, match="did not answer /health"):
        await ProcessRunner(start_timeout=0.3).start(launch, workdir=tmp_path / "slow")
    pid = int((tmp_path / "slow" / LOCK_NAME).read_text())
    for _ in range(100):  # it is killed with its group, and its lock goes with it
        if _gone(pid) and not _lock_held(str(tmp_path / "slow" / LOCK_NAME)):
            break
        await asyncio.sleep(0.05)
    assert _gone(pid) and not _lock_held(str(tmp_path / "slow" / LOCK_NAME))


def _launch(tmp_path: Path) -> Launch:
    return Launch(alias="worker", instance="i1", bundle={}, source_dir=str(tmp_path), depth_remaining=0)


async def test_a_lock_never_names_a_predecessor(tmp_path, monkeypatch):
    """A persistent child's folder holds its predecessor's pid, and a reader that knows only the lock (a parent restarted at this
    instant) would signal whatever that pid is now: the lock is cut the moment it is held, before the child is forked."""
    workdir = tmp_path / "w"
    workdir.mkdir()
    (workdir / LOCK_NAME).write_text("4242424242")
    seen: list[str] = []

    def fork(argv, **kw):
        seen.append((workdir / LOCK_NAME).read_text())
        raise OSError("no process is started by this test")

    monkeypatch.setattr(runner_module.subprocess, "Popen", fork)
    with pytest.raises(OSError, match="no process"):
        await ProcessRunner().start(_launch(tmp_path), workdir=workdir)
    assert seen == [""] and not _lock_held(str(workdir / LOCK_NAME))  # and the failed start left the folder free


async def test_a_held_lock_refuses_a_second_child(tmp_path):
    workdir = tmp_path / "w"
    workdir.mkdir()
    fd = os.open(workdir / LOCK_NAME, os.O_RDWR | os.O_CREAT)  # what a child of that folder would hold
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        with pytest.raises(RunnerError, match="already runs"):
            await ProcessRunner().start(_launch(tmp_path), workdir=workdir)  # refused before anything starts
    finally:
        os.close(fd)
    assert not _lock_held(str(workdir / LOCK_NAME))


async def test_sigterm_ignored_means_sigkill(tmp_path, monkeypatch):
    lock = str(tmp_path / "stubborn.lock")
    fd = os.open(lock, os.O_RDWR | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)  # the child's: held until SIGKILL "ends" it
    sent: list[int] = []

    def killpg(pid: int, sig: int) -> None:
        sent.append(sig)
        if sig == signal.SIGKILL:
            os.close(fd)  # the polite signal was ignored; the other one ends the child, and its lock with it

    monkeypatch.setattr(runner_module.os, "killpg", killpg)
    monkeypatch.setattr(runner_module, "_reap_zombie", lambda pid: -signal.SIGKILL)
    started = time.monotonic()

    code = await ProcessRunner(grace=0.3).stop(json.dumps({"pid": 4242, "lock": lock}))

    assert sent == [signal.SIGTERM, signal.SIGKILL] and code == -signal.SIGKILL
    assert 0.3 <= time.monotonic() - started < 4 and not _lock_held(lock)


async def test_stopping_a_stopped_child_is_fine(tmp_path):
    runner = ProcessRunner(grace=0.3)
    nobody = json.dumps({"lock": str(tmp_path / "never-started.lock")})
    assert await runner.stop(nobody) is None and not await runner.alive(nobody)
    assert await asyncio.wait_for(runner.stop(nobody), 2) is None  # and as often as asked

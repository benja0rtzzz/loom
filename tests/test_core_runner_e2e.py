"""`ProcessRunner` against real processes: how a child is found before and after it is up, and
stopped when it will not go. Every wait is bounded, and each test stops what it started and fails
if a process is left (a child that outlives its test is the bug these tests exist to catch).
"""

from __future__ import annotations

import asyncio
import json
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from loom.contracts import Bundle
from loom.core.runner import LOCK_NAME, Launch, ProcessRunner, RunnerError, _lock_held

from .children_support import child_bundle

# A stand-in child that holds its lock, ignores the polite signal and says when it is ready.
STUBBORN = (
    "import fcntl, os, signal, sys, time\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT)\n"
    "fcntl.flock(fd, fcntl.LOCK_EX)\n"
    "print('ready', flush=True)\n"
    "time.sleep(120)\n"
)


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


def _launch(tmp_path: Path) -> Launch:
    bundle = Bundle.model_validate(child_bundle(None, storage={"options": {"path": str(tmp_path / "s" / "w.sqlite3")}}))
    return Launch(alias="worker", instance="i1", bundle=bundle.model_dump(mode="json"), source_dir=str(tmp_path), depth_remaining=0)


class _WatchedStart(ProcessRunner):
    """Asks, at the first instant the start can look (the child has only just been forked and is
    still importing), whether the child is already alive to its lock."""

    held_at_birth: bool | None = None
    recorded_at_birth: str | None = None

    async def _await_health(self, proc, api, log_path):
        lock = log_path.parent / LOCK_NAME
        self.held_at_birth, self.recorded_at_birth = _lock_held(str(lock)), lock.read_text()
        await super()._await_health(proc, api, log_path)


async def test_a_child_is_locked_from_birth(tmp_path):
    runner = _WatchedStart(start_timeout=60, grace=3.0)
    workdir = tmp_path / "w"
    workdir.mkdir()
    (workdir / LOCK_NAME).write_text("99999999999")  # a predecessor's pid, longer than any this child can have
    started = await runner.start(_launch(tmp_path), workdir=workdir)
    pid = json.loads(started.handle)["pid"]
    try:
        # A parent killed here would leave a child that a restarted one finds by this lock: there is
        # no moment, however early, at which the child runs and its lock is not held.
        assert runner.held_at_birth is True and runner.recorded_at_birth == str(pid)  # and it names its pid already
        assert started.handle == json.dumps({"pid": pid, "lock": str(workdir / LOCK_NAME)})
        assert json.loads(runner.locate(workdir)) == {"lock": str(workdir / LOCK_NAME)}  # what a row written first carries
        assert (workdir / LOCK_NAME).read_text() == str(pid)
    finally:
        # Stopped through the handle a restarted parent has, which names the lock and no pid.
        await runner.stop(runner.locate(workdir))
    assert _gone(pid) and not await runner.alive(runner.locate(workdir))


async def test_a_held_lock_refuses_a_second_child(tmp_path):
    runner = ProcessRunner(start_timeout=60, grace=3.0)
    workdir = tmp_path / "w"
    first = await runner.start(_launch(tmp_path), workdir=workdir)
    try:
        with pytest.raises(RunnerError, match="already runs"):
            await runner.start(_launch(tmp_path), workdir=workdir)  # one folder, one child
        assert await runner.alive(first.handle)  # and the refusal touched nothing of the first
    finally:
        await runner.stop(first.handle)
    assert not await runner.alive(first.handle)


async def test_sigterm_ignored_means_sigkill(tmp_path):
    lock = str(tmp_path / "stubborn.lock")
    proc = subprocess.Popen(
        [sys.executable, "-c", STUBBORN, lock], stdout=subprocess.PIPE, text=True, start_new_session=True
    )
    try:
        assert proc.stdout is not None and select.select([proc.stdout], [], [], 15)[0]  # bounded: it says so, or the test fails
        assert proc.stdout.readline().strip() == "ready"
        assert _lock_held(lock)
        runner = ProcessRunner(grace=0.3)

        started = time.monotonic()
        code = await runner.stop(json.dumps({"pid": proc.pid, "lock": lock}))

        assert code == -signal.SIGKILL  # the polite signal was ignored, so the other one ended it
        assert time.monotonic() - started < 4 and not _lock_held(lock)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)
        assert proc.stdout is not None
        proc.stdout.close()


async def test_stopping_a_stopped_child_is_fine(tmp_path):
    runner = ProcessRunner(grace=0.3)
    nobody = json.dumps({"lock": str(tmp_path / "never-started.lock")})
    assert await runner.stop(nobody) is None and not await runner.alive(nobody)
    assert await asyncio.wait_for(runner.stop(nobody), 2) is None  # and as often as asked

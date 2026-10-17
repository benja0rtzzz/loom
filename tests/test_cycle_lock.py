"""The store's cycle lock (`storage/cycle_lock.py`): any cycle on a store, in any
process, is refused while another holds it, and the refusal names the holder.

The cross-process tests use a real second process and no sleeps: the holder
prints a line once it holds the lock and then blocks reading stdin, so the parent
reads that line before it asks, and releases the holder by closing its stdin (or
kills it, for the crash). What the lock guards is `run_cycle` itself, so the
last tests ask a held store for a cycle by each path that runs one: a command, a
host calling `run_cycle`, and `python -m loom.core`.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from contextlib import contextmanager
from pathlib import Path

import pytest

from loom.contracts import StorageConfig
from loom.core import run_cycle
from loom.core.__main__ import _run
from loom.core.commands import CycleRunning
from loom.storage import CycleLockUnavailable, cycle_lock

from .test_core_commands import ACTOR, _Down, _rig, finance_bundle

_HOLDER = """
import sys
from pathlib import Path
from loom.storage import cycle_lock

with cycle_lock.hold(Path(sys.argv[1]), sys.argv[2]):
    print("held", flush=True)
    sys.stdin.read()  # until the parent closes our stdin
"""

_ASKER = """
import sys
from pathlib import Path
from loom.storage import CycleRunning, cycle_lock

try:
    with cycle_lock.hold(Path(sys.argv[1]), sys.argv[2]):
        print("held")
except CycleRunning as exc:
    print("refused", exc.cycle_id)
"""


@contextmanager
def _other_process_holding(db_path: Path, cycle_id: str):
    """A second process holding the cycle lock on `db_path` until the block ends or the test kills it."""
    proc = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(db_path), cycle_id],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    try:
        assert proc.stdout.readline().strip() == "held"  # blocks until the child holds it
        yield proc
    finally:
        if proc.poll() is None:
            proc.stdin.close()  # the child's read ends and it releases
        proc.wait()


def _ask_from_another_process(db_path: Path, cycle_id: str) -> str:
    done = subprocess.run(
        [sys.executable, "-c", _ASKER, str(db_path), cycle_id], capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


def test_a_second_open_is_refused_in_process(tmp_path):
    db = tmp_path / "s.sqlite3"
    with cycle_lock.hold(db, "cycle-1"):
        with pytest.raises(CycleRunning) as refused, cycle_lock.hold(db, "cycle-2"):
            pass
        assert refused.value.cycle_id == "cycle-1" and "cycle-1" in str(refused.value)
    with cycle_lock.hold(db, "cycle-2"):  # released with the block
        pass


def test_the_same_cycle_passes_through(tmp_path):
    db = tmp_path / "s.sqlite3"
    with cycle_lock.hold(db, "cycle-1"):
        with cycle_lock.hold(db, "cycle-1"):  # a command holds it, then `run_cycle` asks for its own cycle
            pass
        with pytest.raises(CycleRunning) as refused, cycle_lock.hold(db, "cycle-2"):
            pass
        assert refused.value.cycle_id == "cycle-1"  # the inner exit released nothing
    with cycle_lock.hold(db, "cycle-2"):
        pass


def test_another_process_holds_the_store(tmp_path):
    db = tmp_path / "s.sqlite3"
    with _other_process_holding(db, "cycle-elsewhere") as holder:
        with pytest.raises(CycleRunning) as refused, cycle_lock.hold(db, "cycle-mine"):
            pass
        assert refused.value.cycle_id == "cycle-elsewhere"
        holder.stdin.close()
        holder.wait()
    with cycle_lock.hold(db, "cycle-mine"):  # it let go when it finished
        pass


def test_a_pid_must_match_the_cycle_id(tmp_path):
    db = tmp_path / "s.sqlite3"
    with _other_process_holding(db, "cycle-1"):
        with pytest.raises(CycleRunning) as refused, cycle_lock.hold(db, "cycle-1"):
            pass  # the pass-through is for the process that holds the id, not for any caller naming it
        assert refused.value.cycle_id == "cycle-1"


def test_a_refused_caller_waits_for_the_name(tmp_path, monkeypatch):
    """The holder has the lock and has not named itself yet: a refused caller must not read the
    name now (empty, or a dead holder's). It waits on the mutex until the holder has written it."""
    db = tmp_path / "s.sqlite3"
    paused, proceed, release = threading.Event(), threading.Event(), threading.Event()
    real_truncate = os.ftruncate

    def pausing_truncate(fd, length):  # the first step of writing the name, after the lock is taken
        paused.set()
        proceed.wait()
        return real_truncate(fd, length)

    monkeypatch.setattr(cycle_lock.os, "ftruncate", pausing_truncate)

    def holder():
        with cycle_lock.hold(db, "cycle-1"):
            release.wait()

    outcome = []

    def asker():
        try:
            with cycle_lock.hold(db, "cycle-2"):
                outcome.append("held")
        except CycleRunning as exc:
            outcome.append(exc.cycle_id)

    holding = threading.Thread(target=holder, daemon=True)  # daemon: a failing assert must not hang the exit
    asking = threading.Thread(target=asker, daemon=True)
    holding.start()
    try:
        assert paused.wait(timeout=30)  # a bound against a hang; the holder is paused, not slept for
        asking.start()
        asking.join(timeout=0.3)
        # Blocked on the mutex until `proceed`: it cannot have answered, so this holds however slow the
        # machine. Without the mutex it fails the lock at once and answers "unknown".
        assert asking.is_alive(), f"answered before the holder named itself: {outcome}"
        proceed.set()
        asking.join(timeout=30)  # the holder lets go of the lock only after this: `release` is still unset
    finally:
        proceed.set()
        release.set()
    holding.join(timeout=30)
    assert outcome == ["cycle-1"]


def test_a_failed_name_write_frees_the_lock(tmp_path, monkeypatch):
    db = tmp_path / "s.sqlite3"

    def disk_full(fd, data, offset):
        raise OSError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr(cycle_lock.os, "pwrite", disk_full)
        with pytest.raises(OSError, match="disk full"), cycle_lock.hold(db, "cycle-1"):
            pass

    with cycle_lock.hold(db, "cycle-2"):  # a descriptor leaked by the failure would still hold the lock
        pass


async def test_without_fcntl_no_cycle_starts(tmp_path, monkeypatch):
    transport = _Down()
    commands, storage, bundle = _rig(tmp_path, transport)
    registry, executor = commands._registry, commands._executor
    monkeypatch.setitem(sys.modules, "fcntl", None)  # `import fcntl` now fails, as on a platform without it

    with pytest.raises(CycleLockUnavailable, match=sys.platform):
        await run_cycle(bundle, storage, registry, executor, actor=ACTOR, transport=transport)

    assert transport.calls == 0  # refused with its reason, never run without the guard
    assert not any(p.name.endswith((".cycle-lock", ".cycle-id")) for p in storage.path.parent.iterdir())


def test_a_crashed_holder_frees_the_store(tmp_path):
    db = tmp_path / "s.sqlite3"
    with _other_process_holding(db, "cycle-dead") as holder:
        holder.kill()
        holder.wait()

    with cycle_lock.hold(db, "cycle-alive"):  # the OS dropped the lock with the process
        # The dead holder's name is still in the file, but never offered: a refused caller
        # is told who holds the lock now.
        assert _ask_from_another_process(db, "cycle-third") == "refused cycle-alive"


async def test_command_refused_by_another_process(tmp_path):
    transport = _Down()
    commands, storage, bundle = _rig(tmp_path, transport)
    registry, executor = commands._registry, commands._executor
    with _other_process_holding(storage.path, "cycle-elsewhere"):
        with pytest.raises(CycleRunning) as by_command:
            await commands.run_now("k1", actor=ACTOR)
        with pytest.raises(CycleRunning) as by_host:
            await run_cycle(bundle, storage, registry, executor, actor=ACTOR, transport=transport)
        assert by_command.value.cycle_id == by_host.value.cycle_id == "cycle-elsewhere"
        assert storage.get_cycle_command("k1") is None  # a refusal spends no key
        assert transport.calls == 0 and storage.query_cycle_records() == []

    assert (await commands.run_now("k1", actor=ACTOR)).error is None  # the key was still free


async def test_scheduled_cycle_is_refused_too(tmp_path, monkeypatch, capsys):
    """`python -m loom.core` over a held store exits 1 and names the running cycle."""
    store = tmp_path / "cli.sqlite3"
    bundle = finance_bundle(tmp_path / "inbox").model_copy(
        update={"storage": StorageConfig(options={"path": str(store)})}
    )
    transport = _Down()
    monkeypatch.setattr("loom.core.__main__.load_bundle", lambda path: bundle)
    monkeypatch.setattr("loom.core.__main__.build_transport", lambda cfg: transport)
    with _other_process_holding(store, "cycle-elsewhere"):
        assert await _run("bundle.yaml") == 1

    err = capsys.readouterr().err
    assert "refused" in err and "cycle-elsewhere" in err
    assert transport.calls == 0


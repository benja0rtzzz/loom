"""The store's cycle lock (`storage/cycle_lock.py`): any cycle on a store, in any
process, is refused while another holds it, and the refusal names the holder.

The cross-process tests use a real second process and no sleeps: the holder
prints a line once it holds the lock and then blocks reading stdin, so the parent
reads that line before it asks. Importing Loom is most of what a process costs, so
one such process serves the file (`other_process`: it takes the lock, lets it go and
asks for it on a line each); the crash, which kills its holder, gets a process of its
own. What the lock guards is `run_cycle` itself, so the last tests ask a held store for
a cycle by each path that runs one: a command, a host calling `run_cycle`, and
`python -m loom.core`.
"""

from __future__ import annotations

import json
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
from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_HOLDER = """
import sys
from pathlib import Path
from loom.storage import cycle_lock

with cycle_lock.hold(Path(sys.argv[1]), sys.argv[2]):
    print("held", flush=True)
    sys.stdin.read()  # until the parent closes our stdin
"""

_HELPER = """
import json, sys
from pathlib import Path
from loom.storage import CycleRunning, cycle_lock

held = {}
for line in sys.stdin:  # until the parent closes our stdin
    verb, db, cycle = json.loads(line)
    if verb == "hold":
        held[db] = cycle_lock.hold(Path(db), cycle)
        held[db].__enter__()
        print("held", flush=True)
    elif verb == "release":
        held.pop(db).__exit__(None, None, None)
        print("released", flush=True)
    else:
        try:
            with cycle_lock.hold(Path(db), cycle):
                print("held", flush=True)
        except CycleRunning as exc:
            print("refused", exc.cycle_id, flush=True)
"""


class _Hold:
    """The lock another process holds for the block that made it: `release` lets it go sooner."""

    def __init__(self, helper: _Helper, db_path: Path) -> None:
        self._helper, self._db, self.held = helper, str(db_path), True

    def release(self) -> None:
        assert self._helper.say("release", self._db, "-") == "released"
        self.held = False


class _Helper:
    """One process that holds and asks for the cycle lock when told to, a line each."""

    def __init__(self) -> None:
        self._proc = subprocess.Popen(
            [sys.executable, "-c", _HELPER], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )

    def say(self, verb: str, db_path: str, cycle_id: str) -> str:
        self._proc.stdin.write(json.dumps([verb, db_path, cycle_id]) + "\n")
        self._proc.stdin.flush()
        return self._proc.stdout.readline().strip()  # blocks until the process has done it

    @contextmanager
    def holding(self, db_path: Path, cycle_id: str):
        """The other process holding the cycle lock on `db_path` until the block ends or the test lets it go."""
        assert self.say("hold", str(db_path), cycle_id) == "held"
        hold = _Hold(self, db_path)
        try:
            yield hold
        finally:
            if hold.held:
                hold.release()

    def ask(self, db_path: Path, cycle_id: str) -> str:
        return self.say("ask", str(db_path), cycle_id)

    def close(self) -> None:
        self._proc.stdin.close()
        self._proc.wait()


@pytest.fixture(scope="module")
def other_process():
    helper = _Helper()
    yield helper
    helper.close()


@contextmanager
def _doomed_holder(db_path: Path, cycle_id: str):
    """A process of its own holding the cycle lock on `db_path`, for a test that kills it while it does."""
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


def test_another_process_holds_the_store(tmp_path, other_process):
    db = tmp_path / "s.sqlite3"
    with other_process.holding(db, "cycle-elsewhere") as holder:
        with pytest.raises(CycleRunning) as refused, cycle_lock.hold(db, "cycle-mine"):
            pass
        assert refused.value.cycle_id == "cycle-elsewhere"
        holder.release()
    with cycle_lock.hold(db, "cycle-mine"):  # it let go when it finished
        pass


def test_a_pid_must_match_the_cycle_id(tmp_path, other_process):
    db = tmp_path / "s.sqlite3"
    with other_process.holding(db, "cycle-1"):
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


def test_a_crashed_holder_frees_the_store(tmp_path, other_process):
    db = tmp_path / "s.sqlite3"
    with _doomed_holder(db, "cycle-dead") as holder:
        holder.kill()
        holder.wait()

    with cycle_lock.hold(db, "cycle-alive"):  # the OS dropped the lock with the process
        # The dead holder's name is still in the file, but never offered: a refused caller
        # is told who holds the lock now.
        assert other_process.ask(db, "cycle-third") == "refused cycle-alive"


async def test_command_refused_by_another_process(tmp_path, other_process):
    transport = _Down()
    commands, storage, bundle = _rig(tmp_path, transport)
    registry, executor = commands._registry, commands._executor
    with other_process.holding(storage.path, "cycle-elsewhere"):
        with pytest.raises(CycleRunning) as by_command:
            await commands.run_now("k1", actor=ACTOR)
        with pytest.raises(CycleRunning) as by_host:
            await run_cycle(bundle, storage, registry, executor, actor=ACTOR, transport=transport)
        assert by_command.value.cycle_id == by_host.value.cycle_id == "cycle-elsewhere"
        assert storage.get_cycle_command("k1") is None  # a refusal spends no key
        assert transport.calls == 0 and storage.query_cycle_records() == []

    assert (await commands.run_now("k1", actor=ACTOR)).error is None  # the key was still free


async def test_scheduled_cycle_is_refused_too(tmp_path, monkeypatch, capsys, other_process):
    """`python -m loom.core` over a held store exits 1 and names the running cycle."""
    store = tmp_path / "cli.sqlite3"
    bundle = finance_bundle(tmp_path / "inbox").model_copy(
        update={"storage": StorageConfig(options={"path": str(store)})}
    )
    transport = _Down()
    monkeypatch.setattr("loom.core.__main__.load_bundle", lambda path: bundle)
    monkeypatch.setattr("loom.core.__main__.build_transport", lambda cfg, **_: transport)
    with other_process.holding(store, "cycle-elsewhere"):
        assert await _run("bundle.yaml") == 1

    err = capsys.readouterr().err
    assert "refused" in err and "cycle-elsewhere" in err
    assert transport.calls == 0


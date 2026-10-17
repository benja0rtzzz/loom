"""The one-cycle-at-a-time lock beside a store: any cycle on it, in any process
(the scheduler's `python -m loom.core`, a host calling `run_cycle`, the API),
holds it for the whole cycle or is refused naming the cycle that does.

Two flock files beside the SQLite file. `.cycle-lock` is the lock itself: held by
the cycle's open file description, so a second open conflicts even inside one
process (POSIX record locks would not), and the OS drops it when the holder dies,
a crash included. `.cycle-id` names the holder (`<pid> <cycle_id>`) and is also a
mutex taken only for the instants of acquiring the lock and writing the name, or
of failing to and reading it: a refused caller therefore never sees the lock held
with the name not yet written, or with a name a dead holder left. A crash leaves
the name stale but the lock free, and the next holder overwrites the name first.
The same process asking again for the cycle id it already holds passes through,
which lets `core.commands` hold the lock while it claims its key, then run the cycle.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .backend import CycleLockUnavailable, CycleRunning

__all__ = ["hold"]

LOCK_SUFFIX = ".cycle-lock"
ID_SUFFIX = ".cycle-id"
_NAME_BYTES = 512


@contextmanager
def hold(db_path: Path, cycle_id: str) -> Iterator[None]:
    """Hold the store's cycle lock as `cycle_id`, or raise `CycleRunning` naming the
    cycle that does. Never waits for the lock."""
    lock = _acquire(db_path, cycle_id)
    try:
        yield
    finally:
        if lock is not None:  # None: this process already holds `cycle_id`, whose hold ends it
            os.close(lock)  # closing drops the flock


def _acquire(db_path: Path, cycle_id: str) -> int | None:
    try:
        import fcntl
    except ImportError as exc:  # POSIX only: where it is missing a cycle is refused, never run unguarded
        raise CycleLockUnavailable(
            f"the cycle lock needs fcntl, which this platform ({sys.platform}) lacks, so no cycle starts here"
        ) from exc

    guard = os.open(f"{db_path}{ID_SUFFIX}", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(guard, fcntl.LOCK_EX)
        lock = os.open(f"{db_path}{LOCK_SUFFIX}", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.ftruncate(guard, 0)
            os.pwrite(guard, f"{os.getpid()} {cycle_id}".encode(), 0)
            return lock
        except BlockingIOError:
            os.close(lock)
            pid, _, holder = os.pread(guard, _NAME_BYTES, 0).decode(errors="replace").partition(" ")
            if pid == str(os.getpid()) and holder == cycle_id:
                return None
            raise CycleRunning(holder or "unknown") from None
        except BaseException:
            os.close(lock)
            raise
    finally:
        os.close(guard)  # closing drops the mutex

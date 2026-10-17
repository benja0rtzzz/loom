"""The one-add-at-a-time lock beside a store: an add (`core.intake`) holds it for its whole
call, in any process, and a second add waits for it.

A resend overlapping its first call would otherwise read the row before that call has
written it, spend a second model call and write the row again; held off, it finds the row
stored and replays. A flock file of its own (`<store>.add-lock`), never the cycle lock
(`cycle_lock`): an add lands while a cycle runs, and no cycle waits for an add. Held by the
open file description, so a second open conflicts even inside one process, and the OS drops
it when the holder dies, a crash included. Taken without blocking and retried, so a holder
awaiting a model on the same event loop is never starved of a thread by its waiters, and a
cancelled waiter owns nothing.
"""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from .backend import CycleLockUnavailable

__all__ = ["hold"]

LOCK_SUFFIX = ".add-lock"
_POLL = 0.05  # seconds between tries while another add holds the lock


async def _wait() -> None:
    await asyncio.sleep(_POLL)


@asynccontextmanager
async def hold(db_path: Path) -> AsyncIterator[None]:
    """Hold the store's add lock for the block, waiting for any other holder."""
    try:
        import fcntl
    except ImportError as exc:  # POSIX only: where it is missing an add is refused, never run unguarded
        raise CycleLockUnavailable(
            f"the add lock needs fcntl, which this platform ({sys.platform}) lacks, so no add runs here"
        ) from exc

    fd = os.open(f"{db_path}{LOCK_SUFFIX}", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await _wait()
        yield
    finally:
        os.close(fd)  # closing drops the flock

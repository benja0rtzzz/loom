"""The store's add lock (`storage/add_lock.py`): adds to one store, in any process, take turns.

No test sleeps to order events: a waiter's retry is the seam (`add_lock._wait`), so the test
knows the lock was found held before it lets the holder go. The crash is a real second
process, killed while it holds.
"""

from __future__ import annotations

import asyncio
import contextlib
import subprocess
import sys
from pathlib import Path

import pytest

from loom.storage import add_lock, cycle_lock

from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_HOLDER = """
import asyncio, sys
from pathlib import Path
from loom.storage import add_lock

async def main():
    async with add_lock.hold(Path(sys.argv[1])):
        print("held", flush=True)
        sys.stdin.read()  # until the parent kills us

asyncio.run(main())
"""


@pytest.fixture
def found_held(monkeypatch):
    """Set when an add finds the lock held and is about to try again."""
    waiting, real = asyncio.Event(), add_lock._wait

    async def noted() -> None:
        waiting.set()
        await real()

    monkeypatch.setattr("loom.storage.add_lock._wait", noted)
    return waiting


def _within(waiting):
    """A wait that fails instead of hanging the suite if the lock stops holding anything off."""
    return asyncio.wait_for(waiting, timeout=10)


async def _hold(db: Path, name: str, order: list[str], *, entered=None, release=None) -> None:
    async with add_lock.hold(db):
        order.append(name)
        if entered is not None:
            entered.set()
        if release is not None:
            await release.wait()


async def test_a_second_add_waits_its_turn(tmp_path, found_held):
    db, order, entered, release = tmp_path / "s.sqlite3", [], asyncio.Event(), asyncio.Event()
    first = asyncio.create_task(_hold(db, "first", order, entered=entered, release=release))
    await _within(entered.wait())
    second = asyncio.create_task(_hold(db, "second", order))

    await _within(found_held.wait())

    assert order == ["first"] and not second.done()  # held off, not refused
    release.set()
    await asyncio.gather(first, second)
    assert order == ["first", "second"]


async def test_a_cancelled_holder_frees_it(tmp_path, found_held):
    db, order, entered = tmp_path / "s.sqlite3", [], asyncio.Event()
    first = asyncio.create_task(_hold(db, "first", order, entered=entered, release=asyncio.Event()))
    await _within(entered.wait())
    second = asyncio.create_task(_hold(db, "second", order))
    await _within(found_held.wait())

    first.cancel()

    with contextlib.suppress(asyncio.CancelledError):
        await first
    await second
    assert order == ["first", "second"]


async def test_a_crashed_process_frees_it(tmp_path, found_held):
    db, order = tmp_path / "s.sqlite3", []
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(db)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    try:
        assert holder.stdout.readline().strip() == "held"  # blocks until the other process holds it
        waiter = asyncio.create_task(_hold(db, "waiter", order))
        await _within(found_held.wait())
        assert order == []

        holder.kill()
        holder.wait()

        await waiter
        assert order == ["waiter"]
    finally:
        holder.kill()
        holder.wait()


async def test_it_is_not_the_cycle_lock(tmp_path):
    # An add lands while a cycle runs, and a cycle starts while an add is held.
    db = tmp_path / "s.sqlite3"
    with cycle_lock.hold(db, "cycle-1"):
        async with add_lock.hold(db):
            pass
    async with add_lock.hold(db):
        with cycle_lock.hold(db, "cycle-2"):
            pass

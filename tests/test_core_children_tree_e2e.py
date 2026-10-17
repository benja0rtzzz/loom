"""A lineage of real processes: a parent (this test) spawns a child, which spawns a child of its own
(DESIGN.md §5, ADR 0007 §2). What only a tree of processes proves: the depth each generation is
handed, the refusal one generation below that, and that reaping a child takes what it spawned with
it instead of leaving a process no row can find. Every wait is bounded; every process the test
tree started, at any depth, is stopped at teardown and the test fails if one outlives it.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import os
import signal
import time
from pathlib import Path

import pytest

from loom.contracts import Bundle
from loom.core import Supervision, Supervisor
from loom.core.runner import ProcessRunner
from loom.storage import SqliteStorageBackend, read_lineage

from .children_support import child_bundle, model_app, parent_bundle, serving, spawn_capability, until, write_json
from .test_core_children_e2e import gone


def _spawn(child: str, task: list | None = None) -> dict:
    params = {"child": child, **({"task": task} if task is not None else {})}
    return {
        "proposals": [{"method": "spawn_worker", "params": params, "rationale": "r"}],
        "output": {"recommendation": "spawn", "rationale": "r"},
    }


class Tree:
    """A parent over real processes: `boss` (this process) may spawn `mid`, which may spawn `leaf`
    (detached, so it outlives the cycle that made it), which declares a child of its own it is
    allowed no generation to spawn. `mid` and `leaf` each reason through a real HTTP model endpoint."""

    def __init__(self, tmp_path: Path, stack: list, *, mid_declares: int = 5, boss_depth: int = 2) -> None:
        self.folder = tmp_path / "conf"
        (tmp_path / "store").mkdir()
        urls = []
        for replies in ([_spawn("leaf", [{"job": "g1"}])], [_spawn("never")]):
            ctx = serving(model_app(replies))
            urls.append(ctx.__enter__())
            stack.append(ctx)
        write_json(self.folder / "leaf.json", child_bundle(
            urls[1], name="leaf", capabilities=[spawn_capability()],
            agents={"max_depth": 5, "children": {"never": {"bundle": "leaf.json"}}},
        ))
        write_json(self.folder / "mid.json", child_bundle(
            urls[0], name="mid", capabilities=[spawn_capability()],
            agents={"max_depth": mid_declares, "children": {"leaf": {"bundle": "leaf.json", "on_parent_exit": "detach"}}},
        ))
        children = {"mid": {"bundle": "mid.json"}}
        data = parent_bundle(tmp_path / "store", children, agents={"max_depth": boss_depth, "children": children})
        write_json(self.folder / "boss.json", data)
        self.bundle = Bundle.model_validate(data)
        self.storage = SqliteStorageBackend(self.bundle, shared_across_threads=True)
        self.supervisor = Supervisor(
            self.bundle, self.storage,
            Supervision(base_dir=self.folder, runner=ProcessRunner(start_timeout=60, grace=3.0), cycle_wait=60.0),
        )
        self.pids: set[int] = set()

    def below(self, row) -> list:
        """The open lineage rows in the store of the child `row`, read off its file."""
        store = next(iter(sorted(Path(row.store).glob("*.sqlite3"))), None)
        return read_lineage(store) if store is not None else []

    def note_pids(self) -> None:
        """Remember every process in the tree as it stands, so teardown can prove none is left."""
        pending = list(self.storage.query_lineage())
        while pending:
            row = pending.pop()
            self.pids.add(json.loads(row.handle)["pid"])
            if row.reaped_at is None:
                pending += self.below(row)


@pytest.fixture
def tree(tmp_path):
    stack: list = []
    made: list[Tree] = []

    def build(**kw) -> Tree:
        made.append(Tree(tmp_path, stack, **kw))
        return made[-1]

    yield build
    leaked: list[int] = []
    for t in made:
        t.note_pids()
        for row in t.storage.query_lineage(open_only=True):
            asyncio.run(t.supervisor.reap(row.instance))
        t.storage.close()
        for pid in t.pids:
            deadline = time.monotonic() + 5
            while not gone(pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            if not gone(pid):
                leaked.append(pid)
                os.killpg(pid, signal.SIGKILL)  # not left behind for the next test, whatever this one found
    for ctx in reversed(stack):
        ctx.__exit__(None, None, None)
    assert not leaked, f"processes left running: {leaked}"


async def _grandchild(t: Tree) -> tuple[object, object]:
    """Spawn `mid` with a task; its cycle spawns `leaf` and hands it a task. Returns both rows."""
    result = await t.supervisor.request_spawn("mid", task=[{"job": "t1"}])
    assert result["cycle"]["finished"] and result["cycle"]["error"] is None, result
    mid = t.storage.get_lineage(result["instance"])
    [leaf] = t.below(mid)
    t.note_pids()
    return mid, leaf


async def test_each_generation_gets_its_depth(tree):
    t = tree()  # boss allows 2 generations; mid and leaf each declare 5 of their own

    mid, leaf = await _grandchild(t)

    assert t.storage.get_lineage(mid.instance).depth_remaining == 1  # boss: min(2 - 1, mid's own 5)
    assert leaf.depth_remaining == 0  # mid was handed 1, so its own 5 does not widen it: min(1 - 1, leaf's own 5)

    # The grandchild was handed nothing: its cycle asked for a child of its own and was refused.
    async with t.supervisor._runner.client(leaf.handle, leaf.api) as child:
        [cycle] = (await child.get("/cycles")).json()["cycles"]
        detail = (await child.get(f"/cycles/{cycle['cycle_id']}")).json()
    refusals = [s["data"] for s in detail["stages"] if "may spawn no generation below itself" in json.dumps(s["data"])]
    assert refusals, detail["stages"]


async def test_a_reap_takes_the_grandchild(tree):
    t = tree()
    mid, leaf = await _grandchild(t)
    mid_pid, leaf_pid = json.loads(mid.handle)["pid"], json.loads(leaf.handle)["pid"]
    assert not gone(mid_pid) and not gone(leaf_pid)  # detached: it outlived the cycle that spawned it

    await t.supervisor.reap(mid.instance)

    until(lambda: gone(leaf_pid), timeout=10, what="the grandchild to stop with its parent's reap")
    assert gone(mid_pid)
    row = t.storage.get_lineage(mid.instance)
    assert row.reaped_at is not None and not Path(row.store).exists()  # its folder, and the grandchild's row in it, are gone
    kept = t.supervisor._children_dir / ".archive" / f"leaf.{leaf.instance}.audit-archive.jsonl.gz"
    with gzip.open(kept, "rt") as handle:  # but the grandchild's own record is kept
        assert len(handle.readlines()) >= 3

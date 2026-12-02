"""A lineage: a parent (this test) spawns a child, which spawns a child of its own (DESIGN.md §5, ADR 0007 §2). What only a tree
proves: the depth each generation is handed, the refusal one generation below that, and that reaping a child takes what it
spawned with it instead of leaving a child no row can find, and that a child's own children report to it, never to its parent. Every wait is bounded; every child the tree started, at any depth,
is stopped at teardown and the test fails if one outlives it.
"""

from __future__ import annotations

import gzip
import json
from functools import partial
from pathlib import Path

import pytest

from loom.contracts import Bundle
from loom.core import Commands, Supervision, Supervisor
from loom.core.children import child_secrets, held_child_token
from loom.safety.executor import Executor
from loom.safety.registry import Registry
from loom.storage import SqliteStorageBackend, read_lineage, workspace_dir

from .children_support import REPORT, child_bundle, child_client, children_settled, model_app, parent_bundle, serving, spawn_capability, write_json  # noqa: F401  (a fixture)
from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .one_certificate import one_certificate  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

pytestmark = pytest.mark.usefixtures("children_settled")  # every child these tests start is gone, with its work, when each ends


from .support import signed_app

def _spawn(child: str, task: list | None = None) -> dict:
    params = {"child": child, **({"task": task} if task is not None else {})}
    return {
        "proposals": [{"method": "spawn_worker", "params": params, "rationale": "r"}],
        "output": {"recommendation": "spawn", "rationale": "r"},
    }


class Tree:
    """A parent over the default runner: `boss` (this process) may spawn `mid`, which may spawn `leaf`
    (detached, so it outlives the cycle that made it), which declares a child of its own it is
    allowed no generation to spawn. `mid` and `leaf` each reason through a real HTTP model endpoint."""

    def __init__(self, tmp_path: Path, stack: list, *, mid_declares: int = 5, boss_depth: int = 2, leaf_reports: bool = False) -> None:
        """`leaf_reports`: the leaf is the plain worker, whose model reports a result, and the boss's Agent API is served, so that a
        report that went to the wrong parent would land (the boss is reachable) instead of just failing."""
        self.folder = tmp_path / "conf"
        (tmp_path / "store").mkdir()
        urls = []
        for replies in ([_spawn("leaf", [{"job": "g1"}])], [REPORT] if leaf_reports else [_spawn("never")]):
            ctx = serving(model_app(replies))
            urls.append(ctx.__enter__())
            stack.append(ctx)
        write_json(self.folder / "leaf.json", child_bundle(urls[1], name="leaf") if leaf_reports else child_bundle(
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
        boss_api, secrets = None, None
        if leaf_reports:
            plain = Registry(self.bundle)
            app = signed_app(self.bundle, self.storage, commands=Commands(
                self.bundle, self.storage, plain, Executor(plain, self.storage, workspace_for=partial(workspace_dir, self.bundle))))
            ctx = serving(app)
            boss_api = ctx.__enter__()
            stack.append(ctx)
            secrets = app.state.test_secrets
        self.supervisor = Supervisor(
            self.bundle, self.storage,
            Supervision(base_dir=self.folder, cycle_wait=60.0, self_api=boss_api, secrets=secrets),
        )

    def below(self, row) -> list:
        """The open lineage rows in the store of the child `row`, read off its file."""
        store = next(iter(sorted(Path(row.store).glob("*.sqlite3"))), None)
        return read_lineage(store) if store is not None else []


@pytest.fixture
async def tree(tmp_path):
    stack: list = []
    made: list[Tree] = []

    def build(**kw) -> Tree:
        made.append(Tree(tmp_path, stack, **kw))
        return made[-1]

    yield build
    leaked: list[str] = []
    for t in made:
        for row in t.storage.query_lineage(open_only=True):  # (the tree is found by its rows, the children of children by theirs)
            await t.supervisor.reap(row.instance)
            leaked += [r.instance for r in t.storage.query_lineage(open_only=True) if r.instance == row.instance]
        t.storage.close()
    for ctx in reversed(stack):
        ctx.__exit__(None, None, None)
    assert not leaked, f"children left running: {leaked}"


async def _grandchild(t: Tree) -> tuple[object, object]:
    """Spawn `mid` with a task; its cycle spawns `leaf` and hands it a task. Returns both rows."""
    result = await t.supervisor.request_spawn("mid", task=[{"job": "t1"}])
    assert result["cycle"]["finished"] and result["cycle"]["error"] is None, result
    mid = t.storage.get_lineage(result["instance"])
    [leaf] = t.below(mid)
    return mid, leaf


async def test_each_generation_gets_its_depth(tree):
    t = tree()  # boss allows 2 generations; mid and leaf each declare 5 of their own

    mid, leaf = await _grandchild(t)

    assert t.storage.get_lineage(mid.instance).depth_remaining == 1  # boss: min(2 - 1, mid's own 5)
    assert leaf.depth_remaining == 0  # mid was handed 1, so its own 5 does not widen it: min(1 - 1, leaf's own 5)

    # The grandchild was handed nothing: its cycle asked for a child of its own and was refused.
    # (the leaf's parent is mid, so the token that signs in to the leaf is mid's, kept in mid's own store)
    token = held_child_token(child_secrets(Path(mid.store)), "mid", leaf.instance)
    async with t.supervisor._runner.client(leaf.handle, leaf.api, token) as child:
        [cycle] = (await child.get("/cycles")).json()["cycles"]
        detail = (await child.get(f"/cycles/{cycle['cycle_id']}")).json()
    refusals = [s["data"] for s in detail["stages"] if "may spawn no generation below itself" in json.dumps(s["data"])]
    assert refusals, detail["stages"]


async def test_a_reap_takes_the_grandchild(tree):
    t = tree()
    mid, leaf = await _grandchild(t)
    runner = t.supervisor._runner
    assert await runner.alive(mid.handle) and await runner.alive(leaf.handle)  # detached: it outlived the cycle that spawned it

    await t.supervisor.reap(mid.instance)

    assert not await runner.alive(leaf.handle) and not await runner.alive(mid.handle)  # the grandchild stopped with its parent's reap
    row = t.storage.get_lineage(mid.instance)
    assert row.reaped_at is not None and not Path(row.store).exists()  # its folder, and the grandchild's row in it, are gone
    kept = t.supervisor._children_dir / ".archive" / f"leaf.{leaf.instance}.audit-archive.jsonl.gz"
    with gzip.open(kept, "rt") as handle:  # but the grandchild's own record is kept
        assert len(handle.readlines()) >= 3


async def test_a_grandchild_reports_to_its_parent(tree):
    """Three generations through the real wiring: the leaf's parent is mid, whose address only this runner answers, and nothing is
    shared between the generations but the JSON that crosses. The report lands in mid's store, never in the boss's, which is up."""
    t = tree(leaf_reports=True)

    mid, leaf = await _grandchild(t)

    async with child_client(t.supervisor, mid) as child:
        got = (await child.get("/observations", params={"select": ["type", "fields"], "filter": "type == 'task'", "limit": 50})).json()["rows"]
    assert [r["fields"] for r in got if "result" in r["fields"]] == [{"task": "t1", "result": "done"}]  # what the leaf reported, in mid's store
    assert [r.instance for r in t.below(mid)] == [leaf.instance]
    assert t.storage.query_observations(select=["fields"], filter="type == 'result'", limit=10).rows == []  # and the boss heard none of it

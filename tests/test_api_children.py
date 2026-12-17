"""A parent served as `python -m loom.api` serves it: a held request to spawn a child, approved over
`POST /proposals/{id}/approve`, executes through the supervised registry its own cycles dispatch
through. The app is built as `api/__main__.py` builds it (a `PendingStorage` over an existing store,
`LazyCommands` over `build_commands`), driven over ASGI; the runner is the double of
`tests/test_core_children.py`. `tests/test_api_children_e2e.py` serves one for real.
"""

from __future__ import annotations

from functools import partial

import httpx
import pytest

from loom.api.__main__ import main as api_main
from loom.api.lazy_storage import PendingStorage
from loom.contracts import ActionProposal, ApprovalMode, Bundle
from loom.core import Supervision
from loom.core.__main__ import build_commands
from loom.core.commands import LazyCommands
from loom.safety.executor import Executor
from loom.safety.gate import GateDecision
from loom.safety.registry import Registry
from loom.storage import SqliteStorageBackend, workspace_dir

from .children_support import child_bundle, parent_bundle, spawn_capability, write_json
from .test_core_children import RecordingRunner, spawn_reply
from .test_core_loop import _ScriptedTransport
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

from .support import signed_app, issue_on_disk

ACTOR = {"actor": {"id": "operator-1", "kind": "human", "authenticated": True}}


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1", headers=app.state.test_headers)


class Served:
    """A parent as `python -m loom.api` wires it, over an existing store."""

    def __init__(self, tmp_path, monkeypatch, *, approval: str = "human", transport=None):
        self.conf = tmp_path / "conf"
        (tmp_path / "store").mkdir()
        write_json(self.conf / "worker.json", child_bundle(None))
        data = parent_bundle(
            tmp_path / "store", {"worker": {"bundle": "worker.json", "on_parent_exit": "detach"}},
            capabilities=[spawn_capability(approval=approval)],
        )
        self.bundle = Bundle.model_validate(data)
        SqliteStorageBackend(self.bundle).close()  # `python -m loom.core` made the store
        self.pending = PendingStorage(self.bundle)
        self.runner = RecordingRunner()
        monkeypatch.setattr(
            "loom.core.__main__._model_transport",
            lambda bundle, who: transport or _ScriptedTransport([spawn_reply()]),
        )
        supervision = Supervision(base_dir=self.conf, runner=self.runner)
        self.lazy = LazyCommands(lambda: build_commands(self.bundle, self.pending, supervision=supervision))
        self.app = signed_app(self.bundle, self.pending, commands=self.lazy)

    def lineage(self):
        store = SqliteStorageBackend(self.bundle, read_only=True)
        try:
            return store.query_lineage()
        finally:
            store.close()


async def test_a_held_spawn_approved_spawns(tmp_path, monkeypatch):
    served = Served(tmp_path, monkeypatch)
    async with _client(served.app) as client:
        cycle = await client.post("/cycles", json={"key": "k1"})
        assert cycle.status_code == 200 and cycle.json()["error"] is None
        [held] = (await client.get("/proposals")).json()
        assert held["method"] == "spawn_worker" and served.lineage() == []  # held at the gate: nothing spawned

        approved = await client.post(f"/proposals/{held['proposal_id']}/approve")

    body = approved.json()
    assert approved.status_code == 200 and body["outcome"] == "success", body
    [row] = served.lineage()  # the child is in the parent's lineage, which PendingStorage delegated
    assert row.alias == "worker" and row.reaped_at is None
    assert len(served.runner.launches) == 1 and body["result"]["instance"] == row.instance
    served.pending.close()


async def test_no_engine_no_release(tmp_path, monkeypatch):
    served = Served(tmp_path, monkeypatch)
    executor = Executor(Registry(served.bundle), served.pending, workspace_for=partial(workspace_dir, served.bundle))
    await executor.run(
        ActionProposal(method="spawn_worker", params={"child": "worker"}, rationale="r"), "p-held",
        GateDecision(mode=ApprovalMode.human),
    )

    def broken():
        raise RuntimeError("no wiring for this parent")

    app = signed_app(served.bundle, served.pending, commands=LazyCommands(broken))
    async with _client(app) as client:
        resp = await client.post("/proposals/p-held/approve")
        still_held = (await client.get("/proposals")).json()

    assert resp.status_code == 503 and "no wiring for this parent" in resp.json()["detail"]
    assert [p["proposal_id"] for p in still_held] == ["p-held"] and served.lineage() == []
    served.pending.close()


async def test_a_read_only_parent_app_still_serves(tmp_path, monkeypatch):
    served = Served(tmp_path, monkeypatch)
    async with _client(signed_app(served.bundle, served.pending)) as client:  # no commands handed in
        assert (await client.get("/health")).status_code == 200
        assert (await client.get("/proposals")).json() == []
    served.pending.close()


async def test_a_rejection_needs_no_spawn(tmp_path, monkeypatch):
    served = Served(tmp_path, monkeypatch)
    async with _client(served.app) as client:
        await client.post("/cycles", json={"key": "k1"})
        [held] = (await client.get("/proposals")).json()
        rejected = await client.post(f"/proposals/{held['proposal_id']}/reject")
    assert rejected.status_code == 200 and rejected.json()["outcome"] == "rejected"
    assert served.lineage() == [] and served.runner.launches == []
    served.pending.close()


def _main(monkeypatch, served: Served, argv: list[str], *, record: bool = True) -> dict:
    """`python -m loom.api`'s `main()` for the parent in `served`, its server and (by default)
    `build_commands` recorded."""
    got: dict = {}
    monkeypatch.setattr("loom.api.__main__.load_bundle", lambda path: served.bundle)
    monkeypatch.setattr("loom.api.__main__.PendingStorage", lambda bundle: served.pending)
    monkeypatch.setattr("loom.api.__main__._serve", lambda app, *, host, port, stopping: got.update(app=app))

    def spy(bundle, storage, *, supervision=None, **_wiring):  # `workspace=`, `delegation_for=` (ADR 0016) are not this test's
        got["supervision"] = supervision
        raise RuntimeError("recorded")

    if record:
        monkeypatch.setattr("loom.api.__main__.build_commands", spy)
    monkeypatch.chdir(served.conf)  # the store `main()` reads its callers from is cwd-relative
    headers = issue_on_disk(served.bundle, served.conf)
    assert api_main([str(served.conf / "boss.json"), *argv]) == 0
    got["app"].state.test_headers = headers
    return got


@pytest.mark.parametrize(
    ("host", "reply"),
    [("127.0.0.1", "127.0.0.1"), ("0.0.0.0", "127.0.0.1"), ("192.168.1.5", "192.168.1.5")],
)
async def test_a_served_parent_gets_supervision(tmp_path, monkeypatch, host, reply):
    served = Served(tmp_path, monkeypatch)
    got = _main(monkeypatch, served, ["--host", host, "--port", "8765"])
    async with _client(got["app"]) as client:
        await client.post("/cycles", json={"key": "k1"})  # the first command builds the wiring
    supervision = got["supervision"]
    assert supervision.base_dir == served.conf and supervision.self_api == f"http://{reply}:8765"
    served.pending.close()


async def test_a_parent_needs_a_fixed_port(tmp_path, monkeypatch):
    served = Served(tmp_path, monkeypatch)
    got = _main(monkeypatch, served, ["--port", "0"], record=False)
    async with _client(got["app"]) as client:
        refused = await client.post("/cycles", json={"key": "k1"})  # its children could not find it to report to
    assert refused.status_code == 503 and "needs a fixed --port" in refused.json()["detail"]
    served.pending.close()

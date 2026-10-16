"""`GET /proposals` / `POST /proposals/{id}/approve` / `POST
/proposals/{id}/reject` — the uniform lifecycle surface (ADR 0003 §7).

HTTP-level coverage only: `tests/test_safety_release.py` covers the engine
logic (`loom.safety.release`) directly; this proves the FastAPI plumbing
(`api/lifecycle.py`) wires it correctly -- request/response shapes, and the
404/409 status mapping for unknown/already-resolved proposals.
"""

from __future__ import annotations

import asyncio

import pytest

from loom.contracts import Bundle
from loom.safety.executor import Executor
from loom.safety.registry import Registry

from .support import client, make_bundle, park, storage, transfer_cap


def _bundle(**overrides) -> Bundle:
    return make_bundle("lifecycle-test", **{"capabilities": [transfer_cap()], **overrides})


@pytest.fixture
def bundle() -> Bundle:
    return _bundle()


async def _park(bundle, storage, proposal_id: str, *, amount: float = 100) -> None:
    """Park one proposal through a `Registry`/`Executor` of its own, not
    `create_app`'s: only the storage agrees, as a real deployment's
    `python -m loom.core` and `python -m loom.api` are two processes sharing
    one SQLite file."""
    await park(Executor(Registry(bundle), storage), proposal_id, amount=amount)


ACTOR = {"actor": {"id": "operator-1", "kind": "human", "authenticated": True}}


def test_list_proposals_shows_parked(client, bundle, storage):
    asyncio.run(_park(bundle, storage, "p-1", amount=42))

    resp = client.get("/proposals")
    assert resp.status_code == 200
    body = resp.json()
    assert len(body) == 1
    assert body[0]["proposal_id"] == "p-1"
    assert body[0]["method"] == "transfer"
    assert body[0]["params"] == {"amount": 42}


def test_list_proposals_empty(client):
    resp = client.get("/proposals")
    assert resp.status_code == 200
    assert resp.json() == []


def test_approve_executes_and_returns_result(client, bundle, storage):
    asyncio.run(_park(bundle, storage, "p-2", amount=42))

    resp = client.post("/proposals/p-2/approve", json=ACTOR)
    assert resp.status_code == 200
    body = resp.json()
    assert body["checkpoint_stage"] == "executed"
    assert body["outcome"] == "success"
    assert body["result"] == {"echo": {"amount": 42}}

    assert client.get("/proposals").json() == []  # no longer pending


def test_reject_never_executes(client, bundle, storage):
    asyncio.run(_park(bundle, storage, "p-3", amount=42))

    resp = client.post("/proposals/p-3/reject", json=ACTOR)
    assert resp.status_code == 200
    body = resp.json()
    assert body["checkpoint_stage"] == "failed"
    assert body["outcome"] == "rejected"

    assert client.get("/proposals").json() == []


def test_approve_unknown_proposal_is_404(client):
    resp = client.post("/proposals/nope/approve", json=ACTOR)
    assert resp.status_code == 404


def test_reject_unknown_proposal_is_404(client):
    resp = client.post("/proposals/nope/reject", json=ACTOR)
    assert resp.status_code == 404


def test_double_approve_is_409(client, bundle, storage):
    asyncio.run(_park(bundle, storage, "p-4", amount=1))

    first = client.post("/proposals/p-4/approve", json=ACTOR)
    assert first.status_code == 200

    second = client.post("/proposals/p-4/approve", json=ACTOR)
    assert second.status_code == 409


def test_approve_forbids_unknown_keys(client, bundle, storage):
    asyncio.run(_park(bundle, storage, "p-5", amount=1))

    resp = client.post(
        "/proposals/p-5/approve",
        json={"actor": {"id": "x", "kind": "human"}, "bogus": True},
    )
    assert resp.status_code == 422

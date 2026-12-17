"""`POST /cycles` — run a cycle now, over HTTP, through the one `Commands.run_now`
`tests/test_core_commands.py` drives in-process (its rig is imported here): the
real loop, a real SQLite store, `tests/bundles/bundle.finance.yaml`, a fake only
at the model seam. The app is driven by `httpx.ASGITransport` on the test's own
event loop, so a second request can land while the first holds a cycle open.
"""

from __future__ import annotations

import asyncio
import sqlite3
import sys
from dataclasses import asdict

import httpx
import pytest

from loom.api.__main__ import main as api_main
from loom.api.lazy_storage import PendingStorage
from loom.audit import CheckpointStage
from loom.contracts import Principal, PrincipalKind
from loom.core import Commands, history, loop
from loom.core.__main__ import _build_adapters as real_build_adapters
from loom.inference import ChatTransport, TransportError
from loom.storage import SqliteStorageBackend

from .support import make_bundle, wire, signed_app, issue_on_disk, SIGNIN_CALLER
from .test_core_commands import (
    ACTOR, PROPOSES, _Down, _Gated, _Revoked, _rig, commands_over, finance_bundle,
)
from .test_core_loop import _extraction_adapter_config, _pending_envelope, _PendingExtractionAdapter, _ScriptedTransport
from .test_cycle_lock import other_process  # noqa: F401  (a fixture)
from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)


_WIRE_KEYS = {
    "key", "cycle_id", "outcome", "error", "error_kind", "error_type", "proposals", "pending", "observations",
    "set_aside", "usage",
}


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1", headers=app.state.test_headers)


async def test_post_cycles_runs_one_cycle(tmp_path):
    transport = _Down()
    commands, storage, bundle = _rig(tmp_path, transport)
    async with _client(signed_app(bundle, storage, commands=commands)) as client:
        resp = await client.post("/cycles", json={"key": "k1"})
        body = resp.json()
        assert resp.status_code == 200
        assert set(body) == _WIRE_KEYS and body["error"] is None
        [record] = storage.query_cycle_records()
        assert body["cycle_id"] == record.cycle_id and transport.calls == 1
        assert (await client.get(f"/cycles/{body['cycle_id']}")).status_code == 200  # the cycle it names

    # The same store through the other transport: the in-process call finds the command HTTP made.
    assert (await commands.run_now("k1", actor=ACTOR)).to_wire() == body
    assert transport.calls == 1


async def test_http_and_host_agree(tmp_path):
    over_http, http_store, bundle = _rig(tmp_path / "http", _Down())
    in_process, host_store = commands_over(bundle, tmp_path / "host", _Down())  # the same bundle and inbox
    async with _client(signed_app(bundle, http_store, commands=over_http)) as client:
        body = (await client.post("/cycles", json={"key": "k1"})).json()
    result = asdict(await in_process.run_now("k1", actor=ACTOR))

    assert body["error"] == result["error"] is None
    [http_cycle] = history.list_cycles(http_store, limit=10).cycles
    [host_cycle] = history.list_cycles(host_store, limit=10).cycles
    assert http_cycle.cycle_id == body["cycle_id"] and host_cycle.cycle_id == result["cycle_id"]
    ids = {"cycle_id", "timestamp"}
    assert {k: v for k, v in vars(http_cycle).items() if k not in ids} == {
        k: v for k, v in vars(host_cycle).items() if k not in ids
    }


async def test_post_during_cycle_is_409(tmp_path):
    transport = _Gated()
    commands, storage, bundle = _rig(tmp_path, transport)
    async with _client(signed_app(bundle, storage, commands=commands)) as client:
        first = asyncio.create_task(client.post("/cycles", json={"key": "k1"}))
        await transport.entered.wait()

        refused = await client.post("/cycles", json={"key": "k2"})

        assert refused.status_code == 409
        assert set(refused.json()) == {"detail"} and isinstance(refused.json()["detail"], str)
        assert storage.get_cycle_command("k2") is None
        transport.release.set()
        done = await first
    assert done.status_code == 200 and done.json()["cycle_id"] in refused.json()["detail"]
    assert len(storage.query_cycle_records()) == 1  # k2 was not queued


async def test_post_resend_returns_first_result(tmp_path):
    transport = _Down()
    commands, storage, bundle = _rig(tmp_path, transport)
    async with _client(signed_app(bundle, storage, commands=commands)) as client:
        first = await client.post("/cycles", json={"key": "k1"})
        resent = await client.post("/cycles", json={"key": "k1"})
        cycles = (await client.get("/cycles")).json()["cycles"]

    assert resent.status_code == 200 and resent.json() == first.json()
    assert transport.calls == 1 and [c["cycle_id"] for c in cycles] == [first.json()["cycle_id"]]


async def test_post_failed_cycle_is_reported(tmp_path):
    commands, storage, bundle = _rig(tmp_path, _Down(), adapter_type=_Revoked)
    async with _client(signed_app(bundle, storage, commands=commands)) as client:
        failed = await client.post("/cycles", json={"key": "k1"})
        next_one = await client.post("/cycles", json={"key": "k2"})

    assert failed.status_code == 200
    assert failed.json()["error"] == "PermissionError: token revoked"
    assert next_one.status_code == 200 and next_one.json()["error"] is None


@pytest.mark.parametrize(
    "body",
    [{}, {"key": ""}, {"key": "k" * 201}, {"key": "k1", "actor": {"id": "root", "kind": "human"}}],
)
async def test_post_rejects_bad_bodies(tmp_path, body):
    transport = _Down()
    commands, storage, bundle = _rig(tmp_path, transport)
    async with _client(signed_app(bundle, storage, commands=commands)) as client:
        resp = await client.post("/cycles", json=body)

    assert resp.status_code == 422 and transport.calls == 0
    assert storage.query_cycle_records() == [] and storage.get_cycle_command("k1") is None


async def test_post_cycles_needs_commands(tmp_path):
    _, storage, bundle = _rig(tmp_path, _Down())
    app = signed_app(bundle, storage)
    async with _client(app) as client:
        resp = await client.post("/cycles", json={"key": "k1"})

    assert resp.status_code == 405 and "post" not in app.openapi()["paths"]["/cycles"]


async def test_post_cycles_refuses_foreign_host(tmp_path):
    commands, storage, bundle = _rig(tmp_path, _Down())
    app = signed_app(bundle, storage, commands=commands)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://evil.example:8000") as client:
        resp = await client.post("/cycles", json={"key": "k1"})

    assert resp.status_code == 400 and resp.text == "Invalid host header"
    assert storage.get_cycle_command("k1") is None


async def test_post_cycles_refuses_host_zone(tmp_path):
    bundle = make_bundle("host-zone-command-test", timezone="host")
    storage, registry, executor = wire(tmp_path, bundle)
    commands = Commands(bundle, storage, registry, executor)
    async with _client(signed_app(bundle, storage, commands=commands)) as client:
        resp = await client.post("/cycles", json={"key": "k1"})

    assert resp.status_code == 501
    assert "POST /cycles" in resp.json()["detail"] and "timezone 'host'" in resp.json()["detail"]
    assert storage.get_cycle_command("k1") is None


# --- the server's own construction: `python -m loom.api` serves POST /cycles ---------------


def _served(monkeypatch, tmp_path, transport):
    """(bundle, store folder, app) as `main()` of `python -m loom.api` builds them: the bundle,
    the store folder and the model transport are the test's; the adapters, registry, `Commands`
    and routes are the server's own construction (`build_commands`, shared with `python -m loom.core`)."""
    bundle = finance_bundle(tmp_path / "inbox", stats=False)
    folder, served = tmp_path / "store", {}
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("loom.api.__main__.load_bundle", lambda path: bundle)
    monkeypatch.setattr("loom.api.__main__.PendingStorage", lambda b: PendingStorage(b, folder))
    monkeypatch.setattr("loom.core.__main__.build_transport", lambda cfg, **_: transport)
    monkeypatch.setattr("loom.api.__main__._serve", lambda app, *, host, port, stopping: served.update(app=app))
    headers = issue_on_disk(bundle, tmp_path)
    assert api_main(["bundle.yaml"]) == 0
    served["app"].state.test_headers = headers
    return bundle, folder, served["app"]


async def test_server_runs_a_cycle_when_ready(tmp_path, monkeypatch, other_process):
    transport = _Down()
    bundle, folder, app = _served(monkeypatch, tmp_path, transport)
    db = folder / f"{bundle.name}.sqlite3"
    async with _client(app) as client:
        early = await client.post("/cycles", json={"key": "k1"})
        assert early.status_code == 503
        assert "no store" in early.json()["detail"] and "python -m loom.core <bundle>" in early.json()["detail"]
        assert not folder.exists() and transport.calls == 0  # this process created nothing

        SqliteStorageBackend(bundle, base_dir=folder).close()  # `python -m loom.core` has run once
        first = await client.post("/cycles", json={"key": "k1"})
        assert first.status_code == 200 and first.json()["error"] is None and transport.calls == 1
        reader = SqliteStorageBackend(bundle, base_dir=folder, read_only=True)
        assert [r.cycle_id for r in reader.query_cycle_records()] == [first.json()["cycle_id"]]
        reader.close()

        with other_process.holding(db, "cycle-elsewhere"):  # a cycle in another process
            refused = await client.post("/cycles", json={"key": "k2"})
            resent = await client.post("/cycles", json={"key": "k1"})
        assert refused.status_code == 409 and "cycle-elsewhere" in refused.json()["detail"]
        assert resent.json() == first.json()  # a resend starts nothing, so nothing refuses it


async def test_server_refuses_a_behind_store(tmp_path, monkeypatch):
    transport = _Down()
    bundle, folder, app = _served(monkeypatch, tmp_path, transport)
    SqliteStorageBackend(bundle, base_dir=folder).close()
    db = folder / f"{bundle.name}.sqlite3"
    conn = sqlite3.connect(db)
    conn.execute("DROP TABLE cycle_commands")
    conn.execute("PRAGMA user_version = 7")
    conn.commit()
    conn.close()

    async with _client(app) as client:
        resp = await client.post("/cycles", json={"key": "k1"})

    assert resp.status_code == 503
    assert "version 7" in resp.json()["detail"] and "python -m loom.core <bundle>" in resp.json()["detail"]
    conn = sqlite3.connect(db)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 7  # this process never migrates a store
    assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'cycle_commands'").fetchall() == []
    conn.close()
    assert transport.calls == 0


async def test_post_cycles_gates_as_the_api_actor(tmp_path, monkeypatch):
    """The HTTP caller never chooses the actor the gate sees: a cycle that proposes is gated as
    `api`/service, and a condition that reads the actor holds for exactly that principal."""
    seen = []
    real_gate = loop.evaluate_gate

    def spy(capability, actor, values, proposal):
        seen.append(actor)
        return real_gate(capability, actor, values, proposal)

    monkeypatch.setattr("loom.core.loop.evaluate_gate", spy)
    bundle = finance_bundle(tmp_path / "inbox")
    alert = bundle.capabilities[0].model_copy(update={
        "condition": f"actor.id == '{SIGNIN_CALLER}' && actor.kind == 'service' && actor.authenticated && size(actor.roles) == 0"
    })
    bundle = bundle.model_copy(update={"capabilities": [alert]})
    commands, storage = commands_over(bundle, tmp_path / "store", _Down(reply=PROPOSES))
    async with _client(signed_app(bundle, storage, commands=commands)) as client:
        resp = await client.post("/cycles", json={"key": "k1"})

    assert resp.status_code == 200 and resp.json()["error"] is None
    assert seen == [Principal(id=SIGNIN_CALLER, kind=PrincipalKind.service, authenticated=True)]
    # The ledger: the condition on the actor held, so the proposal parked at the human gate
    # instead of being denied by it.
    trail = [
        (e.checkpoint_stage.value, e.outcome.value if e.outcome else None)
        for e in storage.query_audit(cycle_id=resp.json()["cycle_id"])
        if e.checkpoint_stage is not CheckpointStage.inferred
    ]
    assert trail == [("proposed", None), ("validated", None), ("validated", "pending")]


async def test_post_without_the_lock_is_503(tmp_path, monkeypatch):
    commands, storage, bundle = _rig(tmp_path, _Down())
    monkeypatch.setitem(sys.modules, "fcntl", None)  # a platform without it
    async with _client(signed_app(bundle, storage, commands=commands)) as client:
        resp = await client.post("/cycles", json={"key": "k1"})

    assert resp.status_code == 503 and sys.platform in resp.json()["detail"]
    assert storage.get_cycle_command("k1") is None


async def test_server_builds_wiring_on_demand(tmp_path, monkeypatch):
    """`python -m loom.api` starts as it always did, whatever the bundle's adapters: the wiring a
    cycle needs is built on the first command and kept, and one it cannot build refuses only that command."""
    transport, built = _Down(), []

    def cannot_construct(bundle):
        built.append("refused")
        raise ValueError("adapter 'inbox': transport 'mcp' has no CLI-constructible adapter")

    def construct(bundle):
        built.append("built")
        return real_build_adapters(bundle)

    monkeypatch.setattr("loom.core.__main__._build_adapters", cannot_construct)
    bundle, folder, app = _served(monkeypatch, tmp_path, transport)  # starts: nothing is built yet
    assert built == []
    SqliteStorageBackend(bundle, base_dir=folder).close()
    async with _client(app) as client:
        assert (await client.get("/status")).status_code == 200  # reads never needed the wiring
        refused = await client.post("/cycles", json={"key": "k1"})
        assert refused.status_code == 503 and "CLI-constructible" in refused.json()["detail"]
        assert transport.calls == 0 and built == ["refused"]

        monkeypatch.setattr("loom.core.__main__._build_adapters", construct)  # the next command tries again
        first = await client.post("/cycles", json={"key": "k1"})
        second = await client.post("/cycles", json={"key": "k2"})

    assert first.status_code == second.status_code == 200 and first.json()["error"] is None
    assert built == ["refused", "built"]  # built once, then kept


async def test_http_result_is_the_host_result(tmp_path):
    over_http, http_store, bundle = _rig(tmp_path / "http", _Down(reply=PROPOSES))
    in_process, _ = commands_over(bundle, tmp_path / "host", _Down(reply=PROPOSES))
    async with _client(signed_app(bundle, http_store, commands=over_http)) as client:
        body = (await client.post("/cycles", json={"key": "k1"})).json()
    result = (await in_process.run_now("k1", actor=ACTOR)).to_wire()

    def alike(wire):  # the ids differ between two stores, and so do the seconds a call took
        return {
            **{k: v for k, v in wire.items() if k not in ("cycle_id", "usage")},
            "proposals": [{**p, "proposal_id": None} for p in wire["proposals"]],
        }

    assert alike(body) == alike(result)
    assert body["usage"]["calls"] == result["usage"]["calls"] == 1
    assert body["outcome"] == "reasoned" and body["pending"] == 1 and body["observations"] == {"transaction-inbox": 1}


class _TimesOut(ChatTransport):
    """A model whose HTTP request times out, as `HttpChatTransport` reports it: a `TransportError` raised from the cause."""

    async def complete(self, messages, *, temperature=None, max_tokens=None):
        try:
            raise httpx.ReadTimeout("timed out")
        except httpx.HTTPError as cause:
            raise TransportError("chat request failed: purchase at Acme for $45.00") from cause


async def test_http_failure_carries_kind_and_type(tmp_path):
    commands, storage, bundle = _rig(tmp_path, _TimesOut())
    async with _client(signed_app(bundle, storage, commands=commands)) as client:
        body = (await client.post("/cycles", json={"key": "k1"})).json()
        resent = (await client.post("/cycles", json={"key": "k1"})).json()

    assert (body["outcome"], body["error_kind"], body["error_type"]) == ("failed", "timeout", "TransportError")
    assert "exception" not in body and resent == body
    assert (await commands.run_now("k1", actor=ACTOR)).to_wire() == body


async def test_http_set_aside_is_the_hosts(tmp_path):
    bundle = finance_bundle(tmp_path / "inbox", amount=100)  # on target: only the extraction asks the model
    adapter = _PendingExtractionAdapter(
        _extraction_adapter_config(amount="number", merchant="string"),
        [_pending_envelope("o1", "Paid $45.00 to Acme Corp.", "amount", "merchant")],
    )
    reply = _ScriptedTransport(['{"amount": 45.0, "merchant": "Globex Corp"}'])
    storage, registry, executor = wire(tmp_path / "store", bundle, shared=True)
    commands = Commands(bundle, storage, registry, executor, transport=reply, adapters=[adapter])
    async with _client(signed_app(bundle, storage, commands=commands)) as client:
        body = (await client.post("/cycles", json={"key": "k1"})).json()

    assert body["set_aside"] == {"not_in_text": 1} and body["observations"] == {"bank": 1}
    assert (await commands.run_now("k1", actor=ACTOR)).to_wire() == body

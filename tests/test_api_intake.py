"""`POST /observations` — add observations over HTTP, through the one `Commands.add_observations`
`tests/test_core_intake.py` drives in-process (its rig is imported here): the real gate, loop step
and SQLite store, with a fake only at the model seam. The app is driven by `httpx.ASGITransport`
on the test's own event loop, so a second request can land while a cycle holds one open.
"""

from __future__ import annotations

import asyncio
import sqlite3
import sys
from dataclasses import asdict

import pytest

from loom.api.__main__ import main as api_main
from loom.api.lazy_storage import PendingStorage
from loom.contracts import SetAsideReason
from loom.core import LazyCommands, RefusalReason
from loom.core.intake import MAX_RECORDS
from loom.storage import SqliteStorageBackend, StorageFull

from .test_api_commands import _client
from .test_core_commands import _Down, _Gated, commands_over
from .test_core_intake import _AMOUNT_AND_MERCHANT, _rig, _second_connection, push_bundle, sale
from .test_core_loop import _ScriptedTransport
from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

from .support import signed_app, issue_on_disk

_COLUMNS = ["source", "id", "type", "timestamp", "fields", "tags", "extracted", "unextracted", "cycle_id"]


def _rows(storage) -> list:
    return storage.query_observations(select=_COLUMNS, limit=100).rows


async def test_run_token_ships_observations(tmp_path):
    """A delegated run ships its observations over `POST /observations` (ADR 0016 rule 5) and opens no other write:
    its token adds the records, and `POST /cycles` refuses it with 403."""
    from loom.api.tokens import issue, namespace_for
    from loom.delegated.escalation import run_caller_id

    over_http, http_store, bundle = _rig(tmp_path)
    app = signed_app(bundle, http_store, commands=over_http)
    token = issue(app.state.test_secrets, namespace_for(bundle.name), run_caller_id("00000000-0000-4000-8000-000000000001"))
    run = {"Authorization": f"Bearer {token}"}
    async with _client(app) as client:

        shipped = await client.post("/observations", json={"adapter": "hook", "records": [sale("s1")]}, headers=run)
        refused = await client.post("/cycles", json={"key": "k1"}, headers=run)

    assert shipped.status_code == 200
    assert refused.status_code == 403
    assert len(_rows(http_store)) == 1


async def test_http_and_host_agree(tmp_path):
    over_http, http_store, bundle = _rig(tmp_path / "http")
    in_process, host_store = commands_over(bundle, tmp_path / "host", None)  # the same bundle, its own store
    records = [sale("s1"), "not an object", sale("s2", 40)]
    async with _client(signed_app(bundle, http_store, commands=over_http)) as client:
        resp = await client.post("/observations", json={"adapter": "hook", "records": records})
        assert resp.status_code == 200
        other = _second_connection(bundle, tmp_path / "http")  # the reply came after the rows were stored
        assert len(other.query_observations(select=["id"], limit=10).rows) == 2
        other.close()

    result = asdict(await in_process.add_observations("hook", records))

    assert resp.json() == result
    assert [o["status"] for o in result["records"]] == ["stored", "refused", "stored"]
    assert _rows(http_store) == _rows(host_store) and len(_rows(http_store)) == 2


@pytest.mark.parametrize(
    ("adapter", "reason"),
    [("transaction-inbox", "poll adapter"), ("nope", "no adapter named 'nope'")],
    ids=["poll_adapter", "unknown_adapter"],
)
async def test_post_refuses_a_non_push_adapter(tmp_path, adapter, reason):
    commands, storage, bundle = _rig(tmp_path)
    async with _client(signed_app(bundle, storage, commands=commands)) as client:
        resp = await client.post("/observations", json={"adapter": adapter, "records": [sale("s1")]})

    assert resp.status_code == 422
    assert set(resp.json()) == {"detail"} and reason in resp.json()["detail"]
    assert storage.query_observations(select=["id"], limit=10).rows == []


@pytest.mark.parametrize(
    "body",
    [
        {}, {"adapter": "hook"}, {"records": [{}]}, {"adapter": "", "records": [{}]},
        {"adapter": "hook", "records": []},
        {"adapter": "hook", "records": [{}], "actor": {"id": "root", "kind": "human"}},
    ],
    ids=["empty", "no_records", "no_adapter", "blank_adapter", "empty_records", "extra_key"],
)
async def test_post_rejects_bad_bodies(tmp_path, body):
    commands, storage, bundle = _rig(tmp_path)
    async with _client(signed_app(bundle, storage, commands=commands)) as client:
        resp = await client.post("/observations", json=body)

    assert resp.status_code == 422 and storage.query_observations(select=["id"], limit=10).rows == []


async def test_post_bounds_the_call(tmp_path):
    # The most records a call may hold are taken whole; one more is refused by the request model itself,
    # before a handler runs. Fails without `max_length`: the handler's own refusal would answer a string.
    commands, storage, bundle = _rig(tmp_path)
    async with _client(signed_app(bundle, storage, commands=commands)) as client:
        whole = await client.post("/observations", json={"adapter": "hook", "records": ["x"] * MAX_RECORDS})
        over = await client.post("/observations", json={"adapter": "hook", "records": ["x"] * (MAX_RECORDS + 1)})

    assert whole.status_code == 200 and len(whole.json()["records"]) == MAX_RECORDS
    assert over.status_code == 422 and over.json()["detail"][0]["type"] == "too_long"


async def test_the_handler_bound_is_a_422(tmp_path, monkeypatch):
    # The bound in-process raises `AddRefused`. Fails if the route does not answer it with its reason:
    # a plain `ValueError` there would be a 500.
    monkeypatch.setattr("loom.core.intake.MAX_RECORDS", 2)  # the request model's own bound is the real one
    commands, storage, bundle = _rig(tmp_path)
    async with _client(signed_app(bundle, storage, commands=commands)) as client:
        resp = await client.post("/observations", json={"adapter": "hook", "records": [sale("a"), sale("b"), sale("c")]})

    assert resp.status_code == 422 and resp.json()["detail"] == "an add takes 1 to 2 records, got 3"
    assert storage.query_observations(select=["id"], limit=10).rows == []


async def test_post_503_when_wiring_cannot_build(tmp_path):
    _, storage, bundle = _rig(tmp_path)

    def broken():
        raise RuntimeError("no wiring for this bundle")

    async with _client(signed_app(bundle, storage, commands=LazyCommands(broken))) as client:
        resp = await client.post("/observations", json={"adapter": "hook", "records": [sale("s1")]})

    assert resp.status_code == 503
    assert resp.json()["detail"] == "cannot add observations here: RuntimeError: no wiring for this bundle"
    assert storage.query_observations(select=["id"], limit=10).rows == []


async def test_post_503_without_the_add_lock(tmp_path, monkeypatch):
    commands, storage, bundle = _rig(tmp_path)
    monkeypatch.setitem(sys.modules, "fcntl", None)  # a platform without it: no add runs unguarded
    async with _client(signed_app(bundle, storage, commands=commands)) as client:
        resp = await client.post("/observations", json={"adapter": "hook", "records": [sale("s1")]})

    assert resp.status_code == 503 and "the add lock needs fcntl" in resp.json()["detail"]
    assert storage.query_observations(select=["id"], limit=10).rows == []


async def test_post_names_a_host_mismatch(tmp_path):
    # The bundle declares a host-supplied model and the server wired none (ADR 0012 §4): refused with
    # the reason before any record is stored or any call is spent, never a 500.
    bundle = push_bundle(tmp_path / "inbox")
    bundle = bundle.model_copy(update={"inference": bundle.inference.model_copy(update={"provider": "host"})})
    transport = _ScriptedTransport([_AMOUNT_AND_MERCHANT])
    commands, storage = commands_over(bundle, tmp_path / "store", transport)
    async with _client(signed_app(bundle, storage, commands=commands)) as client:
        resp = await client.post("/observations", json={"adapter": "receipts", "records": [
            {"id": "r1", "at": sale("x")["at"], "body": "Paid $45.00 to Acme Corp on Monday."}]})

    assert resp.status_code == 422
    assert "inference.provider 'host' but no host-supplied transport" in resp.json()["detail"]
    assert transport.calls == [] and storage.query_observations(select=["id"], limit=10).rows == []


async def test_post_needs_commands(tmp_path):
    _, storage, bundle = _rig(tmp_path)
    app = signed_app(bundle, storage)
    async with _client(app) as client:
        resp = await client.post("/observations", json={"adapter": "hook", "records": [sale("s1")]})

    assert resp.status_code == 405 and "post" not in app.openapi()["paths"]["/observations"]


async def test_post_during_a_cycle_lands(tmp_path):
    transport = _Gated()
    commands, storage, bundle = _rig(tmp_path, transport, amount=1500)
    async with _client(signed_app(bundle, storage, commands=commands)) as client:
        cycle = asyncio.create_task(client.post("/cycles", json={"key": "k1"}))
        await transport.entered.wait()

        added = await client.post("/observations", json={"adapter": "hook", "records": [sale("s1")]})
        refused = await client.post("/cycles", json={"key": "k2"})  # a second cycle is still refused

        assert added.status_code == 200 and added.json()["records"][0]["status"] == "stored"
        assert refused.status_code == 409
        transport.release.set()
        assert (await cycle).status_code == 200


async def test_push_adapter_shows_no_transport(tmp_path):
    # A push adapter fetches nothing, so the `native` it carries by default is no answer:
    # `/info` and the definition's `sources` say none (null), a poll adapter keeps its own.
    commands, storage, bundle = _rig(tmp_path)
    async with _client(signed_app(bundle, storage, commands=commands)) as client:
        adapters = (await client.get("/info")).json()["adapters"]
        sources = (await client.get("/definition")).json()["sources"]

    expected = [("transaction-inbox", "native"), ("hook", None), ("receipts", None)]
    assert [(a["name"], a["transport"]) for a in adapters] == expected
    assert [(s["name"], s["transport"]) for s in sources] == expected


async def test_a_full_store_is_507(tmp_path, monkeypatch):
    commands, storage, bundle = _rig(tmp_path)

    def full(*args, **kwargs):
        raise StorageFull("storage is at its retention.max_bytes cap")

    monkeypatch.setattr(storage, "write_envelope", full)
    async with _client(signed_app(bundle, storage, commands=commands)) as client:
        resp = await client.post("/observations", json={"adapter": "hook", "records": [sale("s1")]})

    assert resp.status_code == 507 and "max_bytes" in resp.json()["detail"]


# --- the server's own construction: `python -m loom.api` serves POST /observations -------------


def _served(monkeypatch, tmp_path, transport=None):
    """(bundle, store folder, app) as `main()` of `python -m loom.api` builds them: the bundle and the
    store folder are the test's; the wiring, `Commands` and routes are the server's own construction."""
    bundle = push_bundle(tmp_path / "inbox")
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


async def test_server_adds_only_to_a_ready_store(tmp_path, monkeypatch):
    bundle, folder, app = _served(monkeypatch, tmp_path, _Down())
    body = {"adapter": "hook", "records": [sale("s1")]}
    async with _client(app) as client:
        early = await client.post("/observations", json=body)
        assert early.status_code == 503
        assert "no store" in early.json()["detail"] and "python -m loom.core <bundle>" in early.json()["detail"]
        assert not folder.exists()  # this process created nothing

        SqliteStorageBackend(bundle, base_dir=folder).close()  # `python -m loom.core` has run once
        added = await client.post("/observations", json=body)
        resent = await client.post("/observations", json=body)

    assert added.status_code == 200 and resent.json() == added.json()
    reader = SqliteStorageBackend(bundle, base_dir=folder, read_only=True)
    [outcome] = added.json()["records"]
    assert reader.get_envelope(outcome["source"], outcome["id"]).fields["amount"] == 30
    reader.close()


async def test_server_refuses_a_behind_store(tmp_path, monkeypatch):
    bundle, folder, app = _served(monkeypatch, tmp_path)
    SqliteStorageBackend(bundle, base_dir=folder).close()
    db = folder / f"{bundle.name}.sqlite3"
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA user_version = 7")
    conn.commit()
    conn.close()

    async with _client(app) as client:
        resp = await client.post("/observations", json={"adapter": "hook", "records": [sale("s1")]})

    assert resp.status_code == 503 and "version 7" in resp.json()["detail"]
    conn = sqlite3.connect(db)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 7  # this process never migrates a store
    assert conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 0
    conn.close()


async def test_server_builds_no_push_adapter(tmp_path, monkeypatch):
    """The wiring `python -m loom.api` builds on the first command skips a push adapter: with one in the
    bundle the add is served, where building it (a native adapter with no path) refuses every command."""
    bundle, folder, app = _served(monkeypatch, tmp_path)
    SqliteStorageBackend(bundle, base_dir=folder).close()
    async with _client(app) as client:
        resp = await client.post("/observations", json={"adapter": "receipts", "records": [
            {"id": "r1", "at": sale("x")["at"], "body": "Paid $45.00 to Acme Corp on Monday."}]})

    assert resp.status_code == 200
    held = resp.json()["records"][0]["unextracted"]
    assert set(held) == {"amount", "merchant"}  # no model was built for this bundle: the fields are held


async def test_http_carries_the_closed_reason(tmp_path):
    over_http, http_store, bundle = _rig(tmp_path / "http")  # no model: both fields are held
    in_process, _ = commands_over(bundle, tmp_path / "host", None)
    records = [{"id": "r1", "at": sale("x")["at"], "body": "Paid $45.00 to Acme Corp on Monday."}]
    async with _client(signed_app(bundle, http_store, commands=over_http)) as client:
        [over] = (await client.post("/observations", json={"adapter": "receipts", "records": records})).json()["records"]
    [here] = (await in_process.add_observations("receipts", records)).records

    assert over["unextracted_reason"] == {"amount": "no_model", "merchant": "no_model"}
    assert here.unextracted_reason == {"amount": SetAsideReason.no_model, "merchant": SetAsideReason.no_model}
    assert over == asdict(here)


async def test_http_carries_the_refusal_kind(tmp_path):
    over_http, http_store, bundle = _rig(tmp_path / "http")
    in_process, _ = commands_over(bundle, tmp_path / "host", None)
    records = [sale("s1"), "not an object", {"amount": 3}]
    async with _client(signed_app(bundle, http_store, commands=over_http)) as client:
        over = (await client.post("/observations", json={"adapter": "hook", "records": records})).json()["records"]
    here = (await in_process.add_observations("hook", records)).records

    assert [o["refusal_reason"] for o in over] == [None, "not_an_object", "id_missing"]
    assert [r.refusal_reason for r in here] == [None, RefusalReason.not_an_object, RefusalReason.id_missing]
    assert over == [asdict(r) for r in here]

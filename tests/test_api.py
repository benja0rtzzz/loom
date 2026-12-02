"""Agent API — `/health` `/info` `/status` over stored runtime
state only. Proves DESIGN.md §12's "the agent and the API can never disagree":
every assertion here reads what a `StorageBackend` already has on disk, never
what `create_app` computes independently.
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from loom.api import create_app
from loom.contracts import (
    AdapterConfig,
    Bundle,
    Envelope,
    NormalizeSpec,
    OnConflict,
    Transport,
    TriggerMode,
    TriggerSpec,
)
from loom.storage import (
    ObjectiveLifecycle,
    ObjectiveStatus,
    SqliteStorageBackend,
    StatusRecord,
    StorageBackend,
)

from .support import client, make_bundle, signin, storage

_T0 = datetime(2026, 7, 26, 12, 0, 0, tzinfo=timezone.utc)


def _bundle(**overrides) -> Bundle:
    return make_bundle("api-test-agent", objectives={"no_open_threads": "1 == 1"}, **overrides)


@pytest.fixture
def bundle() -> Bundle:
    adapter = AdapterConfig(
        name="mail",
        transport=Transport.native,
        trigger=TriggerSpec(mode=TriggerMode.poll),
        normalize=NormalizeSpec(type="raw"),
        options={"path": "inbox"},
    )
    return _bundle(adapters=[adapter])


def test_health_never_touches_storage(bundle, tmp_path):
    """The response, and that `/health` skips storage. A `Mock(spec=StorageBackend)`
    makes any storage call observable: if `create_app` ever wires `/health` to
    read state (the DESIGN.md §12 uniform surface still needs *some* endpoint
    that answers even with a cold/missing store), `mock_calls` stops being empty."""
    storage = Mock(spec=StorageBackend)
    check, _ = signin(bundle)
    with TestClient(create_app(bundle, storage, signin=check), base_url="http://127.0.0.1") as client:
        resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}
    assert storage.mock_calls == []


def test_info_name_revision_adapters(client, bundle):
    resp = client.get("/info")
    assert resp.status_code == 200
    body = resp.json()
    assert body["name"] == bundle.name
    assert body["revision"] == bundle.revision
    assert body["adapters"] == [{"name": "mail", "transport": "native"}]
    assert body["uptime_seconds"] >= 0.0


def test_info_no_adapters_declared(tmp_path):
    no_adapter_bundle = _bundle()
    backend = SqliteStorageBackend(no_adapter_bundle, base_dir=tmp_path, shared_across_threads=True)
    check, headers = signin(no_adapter_bundle)
    try:
        app = create_app(no_adapter_bundle, backend, signin=check)
        with TestClient(app, base_url="http://127.0.0.1", headers=headers) as client:
            resp = client.get("/info")
    finally:
        backend.close()
    assert resp.status_code == 200
    assert resp.json()["adapters"] == []


@pytest.mark.parametrize("path", ["/health", "/info", "/status"])
def test_uniform_endpoints_reject_writes(client, path):
    """DESIGN.md §12: this surface is reads only — "the write surface is one
    generic discriminated POST", not layered onto the uniform GET endpoints.
    A `POST` here must 405, never silently accept or fall through to a GET
    handler."""
    resp = client.post(path)
    assert resp.status_code == 405


def test_unknown_route_is_404(client):
    resp = client.get("/does-not-exist")
    assert resp.status_code == 404


def test_status_reflects_last_write(client, storage):
    storage.write_status(
        StatusRecord(
            objective="no_open_threads",
            status=ObjectiveStatus.passed,
            evaluated_at=_T0,
            activated_at=_T0,
            updated_at=_T0,
        )
    )
    storage.write_envelope(
        Envelope(id="e1", source="tap-mail", type="obs", timestamp=_T0, ingested_at=_T0, fields={}),
        OnConflict.update,
    )

    resp = client.get("/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["objectives"] == [
        {
            "objective": "no_open_threads",
            "status": "pass",
            "lifecycle": "active",
            "evaluated_at": "2026-07-26T12:00:00Z",
        }
    ]
    assert body["liveness"]["idle"] is False
    assert body["liveness"]["last_signal_at"] == "2026-07-26T12:00:00Z"
    assert body["liveness"]["last_cycle_at"] == "2026-07-26T12:00:00Z"


def test_status_echoes_dropped_objectives(
    client, storage
):
    """DESIGN.md §12: '/status ... read the *same* runtime state the loop last
    wrote'. `_read_status` never filters `storage.list_status()` against the
    *current* `bundle.goal.objectives` — a revision that drops an objective
    still leaves its last-known row in storage, and the read surface must keep
    echoing it verbatim rather than silently hiding stale state (a bundle-
    revision mismatch). `list_status` orders rows
    `ORDER BY objective` (sqlite_backend.py), so alphabetical order is asserted
    directly rather than restated as a constant."""
    storage.write_status(
        StatusRecord(
            objective="no_open_threads",
            status=ObjectiveStatus.passed,
            evaluated_at=_T0,
            activated_at=_T0,
            updated_at=_T0,
        )
    )
    storage.write_status(
        StatusRecord(
            objective="z_retired_objective",
            status=ObjectiveStatus.no_data,
            lifecycle=ObjectiveLifecycle.expired,
            evaluated_at=_T0,
            activated_at=_T0,
            updated_at=_T0,
        )
    )

    resp = client.get("/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["objectives"] == [
        {
            "objective": "no_open_threads",
            "status": "pass",
            "lifecycle": "active",
            "evaluated_at": "2026-07-26T12:00:00Z",
        },
        {
            "objective": "z_retired_objective",
            "status": "no_data",
            "lifecycle": "expired",
            "evaluated_at": "2026-07-26T12:00:00Z",
        },
    ]


def test_status_idle_before_envelope(client):
    resp = client.get("/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["objectives"] == []
    assert body["liveness"] == {"last_signal_at": None, "last_cycle_at": None, "idle": True}


def test_status_liveness_survives_fresh_app(bundle, storage, tmp_path):
    """The point of `last_observation_at` (storage/backend.py): a *new* `create_app`
    call — the "process restarted" case — still sees the signal, because it was
    never held only in the old app's memory."""
    storage.write_envelope(
        Envelope(id="e1", source="tap-mail", type="obs", timestamp=_T0, ingested_at=_T0, fields={}),
        OnConflict.update,
    )
    check, headers = signin(bundle)
    fresh_client = TestClient(create_app(bundle, storage, signin=check), base_url="http://127.0.0.1", headers=headers)
    body = fresh_client.get("/status").json()
    assert body["liveness"]["last_signal_at"] == "2026-07-26T12:00:00Z"

"""`timezone: host` through the release path (ADR 0012 §4).

`release.approve` takes the host's zone as `run_cycle` does, through the one check
(`safety/zone.py::validate_host_timezone`): required for a `timezone: host` bundle,
refused for one that did not declare `host`, refused before any work, never defaulted.
The Agent API is never given a zone, so `POST /proposals/{id}/approve` and
`GET /reports[/{name}]` refuse such a bundle with a reason (`api/zone.py`) and keep
working for a bundle that names its own zone.

The fixture: two records on 2026-07-15, at 10:00Z (1) and 15:00Z (10), `now` = 21:00Z.
"Today" began at 06:00Z in Mexico City (spent 11) and at 12:00Z in Auckland (spent 10),
and the capability's gate is `m.spent_today <= 10`, so the zone decides whether an
approval executes or is denied.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from loom.api import create_app
from loom.audit.ledger import CheckpointStage, LedgerOutcome
from loom.contracts import (
    Aggregation,
    Bundle,
    Envelope,
    MeasureSpec,
    OnConflict,
    Period,
    Principal,
    PrincipalKind,
)
from loom.safety import release

from .support import make_bundle, park, transfer_cap, wire
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

UTC = timezone.utc
MX = "America/Mexico_City"
AKL = "Pacific/Auckland"
NOW = datetime(2026, 7, 15, 21, 0, tzinfo=UTC)
ACTOR = Principal(id="operator-1", kind=PrincipalKind.human, authenticated=True)
ACTOR_BODY = {"actor": {"id": "operator-1", "kind": "human", "authenticated": True}}


def _bundle(zone: str | None) -> Bundle:
    """`zone=None`: a bundle with no timezone, so no period measure (a period needs one)."""
    measures = {}
    condition = None
    if zone is not None:
        measures = {
            "spent_today": MeasureSpec(
                aggregation=Aggregation.sum, field="fields.amount", period=Period.day, default=0
            )
        }
        condition = "m.spent_today <= 10"
    return make_bundle(
        "host-zone-release-test", measures=measures, capabilities=[transfer_cap(condition=condition)],
        timezone=zone,
    )


def _row(id: str, hour: int, amount: float) -> Envelope:
    ts = datetime(2026, 7, 15, hour, tzinfo=UTC)
    return Envelope(
        id=id, source="bank", type="txn", timestamp=ts, ingested_at=ts, fields={"amount": amount}
    )


def _rig(tmp_path, zone: str | None, *, shared: bool = False):
    bundle = _bundle(zone)
    storage, registry, executor = wire(tmp_path, bundle, shared=shared)
    storage.write_envelope(_row("early", 10, 1), OnConflict.update)
    storage.write_envelope(_row("late", 15, 10), OnConflict.update)
    return bundle, storage, registry, executor


def _trail(storage, proposal_id: str) -> list[tuple[CheckpointStage, LedgerOutcome | None]]:
    return [(r.checkpoint_stage, r.outcome) for r in storage.query_audit(proposal_id=proposal_id)]


def _forbid_measures(monkeypatch, storage) -> None:
    def refuse(*args, **kwargs):
        raise AssertionError("measures were computed before the zone was checked")

    monkeypatch.setattr(storage, "compute_measures", refuse)


# --- release.approve: the host's zone -------------------------------------------------------


@pytest.mark.parametrize(
    "zone, stage, outcome",
    [
        (MX, CheckpointStage.failed, LedgerOutcome.rejected),  # spent 11: the gate denies
        (AKL, CheckpointStage.executed, LedgerOutcome.success),  # spent 10: the gate admits
    ],
)
async def test_approve_reads_host_zone(tmp_path, zone, stage, outcome):
    bundle, storage, registry, executor = _rig(tmp_path, "host")
    await park(executor, "p-1")

    result = await release.approve(
        bundle, storage, registry, executor, proposal_id="p-1", actor=ACTOR, now=NOW, timezone=zone
    )

    assert (result.checkpoint_stage, result.outcome) == (stage, outcome)
    assert _trail(storage, "p-1")[-1] == (stage, outcome)
    storage.close()


@pytest.mark.parametrize(
    "zone, outcome", [(MX, LedgerOutcome.rejected), (AKL, LedgerOutcome.success)]
)
async def test_approve_host_zone_anchors_clock(
    tmp_path, monkeypatch, zone, outcome
):
    monkeypatch.setattr("loom.safety.release.now_utc", lambda: NOW)  # the unpinned instant
    bundle, storage, registry, executor = _rig(tmp_path, "host")
    await park(executor, "p-1")

    result = await release.approve(
        bundle, storage, registry, executor, proposal_id="p-1", actor=ACTOR, timezone=zone
    )

    assert result.outcome is outcome
    storage.close()


@pytest.mark.parametrize("missing", ["omitted", None, ""])
async def test_approve_no_host_zone_refused(
    tmp_path, monkeypatch, missing
):
    bundle, storage, registry, executor = _rig(tmp_path, "host")
    await park(executor, "p-1")
    before = _trail(storage, "p-1")
    _forbid_measures(monkeypatch, storage)
    kwargs = {} if missing == "omitted" else {"timezone": missing}

    with pytest.raises(ValueError, match=r"no timezone was given.*timezone= to approve"):
        await release.approve(
            bundle, storage, registry, executor, proposal_id="p-1", actor=ACTOR, now=NOW, **kwargs
        )

    assert _trail(storage, "p-1") == before  # no ledger row
    assert [p.proposal_id for p in release.list_pending(storage)] == ["p-1"]  # still parked
    monkeypatch.undo()
    result = await release.approve(  # and releasable once the host says where it is
        bundle, storage, registry, executor, proposal_id="p-1", actor=ACTOR, now=NOW, timezone=AKL
    )
    assert result.outcome is LedgerOutcome.success
    storage.close()


@pytest.mark.parametrize("named", [None, MX])
async def test_approve_refuses_undeclared_zone(
    tmp_path, monkeypatch, named
):
    # No zone at all, or the bundle's own: a host never silently overrides it (ADR 0012).
    bundle, storage, registry, executor = _rig(tmp_path, named)
    await park(executor, "p-1")
    before = _trail(storage, "p-1")
    _forbid_measures(monkeypatch, storage)

    with pytest.raises(ValueError, match=r"passed to approve.*never silently overrides"):
        await release.approve(
            bundle, storage, registry, executor, proposal_id="p-1", actor=ACTOR, now=NOW, timezone=AKL
        )

    assert _trail(storage, "p-1") == before
    storage.close()


# macOS resolves `ZoneInfo("europe/paris")`, Linux does not; approve refuses it on both.
@pytest.mark.parametrize(
    ("zone", "reason"),
    [("Not/AZone", "passed to approve is not a zone in the IANA tz database"),
     ("europe/paris", r"passed to approve is spelled in the wrong case.*'Europe/Paris'")],
    ids=["not_in_tzdb", "wrong_case"],
)
async def test_approve_refuses_bad_zone(tmp_path, monkeypatch, zone, reason):
    bundle, storage, registry, executor = _rig(tmp_path, "host")
    await park(executor, "p-1")
    before = _trail(storage, "p-1")
    _forbid_measures(monkeypatch, storage)

    with pytest.raises(ValueError, match=reason):
        await release.approve(
            bundle, storage, registry, executor, proposal_id="p-1", actor=ACTOR, now=NOW,
            timezone=zone,
        )

    assert _trail(storage, "p-1") == before
    storage.close()


async def test_approve_refuses_naive_now(tmp_path):
    # `astimezone` would silently take a naive value as this machine's zone; the engine
    # already refuses a naive `now`, and the host-zone path must not weaken that.
    bundle, storage, registry, executor = _rig(tmp_path, "host")
    await park(executor, "p-1")

    with pytest.raises(ValueError, match="timezone-aware"):
        await release.approve(
            bundle, storage, registry, executor, proposal_id="p-1", actor=ACTOR,
            now=datetime(2026, 7, 15, 21, 0), timezone=AKL,
        )

    assert _trail(storage, "p-1")[-1] == (CheckpointStage.validated, LedgerOutcome.pending)
    storage.close()


async def test_named_zone_bundle_approves(tmp_path):
    # The bundle's own zone is applied by the store for every caller, as before: Mexico
    # City's day holds both records (11), so the gate denies.
    bundle, storage, registry, executor = _rig(tmp_path, MX)
    await park(executor, "p-1")

    result = await release.approve(
        bundle, storage, registry, executor, proposal_id="p-1", actor=ACTOR, now=NOW
    )

    assert result.outcome is LedgerOutcome.rejected
    storage.close()


# --- the Agent API: never given a zone, so it refuses a `host` bundle ------------------------


def _client(bundle: Bundle, storage) -> TestClient:
    return TestClient(create_app(bundle, storage), base_url="http://127.0.0.1")


def test_reports_refuse_host_zone(tmp_path):
    bundle, storage, _, _ = _rig(tmp_path, "host", shared=True)
    client = _client(bundle, storage)
    try:
        for path, route in [
            ("/reports", "GET /reports"),
            ("/reports/spent_today", "GET /reports/{name}"),
            ("/reports/no_such_measure", "GET /reports/{name}"),  # refused first, not a 404
        ]:
            resp = client.get(path)
            assert resp.status_code == 501, path
            detail = resp.json()["detail"]
            assert route in detail and "timezone 'host'" in detail, detail
            assert "safety.release.approve(timezone=" in detail  # where the host goes instead
    finally:
        storage.close()


def test_approve_route_refuses_host_zone(tmp_path, monkeypatch):
    bundle, storage, registry, executor = _rig(tmp_path, "host", shared=True)
    asyncio.run(park(executor, "p-1"))
    before = _trail(storage, "p-1")
    _forbid_measures(monkeypatch, storage)
    client = _client(bundle, storage)
    try:
        resp = client.post("/proposals/p-1/approve", json=ACTOR_BODY)
        assert resp.status_code == 501
        detail = resp.json()["detail"]
        assert "POST /proposals/{id}/approve" in detail and "timezone 'host'" in detail, detail

        assert _trail(storage, "p-1") == before  # nothing written
        assert [p["proposal_id"] for p in client.get("/proposals").json()] == ["p-1"]  # still parked
        # Rejecting reads no measure and needs no zone: it is not refused.
        assert client.post("/proposals/p-1/reject", json=ACTOR_BODY).status_code == 200
    finally:
        storage.close()


def test_routes_serve_named_zone_bundle(tmp_path, monkeypatch):
    # The refusal is keyed on `host`, not on having a zone: the store applies a named one,
    # so Mexico City's day holds both records (11) on the report and at the approve's gate.
    monkeypatch.setattr("loom.api.reports.now_utc", lambda: NOW)
    monkeypatch.setattr("loom.storage.sqlite_backend.now_utc", lambda: NOW)  # approve's `now=None`
    bundle, storage, registry, executor = _rig(tmp_path, MX, shared=True)
    asyncio.run(park(executor, "p-1"))
    client = _client(bundle, storage)
    try:
        report = client.get("/reports")
        assert report.status_code == 200 and report.json()["spent_today"]["value"] == 11
        assert client.get("/reports/spent_today").json()["value"] == 11
        resp = client.post("/proposals/p-1/approve", json=ACTOR_BODY)
        assert resp.status_code == 200  # computed, not refused
        assert resp.json()["outcome"] == "rejected"  # 11 > 10: the gate denies, with a reason
    finally:
        storage.close()

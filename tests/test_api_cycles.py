"""``GET /cycles`` / ``GET /cycles/{cycle_id}`` — the HTTP surface over
``loom.core.history``. The DoD's own cross-check —
"the in-process read and ``GET /cycles`` return the same data for the same
store, and a test fails if they diverge" — is exercised directly: every
summary/detail test below also calls `loom.core.history` against the exact
same store and asserts the two agree, not just that the HTTP route "looks
right" in isolation.

Every test fabricates state through a *writing* `SqliteStorageBackend` first,
then serves it with a *read-only* one — never raw SQL, mirroring
`tests/test_api_observations.py`'s own convention.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from loom.api.cycles import DEFAULT_LIMIT, MAX_LIMIT, _decode_cursor, _encode_cursor
from loom.audit.ledger import AuditEntry, CheckpointStage, LedgerOutcome
from loom.contracts import (
    Aggregation,
    Bundle,
    MeasureSpec,
    ObjectiveSpec,
    OnConflict,
)
from loom.core import history
from loom.core.definition import definition_view
from loom.storage import ObjectiveStatus
from loom.storage.backend import CycleCursor
from loom.storage.records import MeasureSample, SkipRecord

from .support import envelope as _envelope, make_bundle, read_only_storage, reader_client, status

_T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _bundle(**overrides) -> Bundle:
    return make_bundle("cycles-test-agent", **overrides)


@pytest.fixture
def bundle() -> Bundle:
    return _bundle()


# --- GET /cycles: matches the in-process read, exactly -------------------------------------


def test_list_cycles_quiet_matches_read(reader_client, read_only_storage):
    writer, _ = read_only_storage
    writer.write_envelope(_envelope("o1"), OnConflict.update, cycle_id="cycle-q1")
    writer.write_status(status("has_x", ObjectiveStatus.passed), cycle_id="cycle-q1")

    c = reader_client()
    with c:
        resp = c.get("/cycles")
    assert resp.status_code == 200
    body = resp.json()

    direct = history.list_cycles(c.reader, limit=DEFAULT_LIMIT)
    assert len(body["cycles"]) == len(direct.cycles) == 1
    [wire] = body["cycles"]
    [summary] = direct.cycles
    assert wire["cycle_id"] == summary.cycle_id == "cycle-q1"
    assert wire["new_records"] == summary.new_records == 1
    assert wire["objective_status"] == summary.objective_status == {"has_x": "pass"}
    assert wire["reasoned"] == summary.reasoned is False
    assert wire["proposals"] == []
    assert wire["truncated"] == summary.truncated is False


def test_list_cycles_reasoning_matches(reader_client, read_only_storage):
    writer, _ = read_only_storage
    cycle = "cycle-r1"
    writer.write_status(status("has_x", ObjectiveStatus.failed), cycle_id=cycle)
    writer.write_audit(
        AuditEntry(
            proposal_id="call-1", checkpoint_stage=CheckpointStage.inferred, cycle_id=cycle,
            outcome=LedgerOutcome.success,
        )
    )
    writer.write_audit(
        AuditEntry(
            proposal_id="prop-1", checkpoint_stage=CheckpointStage.proposed, cycle_id=cycle,
            model_output={"method": "append_note", "params": {}, "rationale": "r"},
        )
    )
    writer.write_audit(
        AuditEntry(
            proposal_id="prop-1", checkpoint_stage=CheckpointStage.executed, cycle_id=cycle,
            outcome=LedgerOutcome.success,
        )
    )

    c = reader_client()
    with c:
        resp = c.get("/cycles")
    [wire] = resp.json()["cycles"]
    [summary] = history.list_cycles(c.reader, limit=DEFAULT_LIMIT).cycles

    assert wire["reasoned"] == summary.reasoned is True
    assert wire["proposals"] == [
        {
            "proposal_id": "prop-1", "method": "append_note",
            "checkpoint_stage": "executed", "outcome": "success",
        }
    ]
    assert wire["proposals"][0]["method"] == summary.proposals[0].method


def test_list_cycles_cursor_page_boundary(reader_client, read_only_storage):
    writer, _ = read_only_storage
    for i in range(3):
        writer.write_status(
            status("x", ObjectiveStatus.passed, ts=_T0 + timedelta(hours=i)), cycle_id=f"cycle-{i}"
        )

    c = reader_client()
    with c:
        page1 = c.get("/cycles", params={"limit": 2}).json()
        assert [cy["cycle_id"] for cy in page1["cycles"]] == ["cycle-2", "cycle-1"]
        assert page1["next_cursor"] is not None

        page2 = c.get("/cycles", params={"limit": 2, "cursor": page1["next_cursor"]}).json()
        assert [cy["cycle_id"] for cy in page2["cycles"]] == ["cycle-0"]
        assert page2["next_cursor"] is None


def test_empty_store_empty_200(reader_client):
    c = reader_client()
    with c:
        resp = c.get("/cycles")
    assert resp.status_code == 200
    assert resp.json() == {"cycles": [], "next_cursor": None}


def test_malformed_cursor_is_a_4xx_not_a_500(reader_client):
    c = reader_client()
    with c:
        resp = c.get("/cycles", params={"cursor": "not-valid-base64!!"})
    assert 400 <= resp.status_code < 500


def test_cursor_round_trips():
    cursor = CycleCursor(timestamp=_T0 + timedelta(seconds=1), cycle_id="cycle-abc123")
    assert _decode_cursor(_encode_cursor(cursor)) == cursor


def test_limit_is_capped(reader_client):
    c = reader_client()
    with c:
        resp = c.get("/cycles", params={"limit": MAX_LIMIT + 1})
    assert resp.status_code == 422


# --- GET /cycles/{cycle_id}: matches the in-process read, exactly --------------------------


def test_get_cycle_matches_read(reader_client, read_only_storage):
    writer, _ = read_only_storage
    cycle = "cycle-full"
    writer.write_envelope(_envelope("obs-1"), OnConflict.update, cycle_id=cycle)
    writer.write_status(status("has_x", ObjectiveStatus.failed), cycle_id=cycle)
    writer.write_audit(
        AuditEntry(
            proposal_id="call-9", checkpoint_stage=CheckpointStage.inferred, cycle_id=cycle,
            outcome=LedgerOutcome.success,
        )
    )

    c = reader_client()
    with c:
        resp = c.get(f"/cycles/{cycle}")
    assert resp.status_code == 200
    body = resp.json()

    direct = history.cycle_detail(c.reader, cycle)
    assert [s["kind"] for s in body["stages"]] == [s.kind for s in direct.stages] == [
        "observation", "status", "model_call",
    ]
    assert body["cycle_id"] == direct.cycle_id == cycle
    assert all(s["data"]["cycle"] == cycle for s in body["stages"])
    assert body["truncated"] == direct.truncated is False


def _cycle_record_bundle(**overrides) -> Bundle:
    kwargs = dict(
        goal=ObjectiveSpec(objectives={"has_x": "m.count_x > 0"}),
        measures={"count_x": MeasureSpec(aggregation=Aggregation.count, filter="type == 'x'")},
    )
    kwargs.update(overrides)
    return _bundle(**kwargs)


def test_list_wire_no_record_fields(reader_client, read_only_storage):
    # A cycle with no record reads as no record, never as an error.
    writer, _ = read_only_storage
    writer.write_status(status("has_x", ObjectiveStatus.passed), cycle_id="cycle-no-record")

    c = reader_client()
    with c:
        body = c.get("/cycles").json()

    [wire] = body["cycles"]
    assert wire["measures"] is None
    assert wire["margins"] is None
    assert wire["revision"] is None
    assert wire["error"] is None


def test_list_wire_joins_record_fields(reader_client, read_only_storage, bundle, tmp_path):
    writer, _ = read_only_storage
    record_bundle = _cycle_record_bundle(name=bundle.name)
    cycle = "cycle-with-record"
    writer.write_status(status("has_x", ObjectiveStatus.failed), cycle_id=cycle)
    writer.write_cycle_record(
        record_bundle,
        cycle_id=cycle,
        started_at=_T0,
        ended_at=_T0,
        measures={"count_x": MeasureSample(value=0)},
        objective_status={"has_x": ObjectiveStatus.failed},
        definition=definition_view(record_bundle).model_dump(mode="json"),
        error="TransportError: host transport unreachable",
    )

    c = reader_client()
    with c:
        body = c.get("/cycles").json()
    direct = history.list_cycles(c.reader, limit=DEFAULT_LIMIT)

    [wire] = body["cycles"]
    [summary] = direct.cycles
    assert wire["measures"] == {"count_x": {"no_data": False, "value": 0}}
    assert summary.measures == {"count_x": MeasureSample(value=0)}
    assert wire["margins"] == summary.margins == {"has_x": 0.0}
    assert wire["revision"] == summary.revision == record_bundle.revision
    assert wire["error"] == summary.error == "TransportError: host transport unreachable"


def test_get_wire_joins_record_fields(reader_client, read_only_storage, bundle):
    writer, _ = read_only_storage
    record_bundle = _cycle_record_bundle(name=bundle.name)
    cycle = "cycle-detail-with-record"
    writer.write_status(status("has_x", ObjectiveStatus.failed), cycle_id=cycle)
    writer.write_cycle_record(
        record_bundle,
        cycle_id=cycle,
        started_at=_T0,
        ended_at=_T0,
        measures={"count_x": MeasureSample(value=0)},
        objective_status={"has_x": ObjectiveStatus.failed},
        definition=definition_view(record_bundle).model_dump(mode="json"),
        error="TransportError: host transport unreachable",
    )

    c = reader_client()
    with c:
        body = c.get(f"/cycles/{cycle}").json()
    direct = history.cycle_detail(c.reader, cycle)

    assert body["measures"] == {"count_x": {"no_data": False, "value": 0}}
    assert direct.measures == {"count_x": MeasureSample(value=0)}
    assert body["margins"] == direct.margins == {"has_x": 0.0}
    assert body["revision"] == direct.revision == record_bundle.revision
    assert body["error"] == direct.error == "TransportError: host transport unreachable"


def test_get_wire_carries_skips(reader_client, read_only_storage, bundle):
    # So the API and viewer can see skips, the detail wire
    # names each skipped adapter/stream with its count and first record id.
    # Fails if `_cycle_detail_wire` drops `skips`.
    writer, _ = read_only_storage
    record_bundle = _cycle_record_bundle(name=bundle.name)
    cycle = "cycle-with-skips"
    writer.write_status(status("has_x", ObjectiveStatus.passed), cycle_id=cycle)
    writer.write_cycle_record(
        record_bundle,
        cycle_id=cycle,
        started_at=_T0,
        ended_at=_T0,
        measures={"count_x": MeasureSample(value=1)},
        objective_status={"has_x": ObjectiveStatus.passed},
        definition=definition_view(record_bundle).model_dump(mode="json"),
        skips=[SkipRecord(adapter="anki", stream="leeches", count=4, first_record_id="r7")],
    )

    c = reader_client()
    with c:
        body = c.get(f"/cycles/{cycle}").json()
    direct = history.cycle_detail(c.reader, cycle)

    assert body["skips"] == [{"adapter": "anki", "stream": "leeches", "count": 4, "first_record_id": "r7"}]
    assert [SkipRecord(**s) for s in body["skips"]] == direct.skips


def test_get_wire_empty_skips(reader_client, read_only_storage):
    writer, _ = read_only_storage
    writer.write_status(status("has_x", ObjectiveStatus.passed), cycle_id="cycle-quiet")

    c = reader_client()
    with c:
        body = c.get("/cycles/cycle-quiet").json()

    assert body["skips"] == []


def test_get_unknown_cycle_is_a_404(reader_client):
    c = reader_client()
    with c:
        resp = c.get("/cycles/no-such-cycle")
    assert resp.status_code == 404

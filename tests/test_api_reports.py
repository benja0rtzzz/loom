"""`GET /reports` / `GET /reports/{name}` — every declared
measure's live value via `StorageBackend.compute_measures`. Proves the API
never disagrees with stored state: every assertion here
fabricates observations through the storage backend (never raw SQL: a
hand-written INSERT would bypass `write_envelope`'s JSON encoding and
generated-column derivation, so a test could pass against a row shape no
real write path ever produces) and checks the response against what
`compute_measures` itself would produce over that same log.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from loom.api import create_app
from loom.contracts import (
    Aggregation,
    Bundle,
    Envelope,
    MeasureSpec,
    OnConflict,
)
from loom.storage import SqliteStorageBackend

from .support import make_bundle
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

NOW = datetime(2026, 7, 30, 12, 0, 0, tzinfo=timezone.utc)


def _bundle(measures: dict[str, MeasureSpec], **overrides) -> Bundle:
    return make_bundle("reports-test-agent", measures=measures, **overrides)


def _env(id: str, *, hours_ago: float = 0.0, fields: dict | None = None) -> Envelope:
    ts = NOW - timedelta(hours=hours_ago)
    return Envelope(id=id, source="src", type="obs", timestamp=ts, ingested_at=ts, fields=fields or {})


def _client(measures: dict[str, MeasureSpec], envelopes: list[Envelope], tmp_path):
    bundle = _bundle(measures)
    backend = SqliteStorageBackend(bundle, base_dir=tmp_path, shared_across_threads=True)
    for e in envelopes:
        backend.write_envelope(e, OnConflict.update)
    app = create_app(bundle, backend)
    client = TestClient(app, base_url="http://127.0.0.1")
    return client, backend


def test_reports_empty_set_200(tmp_path):
    client, backend = _client({}, [], tmp_path)
    try:
        resp = client.get("/reports")
        assert resp.status_code == 200
        assert resp.json() == {}
    finally:
        backend.close()


def test_reports_every_measure_value(tmp_path):
    measures = {"total": MeasureSpec(aggregation=Aggregation.count)}
    envelopes = [_env("e1"), _env("e2"), _env("e3")]
    client, backend = _client(measures, envelopes, tmp_path)
    try:
        resp = client.get("/reports")
        assert resp.status_code == 200
        body = resp.json()
        assert body["total"]["no_data"] is False
        assert body["total"]["value"] == 3
        assert "computed_at" in body["total"]
    finally:
        backend.close()


def test_reports_single_route_one_measure(tmp_path):
    measures = {
        "total": MeasureSpec(aggregation=Aggregation.count),
        "avg_x": MeasureSpec(aggregation=Aggregation.avg, field="fields.x"),
    }
    envelopes = [_env("e1", fields={"x": 10}), _env("e2", fields={"x": 20})]
    client, backend = _client(measures, envelopes, tmp_path)
    try:
        resp = client.get("/reports/avg_x")
        assert resp.status_code == 200
        body = resp.json()
        assert body["name"] == "avg_x"
        assert body["no_data"] is False
        assert body["value"] == 15.0
    finally:
        backend.close()


def test_reports_unknown_name_is_404(tmp_path):
    client, backend = _client({}, [], tmp_path)
    try:
        resp = client.get("/reports/does-not-exist")
        assert resp.status_code == 404
    finally:
        backend.close()


def test_reports_no_data_vs_null_zero(tmp_path):
    """ADR 0004 §6: "nothing happened ≠ nothing succeeded" — an empty aggregate must
    not collapse into a value a legitimate computation could also produce. `avg`
    over an empty window has no rows at all (contrast the next test, where a row
    exists but its selected field is legitimately `null`)."""
    measures = {"avg_x": MeasureSpec(aggregation=Aggregation.avg, field="fields.x")}
    client, backend = _client(measures, [], tmp_path)  # no envelopes at all
    try:
        resp = client.get("/reports/avg_x")
        assert resp.status_code == 200
        body = resp.json()
        assert body["no_data"] is True
        assert body["value"] is None
    finally:
        backend.close()


def test_reports_legit_null_not_no_data(tmp_path):
    """The `no_data` flag, not `value`'s shape, is the discriminant (module
    docstring of `api.reports`): a `latest` selection over a row whose field is
    genuinely absent returns `None` as a real value, distinct from no rows
    existing at all."""
    measures = {"latest_x": MeasureSpec(aggregation=Aggregation.latest, field="fields.x")}
    envelopes = [_env("e1", fields={})]  # one row, but "x" is absent -> selected value is None
    client, backend = _client(measures, envelopes, tmp_path)
    try:
        resp = client.get("/reports/latest_x")
        assert resp.status_code == 200
        body = resp.json()
        assert body["no_data"] is False
        assert body["value"] is None
    finally:
        backend.close()


def test_reports_group_by_key_map(tmp_path):
    measures = {
        "count_by_source": MeasureSpec(aggregation=Aggregation.count, group_by="source")
    }
    envelopes = [
        Envelope(id="e1", source="a", type="obs", timestamp=NOW, ingested_at=NOW, fields={}),
        Envelope(id="e2", source="a", type="obs", timestamp=NOW, ingested_at=NOW, fields={}),
        Envelope(id="e3", source="b", type="obs", timestamp=NOW, ingested_at=NOW, fields={}),
    ]
    client, backend = _client(measures, envelopes, tmp_path)
    try:
        resp = client.get("/reports/count_by_source")
        assert resp.status_code == 200
        body = resp.json()
        assert body["no_data"] is False
        assert body["value"] == {"a": 2, "b": 1}
    finally:
        backend.close()


def test_reports_live_never_cached(tmp_path):
    """Ground: measure values are stored nowhere, so a second
    request after a new envelope arrives must reflect it immediately — proving
    there is no cached/stale response anywhere in this path."""
    measures = {"total": MeasureSpec(aggregation=Aggregation.count)}
    client, backend = _client(measures, [_env("e1")], tmp_path)
    try:
        first = client.get("/reports/total").json()
        assert first["value"] == 1

        backend.write_envelope(_env("e2"), OnConflict.update)

        second = client.get("/reports/total").json()
        assert second["value"] == 2
    finally:
        backend.close()


@pytest.mark.parametrize("path", ["/reports", "/reports/total"])
def test_reports_reject_writes(tmp_path, path):
    measures = {"total": MeasureSpec(aggregation=Aggregation.count)}
    client, backend = _client(measures, [], tmp_path)
    try:
        resp = client.post(path)
        assert resp.status_code == 405
    finally:
        backend.close()


def test_reports_windowed_explicit_now(tmp_path):
    """Watch: `compute_measures` anchors `window`/`offset` at the current instant
    by default — the route itself always calls `now_utc()` fresh per-request, so
    this test controls the *envelope* timestamps relative to wall-clock `now`
    instead of trying to control the route's `now` (it has no way to inject
    one, by design — every request is a live read). A row far in the past is
    excluded from a short window regardless of when the test runs."""
    measures = {
        "recent_count": MeasureSpec(aggregation=Aggregation.count, window="1h")
    }
    now = datetime.now(timezone.utc)
    old = Envelope(
        id="old", source="src", type="obs",
        timestamp=now - timedelta(days=3650), ingested_at=now - timedelta(days=3650), fields={},
    )
    recent = Envelope(
        id="recent", source="src", type="obs", timestamp=now, ingested_at=now, fields={}
    )
    client, backend = _client(measures, [old, recent], tmp_path)
    try:
        resp = client.get("/reports/recent_count")
        assert resp.status_code == 200
        assert resp.json()["value"] == 1
    finally:
        backend.close()

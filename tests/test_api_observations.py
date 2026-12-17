"""`GET /observations` — the field/filter-selective HTTP read
over the unit-01 seam (`StorageBackend.query_observations`), and
the `python -m loom.api` read-only DB open (second half).

Every test fabricates state through a *writing*
`SqliteStorageBackend` first, then serves it with a *read-only* one — never
raw SQL: a hand-written INSERT would bypass `write_envelope`'s JSON encoding
and generated-column derivation, so a test could pass against a row shape no
real write path ever produces.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from loom.api.__main__ import main as api_main
from loom.api.observations import DEFAULT_LIMIT, MAX_LIMIT, _decode_cursor, _encode_cursor
from loom.contracts import (
    Bundle,
    OnConflict,
    StorageConfig,
)
from loom.storage import ObservationCursor, SqliteStorageBackend

from .support import envelope as _envelope, make_bundle, read_only_storage, reader_client, SignedInClient, issue_on_disk
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _bundle(**overrides) -> Bundle:
    return make_bundle("observations-test-agent", **overrides)


@pytest.fixture
def bundle() -> Bundle:
    return _bundle()


# --- selection passthrough / filter / pagination ----------------------------------


def test_select_requested_columns(reader_client, read_only_storage):
    writer, _ = read_only_storage
    writer.write_envelope(_envelope("o1", fields={"x": 1}), OnConflict.update)

    with reader_client() as c:
        resp = c.get("/observations", params={"select": ["id", "fields.x"], "limit": 10})

    assert resp.status_code == 200
    body = resp.json()
    assert body["rows"] == [{"id": "o1", "fields.x": 1}]
    assert body["next_cursor"] is None


def test_filter_uses_celpy_decider(reader_client, read_only_storage):
    writer, _ = read_only_storage
    writer.write_envelope(_envelope("keep", type="wanted"), OnConflict.update)
    writer.write_envelope(_envelope("drop", type="other"), OnConflict.update)

    with reader_client() as c:
        resp = c.get(
            "/observations", params={"select": ["id"], "filter": "type == 'wanted'", "limit": 10}
        )

    assert resp.status_code == 200
    assert [r["id"] for r in resp.json()["rows"]] == ["keep"]


def test_cursor_page_boundary(reader_client, read_only_storage):
    writer, _ = read_only_storage
    for i in range(3):
        writer.write_envelope(_envelope(f"p{i}", ts=_T0 + timedelta(minutes=i)), OnConflict.update)

    with reader_client() as c:
        page1 = c.get("/observations", params={"select": ["id"], "limit": 2}).json()
        assert [r["id"] for r in page1["rows"]] == ["p2", "p1"]
        assert page1["next_cursor"] is not None

        page2 = c.get(
            "/observations",
            params={"select": ["id"], "limit": 2, "cursor": page1["next_cursor"]},
        ).json()
        assert [r["id"] for r in page2["rows"]] == ["p0"]
        assert page2["next_cursor"] is None


def test_cursor_encode_decode_lossless():
    cursor = ObservationCursor(timestamp=_T0 + timedelta(seconds=1), rowid=42)
    assert _decode_cursor(_encode_cursor(cursor)) == cursor


def test_empty_log_empty_200(reader_client):
    with reader_client() as c:
        resp = c.get("/observations", params={"select": ["id"], "limit": 10})
    assert resp.status_code == 200
    assert resp.json() == {"rows": [], "next_cursor": None}


def test_start_end_window(reader_client, read_only_storage):
    writer, _ = read_only_storage
    writer.write_envelope(_envelope("early", ts=_T0), OnConflict.update)
    writer.write_envelope(_envelope("late", ts=_T0 + timedelta(hours=1)), OnConflict.update)

    with reader_client() as c:
        resp = c.get(
            "/observations",
            params={
                "select": ["id"],
                "start": (_T0 + timedelta(minutes=30)).isoformat(),
                "limit": 10,
            },
        )
    assert resp.status_code == 200
    assert [r["id"] for r in resp.json()["rows"]] == ["late"]


# --- error paths -------------------------------------------------------------------


# (id, query, what the 4xx detail names, or None)
_BAD_QUERIES = [
    ("unknown_selection", {"select": ["not_a_real_column"], "limit": 10}, "unknown selection"),
    ("malformed_cel", {"select": ["id"], "filter": "this is not )( valid cel", "limit": 10},
     "malformed filter"),
    ("malformed_cursor", {"select": ["id"], "cursor": "not-valid-base64!!", "limit": 10},
     "malformed cursor"),
    ("over_cap_limit", {"select": ["id"], "limit": MAX_LIMIT + 1}, None),
    # The API deliberately does not re-validate limit positivity (backend is the
    # one authority): the backend's `ObservationQueryError` still surfaces as a
    # 4xx, not a 500.
    ("non_positive_limit", {"select": ["id"], "limit": 0}, None),
]


@pytest.mark.parametrize(
    ("query", "detail"), [c[1:] for c in _BAD_QUERIES], ids=[c[0] for c in _BAD_QUERIES]
)
def test_bad_query_is_a_4xx(reader_client, query, detail):
    with reader_client() as c:
        resp = c.get("/observations", params=query)
    assert 400 <= resp.status_code < 500
    if detail is not None:
        assert detail in resp.json()["detail"]


def test_default_limit_applied(reader_client, read_only_storage):
    writer, _ = read_only_storage
    for i in range(3):
        writer.write_envelope(_envelope(f"d{i}", ts=_T0 + timedelta(minutes=i)), OnConflict.update)

    with reader_client() as c:
        resp = c.get("/observations", params={"select": ["id"]})
    assert resp.status_code == 200
    assert len(resp.json()["rows"]) == 3
    assert DEFAULT_LIMIT >= 3  # sanity: the default didn't truncate this small fixture


# --- storage wiring / missing DB (python -m loom.api) -------------------------------


def test_writes_rejected_read_only(reader_client, read_only_storage):
    # create_app itself still works fine over read-only storage directly
    # (a valid construction, e.g. a hub-only observer) -- the `/observations`
    # router in particular has no POST route at all regardless.
    writer, _ = read_only_storage
    writer.write_envelope(_envelope("present"), OnConflict.update)
    with reader_client() as c:
        resp = c.post("/observations")
    assert resp.status_code == 405  # no write route exists on this router at all


def test_main_opens_read_only(tmp_path, monkeypatch):
    # A ready `PendingStorage` never opens
    # writable for a read -- only `write_audit` (via `POST /proposals/{id}/
    # approve|reject`) does, lazily, on its own (`tests/test_api_lazy_
    # storage.py` pins that + the race fix in full; this test only proves
    # `main()` wires `PendingStorage`, not `SqliteStorageBackend` directly,
    # through to a real route). Neither open happens at `main()`-call time
    # any more -- deferred to the first real storage access, so this drives
    # one (`GET /status`) after `main()` returns, not before.
    db_path = tmp_path / "ro-main.sqlite3"
    bundle = _bundle(storage=StorageConfig(options={"path": str(db_path)}))
    writer = SqliteStorageBackend(bundle, base_dir=tmp_path)
    writer.write_envelope(_envelope("seen"), OnConflict.update)
    writer.close()

    calls: list[bool] = []
    real_backend = SqliteStorageBackend

    class _SpyBackend(real_backend):
        def __init__(self, bundle, base_dir=None, *, read_only=False, shared_across_threads=False):
            calls.append(read_only)
            super().__init__(
                bundle, base_dir, read_only=read_only, shared_across_threads=shared_across_threads
            )

    monkeypatch.setattr("loom.api.__main__.load_bundle", lambda path: bundle)
    monkeypatch.setattr("loom.api.lazy_storage.SqliteStorageBackend", _SpyBackend)
    served = {}
    monkeypatch.setattr("loom.api.__main__._serve", lambda app, *, host, port, stopping: served.update(app=app))
    monkeypatch.chdir(tmp_path)
    headers = issue_on_disk(bundle, tmp_path)

    code = api_main(["ignored-bundle-path"])
    served["app"].state.test_headers = headers

    assert code == 0
    assert calls == []  # nothing touches storage before the server starts any more

    with SignedInClient(served["app"], base_url="http://127.0.0.1:8000") as client:
        resp = client.get("/status")
    assert resp.status_code == 200
    assert calls == [True]  # read-only only -- a plain read never opens writable


def test_main_missing_db_reads_empty(tmp_path, monkeypatch):
    """Reversing the derived choice this test used to
    pin: a bundle whose loop has never run must NOT fail at process start --
    that refused the one thing a viewer connected before cycle 1 most wants,
    watching it live. `python -m loom.api` now starts regardless and answers
    every read as an empty store (`PendingStorage`) until a real cycle
    creates the file -- never creating or writing it itself."""
    never_ran = tmp_path / "never-ran.sqlite3"
    bundle = _bundle(storage=StorageConfig(options={"path": str(never_ran)}))

    monkeypatch.setattr("loom.api.__main__.load_bundle", lambda path: bundle)
    served = {}
    monkeypatch.setattr("loom.api.__main__._serve", lambda app, *, host, port, stopping: served.update(app=app))
    monkeypatch.chdir(tmp_path)
    headers = issue_on_disk(bundle, tmp_path)

    assert api_main(["ignored-bundle-path"]) == 0
    served["app"].state.test_headers = headers
    assert not never_ran.exists()  # starting up never created it

    with SignedInClient(served["app"], base_url="http://127.0.0.1:8000") as client:
        resp = client.get("/status")
    assert resp.status_code == 200
    assert resp.json()["objectives"] == []
    assert not never_ran.exists()  # answering a read never created it either

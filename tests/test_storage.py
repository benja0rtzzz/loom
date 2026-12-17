"""Storage layer verification (Chunk 1 — persistence foundation).

Exercises the SQLite reference `StorageBackend`: envelope write/read + `on_conflict`
UPSERT vs IGNORE, generated+indexed columns for measure paths, status round-trip,
the audit ledger (`checkpoint_stage` + `gen_ai.*`), the stats table (raw vector +
Welford running moments), and `describe_rollup`/`compact` (the measure-aware
sufficient-statistic derivation). See DESIGN.md §7/§8.
"""

from __future__ import annotations

import gzip
import json
import logging
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import pydantic
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from loom.api.definition import build_router
from loom.audit import AuditEntry, CheckpointStage, LedgerOutcome
from loom.audit.ledger import row_to_entry
from loom.contracts import (
    AdapterConfig,
    Aggregation,
    AuthSpec,
    AuthType,
    BehaviorSpec,
    Bundle,
    Envelope,
    MeasureSpec,
    NormalizeSpec,
    Notification,
    NotificationTransport,
    ObjectiveSpec,
    OnConflict,
    OnFull,
    RetentionSpec,
    Severity,
    StorageConfig,
    Transport,
    TriggerMode,
    TriggerSpec,
)
from loom.core.definition import BundleDefinitionView, definition_view
from loom.storage import (
    GENESIS_CURSOR,
    DeliveryRecord,
    LimitsCap,
    LimitTripRecord,
    MeasureSample,
    ObjectiveStatus,
    ObservationCursor,
    ObservationQueryError,
    RollupPlan,
    SkipRecord,
    SqliteStorageBackend,
    StatsFidelity,
    StatusRecord,
    StorageFull,
    describe_rollup,
)
from loom.util.time import from_utc_iso

from .support import make_bundle
from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)


def _bundle(measures: dict[str, MeasureSpec], **overrides) -> Bundle:
    # Storage tests drive the measure -> generated-column/rollup machinery
    # directly, so their measures need no objective referencing them.
    return make_bundle("storage-test", measures=measures, **overrides)


def _envelope(id: str, *, source="src", type="obs", ts=None, fields=None) -> Envelope:
    ts = ts or datetime.now(timezone.utc)
    return Envelope(id=id, source=source, type=type, timestamp=ts, ingested_at=ts, fields=fields or {})


@pytest.fixture
def backend(tmp_path):
    bundle = _bundle(
        measures={
            "open_by_thread": MeasureSpec(
                aggregation=Aggregation.latest,
                field="fields.open_qs",
                filter="type == 'obs'",
                group_by="fields.thread",
            ),
        }
    )
    b = SqliteStorageBackend(bundle, base_dir=tmp_path)
    yield b
    b.close()


def test_shared_across_threads_fails(tmp_path, monkeypatch):
    # `shared_across_threads=True` (the Agent API's own construction,
    # `api/lazy_storage.py`) shares one connection across FastAPI's threadpool
    # (`check_same_thread=False`) -- only safe in SQLite's "serialized" threading
    # mode (`sqlite3.threadsafety == 3`). Simulates a Python built against a
    # non-serialized libsqlite3 -- the case an iOS host hits: its
    # system SQLite reports `threadsafety == 1`.
    monkeypatch.setattr(sqlite3, "threadsafety", 1)
    bundle = _bundle(measures={})
    with pytest.raises(ValueError, match="threadsafety"):
        SqliteStorageBackend(bundle, base_dir=tmp_path, shared_across_threads=True)


def test_default_construct_multi_thread(tmp_path, monkeypatch):
    # The default (`shared_across_threads=False`) is the CLI's / an embedding
    # host's own construction: it never shares the connection
    # across threads, so it needs no particular `threadsafety` and must still
    # construct -- and actually run a cycle's worth of writes/reads -- on a
    # multi-thread-only SQLite build (`threadsafety == 1`, e.g. iOS's system
    # libsqlite3).
    monkeypatch.setattr(sqlite3, "threadsafety", 1)
    bundle = _bundle(measures={})
    backend = SqliteStorageBackend(bundle, base_dir=tmp_path)
    try:
        backend.write_envelope(_envelope("e1"), OnConflict.update)
        assert backend.get_envelope("src", "e1") is not None
    finally:
        backend.close()


def test_default_mode_cross_thread_rejected(tmp_path):
    # DoD: "A test fails if a connection opened in the default mode can be used
    # from a second thread." The default mode opens `check_same_thread=True`,
    # so SQLite/`sqlite3` itself -- not application code -- refuses cross-thread
    # use, failing loudly instead of silently corrupting the store.
    bundle = _bundle(measures={})
    backend = SqliteStorageBackend(bundle, base_dir=tmp_path)
    errors: list[BaseException] = []

    def _use_from_other_thread() -> None:
        try:
            backend.write_envelope(_envelope("e1"), OnConflict.update)
        except BaseException as exc:  # noqa: BLE001 -- captured to re-raise on the test thread
            errors.append(exc)

    try:
        t = threading.Thread(target=_use_from_other_thread)
        t.start()
        t.join()
        assert len(errors) == 1
        assert isinstance(errors[0], sqlite3.ProgrammingError)
    finally:
        backend.close()


# --- observation log -----------------------------------------------------------------


def test_envelope_write_query_round_trip(backend):
    env = _envelope("e1", fields={"thread": "t1", "open_qs": 3})
    backend.write_envelope(env, OnConflict.update)
    got = backend.get_envelope("src", "e1")
    assert got is not None
    assert got.fields == {"thread": "t1", "open_qs": 3}
    assert got.id == "e1" and got.source == "src"


def test_get_envelope_missing_returns_none(backend):
    assert backend.get_envelope("src", "does-not-exist") is None


def test_on_conflict_update_upserts(backend):
    ts1 = datetime.now(timezone.utc)
    ts2 = ts1 + timedelta(minutes=1)
    backend.write_envelope(_envelope("dup", ts=ts1, fields={"open_qs": 1}), OnConflict.update)
    backend.write_envelope(_envelope("dup", ts=ts2, fields={"open_qs": 9}), OnConflict.update)
    got = backend.get_envelope("src", "dup")
    assert got.fields["open_qs"] == 9  # latest payload wins


def test_on_conflict_ignore_keeps_first_seen(backend):
    ts1 = datetime.now(timezone.utc)
    ts2 = ts1 + timedelta(minutes=1)
    backend.write_envelope(_envelope("dup2", ts=ts1, fields={"open_qs": 1}), OnConflict.ignore)
    backend.write_envelope(_envelope("dup2", ts=ts2, fields={"open_qs": 9}), OnConflict.ignore)
    got = backend.get_envelope("src", "dup2")
    assert got.fields["open_qs"] == 1  # first-seen row wins, later one dropped


def test_identity_is_scoped_to_source(backend):
    # (source, id) is the identity -- the same id from two sources are different rows.
    backend.write_envelope(_envelope("shared-id", source="a", fields={"open_qs": 1}), OnConflict.update)
    backend.write_envelope(_envelope("shared-id", source="b", fields={"open_qs": 2}), OnConflict.update)
    assert backend.get_envelope("a", "shared-id").fields["open_qs"] == 1
    assert backend.get_envelope("b", "shared-id").fields["open_qs"] == 2


def test_last_observation_at_empty(backend):
    assert backend.last_observation_at() is None


def test_last_observation_at_max(backend):
    early = datetime(2026, 7, 26, 12, 0, 0, tzinfo=timezone.utc)
    late = early + timedelta(hours=1)
    # Deliberately written out of chronological order and across two sources --
    # `last_observation_at` is a MAX over the whole log, not "the last write".
    backend.write_envelope(_envelope("e-late", source="b", ts=late), OnConflict.update)
    backend.write_envelope(_envelope("e-early", source="a", ts=early), OnConflict.update)
    assert backend.last_observation_at() == late


def test_generated_column_indexed_paths(backend):
    cols = backend.generated_columns()
    assert cols == {"open_qs": "gc_open_qs", "thread": "gc_thread"}
    # The column is a real, queryable, indexed SQL column -- not just JSON.
    backend.write_envelope(_envelope("g1", fields={"thread": "billing", "open_qs": 4}), OnConflict.update)
    row = backend._conn.execute(
        'SELECT gc_thread, gc_open_qs FROM observations WHERE id = ?', ("g1",)
    ).fetchone()
    assert row["gc_thread"] == "billing"
    assert row["gc_open_qs"] == 4
    idx_names = {
        r["name"] for r in backend._conn.execute("PRAGMA index_list(observations)").fetchall()
    }
    assert "idx_gc_thread" in idx_names and "idx_gc_open_qs" in idx_names


def test_bootstrap_reconciles_columns(tmp_path):
    bundle_a = _bundle(measures={"m1": MeasureSpec(aggregation=Aggregation.count, filter="type == 'x'")})
    b = SqliteStorageBackend(bundle_a, base_dir=tmp_path)
    assert b.generated_columns() == {}  # no fields.<path> refs at all

    # Re-bootstrap with a bundle whose measure now references fields.category.
    bundle_b = _bundle(
        measures={
            "spend": MeasureSpec(aggregation=Aggregation.sum, field="fields.amount", filter="type == 'x'"),
        }
    )
    b.bootstrap(bundle_b)
    assert b.generated_columns() == {"amount": "gc_amount"}

    # Dropping the reference again removes the (now-unused) generated column --
    # a generated column is derived from `fields`, so dropping it loses no data.
    bundle_c = _bundle(measures={"m1": MeasureSpec(aggregation=Aggregation.count, filter="type == 'x'")})
    b.bootstrap(bundle_c)
    assert b.generated_columns() == {}
    b.close()


# --- query_observations (read seam) --------------------------------------------------------


def test_query_obs_newest_first(backend):
    ts0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for i in range(3):
        backend.write_envelope(
            _envelope(f"q{i}", ts=ts0 + timedelta(minutes=i), fields={"open_qs": i}), OnConflict.update
        )
    page = backend.query_observations(select=["id", "fields.open_qs"], limit=10)
    assert page.rows == [
        {"id": "q2", "fields.open_qs": 2},
        {"id": "q1", "fields.open_qs": 1},
        {"id": "q0", "fields.open_qs": 0},
    ]
    assert page.next_cursor is None  # fewer rows than `limit` -> definitely the end


def test_query_obs_keyset_no_gap(backend):
    ts0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for i in range(5):
        backend.write_envelope(_envelope(f"p{i}", ts=ts0 + timedelta(minutes=i)), OnConflict.update)
    page1 = backend.query_observations(select=["id"], limit=2)
    assert [r["id"] for r in page1.rows] == ["p4", "p3"]
    assert page1.next_cursor == ObservationCursor(timestamp=ts0 + timedelta(minutes=3), rowid=4)

    page2 = backend.query_observations(select=["id"], limit=2, before=page1.next_cursor)
    assert [r["id"] for r in page2.rows] == ["p2", "p1"]
    assert page2.next_cursor is not None

    page3 = backend.query_observations(select=["id"], limit=2, before=page2.next_cursor)
    assert [r["id"] for r in page3.rows] == ["p0"]
    assert page3.next_cursor is None  # exhausted the log -- no gap, no overlap across pages


def test_query_obs_tie_insertion_order(backend):
    # ADR 0004 canonical order: same envelope timestamp, ties break by insertion
    # order (rowid) -- the later-inserted row must sort first in a newest-first page.
    ts = datetime(2026, 1, 1, tzinfo=timezone.utc)
    backend.write_envelope(_envelope("tie-a", ts=ts), OnConflict.update)
    backend.write_envelope(_envelope("tie-b", ts=ts), OnConflict.update)
    page = backend.query_observations(select=["id"], limit=10)
    assert [r["id"] for r in page.rows] == ["tie-b", "tie-a"]


def test_query_obs_filter_pushable(backend):
    # `type` is a pushable column (safety.pushdown._PUSHABLE_COLUMNS) -- the SQL
    # scan itself narrows to matching rows; celpy still renders the verdict, but
    # here it agrees with the (already exact) SQL narrowing.
    backend.write_envelope(_envelope("keep", type="wanted"), OnConflict.update)
    backend.write_envelope(_envelope("drop", type="other"), OnConflict.update)
    page = backend.query_observations(select=["id"], filter="type == 'wanted'", limit=10)
    assert [r["id"] for r in page.rows] == ["keep"]


def test_query_obs_filter_non_pushable(backend):
    # `fields.cat` has no generated column in this fixture's bundle -- `narrow()`
    # returns None (pushdown "I don't know"), so the ENTIRE time-bounded scan
    # reaches celpy and it alone renders the verdict (ADR 0004: one decider).
    backend.write_envelope(_envelope("a1", fields={"cat": "keep"}), OnConflict.update)
    backend.write_envelope(_envelope("a2", fields={"cat": "drop"}), OnConflict.update)
    page = backend.query_observations(select=["id"], filter="fields.cat == 'keep'", limit=10)
    assert [r["id"] for r in page.rows] == ["a1"]


def test_query_obs_filter_limit_matching(backend):
    # The pushdown-superset scan can return more rows than celpy accepts; `limit`
    # must bound the ACCEPTED count, never the scanned/narrowed count.
    ts0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for i in range(6):
        backend.write_envelope(
            _envelope(f"f{i}", ts=ts0 + timedelta(minutes=i), type="wanted" if i % 2 == 0 else "other"),
            OnConflict.update,
        )
    page = backend.query_observations(select=["id"], filter="type == 'wanted'", limit=2)
    assert [r["id"] for r in page.rows] == ["f4", "f2"]  # only even-i (wanted) rows counted
    assert page.next_cursor is not None
    page2 = backend.query_observations(
        select=["id"], filter="type == 'wanted'", limit=2, before=page.next_cursor
    )
    assert [r["id"] for r in page2.rows] == ["f0"]
    assert page2.next_cursor is None


def test_query_obs_unknown_selection(backend):
    with pytest.raises(ObservationQueryError, match="unknown selection"):
        backend.query_observations(select=["not_a_real_column"], limit=1)


def test_query_obs_fields_empty_path(backend):
    # "fields" bare selects the whole JSON blob (below); "fields." with nothing
    # after the prefix names no real path and must be rejected the same as any
    # other unknown selection.
    with pytest.raises(ObservationQueryError, match="unknown selection"):
        backend.query_observations(select=["fields."], limit=1)


def test_query_obs_rejects_bad_limit(backend):
    with pytest.raises(ObservationQueryError, match="limit must be positive"):
        backend.query_observations(select=["id"], limit=0)
    with pytest.raises(ObservationQueryError, match="limit must be positive"):
        backend.query_observations(select=["id"], limit=-1)


def test_query_obs_needs_one_field(backend):
    with pytest.raises(ObservationQueryError, match="select must name"):
        backend.query_observations(select=[], limit=1)


def test_query_obs_empty_log_page(backend):
    page = backend.query_observations(select=["id"], limit=10)
    assert page.rows == []
    assert page.next_cursor is None


def test_query_obs_bare_fields_dict(backend):
    backend.write_envelope(_envelope("full", fields={"a": 1, "b": "x"}), OnConflict.update)
    [row] = backend.query_observations(select=["fields"], limit=10).rows
    assert row == {"fields": {"a": 1, "b": "x"}}


def test_query_obs_path_no_generated(backend):
    # This fixture's bundle only generates columns for fields.open_qs/fields.thread
    # (its one measure's refs) -- fields.other has none, so selection must fall
    # back to inline json_extract.
    assert "other" not in backend.generated_columns()
    backend.write_envelope(_envelope("nogc", fields={"other": 42}), OnConflict.update)
    [row] = backend.query_observations(select=["fields.other"], limit=10).rows
    assert row == {"fields.other": 42}


def test_query_obs_path_with_generated(backend):
    assert "open_qs" in backend.generated_columns()  # this fixture's measure references it
    backend.write_envelope(_envelope("withgc", fields={"open_qs": 7}), OnConflict.update)
    [row] = backend.query_observations(select=["fields.open_qs"], limit=10).rows
    assert row == {"fields.open_qs": 7}


def test_query_obs_time_bounds(backend):
    early = datetime(2026, 1, 1, tzinfo=timezone.utc)
    mid = early + timedelta(days=1)
    late = early + timedelta(days=2)
    backend.write_envelope(_envelope("e-early", ts=early), OnConflict.update)
    backend.write_envelope(_envelope("e-mid", ts=mid), OnConflict.update)
    backend.write_envelope(_envelope("e-late", ts=late), OnConflict.update)
    page = backend.query_observations(
        select=["id"], start=early + timedelta(hours=1), end=late - timedelta(hours=1), limit=10
    )
    assert [r["id"] for r in page.rows] == ["e-mid"]


def test_query_obs_cycle_id(backend):
    # A plain equality narrow, separate from `filter` (CEL's row
    # activation never exposes `cycle_id` as a variable, `storage/rollup.py`
    # `row_matches`) -- the primitive a historical "one cycle's stages" read
    # needs, since `select=["cycle_id"]` alone only lets a caller see the
    # column, never filter the scan by it.
    backend.write_envelope(_envelope("in-cycle"), OnConflict.update, cycle_id="cycle-a")
    backend.write_envelope(_envelope("other-cycle"), OnConflict.update, cycle_id="cycle-b")
    backend.write_envelope(_envelope("no-cycle"), OnConflict.update)
    page = backend.query_observations(select=["id"], cycle_id="cycle-a", limit=10)
    assert [r["id"] for r in page.rows] == ["in-cycle"]


# --- query_observations `after` (the WS stream's forward-tail primitive) ------------------


def test_query_obs_after_oldest_first(backend):
    ts0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for i in range(3):
        backend.write_envelope(
            _envelope(f"q{i}", ts=ts0 + timedelta(minutes=i), fields={"open_qs": i}), OnConflict.update
        )
    page = backend.query_observations(select=["id", "fields.open_qs"], after=GENESIS_CURSOR, limit=10)
    assert page.rows == [
        {"id": "q0", "fields.open_qs": 0},
        {"id": "q1", "fields.open_qs": 1},
        {"id": "q2", "fields.open_qs": 2},
    ]


def test_query_obs_after_tie_order(backend):
    # Mirrors `test_query_obs_tie_insertion_order`:
    # same envelope timestamp, ties still break by insertion order (rowid) -- but
    # ascending means the EARLIER-inserted row sorts first (the exact reverse of
    # the newest-first/`before` tie-break above).
    ts = datetime(2026, 1, 1, tzinfo=timezone.utc)
    backend.write_envelope(_envelope("tie-a", ts=ts), OnConflict.update)
    backend.write_envelope(_envelope("tie-b", ts=ts), OnConflict.update)
    page = backend.query_observations(select=["id"], after=GENESIS_CURSOR, limit=10)
    assert [r["id"] for r in page.rows] == ["tie-a", "tie-b"]


def test_query_obs_after_keyset_no_gap(backend):
    ts0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for i in range(5):
        backend.write_envelope(_envelope(f"p{i}", ts=ts0 + timedelta(minutes=i)), OnConflict.update)
    page1 = backend.query_observations(select=["id"], after=GENESIS_CURSOR, limit=2)
    assert [r["id"] for r in page1.rows] == ["p0", "p1"]
    assert page1.next_cursor == ObservationCursor(timestamp=ts0 + timedelta(minutes=1), rowid=2)

    page2 = backend.query_observations(select=["id"], limit=2, after=page1.next_cursor)
    assert [r["id"] for r in page2.rows] == ["p2", "p3"]
    assert page2.next_cursor is not None

    page3 = backend.query_observations(select=["id"], limit=2, after=page2.next_cursor)
    assert [r["id"] for r in page3.rows] == ["p4"]
    # Unlike `before`, `after` never signals "the end" by forgetting the cursor --
    # a live tail must resume from here even though nothing further exists yet.
    assert page3.next_cursor == ObservationCursor(timestamp=ts0 + timedelta(minutes=4), rowid=5)

    page4 = backend.query_observations(select=["id"], limit=2, after=page3.next_cursor)
    assert page4.rows == []
    # Nothing new since the last poll: `next_cursor` is `None` here (no rows
    # to derive one from) -- a poller keeps reusing its own last-known
    # cursor (`page3.next_cursor`) rather than treating this as "reset".
    assert page4.next_cursor is None


def test_query_obs_after_undersized_page(backend):
    # The precise regression this unit's `for...else` addition targets: a page
    # that never hits the peek-past-`limit` branch (fewer matching rows than
    # `limit`) must still expose a resume cursor in `after` mode -- `before`'s
    # existing contract intentionally returns `None` here (`test_query_obs_newest_first`
    # above), and that contract is untouched.
    ts0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    backend.write_envelope(_envelope("solo", ts=ts0), OnConflict.update)
    page = backend.query_observations(select=["id"], after=GENESIS_CURSOR, limit=10)
    assert page.next_cursor == ObservationCursor(timestamp=ts0, rowid=1)


def test_query_obs_after_before_exclusive(backend):
    cursor = ObservationCursor(timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc), rowid=1)
    with pytest.raises(ObservationQueryError, match="mutually exclusive"):
        backend.query_observations(select=["id"], before=cursor, after=cursor, limit=1)


def test_query_obs_after_same_filter(backend):
    ts0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    backend.write_envelope(_envelope("keep1", ts=ts0, type="wanted"), OnConflict.update)
    backend.write_envelope(_envelope("drop1", ts=ts0 + timedelta(minutes=1), type="other"), OnConflict.update)
    backend.write_envelope(_envelope("keep2", ts=ts0 + timedelta(minutes=2), type="wanted"), OnConflict.update)
    page = backend.query_observations(select=["id"], filter="type == 'wanted'", after=GENESIS_CURSOR, limit=10)
    assert [r["id"] for r in page.rows] == ["keep1", "keep2"]


# --- query_observations `last_cursor` ----------------------------------------------------
#
# `next_cursor` only signals "is there another page" (before-mode) or "is
# there more right now" (after-mode) -- neither tells a caller "what is the
# cursor of the row I'm looking at" when the page happens to be the whole
# log. `last_cursor` always does: the final row in `rows` under this page's
# own order, or `None` for an empty page. This is the exact primitive the WS
# stream's connect-time bootstrap needs (`stream._bootstrap_cursor`) to
# watermark "the current tail" without a connect-time replay edge case.


def test_last_cursor_final_row(backend):
    ts0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for i in range(3):
        backend.write_envelope(_envelope(f"lc{i}", ts=ts0 + timedelta(minutes=i)), OnConflict.update)
    page = backend.query_observations(select=["id"], limit=10)  # newest-first, whole log fits
    assert [r["id"] for r in page.rows] == ["lc2", "lc1", "lc0"]
    assert page.next_cursor is None  # whole log fit -- no further page
    assert page.last_cursor == ObservationCursor(timestamp=ts0, rowid=1)  # still names the oldest row


def test_last_cursor_empty_page_none(backend):
    page = backend.query_observations(select=["id"], limit=10)
    assert page.rows == []
    assert page.last_cursor is None


def test_last_cursor_before_limit_one(backend):
    # The exact shape the WS stream's bootstrap relies on: a log holding
    # exactly one row, peeked with `before=None, limit=1` -- `next_cursor`
    # stays `None` here (no second row to peek past), but `last_cursor` still
    # names that one row, so the stream can watermark past it without a
    # connect-time replay.
    ts0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    backend.write_envelope(_envelope("solo", ts=ts0), OnConflict.update)
    page = backend.query_observations(select=["id"], limit=1)
    assert page.next_cursor is None
    assert page.last_cursor == ObservationCursor(timestamp=ts0, rowid=1)


# --- read-only open mode (mechanical, not asserted) ----------------------------------------


def test_read_only_open_queries_written(tmp_path):
    bundle = _bundle(measures={})
    writer = SqliteStorageBackend(bundle, base_dir=tmp_path)
    writer.write_envelope(_envelope("ro1", fields={"x": 1}), OnConflict.update)
    writer.close()

    reader = SqliteStorageBackend(bundle, base_dir=tmp_path, read_only=True)
    try:
        assert reader.read_only is True
        page = reader.query_observations(select=["id"], limit=10)
        assert [r["id"] for r in page.rows] == ["ro1"]
        assert reader.get_envelope("src", "ro1").fields == {"x": 1}
    finally:
        reader.close()


def test_read_only_open_rejects_write(tmp_path):
    bundle = _bundle(measures={})
    writer = SqliteStorageBackend(bundle, base_dir=tmp_path)
    writer.close()

    reader = SqliteStorageBackend(bundle, base_dir=tmp_path, read_only=True)
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            reader.write_envelope(_envelope("blocked"), OnConflict.update)
    finally:
        reader.close()


def test_read_only_open_missing_file(tmp_path):
    bundle = _bundle(measures={}, name="never-ran")
    with pytest.raises(ValueError, match="no storage found"):
        SqliteStorageBackend(bundle, base_dir=tmp_path, read_only=True)


# --- status ----------------------------------------------------------------------------


def test_status_write_and_query_round_trips(backend):
    now = datetime.now(timezone.utc)
    backend.write_status(
        StatusRecord(objective="no_open_threads", status=ObjectiveStatus.passed, evaluated_at=now)
    )
    got = backend.get_status("no_open_threads")
    assert got is not None
    assert got.status is ObjectiveStatus.passed
    assert got.lifecycle.value == "active"


def test_status_write_upserts_not_appends(backend):
    t1 = datetime.now(timezone.utc)
    t2 = t1 + timedelta(days=1)
    backend.write_status(StatusRecord(objective="x", status=ObjectiveStatus.failed, evaluated_at=t1))
    backend.write_status(StatusRecord(objective="x", status=ObjectiveStatus.passed, evaluated_at=t2))
    assert len(backend.list_status()) == 1
    assert backend.get_status("x").status is ObjectiveStatus.passed


def test_get_status_missing_returns_none(backend):
    assert backend.get_status("nope") is None


# --- status history (append-only, ADR 0005 §4) ------------------------------------


def test_status_history_latest_undisturbed(backend):
    t1 = datetime(2026, 9, 1, tzinfo=timezone.utc)
    t2 = t1 + timedelta(days=1)
    backend.write_status(
        StatusRecord(objective="x", status=ObjectiveStatus.failed, evaluated_at=t1), cycle_id="cycle-1"
    )
    backend.write_status(
        StatusRecord(objective="x", status=ObjectiveStatus.passed, evaluated_at=t2), cycle_id="cycle-2"
    )
    # `status` stays the latest-value view -- unchanged by this capture.
    assert backend.get_status("x").status is ObjectiveStatus.passed
    assert len(backend.list_status()) == 1
    # `status_history` gained one row per write, oldest first, each carrying
    # its own cycle -- the fact a plain upsert can never answer.
    history = backend.query_status_history("x")
    assert [(r.status, r.cycle_id) for r in history] == [
        (ObjectiveStatus.failed, "cycle-1"),
        (ObjectiveStatus.passed, "cycle-2"),
    ]


def test_query_status_history_filters(backend):
    now = datetime(2026, 9, 1, tzinfo=timezone.utc)
    backend.write_status(StatusRecord(objective="a", status=ObjectiveStatus.passed, evaluated_at=now))
    backend.write_status(StatusRecord(objective="b", status=ObjectiveStatus.failed, evaluated_at=now))
    backend.write_status(
        StatusRecord(objective="a", status=ObjectiveStatus.failed, evaluated_at=now + timedelta(hours=1))
    )
    assert [r.status for r in backend.query_status_history("a")] == [
        ObjectiveStatus.passed, ObjectiveStatus.failed,
    ]
    assert len(backend.query_status_history(limit=2)) == 2


def test_status_history_one_row_per_write(backend):
    """Pins the DoD line ("removing any one capture fails a test") for this
    specific capture: a single `write_status` call must leave exactly one
    `status_history` row, not zero."""
    backend.write_status(
        StatusRecord(objective="x", status=ObjectiveStatus.passed, evaluated_at=datetime.now(timezone.utc))
    )
    assert len(backend.query_status_history()) == 1


def test_status_history_cycle_id_objective(backend):
    # `core.history`'s per-cycle read narrows by `cycle_id` alone
    # (every objective a cycle evaluated); AND-composed with `objective` when
    # both are given, same convention as the existing `objective`/`limit` pair.
    now = datetime(2026, 9, 1, tzinfo=timezone.utc)
    backend.write_status(
        StatusRecord(objective="a", status=ObjectiveStatus.passed, evaluated_at=now), cycle_id="cycle-1"
    )
    backend.write_status(
        StatusRecord(objective="b", status=ObjectiveStatus.failed, evaluated_at=now), cycle_id="cycle-1"
    )
    backend.write_status(
        StatusRecord(objective="a", status=ObjectiveStatus.failed, evaluated_at=now), cycle_id="cycle-2"
    )
    rows = backend.query_status_history(cycle_id="cycle-1")
    assert [(r.objective, r.status) for r in rows] == [
        ("a", ObjectiveStatus.passed), ("b", ObjectiveStatus.failed),
    ]
    [only] = backend.query_status_history(objective="a", cycle_id="cycle-1")
    assert only.status is ObjectiveStatus.passed


# --- query_cycles (the cycle listing's own keyset primitive) -------------------


def test_query_cycles_lists_newest_first(backend):
    t1 = datetime(2026, 9, 1, tzinfo=timezone.utc)
    t2 = t1 + timedelta(hours=1)
    t3 = t1 + timedelta(hours=2)
    backend.write_status(StatusRecord(objective="x", status=ObjectiveStatus.passed, evaluated_at=t1), cycle_id="c1")
    backend.write_status(StatusRecord(objective="x", status=ObjectiveStatus.passed, evaluated_at=t2), cycle_id="c2")
    backend.write_status(StatusRecord(objective="x", status=ObjectiveStatus.passed, evaluated_at=t3), cycle_id="c3")
    page = backend.query_cycles(limit=10)
    assert [cid for cid, _ in page.cycles] == ["c3", "c2", "c1"]
    assert page.next_cursor is None


def test_query_cycles_one_entry_per_cycle(backend):
    # `status_history` has a row per *objective* per cycle
    # -- `query_cycles` must still list the cycle exactly once.
    now = datetime(2026, 9, 1, tzinfo=timezone.utc)
    backend.write_status(StatusRecord(objective="a", status=ObjectiveStatus.passed, evaluated_at=now), cycle_id="c1")
    backend.write_status(StatusRecord(objective="b", status=ObjectiveStatus.failed, evaluated_at=now), cycle_id="c1")
    page = backend.query_cycles(limit=10)
    assert [cid for cid, _ in page.cycles] == ["c1"]


def test_query_cycles_keyset_no_gap(backend):
    t0 = datetime(2026, 9, 1, tzinfo=timezone.utc)
    for i in range(5):
        backend.write_status(
            StatusRecord(objective="x", status=ObjectiveStatus.passed, evaluated_at=t0 + timedelta(hours=i)),
            cycle_id=f"c{i}",
        )
    first = backend.query_cycles(limit=2)
    assert [cid for cid, _ in first.cycles] == ["c4", "c3"]
    assert first.next_cursor is not None
    second = backend.query_cycles(before=first.next_cursor, limit=2)
    assert [cid for cid, _ in second.cycles] == ["c2", "c1"]
    third = backend.query_cycles(before=second.next_cursor, limit=2)
    assert [cid for cid, _ in third.cycles] == ["c0"]
    assert third.next_cursor is None


def test_query_cycles_no_cycle_id_unlisted(backend):
    backend.write_status(
        StatusRecord(objective="x", status=ObjectiveStatus.passed, evaluated_at=datetime.now(timezone.utc))
    )
    assert backend.query_cycles(limit=10).cycles == []


def test_query_cycles_empty_store_page(backend):
    page = backend.query_cycles(limit=10)
    assert page.cycles == []
    assert page.next_cursor is None


def test_query_cycles_rejects_bad_limit(backend):
    with pytest.raises(ValueError):
        backend.query_cycles(limit=0)


# --- audit ledger ------------------------------------------------------------------------


def test_audit_row_stage_gen_ai_columns(backend):
    entry = AuditEntry(
        proposal_id="p-1",
        checkpoint_stage=CheckpointStage.proposed,
        context_ref="cycle-42",
        model_output={"proposals": [], "output": {"recommendation": "do nothing"}},
        token_usage={"prompt_tokens": 120, "completion_tokens": 30},
        gen_ai_request_model="gpt-5.5",
        gen_ai_response_model="gpt-5.5-2026-06-01",
        gen_ai_usage_input_tokens=120,
        gen_ai_usage_output_tokens=30,
    )
    rowid = backend.write_audit(entry)
    assert rowid > 0
    [got] = backend.query_audit(proposal_id="p-1")
    assert got.checkpoint_stage is CheckpointStage.proposed
    assert got.gen_ai_request_model == "gpt-5.5"
    assert got.gen_ai_response_model == "gpt-5.5-2026-06-01"
    assert got.gen_ai_usage_input_tokens == 120
    assert got.gen_ai_usage_output_tokens == 30
    assert got.token_usage == {"prompt_tokens": 120, "completion_tokens": 30}
    assert got.model_output == {"proposals": [], "output": {"recommendation": "do nothing"}}
    assert got.context_ref == "cycle-42"


def test_audit_row_duration_round_trips(backend):
    entry = AuditEntry(
        proposal_id="call-1",
        checkpoint_stage=CheckpointStage.inferred,
        outcome=LedgerOutcome.success,
        gen_ai_client_operation_duration=1.5,
    )
    backend.write_audit(entry)
    [got] = backend.query_audit(proposal_id="call-1")
    assert got.gen_ai_client_operation_duration == 1.5


def test_audit_row_duration_defaults_to_none(backend):
    backend.write_audit(AuditEntry(proposal_id="call-2", checkpoint_stage=CheckpointStage.inferred))
    [got] = backend.query_audit(proposal_id="call-2")
    assert got.gen_ai_client_operation_duration is None


def test_write_model_call_prompt_one_commit(backend):
    # The ledger row and its transcript are one fact (ADR 0013 §8).
    entry = AuditEntry(proposal_id="call-1", checkpoint_stage=CheckpointStage.inferred, outcome=LedgerOutcome.success)
    ledger_id = backend.write_model_call(
        entry, prompt=[{"role": "user", "content": "hi"}], answer="hello back"
    )
    [got] = backend.query_audit(proposal_id="call-1")
    assert got.id == ledger_id
    transcript = backend.get_transcript(ledger_id)
    assert transcript is not None
    assert transcript.prompt == [{"role": "user", "content": "hi"}]
    assert transcript.answer == "hello back"


def test_write_model_call_no_prompt_ledger(backend):
    # `prompt=None` (the flag was off) -- exactly `write_audit`'s own shape.
    entry = AuditEntry(proposal_id="call-2", checkpoint_stage=CheckpointStage.inferred, outcome=LedgerOutcome.success)
    ledger_id = backend.write_model_call(entry)
    assert backend.query_audit(proposal_id="call-2")[0].id == ledger_id
    assert backend.get_transcript(ledger_id) is None


def test_write_model_call_rolls_back(backend, monkeypatch):
    # A failure writing the transcript must not leave a half-written fact: no
    # `inferred` row with a missing transcript a concurrent /stream reader
    # could tail and never revisit (the production race).
    from loom.audit import ledger as audit_ledger

    monkeypatch.setattr(audit_ledger, "TRANSCRIPT_INSERT_SQL", "INSERT INTO no_such_table (x) VALUES (?)")
    entry = AuditEntry(proposal_id="call-3", checkpoint_stage=CheckpointStage.inferred, outcome=LedgerOutcome.success)

    with pytest.raises(sqlite3.OperationalError):
        backend.write_model_call(entry, prompt=[{"role": "user", "content": "hi"}], answer="hello")

    # Neither row exists -- both or neither.
    assert backend.query_audit(proposal_id="call-3") == []
    assert backend._conn.execute("SELECT COUNT(*) FROM model_call_transcripts").fetchone()[0] == 0
    # The connection is still usable afterward -- the rollback didn't wedge it.
    backend.write_audit(AuditEntry(proposal_id="call-4", checkpoint_stage=CheckpointStage.inferred))
    assert [r.proposal_id for r in backend.query_audit()] == ["call-4"]


def test_audit_row_erasure_key_none(backend):
    """erasure_key_id is nullable and defaults to None. This test verifies the
    column exists and round-trips None correctly."""
    entry = AuditEntry(
        proposal_id="p-erasure-none",
        checkpoint_stage=CheckpointStage.proposed,
    )
    rowid = backend.write_audit(entry)
    assert rowid > 0
    [got] = backend.query_audit(proposal_id="p-erasure-none")
    assert got.erasure_key_id is None


def test_erasure_key_confined_to_audit():
    """erasure_key_id is only referenced within src/loom/audit/ (the module that
    owns the ledger schema). No public API or executor may reference it in v1."""
    from pathlib import Path

    src = Path(__file__).parent.parent / "src"
    # Only matches should be in src/loom/audit/ledger.py (the definition)
    lines = [
        f"{path}:{line}"
        for path in sorted(p for p in src.rglob("*") if p.is_file() and "__pycache__" not in p.parts)
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines()
        if "erasure_key_id" in line
    ]
    audit_lines = [l for l in lines if "src/loom/audit/" in l]
    non_audit_lines = [l for l in lines if "src/loom/audit/" not in l and l]

    assert (
        not non_audit_lines
    ), f"erasure_key_id should only be in src/loom/audit/, but found: {non_audit_lines}"


def test_audit_ledger_append_only_stage(backend):
    backend.write_audit(AuditEntry(proposal_id="p-2", checkpoint_stage=CheckpointStage.proposed))
    backend.write_audit(AuditEntry(proposal_id="p-2", checkpoint_stage=CheckpointStage.validated))
    backend.write_audit(AuditEntry(proposal_id="p-2", checkpoint_stage=CheckpointStage.approved))
    # crash here -- never executed. A recovery scan finds it via the LATEST row, not
    # an in-place update (the ledger never UPDATEs an existing row).
    rows = backend.query_audit(proposal_id="p-2")
    assert [r.checkpoint_stage for r in rows] == [
        CheckpointStage.proposed, CheckpointStage.validated, CheckpointStage.approved,
    ]
    pending = backend.recoverable_proposals()
    assert pending == {"p-2": CheckpointStage.approved}

    backend.write_audit(AuditEntry(proposal_id="p-2", checkpoint_stage=CheckpointStage.executed))
    assert "p-2" not in backend.recoverable_proposals()


def test_audit_failed_not_recoverable(backend):
    backend.write_audit(AuditEntry(proposal_id="p-3", checkpoint_stage=CheckpointStage.proposed))
    backend.write_audit(
        AuditEntry(proposal_id="p-3", checkpoint_stage=CheckpointStage.failed, outcome="rejected")
    )
    assert "p-3" not in backend.recoverable_proposals()


def test_ledger_outcome_vocab_call_sites():
    """Pins `LedgerOutcome`'s full member set byte-identical: ADR 0013 §2's five
    named failure/park dispositions (`invalid`/`rejected`/`handler_error`/
    `invalid_result`/`pending`), `success`, the executed path's own
    terminal outcome that the same decision text implies but does not spell,
    and `transport_error`, an `inferred` call that produced no reply.
    Fails if a member is renamed, added, or removed without this pin changing
    too -- and a new member also needs a `_STORE_VERSION` step, since existing
    stores keep the old `CHECK` until rebuilt."""
    assert {member.value for member in LedgerOutcome} == {
        "invalid",
        "rejected",
        "pending",
        "handler_error",
        "invalid_result",
        "success",
        "transport_error",
    }


def test_ledger_outcome_rejects_unknown():
    """Type-level closure (ADR 0007 §1): an outcome string outside
    `LedgerOutcome` is unspellable on `AuditEntry`, never a value that reaches
    storage to be caught later."""
    with pytest.raises(pydantic.ValidationError):
        AuditEntry(
            proposal_id="p-bad-outcome",
            checkpoint_stage=CheckpointStage.failed,
            outcome="not-a-real-outcome",
        )


def test_ledger_ddl_check_unknown_outcome(backend):
    """Defense in depth (ADR 0007 "correct by construction" — a review reads
    declarations, not code paths): the `outcome` column's own `CHECK`
    mirrors `checkpoint_stage`'s, so even a write that bypasses `AuditEntry`
    entirely (a raw INSERT) cannot land a value outside the vocabulary."""
    with pytest.raises(sqlite3.IntegrityError):
        backend._conn.execute(
            "INSERT INTO audit_ledger (proposal_id, timestamp, checkpoint_stage, outcome) "
            "VALUES (?, ?, ?, ?)",
            ("p-raw", "2026-01-01T00:00:00+00:00", "failed", "not-a-real-outcome"),
        )


def test_audit_window_usage_counts_tokens(backend):
    # Every model-call attempt is a call (ADR 0013 §5) -- a reply with
    # usage, one whose provider reports none (codex-cli), a rejected reply, a
    # transport failure -- and the ones without usage add 0 tokens. A pipeline
    # row never counts, even one carrying usage columns (feeds safety.limits).
    in_window = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for proposal_id, outcome, tokens in (
        ("call-1", LedgerOutcome.success, (100, 20)),
        ("call-2", LedgerOutcome.invalid, (10, 5)),
        ("call-3", LedgerOutcome.success, (None, None)),
        ("call-4", LedgerOutcome.transport_error, (None, None)),
    ):
        backend.write_audit(
            AuditEntry(
                proposal_id=proposal_id, timestamp=in_window, checkpoint_stage=CheckpointStage.inferred,
                outcome=outcome, gen_ai_usage_input_tokens=tokens[0], gen_ai_usage_output_tokens=tokens[1],
            )
        )
    backend.write_audit(
        AuditEntry(
            proposal_id="prop-1", timestamp=in_window, checkpoint_stage=CheckpointStage.proposed,
            gen_ai_usage_input_tokens=999, gen_ai_usage_output_tokens=999,
        )
    )
    backend.write_audit(
        AuditEntry(proposal_id="prop-1", timestamp=in_window, checkpoint_stage=CheckpointStage.validated)
    )
    usage = backend.audit_window_usage(
        datetime(2025, 12, 31, tzinfo=timezone.utc), datetime(2026, 1, 2, tzinfo=timezone.utc)
    )
    assert usage.calls == 4
    assert usage.tokens == 135


def test_audit_window_usage_excludes(backend):
    backend.write_audit(
        AuditEntry(
            proposal_id="p-6", timestamp=datetime(2020, 1, 1, tzinfo=timezone.utc),
            checkpoint_stage=CheckpointStage.inferred,
            gen_ai_usage_input_tokens=999, gen_ai_usage_output_tokens=999,
        )
    )
    usage = backend.audit_window_usage(
        datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 1, 2, tzinfo=timezone.utc)
    )
    assert usage.calls == 0
    assert usage.tokens == 0


# --- limit trips (append-only) ----------------------------------------------------


def _trip(cap=LimitsCap.max_calls, *, ts, window="1d", reason="max_calls reached", cycle_id=None) -> LimitTripRecord:
    return LimitTripRecord(timestamp=ts, cap=cap, window=window, reason=reason, cycle_id=cycle_id)


def test_limit_trip_round_trip(backend):
    ts = datetime(2026, 9, 30, 12, 0, 0, tzinfo=timezone.utc)
    rowid = backend.write_limit_trip(_trip(ts=ts, cycle_id="cycle-1"))
    assert isinstance(rowid, int)
    [got] = backend.query_limit_trips()
    assert got.cap is LimitsCap.max_calls
    assert got.window == "1d"
    assert got.reason == "max_calls reached"
    assert got.timestamp == ts
    assert got.cycle_id == "cycle-1"


def test_limit_trip_names_cap(backend):
    ts = datetime(2026, 9, 30, tzinfo=timezone.utc)
    backend.write_limit_trip(_trip(LimitsCap.max_tokens, ts=ts, reason="max_tokens reached"))
    [got] = backend.query_limit_trips()
    assert got.cap is LimitsCap.max_tokens


def test_query_limit_trips_order(backend):
    ts = datetime(2026, 9, 30, tzinfo=timezone.utc)
    for i in range(3):
        backend.write_limit_trip(_trip(ts=ts + timedelta(minutes=i)))
    got = backend.query_limit_trips(limit=2)
    assert len(got) == 2
    assert got[0].timestamp < got[1].timestamp


def test_limit_trips_fresh_bootstrap(backend):
    # Pins the DoD ("removing this capture fails a test"): a fresh store with
    # nothing tripped yet must still have the table to query, empty.
    assert backend.query_limit_trips() == []


# --- stats (append-only, forward-only) ---------------------------------------------------


def test_stats_write_and_query_round_trips(backend):
    row = backend.write_stats(
        [0.1, 0.2, 0.3], StatsFidelity.proxy, True, ObjectiveStatus.passed,
        model="mxbai-embed-large-v1",
    )
    assert row.id is not None
    assert row.goal_present is True
    assert row.objective_status is ObjectiveStatus.passed
    assert row.running_count == 1
    assert row.running_mean == pytest.approx([0.1, 0.2, 0.3], abs=1e-6)
    assert row.l2_norm == pytest.approx((0.1**2 + 0.2**2 + 0.3**2) ** 0.5, abs=1e-6)
    [got] = backend.query_stats(
        fidelity=StatsFidelity.proxy, goal_present=True, objective_status=ObjectiveStatus.passed
    )
    assert got.vector == pytest.approx([0.1, 0.2, 0.3], abs=1e-6)
    assert got.model == "mxbai-embed-large-v1"


def test_stats_independent_axes(backend):
    # Previously the shipped enum conflated these: a goal-off cycle had no slot to
    # carry a fail/no_data outcome distinctly. ADR 0006's split makes this
    # representable — the exact gap it fixes.
    row = backend.write_stats([1.0], StatsFidelity.proxy, False, ObjectiveStatus.failed)
    assert row.goal_present is False
    assert row.objective_status is ObjectiveStatus.failed
    [got] = backend.query_stats(goal_present=False, objective_status=ObjectiveStatus.failed)
    assert got.goal_present is False
    assert got.objective_status is ObjectiveStatus.failed
    # A goal-present row with the same fidelity/objective_status combo stays a
    # distinct group and isn't returned by the goal_present=False filter.
    backend.write_stats([9.0], StatsFidelity.proxy, True, ObjectiveStatus.failed)
    still_one = backend.query_stats(goal_present=False, objective_status=ObjectiveStatus.failed)
    assert len(still_one) == 1


def test_stats_vector_float32_not_quantized(backend):
    # float32 precision, not int8/binary -- the measurement substrate stays raw.
    vec = [0.123456, -0.654321, 1.0]
    row = backend.write_stats(vec, StatsFidelity.faithful, True, ObjectiveStatus.failed)
    [got] = backend.query_stats(fidelity=StatsFidelity.faithful)
    for a, b in zip(vec, got.vector):
        assert a == pytest.approx(b, abs=1e-6)  # float32 round-trip tolerance, not int quantization


def test_stats_running_moments_welford(backend):
    backend.write_stats([2.0, 4.0], StatsFidelity.proxy, False, ObjectiveStatus.no_data)
    backend.write_stats([4.0, 8.0], StatsFidelity.proxy, False, ObjectiveStatus.no_data)
    row3 = backend.write_stats([6.0, 12.0], StatsFidelity.proxy, False, ObjectiveStatus.no_data)
    assert row3.running_count == 3
    assert row3.running_mean == pytest.approx([4.0, 8.0], abs=1e-4)
    # M2 = sum((x_i - mean)^2); variance = M2 / count. For [2,4,6]: mean=4, M2=(4+0+4)=8.
    assert row3.running_m2 == pytest.approx([8.0, 32.0], abs=1e-3)


def test_stats_moments_scoped_per_group(backend):
    backend.write_stats([1.0], StatsFidelity.proxy, True, ObjectiveStatus.passed)
    row = backend.write_stats([100.0], StatsFidelity.proxy, True, ObjectiveStatus.failed)
    # A different (fidelity, goal_present, objective_status) group starts its own
    # running stats fresh.
    assert row.running_count == 1
    assert row.running_mean == pytest.approx([100.0])


def test_stats_dimension_change_rejected(backend):
    backend.write_stats([1.0, 2.0], StatsFidelity.proxy, True, ObjectiveStatus.passed)
    with pytest.raises(ValueError, match="dimension changed"):
        backend.write_stats([1.0, 2.0, 3.0], StatsFidelity.proxy, True, ObjectiveStatus.passed)


# --- notifications (append-only) -----------------------------------------------------------


def _notification(rule: str, *, ts: datetime, severity=Severity.warning, context=None) -> Notification:
    return Notification(rule=rule, severity=severity, text=f"{rule} fired", ts=ts, context=context or {})


def test_write_notification_round_trip(backend):
    ts = datetime(2026, 8, 6, 12, 0, 0, tzinfo=timezone.utc)
    n = _notification("overdue_loan", ts=ts, context={"recommendation": "flag"})
    rowid = backend.write_notification(n)
    assert isinstance(rowid, int)
    [got] = backend.query_notifications()
    assert got.rule == "overdue_loan"
    assert got.severity is Severity.warning
    assert got.text == "overdue_loan fired"
    assert got.ts == ts
    assert got.context == {"recommendation": "flag"}


def test_query_notifications_filters_by_rule(backend):
    ts = datetime(2026, 8, 6, 12, 0, 0, tzinfo=timezone.utc)
    backend.write_notification(_notification("a", ts=ts))
    backend.write_notification(_notification("b", ts=ts))
    got = backend.query_notifications(rule="a")
    assert [n.rule for n in got] == ["a"]


def test_query_notifications_order(backend):
    ts = datetime(2026, 8, 6, 12, 0, 0, tzinfo=timezone.utc)
    for i in range(3):
        backend.write_notification(_notification("r", ts=ts + timedelta(minutes=i)))
    got = backend.query_notifications(limit=2)
    assert len(got) == 2
    assert got[0].ts < got[1].ts  # oldest first, matches audit's own `query_audit` order


def test_last_notification_times_empty(backend):
    assert backend.last_notification_times() == {}


def test_after_pages_in_id_order(backend):
    ts = datetime(2026, 8, 6, 12, 0, 0, tzinfo=timezone.utc)
    ids = [backend.write_notification(_notification(r, ts=ts), cycle_id="c1") for r in ("a", "b", "c")]
    first = backend.notifications_after(0, 2)
    assert [row.id for row in first] == ids[:2]
    assert [row.rule for row in first] == ["a", "b"]
    assert [row.cycle_id for row in first] == ["c1", "c1"]
    # The cursor is the last id seen: the next page starts strictly after it, never at it.
    assert [row.id for row in backend.notifications_after(ids[1], 10)] == [ids[2]]


def test_after_flags_suppressed(backend):
    ts = datetime(2026, 8, 6, 12, 0, 0, tzinfo=timezone.utc)
    backend.write_notification(_notification("r", ts=ts), cycle_id="c1", suppressed=True)
    [row] = backend.notifications_after(0, 10)
    assert row.suppressed is True
    assert row.severity is Severity.warning
    assert row.ts == ts


def test_after_past_last_is_empty(backend):
    assert backend.notifications_after(0, 10) == []
    backend.write_notification(_notification("r", ts=datetime(2026, 8, 6, tzinfo=timezone.utc)))
    assert backend.notifications_after(999, 10) == []


def test_suppressed_row_seeds_no_cooldown(backend):
    # ADR 0010 §1: a capped firing notified nobody, so it neither starts a cooldown nor counts as delivered.
    ts = datetime(2026, 8, 6, 12, 0, 0, tzinfo=timezone.utc)
    backend.write_notification(_notification("r", ts=ts))
    backend.write_notification(_notification("r", ts=ts + timedelta(hours=1)), suppressed=True)
    backend.write_notification(_notification("only_held", ts=ts + timedelta(hours=1)), suppressed=True)
    assert backend.last_notification_times() == {"r": ts}


def test_count_since_counts_delivered_rows(backend):
    now = datetime(2026, 8, 6, 12, 0, 0, tzinfo=timezone.utc)
    since = now - timedelta(hours=24)
    backend.write_notification(_notification("r", ts=since))  # exactly 24h back: outside the window
    backend.write_notification(_notification("r", ts=now - timedelta(hours=23)))
    backend.write_notification(_notification("r", ts=now - timedelta(hours=1)))
    backend.write_notification(_notification("r", ts=now - timedelta(hours=1)), suppressed=True)
    backend.write_notification(_notification("other", ts=now - timedelta(hours=1)))
    assert backend.count_notifications_since("r", since) == 2
    assert backend.count_notifications_since("nobody", since) == 0


def test_last_notification_times_latest(backend):
    ts0 = datetime(2026, 8, 6, 12, 0, 0, tzinfo=timezone.utc)
    ts1 = ts0 + timedelta(hours=1)
    backend.write_notification(_notification("overdue_loan", ts=ts0))
    backend.write_notification(_notification("overdue_loan", ts=ts1))
    backend.write_notification(_notification("hold_open", ts=ts0))
    assert backend.last_notification_times() == {"overdue_loan": ts1, "hold_open": ts0}


# --- notification deliveries (append-only, ADR 0010 §1) ---------------------------


def test_write_delivery_round_trip(backend):
    ts = datetime(2026, 9, 30, 12, 0, 0, tzinfo=timezone.utc)
    notification_id = backend.write_notification(_notification("overdue_loan", ts=ts))
    rowid = backend.write_delivery(
        DeliveryRecord(
            notification_id=notification_id,
            channel="stdout",
            transport=NotificationTransport.stdout,
            ok=True,
            ts=ts,
            cycle_id="cycle-1",
        )
    )
    assert isinstance(rowid, int)
    [got] = backend.query_deliveries()
    assert got.notification_id == notification_id
    assert got.channel == "stdout"
    assert got.transport is NotificationTransport.stdout
    assert got.ok is True
    assert got.error is None
    assert got.cycle_id == "cycle-1"


def test_write_delivery_records_failure(backend):
    ts = datetime(2026, 9, 30, tzinfo=timezone.utc)
    notification_id = backend.write_notification(_notification("ops", ts=ts))
    backend.write_delivery(
        DeliveryRecord(
            notification_id=notification_id, channel="ops", transport=NotificationTransport.webhook,
            ok=False, error="connection refused", ts=ts,
        )
    )
    [got] = backend.query_deliveries()
    assert got.ok is False
    assert got.error == "connection refused"


def test_query_deliveries_by_notification(backend):
    ts = datetime(2026, 9, 30, tzinfo=timezone.utc)
    n1 = backend.write_notification(_notification("a", ts=ts))
    n2 = backend.write_notification(_notification("b", ts=ts))
    backend.write_delivery(
        DeliveryRecord(notification_id=n1, channel="stdout", transport=NotificationTransport.stdout, ok=True, ts=ts)
    )
    backend.write_delivery(
        DeliveryRecord(notification_id=n2, channel="stdout", transport=NotificationTransport.stdout, ok=True, ts=ts)
    )
    got = backend.query_deliveries(notification_id=n1)
    assert [d.notification_id for d in got] == [n1]


def test_deliveries_table_fresh_bootstrap(backend):
    assert backend.query_deliveries() == []


def test_notifications_survive_four_table_db(tmp_path):
    # A database created before this table opens, migrates, and keeps every
    # existing row -- simulate a pre-unit database: the four
    # tables this backend already shipped, no `notifications` table, and one
    # pre-existing row in `status` that must not be lost.
    bundle = _bundle(measures={})
    db_path = tmp_path / f"{bundle.name}.sqlite3"  # exactly what `_resolve_db_path` computes below
    conn = sqlite3.connect(str(db_path))
    conn.executescript(_STATUS_DDL_FOR_MIGRATION_TEST)
    conn.execute(
        "INSERT INTO status (objective, status, lifecycle, evaluated_at, activated_at, updated_at) "
        "VALUES ('pre', 'pass', 'active', '2026-01-01T00:00:00+00:00', NULL, '2026-01-01T00:00:00+00:00')"
    )
    conn.commit()
    conn.close()

    backend = SqliteStorageBackend(bundle, base_dir=tmp_path)
    try:
        # Opens without error, the notifications table now exists, ...
        assert backend.query_notifications() == []
        backend.write_notification(_notification("new", ts=datetime(2026, 8, 6, tzinfo=timezone.utc)))
        assert len(backend.query_notifications()) == 1
        # ... and the pre-existing row from before this unit landed is intact.
        pre = backend.get_status("pre")
        assert pre is not None and pre.status == ObjectiveStatus.passed
    finally:
        backend.close()


_STATUS_DDL_FOR_MIGRATION_TEST = """
CREATE TABLE IF NOT EXISTS status (
    objective TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('pass','fail','no_data')),
    lifecycle TEXT NOT NULL DEFAULT 'active' CHECK (lifecycle IN ('active','met','expired','served')),
    evaluated_at TEXT NOT NULL,
    activated_at TEXT,
    updated_at TEXT NOT NULL
);
"""


# --- describe_rollup / compact -----------------------------------------------------------


def test_describe_rollup_latest_group_by():
    measures = {
        "open_by_thread": MeasureSpec(
            aggregation=Aggregation.latest, field="fields.open_qs",
            filter="type == 'obs'", group_by="fields.thread",
        ),
    }
    plan = describe_rollup(measures)
    assert isinstance(plan, RollupPlan)
    [mp] = plan.measures
    assert mp.measure == "open_by_thread"
    assert mp.scope == "all_time"
    assert mp.grouped is True
    assert mp.preserve == "last_value_per_group"
    assert "order-dependent" in mp.reason


def test_describe_rollup_windowed_nothing():
    measures = {"recent_count": MeasureSpec(aggregation=Aggregation.count, filter="type == 'x'", window="7d")}
    [mp] = describe_rollup(measures).measures
    assert mp.scope == "windowed"
    assert mp.preserve == "none"


@pytest.mark.parametrize(
    "agg, field, preserve",
    [
        (Aggregation.count, None, "running_count"),
        (Aggregation.sum, "fields.amount", "running_sum"),
        (Aggregation.avg, "fields.amount", "running_avg"),
        (Aggregation.min, "fields.amount", "running_min"),
        (Aggregation.max, "fields.amount", "running_max"),
    ],
)
def test_describe_rollup_all_time_additive(agg, field, preserve):
    kw = {"filter": "type == 'x'"}
    if field:
        kw["field"] = field
    [mp] = describe_rollup({"m": MeasureSpec(aggregation=agg, **kw)}).measures
    assert mp.scope == "all_time"
    assert mp.grouped is False
    assert mp.preserve == preserve


def test_describe_rollup_ratio():
    m = MeasureSpec(aggregation=Aggregation.ratio, filter="fields.status == 'success'", of="type == 'build'")
    [mp] = describe_rollup({"success_rate": m}).measures
    assert mp.preserve == "running_ratio"


def test_rollup_plan_render_is_printable():
    measures = {"m": MeasureSpec(aggregation=Aggregation.count, filter="type == 'x'", window="1d")}
    text = describe_rollup(measures).render()
    assert "m" in text and "preserve=none" in text


def test_compact_last_value_per_group(backend):
    now = datetime.now(timezone.utc)
    old1 = now - timedelta(days=100)
    old2 = now - timedelta(days=99)
    recent = now - timedelta(days=1)
    backend.write_envelope(_envelope("o1", ts=old1, fields={"thread": "t1", "open_qs": 5}), OnConflict.update)
    backend.write_envelope(_envelope("o2", ts=old2, fields={"thread": "t1", "open_qs": 2}), OnConflict.update)
    backend.write_envelope(_envelope("r1", ts=recent, fields={"thread": "t2", "open_qs": 7}), OnConflict.update)

    bundle = _bundle(
        measures={
            "open_by_thread": MeasureSpec(
                aggregation=Aggregation.latest, field="fields.open_qs",
                filter="type == 'obs'", group_by="fields.thread",
            ),
        }
    )
    cutoff = now - timedelta(days=30)
    plan = backend.compact(bundle.measures, cutoff)
    assert plan.measures[0].preserve == "last_value_per_group"

    remaining_ids = {r["id"] for r in backend._conn.execute("SELECT id FROM observations").fetchall()}
    assert remaining_ids == {"r1"}  # both old rows rolled up + deleted; recent row untouched

    state = backend._conn.execute(
        "SELECT group_key, value_text, value_ts FROM _rollup_state WHERE measure = 'open_by_thread'"
    ).fetchall()
    [row] = state
    assert row["group_key"] == '["t1"]'
    assert row["value_text"] == "2"  # the LATER of the two old rows (open_qs=2), not the first


def test_compact_running_sum_all_time(tmp_path):
    bundle = _bundle(
        measures={"total": MeasureSpec(aggregation=Aggregation.sum, field="fields.amount", filter="type == 'obs'")}
    )
    b = SqliteStorageBackend(bundle, base_dir=tmp_path)
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=100)
    for i in range(5):
        b.write_envelope(
            _envelope(f"o{i}", ts=old + timedelta(hours=i), fields={"amount": 10}), OnConflict.update
        )
    b.write_envelope(_envelope("recent", ts=now, fields={"amount": 100}), OnConflict.update)
    b.compact(bundle.measures, now - timedelta(days=30))
    state = b._conn.execute("SELECT value_num FROM _rollup_state WHERE measure = 'total'").fetchone()
    assert state["value_num"] == 50.0
    remaining = {r["id"] for r in b._conn.execute("SELECT id FROM observations").fetchall()}
    assert remaining == {"recent"}
    b.close()


def test_compact_incremental_runs(tmp_path):
    # Sufficient statistics must ACCUMULATE, not reset, on a second compaction pass.
    bundle = _bundle(
        measures={"total": MeasureSpec(aggregation=Aggregation.count, filter="type == 'obs'")}
    )
    b = SqliteStorageBackend(bundle, base_dir=tmp_path)
    now = datetime.now(timezone.utc)
    very_old = now - timedelta(days=200)
    old = now - timedelta(days=100)
    b.write_envelope(_envelope("v1", ts=very_old), OnConflict.update)
    b.compact(bundle.measures, now - timedelta(days=150))
    b.write_envelope(_envelope("o1", ts=old), OnConflict.update)
    b.compact(bundle.measures, now - timedelta(days=30))
    state = b._conn.execute("SELECT value_num FROM _rollup_state WHERE measure = 'total'").fetchone()
    assert state["value_num"] == 2.0
    b.close()


def test_envelope_round_trips_every_column(backend):
    # tags / raw_ref / timestamp_imputed / non-UTC tz -- the columns the basic
    # round-trip test skips. The +05:30 instant must come back as the same
    # INSTANT and be STORED as UTC text (measure windows and compaction cutoffs
    # compare these strings lexicographically).
    ist = timezone(timedelta(hours=5, minutes=30))
    ts = datetime(2026, 7, 18, 17, 30, 0, tzinfo=ist)  # == 12:00:00Z
    env = Envelope(
        id="full", source="src", type="obs", timestamp=ts, ingested_at=ts,
        timestamp_imputed=True, fields={"nested": {"k": 1}}, tags=["a", "b"],
        raw_ref="raw/123",
    )
    backend.write_envelope(env, OnConflict.update)
    got = backend.get_envelope("src", "full")
    assert got.timestamp_imputed is True
    assert got.tags == ["a", "b"]
    assert got.raw_ref == "raw/123"
    assert got.fields == {"nested": {"k": 1}}
    assert got.timestamp == ts  # same instant
    stored = backend._conn.execute(
        "SELECT timestamp FROM observations WHERE id = 'full'"
    ).fetchone()["timestamp"]
    assert stored == "2026-07-18T12:00:00+00:00"  # normalized to UTC text


def test_write_envelope_refuses_pending(backend):
    # Illegal states unspellable (ADR 0007 §1): `write_envelope` must never
    # store a record mid gate/`_consume` handshake, whichever path hands it
    # one -- here, straight from a test, never through `_consume` at all. This
    # is the test that fails if the
    # refusal in `SqliteStorageBackend.write_envelope` is removed: the write
    # would otherwise silently succeed and `pending_extraction` would be
    # dropped (it is excluded from serialization) with no trace it ran.
    from loom.contracts import PendingExtraction

    env = _envelope("p1", fields={"amount": 1})
    env = env.model_copy(
        update={"pending_extraction": PendingExtraction(fields=["merchant"], text="Paid $1.")}
    )
    with pytest.raises(ValueError, match="pending_extraction"):
        backend.write_envelope(env, OnConflict.update)
    assert backend.get_envelope("src", "p1") is None  # never reached storage


def test_compact_windowed_deletes_no_state(tmp_path):
    bundle = _bundle(
        measures={"recent": MeasureSpec(aggregation=Aggregation.count, filter="type == 'obs'", window="7d")}
    )
    b = SqliteStorageBackend(bundle, base_dir=tmp_path)
    now = datetime.now(timezone.utc)
    b.write_envelope(_envelope("old", ts=now - timedelta(days=100)), OnConflict.update)
    b.write_envelope(_envelope("new", ts=now), OnConflict.update)
    plan = b.compact(bundle.measures, now - timedelta(days=30))
    assert [mp.preserve for mp in plan.measures] == ["none"]
    remaining = {r["id"] for r in b._conn.execute("SELECT id FROM observations").fetchall()}
    assert remaining == {"new"}  # retention still applies...
    assert b._conn.execute("SELECT COUNT(*) FROM _rollup_state").fetchone()[0] == 0  # ...state-free
    b.close()


def test_compact_latest_tie_last_inserted(backend):
    # ADR 0004 §2 "ties break by insertion order", at the _rollup_state level: two
    # retired rows tie on ts; the preserved (value, ts) must be the later rowid's.
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=100)
    backend.write_envelope(_envelope("t1", ts=old, fields={"thread": "t", "open_qs": 5}), OnConflict.update)
    backend.write_envelope(_envelope("t2", ts=old, fields={"thread": "t", "open_qs": 2}), OnConflict.update)
    measures = {
        "open_by_thread": MeasureSpec(
            aggregation=Aggregation.latest, field="fields.open_qs",
            filter="type == 'obs'", group_by="fields.thread",
        ),
    }
    backend.compact(measures, now - timedelta(days=30))
    [row] = backend._conn.execute(
        "SELECT value_text FROM _rollup_state WHERE measure = 'open_by_thread'"
    ).fetchall()
    assert row["value_text"] == "2"  # the later-INSERTED of the tied rows


def test_query_audit_respects_limit(backend):
    for stage in (CheckpointStage.proposed, CheckpointStage.validated, CheckpointStage.approved):
        backend.write_audit(AuditEntry(proposal_id="p-lim", checkpoint_stage=stage))
    rows = backend.query_audit(proposal_id="p-lim", limit=2)
    assert [r.checkpoint_stage for r in rows] == [CheckpointStage.proposed, CheckpointStage.validated]


def test_query_audit_cycle_id_proposal_id(backend):
    # The primitive a historical "one cycle's stages" read uses --
    # a plain equality narrow, AND-composed with `proposal_id`/`after` when given.
    backend.write_audit(AuditEntry(proposal_id="p-1", checkpoint_stage=CheckpointStage.proposed, cycle_id="cycle-x"))
    backend.write_audit(AuditEntry(proposal_id="p-2", checkpoint_stage=CheckpointStage.proposed, cycle_id="cycle-y"))
    backend.write_audit(AuditEntry(proposal_id="p-3", checkpoint_stage=CheckpointStage.proposed))
    rows = backend.query_audit(cycle_id="cycle-x")
    assert [r.proposal_id for r in rows] == ["p-1"]
    assert backend.query_audit(proposal_id="p-2", cycle_id="cycle-x") == []


# --- tenant-namespace confinement --------------------------------------------------------


def test_bundle_gets_its_own_sqlite_file(tmp_path):
    a = _bundle(measures={}, name="agent-a")
    b = _bundle(measures={}, name="agent-b")
    backend_a = SqliteStorageBackend(a, base_dir=tmp_path)
    backend_b = SqliteStorageBackend(b, base_dir=tmp_path)
    assert backend_a.path != backend_b.path
    backend_a.write_envelope(_envelope("shared-id", fields={"x": 1}), OnConflict.update)
    assert backend_b.get_envelope("src", "shared-id") is None  # no cross-tenant leakage
    backend_a.close()
    backend_b.close()


# --- retention circuit breaker ------------------------------------------------

# The cap the retention-breaker tests below use must sit above a freshly
# bootstrapped store's `_disk_bytes()` (at 380_000 the compact test fails on its
# first write, with nothing yet to shrink). Measured on this stdlib
# sqlite3 build: 378_856 before the extraction columns, 387_096 with its two new
# `observations` columns. The columns in the table's DDL account for all of the
# +8_240 bytes (two more WAL frames at bootstrap); the `version < 6` migration
# step adds nothing to a fresh store, and the checkpointed size
# (192_512 bytes, 39 pages) does not move. So the old 380_000 had ~1KB of room
# and those columns spent it; 400_000 left ~13KB. The `cycle_skips` table then added
# three more WAL frames (399_456 fresh), spending that too, so the cap moves to
# 420_000 (~20KB of room), without hardcoding an exact write count (WAL
# growth-per-commit is a real-environment number, not a designed constant) and
# without papering over the next schema addition's need to retune. The
# `objective_state` and `child_lineage` tables were that addition (469_496 fresh), so
# the cap moves to 490_000, the same ~20KB of room. The `conversations` and `turns` tables
# (store version 13, `core.chat`) took a fresh store to 518_936, so the cap moves to 540_000. The
# turn order and per-conversation session tables (versions 14 and 15) took it to 543_656: 565_000.
# The `delegated_leases` table (ADR 0016, no version bump) took a fresh store to 580_736: 600_000.
_SMALL_MAX_BYTES = 600_000


def test_effective_raw_window_explicit(tmp_path):
    bundle = _bundle(
        measures={"total": MeasureSpec(aggregation=Aggregation.count, filter="type == 'obs'", window="1h")},
        storage=StorageConfig(retention=RetentionSpec(raw_window="3h")),
    )
    b = SqliteStorageBackend(bundle, base_dir=tmp_path)
    assert b._effective_raw_window() == timedelta(hours=3)
    b.close()


def test_effective_raw_window_longest(tmp_path):
    bundle = _bundle(
        measures={
            "short": MeasureSpec(aggregation=Aggregation.count, filter="type == 'obs'", window="1h"),
            "long": MeasureSpec(aggregation=Aggregation.count, filter="type == 'obs'", window="6h"),
            "all_time": MeasureSpec(aggregation=Aggregation.count, filter="type == 'obs'"),
        }
    )
    b = SqliteStorageBackend(bundle, base_dir=tmp_path)
    assert b._effective_raw_window() == timedelta(hours=6)
    b.close()


def test_effective_raw_zero_no_windowed(tmp_path):
    bundle = _bundle(measures={"total": MeasureSpec(aggregation=Aggregation.count, filter="type == 'obs'")})
    b = SqliteStorageBackend(bundle, base_dir=tmp_path)
    assert b._effective_raw_window() == timedelta(0)
    b.close()


def test_retention_breaker_noop_default(backend):
    # Default max_bytes (500MB) is nowhere close to what a test fixture writes --
    # the breaker must not fire, compact, or refuse anything by default.
    for i in range(20):
        backend.write_envelope(_envelope(f"o{i}", fields={"thread": "t", "open_qs": i}), OnConflict.update)
    count = backend._conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
    assert count == 20


def test_retention_breaker_block_refuses(tmp_path):
    bundle = _bundle(
        measures={},
        storage=StorageConfig(retention=RetentionSpec(max_bytes=_SMALL_MAX_BYTES, on_full=OnFull.block)),
    )
    b = SqliteStorageBackend(bundle, base_dir=tmp_path)
    written = 0
    for i in range(500):
        try:
            b.write_envelope(_envelope(f"o{i}"), OnConflict.update)
            written += 1
        except StorageFull:
            break
    else:
        pytest.fail("on_full='block' never refused a write within the byte budget")
    count = b._conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
    assert count == written  # the refused write never landed
    # Lasting breaker, not one-shot: the next attempt is refused too.
    with pytest.raises(StorageFull):
        b.write_envelope(_envelope("one-more"), OnConflict.update)
    b.close()


def test_retention_breaker_grow_warns(tmp_path, caplog):
    bundle = _bundle(
        measures={},
        storage=StorageConfig(retention=RetentionSpec(max_bytes=_SMALL_MAX_BYTES, on_full=OnFull.grow)),
    )
    b = SqliteStorageBackend(bundle, base_dir=tmp_path)
    crossed_at = None
    with caplog.at_level(logging.WARNING, logger="loom.storage.sqlite_backend"):
        for i in range(500):
            pre_bytes = b._disk_bytes()
            b.write_envelope(_envelope(f"o{i}"), OnConflict.update)  # never raises for 'grow'
            if pre_bytes >= _SMALL_MAX_BYTES:
                crossed_at = i
                break
        else:
            pytest.fail("never crossed max_bytes within the byte budget")
    count = b._conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
    assert count == crossed_at + 1  # the over-cap write still proceeded
    assert any("on_full='grow'" in r.message for r in caplog.records)
    b.close()


def test_retention_breaker_compact_rolls_up(tmp_path):
    # A windowed measure -> `describe_rollup` preserves nothing for it (rows
    # aging out of raw_window are already outside the measure's own live
    # window), so a full sweep at the derived cutoff (`window`) just deletes
    # every old row -- the cleanest observable "compact shrinks" signal.
    bundle = _bundle(
        measures={"recent": MeasureSpec(aggregation=Aggregation.count, filter="type == 'obs'", window="1h")},
        storage=StorageConfig(retention=RetentionSpec(max_bytes=_SMALL_MAX_BYTES, on_full=OnFull.compact)),
    )
    b = SqliteStorageBackend(bundle, base_dir=tmp_path)
    old_ts = datetime.now(timezone.utc) - timedelta(days=2)  # well outside the 1h window
    for i in range(500):
        pre_bytes = b._disk_bytes()
        pre_count = b._conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
        b.write_envelope(_envelope(f"o{i}", ts=old_ts), OnConflict.update)
        post_count = b._conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
        if pre_bytes >= _SMALL_MAX_BYTES:
            assert pre_count > 0  # there was something to shrink
            assert post_count == 1  # every prior old row rolled up + deleted; only this write's row remains
            break
    else:
        pytest.fail("never crossed max_bytes within the byte budget")
    b.close()


def test_retention_breaker_compact_no_raise(tmp_path):
    # DoD: only 'block' refuses a write; 'compact' always proceeds (it reacts by
    # shrinking, not by rejecting).
    bundle = _bundle(
        measures={},
        storage=StorageConfig(retention=RetentionSpec(max_bytes=_SMALL_MAX_BYTES, on_full=OnFull.compact)),
    )
    b = SqliteStorageBackend(bundle, base_dir=tmp_path)
    for i in range(500):
        b.write_envelope(_envelope(f"o{i}"), OnConflict.update)  # must never raise
        if b._disk_bytes() >= _SMALL_MAX_BYTES * 2:
            break
    b.close()


def test_effective_raw_window_plus_offset(tmp_path):
    # A shifted window scans back `window + offset`; deriving from `window`
    # alone would let a breaker sweep roll up rows the offset measure still reads.
    bundle = _bundle(
        measures={
            "last_hour": MeasureSpec(aggregation=Aggregation.count, filter="type == 'obs'", window="2h"),
            "same_hour_yesterday": MeasureSpec(
                aggregation=Aggregation.count, filter="type == 'obs'", window="1h", offset="1d"
            ),
        }
    )
    b = SqliteStorageBackend(bundle, base_dir=tmp_path)
    assert b._effective_raw_window() == timedelta(days=1, hours=1)
    b.close()


def _ledger_rows(b: SqliteStorageBackend) -> dict[int, AuditEntry]:
    return {e.id: e for e in b.query_audit()}


def _archived_rows(path) -> dict[int, AuditEntry]:
    with gzip.open(path, "rt") as fh:
        entries = [row_to_entry(json.loads(line)) for line in fh]
    return {e.id: e for e in entries}


def test_compact_breaker_archives_audit(tmp_path, caplog):
    # Audit-heavy store, no observations to roll up: `on_full: compact`'s second
    # step must zip settled ledger rows to a cold file and get back under cap --
    # while every row stays either queryable or archived, never lost, and the
    # rows the runtime still reads (unsettled proposals, the limits window) stay hot.
    bundle = _bundle(
        measures={},
        storage=StorageConfig(retention=RetentionSpec(max_bytes=_SMALL_MAX_BYTES, on_full=OnFull.compact)),
    )
    b = SqliteStorageBackend(bundle, base_dir=tmp_path)
    old = datetime.now(timezone.utc) - timedelta(days=2)  # outside the default 1d limits.window
    blob = {"text": "x" * 4000}
    b.write_audit(AuditEntry(proposal_id="parked", timestamp=old, checkpoint_stage=CheckpointStage.proposed))
    b.write_audit(AuditEntry(
        proposal_id="recent", checkpoint_stage=CheckpointStage.executed,
        outcome=LedgerOutcome.success, gen_ai_usage_input_tokens=7,
    ))
    def live_bytes() -> int:  # data pages, not WAL/freelist slack a VACUUM alone would reclaim
        pages = b._conn.execute("PRAGMA page_count").fetchone()[0] - b._conn.execute("PRAGMA freelist_count").fetchone()[0]
        return pages * b._conn.execute("PRAGMA page_size").fetchone()[0]

    i = 0
    while live_bytes() < _SMALL_MAX_BYTES:
        for stage, outcome in ((CheckpointStage.proposed, None), (CheckpointStage.failed, LedgerOutcome.rejected)):
            b.write_audit(AuditEntry(
                proposal_id=f"settled-{i}", timestamp=old, checkpoint_stage=stage,
                outcome=outcome, model_output=blob,
            ))
        i += 1
    before = _ledger_rows(b)
    recoverable = b.recoverable_proposals()

    with caplog.at_level(logging.WARNING, logger="loom.storage.sqlite_backend"):
        b.write_envelope(_envelope("trigger"), OnConflict.update)

    assert b._disk_bytes() < _SMALL_MAX_BYTES
    archives = list(tmp_path.glob("*.audit-archive.*.jsonl.gz"))
    assert len(archives) == 1
    assert not list(tmp_path.glob("*.tmp"))
    hot, cold = _ledger_rows(b), _archived_rows(archives[0])
    assert hot.keys().isdisjoint(cold.keys())
    assert {**hot, **cold} == before  # queryable-or-archived, every row intact
    assert {e.proposal_id for e in hot.values()} == {"parked", "recent"}
    assert b.recoverable_proposals() == recoverable == {"parked": CheckpointStage.proposed}
    assert any("archived to" in r.message for r in caplog.records)
    assert not any("still at/over" in r.message for r in caplog.records)
    b.close()


def _pin_disk_bytes(b: SqliteStorageBackend, monkeypatch) -> dict[str, int]:
    """Drive `_disk_bytes` by hand so damping is tested on exact byte levels,
    not on WAL growth-per-commit (an environment number)."""
    level = {"bytes": 0}
    monkeypatch.setattr(b, "_disk_bytes", lambda: level["bytes"])
    return level


def test_compact_breaker_rearm_step_sweep(tmp_path, monkeypatch, caplog):
    bundle = _bundle(
        measures={},
        storage=StorageConfig(retention=RetentionSpec(max_bytes=_SMALL_MAX_BYTES, on_full=OnFull.compact)),
    )
    b = SqliteStorageBackend(bundle, base_dir=tmp_path)
    level = _pin_disk_bytes(b, monkeypatch)
    sweeps = []
    real_sweep = b._sweep
    monkeypatch.setattr(b, "_sweep", lambda m, cutoff, now: sweeps.append(cutoff) or real_sweep(m, cutoff, now))
    step = _SMALL_MAX_BYTES // 10

    level["bytes"] = _SMALL_MAX_BYTES + 1  # over cap, nothing a sweep can free
    with caplog.at_level(logging.WARNING, logger="loom.storage.sqlite_backend"):
        for i in range(20):
            b.write_envelope(_envelope(f"a{i}"), OnConflict.update)
        assert len(sweeps) == 1
        assert sum("still at/over" in r.message for r in caplog.records) == 1

        level["bytes"] += step - 1  # grown, but not a full step yet
        b.write_envelope(_envelope("b0"), OnConflict.update)
        assert len(sweeps) == 1
        level["bytes"] += 1  # a full step past the last attempt: re-armed
        for i in range(5):
            b.write_envelope(_envelope(f"c{i}"), OnConflict.update)
        assert len(sweeps) == 2

        level["bytes"] = 0  # dropped under cap: fully re-armed
        b.write_envelope(_envelope("d0"), OnConflict.update)
        level["bytes"] = _SMALL_MAX_BYTES
        b.write_envelope(_envelope("e0"), OnConflict.update)
        assert len(sweeps) == 3
    b.close()


def test_grow_breaker_warn_once_per_step(tmp_path, monkeypatch, caplog):
    bundle = _bundle(
        measures={},
        storage=StorageConfig(retention=RetentionSpec(max_bytes=_SMALL_MAX_BYTES, on_full=OnFull.grow)),
    )
    b = SqliteStorageBackend(bundle, base_dir=tmp_path)
    level = _pin_disk_bytes(b, monkeypatch)

    def warnings_so_far() -> int:
        return sum("on_full='grow'" in r.message for r in caplog.records)

    level["bytes"] = _SMALL_MAX_BYTES
    with caplog.at_level(logging.WARNING, logger="loom.storage.sqlite_backend"):
        for i in range(20):
            b.write_envelope(_envelope(f"a{i}"), OnConflict.update)
        assert warnings_so_far() == 1
        level["bytes"] += _SMALL_MAX_BYTES // 10
        b.write_envelope(_envelope("b0"), OnConflict.update)
        b.write_envelope(_envelope("b1"), OnConflict.update)
        assert warnings_so_far() == 2
    assert b._conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 22  # every write landed
    b.close()


def test_block_breaker_is_not_damped(tmp_path, monkeypatch):
    # Damping is for the acting branches only: `block` refuses every over-cap write.
    bundle = _bundle(
        measures={},
        storage=StorageConfig(retention=RetentionSpec(max_bytes=_SMALL_MAX_BYTES, on_full=OnFull.block)),
    )
    b = SqliteStorageBackend(bundle, base_dir=tmp_path)
    _pin_disk_bytes(b, monkeypatch)["bytes"] = _SMALL_MAX_BYTES
    for i in range(3):
        with pytest.raises(StorageFull):
            b.write_envelope(_envelope(f"a{i}"), OnConflict.update)
    b.close()


# --- rollup re-insertion --------------------------------------------------------

# One all-time measure per preserve family a double-count would visibly move:
# additive (count, sum), associative (max), order-dependent grouped (latest).
_ALL_TIME_MEASURES = {
    "n": MeasureSpec(aggregation=Aggregation.count, filter="type == 'obs'"),
    "total": MeasureSpec(aggregation=Aggregation.sum, field="fields.amount", filter="type == 'obs'"),
    "peak": MeasureSpec(aggregation=Aggregation.max, field="fields.amount", filter="type == 'obs'"),
    "last_by_thread": MeasureSpec(
        aggregation=Aggregation.latest, field="fields.amount", filter="type == 'obs'", group_by="fields.thread"
    ),
}


def _source_snapshot(now: datetime) -> list[Envelope]:
    """What a re-reading poll (the filesystem adapter) emits every cycle: the
    whole history, three rows past any cutoff below plus one recent row."""
    old = now - timedelta(days=10)
    return [
        _envelope("a", ts=old, fields={"amount": 5, "thread": "t1"}),
        _envelope("b", ts=old + timedelta(hours=1), fields={"amount": 7, "thread": "t1"}),
        _envelope("c", ts=old + timedelta(hours=2), fields={"amount": 3, "thread": "t2"}),
        _envelope("live", ts=now, fields={"amount": 1, "thread": "t2"}),
    ]


def _poll(b: SqliteStorageBackend, snapshot: list[Envelope], on_conflict: OnConflict) -> None:
    for env in snapshot:
        b.write_envelope(env, on_conflict)


@pytest.mark.parametrize("on_conflict", [OnConflict.update, OnConflict.ignore])
def test_repoll_after_compact_unchanged(tmp_path, on_conflict):
    b = SqliteStorageBackend(_bundle(measures=_ALL_TIME_MEASURES), base_dir=tmp_path)
    now = datetime.now(timezone.utc)
    snapshot = _source_snapshot(now)
    _poll(b, snapshot, on_conflict)
    before = b.compute_measures(_ALL_TIME_MEASURES, now=now)
    assert before["n"] == 4  # the fixture really is live data, not NO_DATA

    b.compact(_ALL_TIME_MEASURES, now - timedelta(days=1))
    assert b.compute_measures(_ALL_TIME_MEASURES, now=now) == before
    for _cycle in range(3):  # the probe: count went 3 -> 6 -> 9 here
        _poll(b, snapshot, on_conflict)
        assert b.compute_measures(_ALL_TIME_MEASURES, now=now) == before
    remaining = {r["id"] for r in b._conn.execute("SELECT id FROM observations").fetchall()}
    assert remaining == {"live"}
    b.close()


def test_repoll_after_sweep_unchanged(tmp_path, monkeypatch):
    # The `compact` breaker is the rollup already live in shipped code: the
    # write that trips it sweeps first, and that same write must then be dropped.
    bundle = _bundle(
        measures=_ALL_TIME_MEASURES,
        storage=StorageConfig(
            retention=RetentionSpec(max_bytes=_SMALL_MAX_BYTES, raw_window="1d", on_full=OnFull.compact)
        ),
    )
    b = SqliteStorageBackend(bundle, base_dir=tmp_path)
    level = _pin_disk_bytes(b, monkeypatch)
    now = datetime.now(timezone.utc)
    snapshot = _source_snapshot(now)
    _poll(b, snapshot, OnConflict.update)
    before = b.compute_measures(_ALL_TIME_MEASURES, now=now)

    level["bytes"] = _SMALL_MAX_BYTES  # the next poll's first write trips the sweep
    _poll(b, snapshot, OnConflict.update)
    assert b._conn.execute("SELECT COUNT(*) FROM _rolled_up_keys").fetchone()[0] == 3
    assert b.compute_measures(_ALL_TIME_MEASURES, now=now) == before
    level["bytes"] = 0
    for _cycle in range(3):
        _poll(b, snapshot, OnConflict.update)
        assert b.compute_measures(_ALL_TIME_MEASURES, now=now) == before
    b.close()


def _fake_clock(monkeypatch, start: datetime) -> dict[str, datetime]:
    """Drive the backend's wall clock by hand (sweep damping, tombstone horizon)."""
    clock = {"now": start}
    monkeypatch.setattr("loom.storage.sqlite_backend.now_utc", lambda: clock["now"])
    return clock


def test_tombstones_pruned_one_interval(tmp_path, monkeypatch):
    measures = {"n": MeasureSpec(aggregation=Aggregation.count, filter="type == 'obs'")}
    b = SqliteStorageBackend(_bundle(measures=measures), base_dir=tmp_path)
    now = datetime.now(timezone.utc)
    clock = _fake_clock(monkeypatch, now)
    old = now - timedelta(days=10)

    def tombstoned() -> set[str]:
        return {r["id"] for r in b._conn.execute("SELECT id FROM _rolled_up_keys").fetchall()}

    def sweep(new_id: str) -> None:  # a sweep only advances the generation if it rolls something up
        clock["now"] += timedelta(days=2)  # past the wall-clock floor: generations alone decide
        b.write_envelope(_envelope(new_id, ts=old), OnConflict.update)
        b.compact(measures, now - timedelta(days=1))

    b.write_envelope(_envelope("kept", ts=old), OnConflict.update)
    b.write_envelope(_envelope("gone", ts=old), OnConflict.update)
    sweep("s1")  # gen 1: kept, gone, s1
    b.write_envelope(_envelope("kept", ts=old), OnConflict.update)  # re-emitted: refreshed
    sweep("s2")  # gen 2: nothing below gen 1 yet
    assert tombstoned() == {"kept", "gone", "s1", "s2"}
    b.write_envelope(_envelope("kept", ts=old), OnConflict.update)  # refreshed to gen 2
    sweep("s3")  # gen 3: drops everything below gen 2
    assert tombstoned() == {"kept", "s2", "s3"}
    assert b.compute_measures(measures, now=now)["n"] == 5  # suppression never lost a count
    b.close()


def test_tombstones_outlive_frequent_sweeps(tmp_path, monkeypatch):
    # With a sweep every cycle, a key silent for one skipped poll must
    # not be forgotten -- generations alone would drop it at the third sweep.
    measures = {"n": MeasureSpec(aggregation=Aggregation.count, filter="type == 'obs'")}
    b = SqliteStorageBackend(_bundle(measures=measures), base_dir=tmp_path)
    now = datetime.now(timezone.utc)
    clock = _fake_clock(monkeypatch, now)
    old = now - timedelta(days=10)

    def tombstoned() -> set[str]:
        return {r["id"] for r in b._conn.execute("SELECT id FROM _rolled_up_keys").fetchall()}

    def sweep(new_id: str, after: timedelta) -> None:
        clock["now"] += after
        b.write_envelope(_envelope(new_id, ts=old), OnConflict.update)
        b.compact(measures, now - timedelta(days=1))

    b.write_envelope(_envelope("gone", ts=old), OnConflict.update)
    sweep("s1", timedelta(0))  # gen 1: gone, s1
    sweep("s2", timedelta(hours=1))
    sweep("s3", timedelta(hours=1))  # gen 1 is two sweeps back but only 2h old
    assert tombstoned() == {"gone", "s1", "s2", "s3"}
    b.write_envelope(_envelope("gone", ts=old), OnConflict.update)  # the late poll: still dropped
    assert b.compute_measures(measures, now=now)["n"] == 4
    sweep("s4", timedelta(days=3))  # gens 1-2 began > 1 day ago; gone was refreshed to gen 3
    assert tombstoned() == {"gone", "s3", "s4"}
    b.close()


def test_rolled_up_lookup_is_a_read(tmp_path, monkeypatch):
    # `core` asks `is_rolled_up` before extracting; the refresh that keeps a
    # tombstone alive stays with the write that drops the record. Fails if the
    # lookup touches the key (its generation would move from 1 to 2).
    measures = {"n": MeasureSpec(aggregation=Aggregation.count, filter="type == 'obs'")}
    b = SqliteStorageBackend(_bundle(measures=measures), base_dir=tmp_path)
    now = datetime.now(timezone.utc)
    clock = _fake_clock(monkeypatch, now)
    old = now - timedelta(days=10)

    def sweep(new_id: str) -> None:
        clock["now"] += timedelta(days=2)
        b.write_envelope(_envelope(new_id, ts=old), OnConflict.update)
        b.compact(measures, now - timedelta(days=1))

    b.write_envelope(_envelope("kept", ts=old), OnConflict.update)
    b.write_envelope(_envelope("live", ts=now), OnConflict.update)
    sweep("s1")
    sweep("s2")  # generation 2 now; "kept" was last seen in 1

    assert b.is_rolled_up("src", "kept") is True
    assert b.is_rolled_up("src", "live") is False  # a stored row is not a tombstone
    assert b.is_rolled_up("src", "never") is False
    gen = b._conn.execute("SELECT seen_gen FROM _rolled_up_keys WHERE id = 'kept'").fetchone()[0]
    assert gen == 1
    b.close()


_RAW_WINDOW_1D = StorageConfig(retention=RetentionSpec(raw_window="1d"))


def _cycle(tmp_path, bundle: Bundle, snapshot: list[Envelope], on_conflict: OnConflict, now: datetime):
    """One `python -m loom.core` run: a fresh process opens the store, polls, reads."""
    b = SqliteStorageBackend(bundle, base_dir=tmp_path)
    try:
        _poll(b, snapshot, on_conflict)
        ids = {r["id"] for r in b.query_observations(select=["id"], limit=100).rows}
        return b.compute_measures(bundle.measures, now=now), ids, b._disk_bytes()
    finally:
        b.close()


@pytest.mark.parametrize("on_conflict", [OnConflict.update, OnConflict.ignore])
def test_declared_raw_window_steady_state(tmp_path, on_conflict):
    bundle = _bundle(measures=_ALL_TIME_MEASURES, storage=_RAW_WINDOW_1D)
    now = datetime.now(timezone.utc)
    snapshot = _source_snapshot(now)
    before, ids, _size = _cycle(tmp_path, bundle, snapshot, on_conflict, now)
    assert before["n"] == 4 and ids == {"a", "b", "c", "live"}
    for _cycle_n in range(3):
        measures, ids, size = _cycle(tmp_path, bundle, snapshot, on_conflict, now)
        assert ids == {"live"}  # rows older than a day rolled up...
        assert size < int(bundle.storage.retention.max_bytes)  # ...with no cap pressure
        assert measures == before


def test_windowed_measure_steady_window(tmp_path):
    measures = {**_ALL_TIME_MEASURES, "recent": MeasureSpec(aggregation=Aggregation.count, window="1d")}
    bundle = _bundle(measures=measures)
    now = datetime.now(timezone.utc)
    snapshot = _source_snapshot(now)
    before, _ids, _size = _cycle(tmp_path, bundle, snapshot, OnConflict.update, now)
    measures_after, ids, _size = _cycle(tmp_path, bundle, snapshot, OnConflict.update, now)
    assert ids == {"live"}
    assert measures_after == before


def test_no_raw_window_no_steady_rollup(tmp_path):
    # A derived zero window means "no window stated", not
    # "roll up everything" -- the hot tier and /observations keep every row.
    bundle = _bundle(measures=_ALL_TIME_MEASURES)
    now = datetime.now(timezone.utc)
    snapshot = _source_snapshot(now)
    before, _ids, _size = _cycle(tmp_path, bundle, snapshot, OnConflict.update, now)
    for _cycle_n in range(3):
        measures, ids, _size = _cycle(tmp_path, bundle, snapshot, OnConflict.update, now)
        assert ids == {"a", "b", "c", "live"}
        assert measures == before


def test_steady_rollup_damped_tenth(tmp_path, monkeypatch):
    b = SqliteStorageBackend(_bundle(measures=_ALL_TIME_MEASURES, storage=_RAW_WINDOW_1D), base_dir=tmp_path)
    clock = _fake_clock(monkeypatch, datetime.now(timezone.utc))
    old = clock["now"] - timedelta(days=10)

    def ids() -> set[str]:
        return {r["id"] for r in b._conn.execute("SELECT id FROM observations").fetchall()}

    b.write_envelope(_envelope("a", ts=old), OnConflict.update)  # sweeps (nothing yet), then lands
    clock["now"] += timedelta(hours=2)
    b.write_envelope(_envelope("b", ts=old), OnConflict.update)  # within 2.4h: no sweep
    assert ids() == {"a", "b"}
    clock["now"] += timedelta(hours=1)
    b.write_envelope(_envelope("c", ts=old), OnConflict.update)  # re-armed: sweeps a, b first
    assert ids() == {"c"}
    b.close()


def test_steady_sweep_tombstone_clock(tmp_path):
    # Determinism: a write stamped with a past cycle clock keeps every row in
    # that day's raw window, and its tombstone generation is dated that day.
    day = datetime(2026, 8, 13, 12, 0, tzinfo=timezone.utc)
    b = SqliteStorageBackend(_bundle(measures=_ALL_TIME_MEASURES, storage=_RAW_WINDOW_1D), base_dir=tmp_path)
    for id, age in {"in_2h": timedelta(hours=2), "in_20h": timedelta(hours=20), "out_3d": timedelta(days=3)}.items():
        b.write_envelope(_envelope(id, ts=day - age), OnConflict.update, now=day)
    b._next_sweep_at = None  # re-arm: the next write is a new cycle
    b.write_envelope(_envelope("in_1h", ts=day - timedelta(hours=1)), OnConflict.update, now=day)
    ids = {r["id"] for r in b.query_observations(select=["id"], limit=10).rows}
    assert ids == {"in_1h", "in_2h", "in_20h"}
    swept_at = b._conn.execute("SELECT swept_at FROM _rolled_up_gens").fetchall()
    assert [from_utc_iso(r[0]) for r in swept_at] == [day]
    b.close()


# --- rollup_state: the cold tier's read surface --------------------


def _rolled_up_backend(tmp_path) -> tuple[SqliteStorageBackend, dict[str, MeasureSpec]]:
    measures = {
        "z_count": MeasureSpec(aggregation=Aggregation.count, filter="type == 'obs'"),
        "a_by_thread": MeasureSpec(aggregation=Aggregation.count, group_by="fields.thread"),
    }
    b = SqliteStorageBackend(_bundle(measures=measures), base_dir=tmp_path)
    old = datetime.now(timezone.utc) - timedelta(days=5)
    for i, thread in enumerate(("t2", "t1", "t2")):
        b.write_envelope(_envelope(f"r{i}", ts=old, fields={"thread": thread}), OnConflict.update)
    b.compact(measures, old + timedelta(days=1))
    return b, measures


def test_rollup_state_named_measures_order(tmp_path):
    b, _ = _rolled_up_backend(tmp_path)
    rows = b.rollup_state(["z_count", "a_by_thread"], limit=10)
    assert [(r.measure, r.group_key, r.preserve, r.value_num) for r in rows] == [
        ("z_count", "", "running_count", 3.0),
        ("a_by_thread", '["t1"]', "running_count_per_group", 1.0),
        ("a_by_thread", '["t2"]', "running_count_per_group", 2.0),
    ]
    assert [r.measure for r in b.rollup_state(["a_by_thread"], limit=10)] == ["a_by_thread"] * 2
    b.close()


def test_rollup_state_bounded_refuses_zero(tmp_path):
    b, _ = _rolled_up_backend(tmp_path)
    assert len(b.rollup_state(["z_count", "a_by_thread"], limit=2)) == 2
    assert b.rollup_state([], limit=5) == []
    with pytest.raises(ValueError):
        b.rollup_state(["z_count"], limit=0)
    b.close()


# --- cycle records (ADR 0005 §5) --------------------------------------------------


def _cycle_bundle(**overrides) -> Bundle:
    """A bundle whose one objective is a bare `m.<name> OP literal`
    comparison — the shape `storage.margin.compute_margin` recognizes —
    distinct from `_bundle`'s own default `"1 == 1"` goal, which isn't."""
    return _bundle(
        measures={"spend": MeasureSpec(aggregation=Aggregation.sum, field="fields.amount", default=0)},
        goal=ObjectiveSpec(objectives={"within_budget": "m.spend < 1000"}),
        **overrides,
    )


def _definition(bundle: Bundle) -> dict:
    """The one redacted view `write_cycle_record`'s caller builds -- standing
    in here for `core.loop.run_cycle`'s own
    `definition_view(bundle).model_dump(mode="json")` call, since storage no
    longer builds this itself."""
    return definition_view(bundle).model_dump(mode="json")


def test_write_cycle_record_round_trips(backend):
    bundle = _cycle_bundle()
    started = datetime(2026, 9, 30, 12, 0, 0, tzinfo=timezone.utc)
    ended = started + timedelta(seconds=2)
    rowid = backend.write_cycle_record(
        bundle,
        cycle_id="cycle-1",
        started_at=started,
        ended_at=ended,
        measures={"spend": MeasureSample(value=733.52)},
        objective_status={"within_budget": ObjectiveStatus.passed},
        definition=_definition(bundle),
    )
    assert isinstance(rowid, int)
    [got] = backend.query_cycle_records()
    assert got.cycle_id == "cycle-1"
    assert got.started_at == started
    assert got.ended_at == ended
    assert got.revision == bundle.revision
    assert got.measures == {"spend": MeasureSample(value=733.52)}
    assert got.objectives["within_budget"].status is ObjectiveStatus.passed
    assert got.objectives["within_budget"].margin == pytest.approx(266.48)


def test_write_cycle_record_no_data_vs_none(backend):
    # ADR 0004: a legitimate `latest`/`earliest` selection can itself be
    # `None` -- distinct from "no data at all". `MeasureSample.no_data` is
    # the sole discriminant (mirrors `api.reports.ReportValue`), so both
    # round-trip without collapsing into each other.
    bundle = _cycle_bundle()
    backend.write_cycle_record(
        bundle,
        cycle_id="cycle-1",
        started_at=datetime(2026, 9, 30, tzinfo=timezone.utc),
        ended_at=datetime(2026, 9, 30, tzinfo=timezone.utc),
        measures={
            "spend": MeasureSample(no_data=True),
            "latest_note": MeasureSample(value=None),
        },
        objective_status={"within_budget": ObjectiveStatus.no_data},
        definition=_definition(bundle),
    )
    [got] = backend.query_cycle_records()
    assert got.measures["spend"].no_data is True
    assert got.measures["spend"].value is None
    assert got.measures["latest_note"].no_data is False
    assert got.measures["latest_note"].value is None
    # A `no_data` objective's margin is never computed from a missing value.
    assert got.objectives["within_budget"].margin is None


def test_write_cycle_record_null_margin(backend):
    bundle = _bundle(
        measures={"a": MeasureSpec(aggregation=Aggregation.count), "b": MeasureSpec(aggregation=Aggregation.count)},
        goal=ObjectiveSpec(objectives={"compound": "m.a < 10 && m.b < 10"}),
    )
    backend.write_cycle_record(
        bundle,
        cycle_id="cycle-1",
        started_at=datetime(2026, 9, 30, tzinfo=timezone.utc),
        ended_at=datetime(2026, 9, 30, tzinfo=timezone.utc),
        measures={"a": MeasureSample(value=1), "b": MeasureSample(value=1)},
        objective_status={"compound": ObjectiveStatus.passed},
        definition=_definition(bundle),
    )
    [got] = backend.query_cycle_records()
    assert got.objectives["compound"].margin is None


def test_write_cycle_record_revision_once(backend):
    bundle = _cycle_bundle()
    definition = _definition(bundle)
    for i in range(3):  # three cycles under the SAME revision
        backend.write_cycle_record(
            bundle,
            cycle_id=f"cycle-{i}",
            started_at=datetime(2026, 9, 30, tzinfo=timezone.utc),
            ended_at=datetime(2026, 9, 30, tzinfo=timezone.utc),
            measures={"spend": MeasureSample(value=1)},
            objective_status={"within_budget": ObjectiveStatus.passed},
            definition=definition,
        )
    [(count,)] = backend._conn.execute("SELECT COUNT(*) FROM bundle_revisions").fetchall()
    assert count == 1
    rev = backend.get_revision(bundle.revision)
    assert rev is not None
    # Storage stores what it is given, verbatim --
    # never recomputed from `bundle` (see `_definition`'s own docstring).
    assert rev.definition == definition


def test_write_cycle_record_no_secret_ref(tmp_path):
    # A wholesale `bundle.model_dump()` into `bundle_revisions` is refused -- it would
    # have leaked a declared `secret_ref` (ADR 0008), exactly what
    # `api/definition.py`'s own `/definition` deliberately never does. This
    # fails if that wholesale dump ever comes back: `definition_view` (now
    # the one builder both `GET /definition` and this call site share) never
    # reads `AuthSpec.secret_ref` off the adapter at all.
    adapter = AdapterConfig(
        name="secret-source",
        transport=Transport.singer,
        trigger=TriggerSpec(mode=TriggerMode.poll),
        normalize=NormalizeSpec(type="note"),
        auth=AuthSpec(type=AuthType.api_token, secret_ref="vault://fixture/token"),
        options={"command": ["true"]},
    )
    bundle = _cycle_bundle(adapters=[adapter], secrets={"namespaces": ["fixture"]})
    assert bundle.adapters[0].auth.secret_ref == "vault://fixture/token"  # fixture still has it

    backend = SqliteStorageBackend(bundle, base_dir=tmp_path)
    try:
        backend.write_cycle_record(
            bundle,
            cycle_id="cycle-1",
            started_at=datetime(2026, 9, 30, tzinfo=timezone.utc),
            ended_at=datetime(2026, 9, 30, tzinfo=timezone.utc),
            measures={"spend": MeasureSample(value=1)},
            objective_status={"within_budget": ObjectiveStatus.passed},
            definition=_definition(bundle),
        )
        rev = backend.get_revision(bundle.revision)
        assert rev is not None
        raw = json.dumps(rev.definition)
        assert "vault://" not in raw
        assert "secret_ref" not in raw
    finally:
        backend.close()


def test_write_cycle_record_def_matches(tmp_path):
    # The stored definition equals what `GET
    # /definition` serves for the same bundle -- one builder
    # (`core.definition.definition_view`), two call sites, byte-identical.
    bundle = _cycle_bundle()
    app = FastAPI()
    app.include_router(build_router(bundle))
    api_body = TestClient(app).get("/definition").json()

    backend = SqliteStorageBackend(bundle, base_dir=tmp_path)
    try:
        backend.write_cycle_record(
            bundle,
            cycle_id="cycle-1",
            started_at=datetime(2026, 9, 30, tzinfo=timezone.utc),
            ended_at=datetime(2026, 9, 30, tzinfo=timezone.utc),
            measures={"spend": MeasureSample(value=1)},
            objective_status={"within_budget": ObjectiveStatus.passed},
            definition=_definition(bundle),
        )
        rev = backend.get_revision(bundle.revision)
        assert rev is not None
        assert rev.definition == api_body
    finally:
        backend.close()


def test_write_cycle_record_two_revisions(backend):
    # DoD: "Two cycles on either side of a bundle edit each leave a record
    # with their own revision and measure values, and one query returns both."
    bundle_v1 = _cycle_bundle()
    bundle_v2 = _cycle_bundle(behavior=BehaviorSpec(directive="an edited directive"))
    assert bundle_v1.revision != bundle_v2.revision
    backend.write_cycle_record(
        bundle_v1, cycle_id="before", started_at=datetime(2026, 9, 30, tzinfo=timezone.utc),
        ended_at=datetime(2026, 9, 30, tzinfo=timezone.utc),
        measures={"spend": MeasureSample(value=1)},
        objective_status={"within_budget": ObjectiveStatus.passed},
        definition=_definition(bundle_v1),
    )
    backend.write_cycle_record(
        bundle_v2, cycle_id="after", started_at=datetime(2026, 9, 30, tzinfo=timezone.utc),
        ended_at=datetime(2026, 9, 30, tzinfo=timezone.utc),
        measures={"spend": MeasureSample(value=2)},
        objective_status={"within_budget": ObjectiveStatus.passed},
        definition=_definition(bundle_v2),
    )
    got = backend.query_cycle_records()
    assert [r.cycle_id for r in got] == ["before", "after"]
    assert [r.revision for r in got] == [bundle_v1.revision, bundle_v2.revision]
    assert backend.get_revision(bundle_v1.revision) is not None
    assert backend.get_revision(bundle_v2.revision) is not None


def test_query_cycle_records_order(backend):
    bundle = _cycle_bundle()
    definition = _definition(bundle)
    for i in range(3):
        backend.write_cycle_record(
            bundle, cycle_id=f"cycle-{i}", started_at=datetime(2026, 9, 30, tzinfo=timezone.utc),
            ended_at=datetime(2026, 9, 30, tzinfo=timezone.utc),
            measures={"spend": MeasureSample(value=i)},
            objective_status={"within_budget": ObjectiveStatus.passed},
            definition=definition,
        )
    got = backend.query_cycle_records(limit=2)
    assert [r.cycle_id for r in got] == ["cycle-0", "cycle-1"]


def test_get_revision_missing_returns_none(backend):
    assert backend.get_revision("does-not-exist") is None


def test_cycle_records_fresh_bootstrap(backend):
    # Pins the DoD ("a test fails if a cycle completes without writing its
    # record"): a fresh store with nothing written yet must still have the
    # table to query, empty.
    assert backend.query_cycle_records() == []


# --- cycle skips (ADR 0005 §6) ---------------------------------------------------


def _write_record_with_skips(backend, cycle_id: str, skips) -> None:
    bundle = _cycle_bundle()
    backend.write_cycle_record(
        bundle,
        cycle_id=cycle_id,
        started_at=datetime(2026, 9, 30, tzinfo=timezone.utc),
        ended_at=datetime(2026, 9, 30, tzinfo=timezone.utc),
        measures={"spend": MeasureSample(value=1)},
        objective_status={"within_budget": ObjectiveStatus.passed},
        definition=_definition(bundle),
        skips=skips,
    )


def test_skips_round_trip_per_stream(backend):
    # What a cycle skipped is stored, not only returned.
    # Fails if `write_cycle_record` stops writing `cycle_skips` rows (or reads
    # them under the wrong cycle): nothing would come back for cycle-1.
    _write_record_with_skips(
        backend,
        "cycle-1",
        [
            SkipRecord(adapter="anki", stream="leeches", count=3, first_record_id="r7"),
            SkipRecord(adapter="anki", stream="", count=1, first_record_id="r9"),
            SkipRecord(adapter="bank", stream="leeches", count=2, first_record_id="b1"),
        ],
    )
    _write_record_with_skips(backend, "cycle-2", [])

    assert backend.query_skips("cycle-1") == [
        SkipRecord(adapter="anki", stream="", count=1, first_record_id="r9"),
        SkipRecord(adapter="anki", stream="leeches", count=3, first_record_id="r7"),
        SkipRecord(adapter="bank", stream="leeches", count=2, first_record_id="b1"),
    ]
    assert backend.query_skips("cycle-2") == []  # skipped nothing: no rows, not an error
    assert backend.query_skips("no-such-cycle") == []


def test_cycle_record_skips_one_txn(backend):
    # The pre-publish rule: rows read together are written together. A skip
    # row the store rejects (the same adapter+stream tallied twice) must take
    # the cycle record down with it, even when a later commit on the same
    # connection would otherwise carry it in. Fails if `write_cycle_record`
    # stops rolling back: the record would survive without its skips.
    twice = [
        SkipRecord(adapter="anki", stream="leeches", count=1, first_record_id="r1"),
        SkipRecord(adapter="anki", stream="leeches", count=1, first_record_id="r2"),
    ]
    with pytest.raises(sqlite3.IntegrityError):
        _write_record_with_skips(backend, "cycle-1", twice)
    backend._conn.commit()  # what any later write on this connection does

    assert backend.query_cycle_records() == []
    assert backend.query_skips("cycle-1") == []
    assert backend._conn.execute("SELECT COUNT(*) FROM bundle_revisions").fetchone()[0] == 0


def test_skip_count_below_one_unspellable():
    # Illegal states unspellable (ADR 0007): a tally exists only because a
    # record was skipped. Fails if `SkipRecord.count` loses its bound.
    with pytest.raises(pydantic.ValidationError):
        SkipRecord(adapter="anki", stream="leeches", count=0, first_record_id="r1")


def test_store_refuses_skip_below_one(backend):
    with pytest.raises(sqlite3.IntegrityError):
        backend._conn.execute(
            "INSERT INTO cycle_skips (cycle_id, adapter, stream, count, first_record_id) "
            "VALUES ('c', 'anki', 'leeches', 0, 'r1')"
        )


def test_old_revision_reads_empty(backend):
    # A revision stored before `notifications` existed: its definition has no such key.
    bundle = _cycle_bundle()
    definition = _definition(bundle)
    del definition["notifications"]
    backend.write_cycle_record(
        bundle,
        cycle_id="cycle-old",
        started_at=datetime(2026, 9, 30, tzinfo=timezone.utc),
        ended_at=datetime(2026, 9, 30, tzinfo=timezone.utc),
        measures={"spend": MeasureSample(value=1)},
        objective_status={"within_budget": ObjectiveStatus.passed},
        definition=definition,
    )
    rev = backend.get_revision(bundle.revision)
    assert rev is not None
    assert "notifications" not in rev.definition
    assert BundleDefinitionView.model_validate(rev.definition).notifications == []


def test_query_includes_suppressed_rows(backend):
    # The table holds suppressed rows too, and `query_notifications` returns them with no flag to tell them apart.
    ts = datetime(2026, 8, 6, 12, 0, 0, tzinfo=timezone.utc)
    backend.write_notification(_notification("r", ts=ts))
    backend.write_notification(_notification("r", ts=ts + timedelta(hours=1)), suppressed=True)
    assert [n.ts for n in backend.query_notifications()] == [ts, ts + timedelta(hours=1)]

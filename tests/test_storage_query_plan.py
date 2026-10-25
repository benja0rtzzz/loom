"""Per-cycle reads stay cheap as a store's cycle count grows (ADR 0005 §5):
`observations`, `status_history` and `audit_ledger` all
carry `cycle_id`, but before this unit none of them indexed it, so every
per-cycle read -- and the cycle list's own `GROUP BY` -- scanned its whole
table. Each test below captures the exact SQL the backend issues (via
``sqlite3.Connection.set_trace_callback``'s literal-expanded text, never a
hand-copied approximation of the query), runs it through ``EXPLAIN QUERY
PLAN``, and asserts the target table is reached by a ``SEARCH ... USING
INDEX``, never a bare ``SCAN`` of it -- then drops that same index and
reruns the identical read, pinning that the plan actually depends on it
(each test fails the moment its index is gone). See `_assert_index_matters`
for why the post-drop check opens a second connection.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

from loom.audit.ledger import AuditEntry, CheckpointStage
from loom.contracts import (
    Bundle,
    Envelope,
    OnConflict,
)
from loom.storage import GENESIS_CURSOR, ObjectiveStatus, SkipRecord, SqliteStorageBackend, StatusRecord

from .support import make_bundle

_T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)

# Enough distinct cycles that SQLite's cost-based planner has a real reason
# to prefer an index over a scan -- a handful of rows is cheap either way,
# so a too-small fixture could pass even if the planner ignored the index.
_N_CYCLES = 100


def _bundle() -> Bundle:
    return make_bundle("query-plan-test")


@pytest.fixture
def backend(tmp_path):
    b = SqliteStorageBackend(_bundle(), base_dir=tmp_path)
    for i in range(_N_CYCLES):
        cid = f"cycle-{i}"
        b.write_envelope(
            Envelope(id=f"o{i}", source="s", type="t", timestamp=_T0, ingested_at=_T0),
            OnConflict.update, cycle_id=cid,
        )
        b.write_status(
            StatusRecord(objective="o", status=ObjectiveStatus.passed, evaluated_at=_T0), cycle_id=cid
        )
        b.write_audit(AuditEntry(proposal_id=f"p{i}", checkpoint_stage=CheckpointStage.inferred, cycle_id=cid))
        b.write_cycle_record(
            _bundle(), cycle_id=cid, started_at=_T0, ended_at=_T0, measures={}, objective_status={},
            definition={},
            skips=[SkipRecord(adapter="a", stream="s", count=1, first_record_id=f"r{i}")],
        )
    yield b
    b.close()


def _capture_sql(backend, table: str, action) -> str:
    """Runs ``action()``, capturing the literal-expanded SQL the backend
    issues against ``backend._conn`` (never a hand-duplicated copy of it),
    and returns the one captured SELECT that actually targets ``table``."""
    captured: list[str] = []
    backend._conn.set_trace_callback(captured.append)
    try:
        action()
    finally:
        backend._conn.set_trace_callback(None)
    matches = [sql for sql in captured if sql.strip().upper().startswith("SELECT") and f"FROM {table}" in sql]
    assert matches, f"no SELECT against {table!r} captured; saw: {captured}"
    return matches[-1]


def _explain(conn: sqlite3.Connection, sql: str) -> str:
    rows = conn.execute("EXPLAIN QUERY PLAN " + sql).fetchall()
    return "\n".join(row[-1] for row in rows)


def _assert_uses_index(plan: str, table: str, index: str) -> None:
    assert index in plan, f"expected {index!r} in the query plan:\n{plan}"
    assert f"SCAN {table}" not in plan, f"found a bare scan of {table!r} in the query plan:\n{plan}"


def _assert_scans_without_index(plan: str, table: str, index: str) -> None:
    assert index not in plan, f"dropped index {index!r} is still named in the query plan:\n{plan}"
    assert f"SCAN {table}" in plan, f"expected a scan of {table!r} once {index!r} is dropped:\n{plan}"


def _assert_index_matters(backend, table: str, index: str, action) -> None:
    sql = _capture_sql(backend, table, action)
    _assert_uses_index(_explain(backend._conn, sql), table, index)

    backend._conn.execute(f"DROP INDEX {index}")
    backend._conn.commit()
    # A second, plain connection to the same file, not `backend._conn` again
    # and never a new `SqliteStorageBackend` (which would just recreate the
    # index via its own `bootstrap()`): Python's `sqlite3` caches compiled
    # statements by their exact SQL text, and re-running identical `EXPLAIN
    # QUERY PLAN` text on the same connection handed back the pre-drop plan
    # verbatim in practice, even though the index was genuinely gone and a
    # fresh connection saw that correctly.
    with closing(sqlite3.connect(str(backend.path))) as fresh:
        plan = _explain(fresh, sql)
    _assert_scans_without_index(plan, table, index)


# --- query_cycles: the cycle listing's own GROUP BY ----------------------------------------


def test_query_cycles_uses_cycle_index(backend):
    _assert_index_matters(
        backend, "status_history", "idx_status_history_cycle", lambda: backend.query_cycles(limit=50)
    )


# --- is_rolled_up: the tombstone lookup `core` makes per record pending extraction ---------


def test_rolled_up_lookup_uses_index(backend):
    # A key search on the primary key, never a table scan.
    backend.compact({}, _T0 + timedelta(days=1))
    sql = _capture_sql(backend, "_rolled_up_keys", lambda: backend.is_rolled_up("s", "o7"))
    plan = _explain(backend._conn, sql)
    assert "sqlite_autoindex__rolled_up_keys_1" in plan and "SCAN _rolled_up_keys" not in plan, plan


# --- query_observations, narrowed to one cycle ---------------------------------------------


def test_query_obs_cycle_uses_index(backend):
    _assert_index_matters(
        backend, "observations", "idx_observations_cycle",
        lambda: backend.query_observations(
            select=["id"], cycle_id="cycle-50", after=GENESIS_CURSOR, limit=10_000
        ),
    )


# --- query_status_history, narrowed to one cycle ------------------------------------------


def test_status_history_cycle_uses_index(backend):
    _assert_index_matters(
        backend, "status_history", "idx_status_history_cycle",
        lambda: backend.query_status_history(cycle_id="cycle-50"),
    )


# --- query_audit, narrowed to one cycle ---------------------------------------------------


def test_query_audit_cycle_uses_index(backend):
    _assert_index_matters(
        backend, "audit_ledger", "idx_audit_ledger_cycle",
        lambda: backend.query_audit(cycle_id="cycle-50"),
    )


# --- the cycle record lookup ---------------------------------------------------------------


def test_cycle_record_lookup_uses_index(backend):
    """`cycle_records` is keyed by `cycle_id` through `idx_cycle_records_cycle`,
    so it needs no new index; this pins that the one it has still does the
    job."""
    _assert_index_matters(
        backend, "cycle_records", "idx_cycle_records_cycle",
        lambda: backend.query_cycle_records(cycle_id="cycle-50"),
    )


# --- query_skips ---------------------------------------------------------------


def test_skips_lookup_primary_key_search(backend):
    """`cycle_skips` has no separate index: its primary key leads with
    `cycle_id`, so a per-cycle read is a key search. Unlike the tests above
    there is no index to drop, so this pins the plan itself -- it fails if the
    key's column order ever stops leading with `cycle_id`."""
    sql = _capture_sql(backend, "cycle_skips", lambda: backend.query_skips("cycle-50"))
    plan = _explain(backend._conn, sql)
    assert "SEARCH cycle_skips USING PRIMARY KEY (cycle_id=?)" in plan, plan
    assert "SCAN cycle_skips" not in plan, plan


# --- tally_cycle_observations: a command's per-source and per-reason counts ---------------


def _tally_sqls(backend) -> list[str]:
    captured: list[str] = []
    backend._conn.set_trace_callback(captured.append)
    try:
        backend.tally_cycle_observations("cycle-50")
    finally:
        backend._conn.set_trace_callback(None)
    sqls = [q for q in captured if q.strip().upper().startswith("SELECT") and "FROM observations" in q]
    assert len(sqls) == 2, captured  # the count per source, and the count per held field's reason
    return sqls


def test_tally_cycle_uses_index(backend):
    sqls = _tally_sqls(backend)
    for sql in sqls:
        _assert_uses_index(_explain(backend._conn, sql), "observations", "idx_observations_cycle")

    backend._conn.execute("DROP INDEX idx_observations_cycle")
    backend._conn.commit()
    with closing(sqlite3.connect(str(backend.path))) as fresh:  # a fresh connection: see `_assert_index_matters`
        for sql in sqls:
            _assert_scans_without_index(_explain(fresh, sql), "observations", "idx_observations_cycle")

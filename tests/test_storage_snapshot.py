"""A measure read is one snapshot (ADR 0005 §5: rows written together are read together).

An all-time measure reads the live rows, then `_rollup_state`; a sweep committing in another
process between the two statements (an add writes outside the cycle lock) counted its rolled-up
rows twice. The seam below is `_merge_rollup_state`, the second read: a second connection sweeps
just before it runs, the way a writer in another process can. Two sweeps meet the same way: the
seam is the sweep's read of the state it folds into.
"""

from __future__ import annotations

import contextlib
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from loom.contracts import Envelope, OnConflict
from loom.safety import measures as safety_measures
from loom.storage import SqliteStorageBackend, rollup

from .support import make_bundle
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

NOW = datetime(2026, 7, 26, 12, 0, tzinfo=timezone.utc)


def _store(tmp_path):
    """(bundle, writer, reader): three old rows in a store, a count measure over all time, and a
    reader on its own connection, as a cycle in another process has."""
    bundle = make_bundle("snapshot", measures={"n": {"aggregation": "count", "default": 0}})
    writer = SqliteStorageBackend(bundle, base_dir=tmp_path)
    reader = SqliteStorageBackend(bundle, base_dir=tmp_path)
    old = NOW - timedelta(days=10)
    for i in range(3):
        writer.write_envelope(
            Envelope(id=f"e{i}", source="s", type="t", timestamp=old, ingested_at=old), OnConflict.update, now=NOW
        )
    return bundle, writer, reader


def test_sweep_between_reads_is_not_seen(tmp_path, monkeypatch):
    # Fails without the read transaction: the first statement reads the three rows, the sweep
    # moves them into the rollup state, and the second statement counts them again (6).
    bundle, writer, reader = _store(tmp_path)
    assert reader._conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"  # the writer is not held off
    real, swept = safety_measures._merge_rollup_state, []

    def sweep_between(conn, name, spec, buckets):
        writer.compact(bundle.measures, NOW)
        swept.append(writer.rollup_state(["n"], limit=10))
        return real(conn, name, spec, buckets)

    monkeypatch.setattr("loom.safety.measures._merge_rollup_state", sweep_between)

    assert reader.compute_measures(bundle.measures, now=NOW) == {"n": 3}

    assert [s.value_num for s in swept[0]] == [3]  # the sweep committed during the read, snapshot held
    monkeypatch.setattr("loom.safety.measures._merge_rollup_state", real)
    assert reader.compute_measures(bundle.measures, now=NOW) == {"n": 3}  # and the next read sees it whole


def test_overlapping_sweeps_roll_up_once(tmp_path, monkeypatch):
    # Fails without the write lock taken before a sweep reads: both read the three rows, and the
    # sweep that folds second adds its three to the state the first saved (6, for ever).
    bundle, writer, _ = _store(tmp_path)
    other = SqliteStorageBackend(bundle, base_dir=tmp_path)
    other._conn.execute("PRAGMA busy_timeout=0")  # held off at once; a process waits for the lock instead
    real, overlapped = rollup._load_state, []

    def other_sweeps_meanwhile(conn, measure, key):
        if not overlapped:
            overlapped.append(True)
            with contextlib.suppress(sqlite3.OperationalError):  # it is held off the rows this sweep is folding
                other.compact(bundle.measures, NOW)
        return real(conn, measure, key)

    monkeypatch.setattr("loom.storage.rollup._load_state", other_sweeps_meanwhile)

    writer.compact(bundle.measures, NOW)
    other.compact(bundle.measures, NOW)  # the sweep that waited finds nothing left to fold

    assert overlapped
    assert [s.value_num for s in writer.rollup_state(["n"], limit=10)] == [3]
    assert writer.compute_measures(bundle.measures, now=NOW) == {"n": 3}


def test_a_snapshot_is_nobody_elses(tmp_path, monkeypatch):
    # The API shares one reader across threads: while a report is mid-snapshot, an add's decision read
    # on that reader (a stored row, a rolled-up key) must see the store as it is, not as the report began.
    # Fails with the snapshot begun on the shared connection: the read inside it sees the older state.
    bundle, writer, reader = _store(tmp_path)
    real, seen = safety_measures._merge_rollup_state, []
    old = NOW - timedelta(days=10)

    def commit_then_read(conn, name, spec, buckets):
        writer.write_envelope(Envelope(id="late", source="s", type="t", timestamp=old, ingested_at=old), OnConflict.update, now=NOW)
        stored = reader.get_envelope("s", "late")
        writer.compact(bundle.measures, NOW)
        seen.append((stored is not None, reader.is_rolled_up("s", "late"), conn is reader._conn))
        return real(conn, name, spec, buckets)

    monkeypatch.setattr("loom.safety.measures._merge_rollup_state", commit_then_read)

    assert reader.compute_measures(bundle.measures, now=NOW) == {"n": 3}  # the report keeps its own snapshot

    assert seen == [(True, True, False)]  # while the plain reads saw each commit as it landed


def test_read_ends_before_caller_writes(tmp_path, monkeypatch):
    bundle, writer, reader = _store(tmp_path)
    seen = []

    def inside(conn, name, spec, buckets):
        seen.append((conn, conn.in_transaction, reader._conn.in_transaction))  # its own, open; the shared one is not
        raise RuntimeError("the read fails")

    monkeypatch.setattr("loom.safety.measures._merge_rollup_state", inside)

    with pytest.raises(RuntimeError, match="the read fails"):
        reader.compute_measures(bundle.measures, now=NOW)

    [(conn, own_open, shared_open)] = seen
    assert (own_open, shared_open) == (True, False) and conn is not reader._conn
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")  # closed, even on an error
    old = NOW - timedelta(days=10)
    reader.write_envelope(Envelope(id="e9", source="s", type="t", timestamp=old, ingested_at=old), OnConflict.update, now=NOW)
    assert writer.get_envelope("s", "e9") is not None  # the connection writes at once, nothing waits


def test_an_open_transaction_is_left_alone(tmp_path):
    # A caller already inside a transaction keeps its own: the read neither nests nor ends it.
    bundle, _, reader = _store(tmp_path)
    reader._conn.execute("BEGIN")

    assert reader.compute_measures(bundle.measures, now=NOW) == {"n": 3}

    assert reader._conn.in_transaction
    reader._conn.rollback()

"""`cycle_commands` — the keyed run-now table (`core.commands`): one cycle per
command and one command per cycle are unspellable to break, a refused claim
leaves the write lock free, the table arrives with store version 8 (a brand-new
table, so `bootstrap` creates it and no ALTER runs), and `PendingStorage`
forwards it. The loop's use of it is `tests/test_core_commands.py`."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from loom.api.lazy_storage import PendingStorage
from loom.audit import AuditEntry, CheckpointStage
from loom.contracts import Envelope, OnConflict, SetAsideReason
from loom.storage import ObjectiveStatus, SkipRecord, SqliteStorageBackend, StatusRecord
from loom.storage import sqlite_backend

from .support import make_bundle
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_T0 = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)


def _bundle(tmp_path):
    return make_bundle("commands-store-test", storage={"options": {"path": str(tmp_path / "s.sqlite3")}})


def test_claim_binds_a_key_to_one_cycle(tmp_path):
    storage = SqliteStorageBackend(_bundle(tmp_path))
    assert storage.get_cycle_command("k1") is None

    storage.claim_cycle_command("k1", "cycle-1", started_at=_T0)

    running = storage.get_cycle_command("k1")
    assert (running.cycle_id, running.started_at, running.finished_at, running.error) == ("cycle-1", _T0, None, None)
    with pytest.raises(ValueError, match="already claimed"):
        storage.claim_cycle_command("k1", "cycle-2", started_at=_T0)  # one cycle per command
    with pytest.raises(ValueError, match="already claimed"):
        storage.claim_cycle_command("k2", "cycle-1", started_at=_T0)  # one command per cycle
    assert storage.get_cycle_command("k2") is None

    storage.finish_cycle_command("k1", finished_at=_T0 + timedelta(seconds=3), error="Boom: x")
    done = storage.get_cycle_command("k1")
    assert (done.finished_at, done.error) == (_T0 + timedelta(seconds=3), "Boom: x")
    with pytest.raises(ValueError, match="already finished"):
        storage.finish_cycle_command("k1", finished_at=_T0)
    with pytest.raises(ValueError, match="not claimed"):
        storage.finish_cycle_command("nope", finished_at=_T0)
    storage.close()


def test_refused_claim_frees_the_write_lock(tmp_path):
    bundle = _bundle(tmp_path)
    storage = SqliteStorageBackend(bundle)
    storage.claim_cycle_command("k1", "cycle-1", started_at=_T0)
    with pytest.raises(ValueError):
        storage.claim_cycle_command("k1", "cycle-2", started_at=_T0)

    other = sqlite3.connect(storage.path, timeout=0.2)  # a second process writing the same file
    other.execute("INSERT INTO cycle_commands (key, cycle_id, started_at) VALUES ('k9', 'cycle-9', 'x')")
    other.commit()
    other.close()
    storage.close()


def test_an_error_needs_a_finish_time(tmp_path):
    storage = SqliteStorageBackend(_bundle(tmp_path))
    storage.claim_cycle_command("k1", "cycle-1", started_at=_T0)

    with pytest.raises(sqlite3.IntegrityError):
        storage._conn.execute("UPDATE cycle_commands SET error = 'x' WHERE key = 'k1'")
    storage.close()


def test_v7_store_gains_cycle_commands(tmp_path):
    bundle = _bundle(tmp_path)
    storage = SqliteStorageBackend(bundle)
    storage.write_cycle_record(
        bundle, cycle_id="cycle-before", started_at=_T0, ended_at=_T0,
        measures={}, objective_status={}, definition={},
    )
    storage.close()
    conn = sqlite3.connect(storage.path)
    conn.execute("DROP TABLE cycle_commands")
    conn.execute("PRAGMA user_version = 7")
    conn.commit()
    conn.close()

    migrated = SqliteStorageBackend(bundle)

    assert sqlite_backend._STORE_VERSION >= 8
    assert migrated._conn.execute("PRAGMA user_version").fetchone()[0] == sqlite_backend._STORE_VERSION
    assert [r.cycle_id for r in migrated.query_cycle_records()] == ["cycle-before"]
    migrated.claim_cycle_command("k1", "cycle-1", started_at=_T0)
    assert migrated.get_cycle_command("k1").cycle_id == "cycle-1"
    migrated.close()


def test_v7_store_is_not_ready(tmp_path):
    """The API's read-only open can never create the table, so a store still at 7 must
    read as behind. Fails if `_STORE_VERSION` is not bumped for it."""
    bundle = _bundle(tmp_path)
    SqliteStorageBackend(bundle).close()
    conn = sqlite3.connect(tmp_path / "s.sqlite3")
    conn.execute("DROP TABLE cycle_commands")
    conn.execute("PRAGMA user_version = 7")
    conn.commit()
    conn.close()
    pending = PendingStorage(bundle)

    assert pending.get_cycle_command("k1") is None
    assert "version 7" in pending.not_ready_reason()
    with pytest.raises(RuntimeError, match="no usable storage"):
        pending.claim_cycle_command("k1", "cycle-1", started_at=_T0)


def test_pending_storage_forwards_commands(tmp_path):
    bundle = _bundle(tmp_path)
    pending = PendingStorage(bundle)
    assert pending.get_cycle_command("k1") is None  # no store yet reads empty
    SqliteStorageBackend(bundle).close()

    pending.claim_cycle_command("k1", "cycle-1", started_at=_T0)
    pending.finish_cycle_command("k1", finished_at=_T0, error="Boom: x")

    assert pending.get_cycle_command("k1").error == "Boom: x"
    pending.close()


def test_finish_keeps_how_the_command_went(tmp_path):
    storage = SqliteStorageBackend(_bundle(tmp_path))
    storage.claim_cycle_command("k1", "cycle-1", started_at=_T0)
    summary = {"outcome": "failed", "pending": 2, "observations": {"mail": 3}}

    storage.finish_cycle_command(
        "k1", finished_at=_T0, error="TransportError: down", error_kind="model_failed",
        error_type="TransportError", summary=summary,
    )

    done = storage.get_cycle_command("k1")
    assert (done.error_kind, done.error_type, done.summary) == ("model_failed", "TransportError", summary)
    storage.claim_cycle_command("k2", "cycle-2", started_at=_T0)
    storage.finish_cycle_command("k2", finished_at=_T0)
    assert storage.get_cycle_command("k2").summary is None
    storage.close()


def test_prune_keeps_the_key_at_the_line(tmp_path):
    storage = SqliteStorageBackend(_bundle(tmp_path))
    for i, age in enumerate([40, 31, 30, 1]):
        storage.claim_cycle_command(f"k{i}", f"cycle-{i}", started_at=_T0 - timedelta(days=age))

    gone = storage.prune_cycle_commands(_T0 - timedelta(days=30))

    assert gone == 2
    assert [k for k in ("k0", "k1", "k2", "k3") if storage.get_cycle_command(k)] == ["k2", "k3"]  # exactly 30 days stays
    assert storage.prune_cycle_commands(_T0 - timedelta(days=30)) == 0
    storage.claim_cycle_command("k0", "cycle-new", started_at=_T0)  # a pruned key is free to claim again
    storage.close()


def test_v11_gains_command_columns_once(tmp_path, monkeypatch):
    bundle = _bundle(tmp_path)
    storage = SqliteStorageBackend(bundle)
    storage.claim_cycle_command("old", "cycle-old", started_at=_T0)
    storage.finish_cycle_command("old", finished_at=_T0, error="Boom: x")
    storage.close()
    conn = sqlite3.connect(storage.path)
    for column in ("error_kind", "error_type", "summary"):
        conn.execute(f"ALTER TABLE cycle_commands DROP COLUMN {column}")
    conn.execute("PRAGMA user_version = 11")
    conn.commit()
    conn.close()

    migrated = SqliteStorageBackend(bundle)

    old = migrated.get_cycle_command("old")
    assert (old.error, old.error_kind, old.error_type, old.summary) == ("Boom: x", None, None, None)
    assert migrated._conn.execute("PRAGMA user_version").fetchone()[0] == sqlite_backend._STORE_VERSION
    migrated.close()

    def boom(self, table, column, sql_type):
        raise AssertionError("a store already at the current version migrated again")

    monkeypatch.setattr(SqliteStorageBackend, "_add_column_if_absent", boom)
    SqliteStorageBackend(bundle).close()


def test_pending_forwards_the_summary(tmp_path):
    bundle = _bundle(tmp_path)
    pending = PendingStorage(bundle)
    assert pending.tally_cycle_observations("c").by_source == {}  # no store yet reads empty
    SqliteStorageBackend(bundle).close()
    pending.claim_cycle_command("k1", "cycle-1", started_at=_T0)

    pending.finish_cycle_command(
        "k1", finished_at=_T0, error="Boom: x", error_kind="other", error_type="Boom", summary={"pending": 1}
    )

    done = pending.get_cycle_command("k1")
    assert (done.error_kind, done.error_type, done.summary) == ("other", "Boom", {"pending": 1})
    assert pending.prune_cycle_commands(_T0 + timedelta(days=1)) == 1 and pending.get_cycle_command("k1") is None
    pending.close()


def _row_counts(storage) -> dict[str, int]:
    tables = [r[0] for r in storage._conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    return {t: storage._conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables}


def test_prune_touches_only_command_rows(tmp_path):
    bundle = _bundle(tmp_path)
    storage = SqliteStorageBackend(bundle)
    old = _T0 - timedelta(days=90)
    storage.write_envelope(
        Envelope(id="o", source="s", type="t", timestamp=old, ingested_at=old), OnConflict.update, cycle_id="c1"
    )
    storage.write_audit(AuditEntry(proposal_id="p", timestamp=old, checkpoint_stage=CheckpointStage.inferred, cycle_id="c1"))
    storage.write_status(StatusRecord(objective="o", status=ObjectiveStatus.passed, evaluated_at=old), cycle_id="c1")
    storage.write_cycle_record(
        bundle, cycle_id="c1", started_at=old, ended_at=old, measures={}, objective_status={}, definition={},
        skips=[SkipRecord(adapter="a", stream="s", count=1, first_record_id="r")],
    )
    storage.claim_cycle_command("k", "c1", started_at=old)
    before = _row_counts(storage)
    assert all(before[t] for t in ("observations", "audit_ledger", "status_history", "cycle_records", "cycle_skips"))

    assert storage.prune_cycle_commands(_T0 + timedelta(days=365)) == 1  # a cutoff past every row they hold

    assert _row_counts(storage) == {**before, "cycle_commands": 0}
    storage.close()


def test_pending_forwards_the_tally(tmp_path):
    bundle = _bundle(tmp_path)
    pending = PendingStorage(bundle)
    SqliteStorageBackend(bundle).close()
    held = Envelope(
        id="o", source="bank", type="t", timestamp=_T0, ingested_at=_T0,
        unextracted={"x": "no model"}, unextracted_reason={"x": SetAsideReason.no_model},
    )
    pending.write_envelope(held, OnConflict.update, cycle_id="c1")

    tally = pending.tally_cycle_observations("c1")

    assert (tally.by_source, tally.set_aside) == ({"bank": 1}, {"no_model": 1})
    assert pending.tally_cycle_observations("c2").by_source == {}
    pending.close()

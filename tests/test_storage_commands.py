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
from loom.storage import SqliteStorageBackend
from loom.storage import sqlite_backend

from .support import make_bundle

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

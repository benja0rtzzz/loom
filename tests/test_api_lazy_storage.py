"""``PendingStorage`` — deterministic, no-timing
regression coverage for the race the governor's stress probe reproduced:
the old write-mode "become ready" open ran `bootstrap()` concurrently with
`python -m loom.core`'s own first one, racing `_reconcile_generated_columns`'s
unlocked ``ALTER TABLE`` (duplicate-column crashes, 2/100 trials).

Every fixture here builds the "mid-setup" states by hand (an absent file, an
empty one, one with only its first table) rather than racing a real second
process — the point is that `PendingStorage` must answer correctly from pure
file state, not from timing. `tests/test_api_server_e2e.py`'s two-process
test stays as the live, real-timing proof the mechanism actually composes.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI

from loom.api.lazy_storage import PendingStorage
from loom.api.stream import build_router as build_stream_router
from loom.contracts import (
    Aggregation,
    Bundle,
    MeasureSpec,
    OnConflict,
    StorageConfig,
)
from loom.contracts.envelope import Envelope
from loom.safety.measures import NO_DATA
from loom.core.history import DEFAULT_SELECT
from loom.storage import SkipRecord, SqliteStorageBackend, TokenCounts, sqlite_backend

from .support import make_bundle, signed_app, SignedInClient, signin
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)


def _bundle(db_path: Path) -> Bundle:
    return make_bundle("lazy-storage-test-agent", storage=StorageConfig(options={"path": str(db_path)}))


def _exercise_every_read(storage: PendingStorage) -> None:
    """Every read reachable through the API's own routes (`__main__.py`'s
    docstring), plus a couple more `StorageBackend` names — none may raise."""
    assert storage.last_observation_at() is None
    assert storage.list_status() == []
    assert storage.get_status("noop") is None
    assert storage.pending_release() == []
    assert storage.recoverable_proposals() == {}
    assert storage.query_audit() == []
    assert storage.latest_audit_id() is None
    assert storage.get_transcript(1) is None
    page = storage.query_observations(select=["id"], limit=10)
    assert page.rows == [] and page.next_cursor is None
    assert storage.compute_measures({}) == {}
    assert storage.query_cycle_records() == []
    assert storage.query_skips("cycle-1") == []
    assert storage.get_revision("nonexistent") is None


def _schema_snapshot(path: Path) -> tuple[frozenset[str], int, tuple[str, ...]]:
    """``(table names, user_version, observations columns)`` — what "the API
    ran no DDL" means operationally: this triple is identical before and
    after `PendingStorage` is exercised."""
    conn = sqlite3.connect(str(path))
    try:
        tables = frozenset(r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"))
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        columns = ()
        if "observations" in tables:
            columns = tuple(r[1] for r in conn.execute("PRAGMA table_info(observations)"))
        return tables, version, columns
    finally:
        conn.close()


def test_no_store_reads_empty(tmp_path):
    db_path = tmp_path / "never-ran.sqlite3"
    storage = PendingStorage(_bundle(db_path))

    assert not db_path.exists()
    _exercise_every_read(storage)
    assert not db_path.exists()  # still -- no read ever creates the file


def test_empty_measures_typed_default(tmp_path):
    """With no store yet, a count's default reads as an int (as `safety.measures` types it), a scalar without one is
    `NO_DATA`, and a grouped measure reads `{}`: the same three answers an empty real store gives."""
    storage = PendingStorage(_bundle(tmp_path / "never-ran.sqlite3"))

    values = storage.compute_measures({
        "counted": MeasureSpec(aggregation=Aggregation.count, default=0.0),
        "silent": MeasureSpec(aggregation=Aggregation.count),
        "grouped": MeasureSpec(aggregation=Aggregation.count, group_by="source", default=0.0),
    })

    assert values["counted"] == 0 and type(values["counted"]) is int
    assert values["silent"] is NO_DATA
    assert values["grouped"] == {}


def test_bare_file_reads_empty_no_ddl(tmp_path):
    """The earliest possible window: `sqlite3.connect()` has created the raw
    file (as `loom.core`'s writable open does, first thing) but `bootstrap()`
    has not run a single `CREATE TABLE` yet."""
    db_path = tmp_path / "bare.sqlite3"
    db_path.write_bytes(b"")  # a 0-byte file is a valid, schema-less sqlite db
    before = _schema_snapshot(db_path)
    storage = PendingStorage(_bundle(db_path))

    _exercise_every_read(storage)

    assert _schema_snapshot(db_path) == before == (frozenset(), 0, ())


def test_partial_bootstrap_no_ddl(tmp_path):
    """One real `bootstrap()` table exists (`observations`, truly empty) but
    `status`/`audit_ledger`/the rest don't yet, and `user_version` is still 0
    — `bootstrap()`'s own order creates every table before it ever sets the
    version (`sqlite_backend.py::bootstrap`). Reads that only need
    `observations` see it (empty, a normal read, not a tolerance path);
    reads that need a table not there yet fall back to the same empty
    default — never "no such table" surfacing as a 500, and never this
    class creating the missing tables itself."""
    db_path = tmp_path / "partial.sqlite3"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(sqlite_backend._OBSERVATIONS_DDL)
    conn.commit()
    conn.close()
    before = _schema_snapshot(db_path)
    assert before == (frozenset({"observations"}), 0, before[2])

    storage = PendingStorage(_bundle(db_path))
    assert storage.last_observation_at() is None  # observations exists, empty -- a real read
    page = storage.query_observations(select=["id"], limit=10)
    assert page.rows == []
    assert storage.list_status() == []  # status does not exist yet -- tolerance path
    assert storage.pending_release() == []  # audit_ledger does not exist yet -- tolerance path

    assert _schema_snapshot(db_path) == before  # unchanged: no DDL, no gc_ columns, no version bump


def test_unopenable_file_raises(tmp_path):
    """Decided: "absent" and "present but
    unopenable" must not read the same. A 0-byte file answers empty (above);
    a file the read-only open genuinely can't open (permissions here —
    corruption would behave the same, `sqlite3` only ever reports
    `OperationalError('unable to open database file')` for both) must not
    be read as "not created yet" forever, which would hide a real
    misconfiguration behind a plausible, empty-looking agent."""
    db_path = tmp_path / "unreadable.sqlite3"
    db_path.write_bytes(b"")
    os.chmod(db_path, 0o000)
    try:
        storage = PendingStorage(_bundle(db_path))
        with pytest.raises(ValueError, match="exists but a read-only open failed"):
            storage.last_observation_at()
    finally:
        os.chmod(db_path, 0o644)


def test_read_connection_opens_once(tmp_path, monkeypatch):
    db_path = tmp_path / "reused.sqlite3"
    SqliteStorageBackend(_bundle(db_path)).close()  # "a cycle has run"

    opens: list[bool] = []
    real_backend = SqliteStorageBackend

    class _SpyBackend(real_backend):
        def __init__(self, bundle, base_dir=None, *, read_only=False, shared_across_threads=False):
            opens.append(read_only)
            super().__init__(
                bundle, base_dir, read_only=read_only, shared_across_threads=shared_across_threads
            )

    monkeypatch.setattr("loom.api.lazy_storage.SqliteStorageBackend", _SpyBackend)
    storage = PendingStorage(_bundle(db_path))

    storage.last_observation_at()
    storage.list_status()
    storage.pending_release()

    assert opens == [True]  # one read-only open total, reused for every read


def test_write_opens_lazily_once(tmp_path, monkeypatch):
    """`write_audit` is the one write this class's caller (`POST
    /proposals/{id}/approve|reject`, via `safety.executor.Executor._write`)
    ever reaches, and only after a read already found a real pending
    proposal — reads alone, however many, must never open writable."""
    db_path = tmp_path / "writes.sqlite3"
    SqliteStorageBackend(_bundle(db_path)).close()

    opens: list[bool] = []
    real_backend = SqliteStorageBackend

    class _SpyBackend(real_backend):
        def __init__(self, bundle, base_dir=None, *, read_only=False, shared_across_threads=False):
            opens.append(read_only)
            super().__init__(
                bundle, base_dir, read_only=read_only, shared_across_threads=shared_across_threads
            )

    monkeypatch.setattr("loom.api.lazy_storage.SqliteStorageBackend", _SpyBackend)
    storage = PendingStorage(_bundle(db_path))

    storage.last_observation_at()
    storage.pending_release()
    assert opens == [True]  # reads alone: read-only only

    from loom.audit.ledger import AuditEntry, CheckpointStage

    entry = AuditEntry(
        proposal_id="p1", cycle_id="c1", checkpoint_stage=CheckpointStage.proposed,
        model_output={"method": "noop", "params": {}, "rationale": "r"},
    )
    storage.write_audit(entry)
    storage.write_audit(entry)

    assert opens == [True, False]  # exactly one writable open, reused for the second write


def test_pending_refuses_serialized_mode(tmp_path, monkeypatch):
    # An embedding host's system SQLite can report
    # `threadsafety == 1` (iOS's Apple-linked libsqlite3). `PendingStorage` is
    # the API's own construction path (`api/__main__.py`) and always asks for
    # `shared_across_threads=True` -- it must still refuse on such a build, and
    # the reason must name serialized mode, exactly as before this issue.
    db_path = tmp_path / "ios-like.sqlite3"
    SqliteStorageBackend(_bundle(db_path)).close()  # "a cycle has run" -- file exists
    monkeypatch.setattr(sqlite3, "threadsafety", 1)

    storage = PendingStorage(_bundle(db_path))
    with pytest.raises(ValueError, match="threadsafety"):
        storage.last_observation_at()


def test_db_path_mirrors_resolver(tmp_path, monkeypatch):
    # `_db_path` mirrors a private storage rule; pinned here so a change to
    # either fails loudly instead of reading a real store as "not created yet".
    from loom.api.lazy_storage import _db_path

    monkeypatch.chdir(tmp_path)
    configured = _bundle(tmp_path / "x.sqlite3")
    default = configured.model_copy(update={"storage": StorageConfig()})
    for bundle in (configured, default):
        for base_dir in (None, tmp_path / "base"):
            assert _db_path(bundle, base_dir) == sqlite_backend._resolve_db_path(bundle, base_dir)


def test_pending_writer_cross_thread(tmp_path):
    # FastAPI runs approve/reject on its threadpool, so the
    # lazily opened writer must be opened in shared mode, or desktop regresses.
    import threading

    db_path = tmp_path / "writer.sqlite3"
    SqliteStorageBackend(_bundle(db_path)).close()  # a cycle has run
    writer = PendingStorage(_bundle(db_path))._open_writer()
    errors: list[BaseException] = []

    def use() -> None:
        try:
            writer.last_observation_at()
        except BaseException as exc:  # noqa: BLE001 -- the test asserts none is raised
            errors.append(exc)

    worker = threading.Thread(target=use)
    worker.start()
    worker.join()
    assert errors == []


def test_token_counts_delegate(tmp_path, monkeypatch):
    db_path = tmp_path / "tokens.sqlite3"
    SqliteStorageBackend(_bundle(db_path)).close()
    counted = TokenCounts(input_tokens=7)
    monkeypatch.setattr(SqliteStorageBackend, "turn_tokens", lambda self, turn_id: counted)
    monkeypatch.setattr(SqliteStorageBackend, "conversation_tokens", lambda self, conv: counted)
    storage = PendingStorage(_bundle(db_path))
    assert storage.turn_tokens("t1") == counted
    assert storage.conversation_tokens("c1") == counted


# --- a store behind `_STORE_VERSION` is not ready, never a crash (ADR 0005 §10) ----------

_TS = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _envelope(id: str, **kwargs) -> Envelope:
    return Envelope(id=id, source="s", type="x", timestamp=_TS, ingested_at=_TS, fields={"a": 1}, **kwargs)


def _v5_store(db_path: Path) -> None:
    """A populated store as version 5 left it: one row, and `observations` without
    the `extracted`/`unextracted` columns version 6 added."""
    storage = SqliteStorageBackend(_bundle(db_path))
    storage.write_envelope(_envelope("o1"), OnConflict.update)
    storage.close()
    conn = sqlite3.connect(str(db_path))
    conn.execute("ALTER TABLE observations DROP COLUMN extracted")
    conn.execute("ALTER TABLE observations DROP COLUMN unextracted")
    conn.execute("PRAGMA user_version = 5")
    conn.commit()
    conn.close()


def test_store_behind_version_reads_empty(tmp_path):
    """SQLite reads a double-quoted unknown column as a string literal, so
    against an unmigrated store the default projection did not raise "no such
    column" but `IndexError: No item with that key`. The API never migrates (a
    read-only open runs no DDL), so a store behind `_STORE_VERSION` is "not
    ready", the same as a missing one -- and ready the moment a writer
    bootstraps it, on the very same instance."""
    db_path = tmp_path / "behind.sqlite3"
    _v5_store(db_path)
    before = _schema_snapshot(db_path)
    assert before[1] == 5
    storage = PendingStorage(_bundle(db_path))

    page = storage.query_observations(select=list(DEFAULT_SELECT), limit=10)
    assert page.rows == [] and page.last_cursor is None
    assert storage.get_envelope("s", "o1") is None
    assert storage.last_observation_at() is None
    assert storage.list_status() == []
    reason = storage.not_ready_reason()
    assert "version 5" in reason and f"needs {sqlite_backend._STORE_VERSION}" in reason
    assert _schema_snapshot(db_path) == before  # the API ran no DDL, no migration

    SqliteStorageBackend(_bundle(db_path)).close()  # a cycle opens the store: bootstraps and migrates it

    assert storage.not_ready_reason() is None
    page = storage.query_observations(select=list(DEFAULT_SELECT), limit=10)
    assert [r["id"] for r in page.rows] == ["o1"]
    assert page.rows[0]["extracted"] == {} and page.rows[0]["unextracted"] == {}
    assert storage.get_envelope("s", "o1") is not None


def test_v6_store_skips_not_ready(tmp_path):
    """Version 7 adds the `cycle_skips` table. A store still at 6 has no
    such table, and the API's read-only open can never create one, so it must
    read as behind (not ready, with the reason) -- never as a ready store whose
    skips are merely empty. Fails if `_STORE_VERSION` is not bumped for the
    table: the store would be reported ready."""
    db_path = tmp_path / "v6.sqlite3"
    SqliteStorageBackend(_bundle(db_path)).close()
    conn = sqlite3.connect(str(db_path))
    conn.execute("DROP TABLE cycle_skips")
    conn.execute("PRAGMA user_version = 6")
    conn.commit()
    conn.close()
    before = _schema_snapshot(db_path)
    storage = PendingStorage(_bundle(db_path))

    assert storage.query_skips("cycle-1") == []
    reason = storage.not_ready_reason()
    assert reason is not None and "version 6" in reason
    assert _schema_snapshot(db_path) == before  # the API ran no DDL

    SqliteStorageBackend(_bundle(db_path)).close()  # a cycle opens the store: migrates it
    assert storage.not_ready_reason() is None
    assert storage.query_skips("cycle-1") == []


def test_skips_forwarded_with_record(tmp_path):
    # `PendingStorage` is a `StorageBackend`: its `write_cycle_record` must hand
    # `skips` on, or a host writing through it would lose them silently. Fails
    # if the forwarding drops `skips`.
    db_path = tmp_path / "forward.sqlite3"
    bundle = _bundle(db_path)
    SqliteStorageBackend(bundle).close()  # the store exists, so a write is usable
    storage = PendingStorage(bundle)
    skips = [SkipRecord(adapter="anki", stream="leeches", count=2, first_record_id="r1")]

    storage.write_cycle_record(
        bundle, cycle_id="cycle-1", started_at=_TS, ended_at=_TS,
        measures={}, objective_status={}, definition={}, skips=skips,
    )

    assert storage.query_skips("cycle-1") == skips


def test_rolled_up_lookup_forwarded(tmp_path):
    # The lookup is a read: it answers from the read-only connection, never
    # opens the writer, and says False before any store exists. Fails if the
    # forwarding is dropped.
    db_path = tmp_path / "tombstone.sqlite3"
    bundle = _bundle(db_path)
    absent = PendingStorage(_bundle(tmp_path / "none.sqlite3"))
    assert absent.is_rolled_up("s", "o1") is False
    store = SqliteStorageBackend(bundle)
    store.write_envelope(_envelope("o1"), OnConflict.update)
    store.compact({}, _TS + timedelta(days=1))
    store.close()
    storage = PendingStorage(bundle)

    assert storage.is_rolled_up("s", "o1") is True
    assert storage.is_rolled_up("s", "o2") is False
    assert storage._writer is None
    storage.close()


def test_write_behind_version_refused(tmp_path):
    db_path = tmp_path / "behind-write.sqlite3"
    _v5_store(db_path)
    before = _schema_snapshot(db_path)
    storage = PendingStorage(_bundle(db_path))

    from loom.audit.ledger import AuditEntry, CheckpointStage

    entry = AuditEntry(
        proposal_id="p1", cycle_id="c1", checkpoint_stage=CheckpointStage.proposed,
        model_output={"method": "noop", "params": {}, "rationale": "r"},
    )
    with pytest.raises(RuntimeError, match="version 5"):
        storage.write_audit(entry)
    assert _schema_snapshot(db_path) == before  # and the refused write never opened writable to migrate


def test_health_stream_behind_version(tmp_path):
    db_path = tmp_path / "behind-api.sqlite3"
    _v5_store(db_path)
    storage = PendingStorage(_bundle(db_path))
    health = SignedInClient(signed_app(_bundle(db_path), storage), base_url="http://127.0.0.1")
    check, headers = signin(_bundle(db_path))
    stream_app = FastAPI()
    stream_app.include_router(build_stream_router(storage, check, poll_interval=0.02))
    stream = SignedInClient(stream_app, base_url="http://127.0.0.1", headers=headers)

    body = health.get("/health").json()
    assert body["status"] == "ok" and "version 5" in body["storage"]
    with stream.websocket_connect("/stream"):
        pass  # connecting bootstraps the cursor with the default projection: no IndexError

    writer = SqliteStorageBackend(_bundle(db_path))  # a cycle migrates the store ...
    assert health.get("/health").json() == {"status": "ok"}  # ... and the reason goes away
    with stream.websocket_connect("/stream") as ws:
        writer.write_envelope(
            _envelope("o2", extracted={"a": "snippet"}, unextracted={"b": "no model"}), OnConflict.update
        )
        event = ws.receive_json()
    writer.close()
    assert event["kind"] == "observation" and event["data"]["id"] == "o2"
    assert event["data"]["extracted"] == {"a": "snippet"}
    assert event["data"]["unextracted"] == {"b": "no model"}


def test_reader_one_thread_at_a_time(tmp_path):
    import threading

    db_path = tmp_path / "threads-api.sqlite3"
    SqliteStorageBackend(_bundle(db_path)).close()
    storage = PendingStorage(_bundle(db_path))
    threads, rounds = 16, 50
    barrier = threading.Barrier(threads)
    errors: list[BaseException] = []

    def hammer() -> None:
        barrier.wait()
        try:
            for _ in range(rounds):
                storage.latest_audit_id()
                storage.pending_release()
                assert storage.conversation_exists("c1") is False
                storage.not_ready_reason()
                assert storage.unusable_reason() is None
                assert storage._require() is not None  # `_ready` outside `_read`'s own lock
        except BaseException as exc:  # noqa: BLE001 -- the test reports whatever a thread hit
            errors.append(exc)

    workers = [threading.Thread(target=hammer) for _ in range(threads)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    storage.close()
    assert errors == []

"""The two tables this goal adds to a parent's store: `child_lineage` (who it spawned and how
each ended) and `objective_state` (a terminal objective's pins), plus the audit archive a reaped
child leaves and the folder the children live under. Real SQLite files throughout; a second
connection plays "another process" wherever atomicity is the claim.
"""

from __future__ import annotations

import gzip
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from loom.api.lazy_storage import PendingStorage
from loom.audit import AuditEntry, CheckpointStage, LedgerOutcome
from loom.audit.ledger import row_to_entry, write_cold_file
from loom.storage import (
    ChildExit, LineageRecord, ObjectiveLifecycle, ObjectiveStatus, SqliteStorageBackend, StatusRecord,
    TerminalState, archive_audit, children_dir, sqlite_backend,
)

from .support import make_bundle
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

T0 = datetime(2026, 3, 1, 9, 0, tzinfo=timezone.utc)


def _row(instance: str = "i1", **over) -> LineageRecord:
    fields = dict(
        alias="worker", instance=instance, bundle="worker.json", revision="r-own", composed_revision="r-composed",
        handle='{"pid": 1}', api="http://127.0.0.1:1", store="/tmp/x", depth_remaining=0, spawned_at=T0,
    )
    return LineageRecord(**{**fields, **over})


@pytest.fixture
def store(tmp_path):
    opened = []

    def open_(**kw) -> SqliteStorageBackend:
        opened.append(SqliteStorageBackend(make_bundle("lineage"), base_dir=tmp_path, **kw))
        return opened[-1]

    yield open_
    for s in opened:
        s.close()


def test_lineage_round_trips_and_closes_once(store):
    s = store()
    first = s.record_spawn(_row("i1"))
    s.record_spawn(_row("i2", alias="other"))

    assert first.id is not None and s.get_lineage("i1") == first
    assert [r.instance for r in s.query_lineage(open_only=True)] == ["i1", "i2"]

    s.close_lineage("i1", reaped_at=T0 + timedelta(hours=1), exit_state=ChildExit.ttl, archive="/tmp/a")
    closed = s.get_lineage("i1")
    assert closed.exit_state is ChildExit.ttl and closed.archive == "/tmp/a" and closed.reaped_at == T0 + timedelta(hours=1)
    assert [r.instance for r in s.query_lineage(open_only=True)] == ["i2"]
    assert [r.instance for r in s.query_lineage()] == ["i1", "i2"]
    with pytest.raises(ValueError, match="no open lineage row"):
        s.close_lineage("i1", reaped_at=T0, exit_state=ChildExit.stopped)  # a row closes once
    with pytest.raises(ValueError, match="no open lineage row"):
        s.close_lineage("never", reaped_at=T0, exit_state=ChildExit.stopped)


def test_an_open_rows_endpoint_updates(store, tmp_path):
    s = store()
    s.record_spawn(_row("i1", handle='{"lock": "/x/child.lock"}', api=None))  # written before the child exists

    s.update_lineage_endpoint("i1", handle='{"pid": 7, "lock": "/x/child.lock"}', api="http://127.0.0.1:9")

    row = s.get_lineage("i1")
    assert (row.handle, row.api) == ('{"pid": 7, "lock": "/x/child.lock"}', "http://127.0.0.1:9")
    assert (row.alias, row.store, row.spawned_at) == ("worker", "/tmp/x", T0)  # and nothing else about it moved
    s.close_lineage("i1", reaped_at=T0, exit_state=ChildExit.stopped)
    with pytest.raises(ValueError, match="no open lineage row"):
        s.update_lineage_endpoint("i1", handle="late", api=None)  # a closed row keeps what it ended with
    with pytest.raises(ValueError, match="no open lineage row"):
        s.update_lineage_endpoint("never", handle="x", api=None)
    assert s.get_lineage("i1").handle == '{"pid": 7, "lock": "/x/child.lock"}'
    pending = PendingStorage(make_bundle("lineage"), tmp_path)
    s.record_spawn(_row("i2"))
    pending.update_lineage_endpoint("i2", handle="h2", api="http://127.0.0.1:2")  # a served parent writes through its handle
    assert s.get_lineage("i2").handle == "h2"
    pending.close()


def test_an_instance_has_one_row(store):
    s = store()
    s.record_spawn(_row("i1"))
    with pytest.raises(ValueError, match="already has a lineage row"):
        s.record_spawn(_row("i1", alias="other"))
    s.record_spawn(_row("i2"))  # the failed insert left no transaction holding the store


def test_a_row_closes_whole(store):
    with pytest.raises(ValidationError):
        _row(reaped_at=T0)
    with pytest.raises(ValidationError):
        _row(exit_state=ChildExit.ttl)
    s = store()
    s.record_spawn(_row("i1"))
    with pytest.raises(sqlite3.IntegrityError):  # the table refuses it too, not only the model
        s._conn.execute("UPDATE child_lineage SET reaped_at = ? WHERE instance = 'i1'", (T0.isoformat(),))
    with pytest.raises(sqlite3.IntegrityError):
        s._conn.execute("UPDATE child_lineage SET exit_state = 'vanished', reaped_at = ? WHERE instance = 'i1'", (T0.isoformat(),))


def test_lineage_outlives_its_writer(store):
    writer = store()
    writer.record_spawn(_row("i1"))
    restarted = store()  # a parent restarted after a crash opens the same file
    assert [r.instance for r in restarted.query_lineage(open_only=True)] == ["i1"]


def test_a_pending_handle_delegates_lineage(tmp_path, store):
    pending = PendingStorage(make_bundle("lineage"), tmp_path)
    assert pending.query_lineage() == [] and pending.get_lineage("i1") is None  # no store yet: reads are empty
    with pytest.raises(RuntimeError, match="no usable storage"):
        pending.record_spawn(_row("i1"))  # and it never creates one

    real = store()  # `python -m loom.core` made the store
    spawned = pending.record_spawn(_row("i1"))
    assert real.get_lineage("i1") == spawned and pending.get_lineage("i1") == spawned
    assert [r.instance for r in pending.query_lineage(open_only=True)] == ["i1"]
    pending.close_lineage("i1", reaped_at=T0, exit_state=ChildExit.stopped)
    assert real.get_lineage("i1").exit_state is ChildExit.stopped and pending.query_lineage(open_only=True) == []
    pending.close()


def test_a_v8_store_gains_the_tables(tmp_path, monkeypatch):
    first = SqliteStorageBackend(make_bundle("lineage"), base_dir=tmp_path)
    first.write_status(StatusRecord(objective="o", status=ObjectiveStatus.passed, evaluated_at=T0))
    first.close()
    conn = sqlite3.connect(tmp_path / "lineage.sqlite3")
    conn.execute("DROP TABLE objective_state")
    conn.execute("DROP TABLE child_lineage")
    conn.execute("PRAGMA user_version = 8")
    conn.commit()
    conn.close()

    def _boom(self, table, column, sql_type):
        if column in (
            "gen_ai.conversation.id", "changed_at", "changed_cycle",
            "unextracted_reason", "error_kind", "error_type", "summary",
            "gen_ai.usage.cache_read.input_tokens", "gen_ai.usage.cache_creation.input_tokens",
            "gen_ai.usage.reasoning.output_tokens",
        ) or table == "conversations" or (table, column) in (("notifications", "suppressed"), ("turns", "choice")):
            return  # v10's, v11's, v12's, v16's, v17's, v19's and v20's own steps: a store made from today's schema already has the column
        raise AssertionError(f"ALTER TABLE {table}.{column}: the new tables need none")

    monkeypatch.setattr(SqliteStorageBackend, "_add_column_if_absent", _boom)
    migrated = SqliteStorageBackend(make_bundle("lineage"), base_dir=tmp_path)

    assert sqlite_backend._STORE_VERSION >= 9
    assert migrated._conn.execute("PRAGMA user_version").fetchone()[0] == sqlite_backend._STORE_VERSION
    assert migrated.get_status("o").terminal is None  # the row from before survives, read through the join
    assert migrated.query_lineage() == []
    migrated.close()


def _terminal(**over) -> TerminalState:
    return TerminalState(
        **{"condition": "m.a == 0", "deadline_at": T0 + timedelta(days=1), "streak_since": T0, "streak_count": 3,
           "resolved_revision": "r1", **over}
    )


def test_pins_round_trip_and_clear(store):
    s = store()
    s.write_status(StatusRecord(
        objective="o", status=ObjectiveStatus.passed, lifecycle=ObjectiveLifecycle.met, evaluated_at=T0,
        activated_at=T0, terminal=_terminal(),
    ), cycle_id="c1")

    assert s.get_status("o").terminal == _terminal()
    assert s.list_status()[0].terminal == _terminal()
    assert s.query_status_history("o")[0].terminal is None  # the history carries lifecycle, not pins

    s.write_status(StatusRecord(objective="o", status=ObjectiveStatus.passed, evaluated_at=T0), cycle_id="c2")
    assert s.get_status("o").terminal is None  # no longer terminal: its pins are forgotten


def test_status_and_pins_commit_as_one(store, tmp_path):
    s = store()
    s._conn.execute(
        "CREATE TRIGGER no_pins BEFORE INSERT ON objective_state BEGIN SELECT RAISE(ABORT, 'no pins'); END"
    )
    record = StatusRecord(
        objective="o", status=ObjectiveStatus.passed, lifecycle=ObjectiveLifecycle.met, evaluated_at=T0,
        terminal=_terminal(),
    )

    with pytest.raises(sqlite3.IntegrityError, match="no pins"):
        s.write_status(record, cycle_id="c1")

    other = SqliteStorageBackend(make_bundle("lineage"), base_dir=tmp_path, read_only=True)  # another process
    assert other.get_status("o") is None and other.query_status_history("o") == []
    assert s.get_status("o") is None and s.query_status_history("o") == []  # and none half-written here
    other.close()


def _audit(s: SqliteStorageBackend) -> None:
    s.write_audit(AuditEntry(proposal_id="p1", checkpoint_stage=CheckpointStage.proposed, timestamp=T0))
    s.write_audit(AuditEntry(proposal_id="p1", checkpoint_stage=CheckpointStage.validated, outcome=LedgerOutcome.pending))
    s.write_audit(AuditEntry(proposal_id="p2", checkpoint_stage=CheckpointStage.executed, outcome=LedgerOutcome.success))


def _lines(path) -> list[dict]:
    with gzip.open(path, "rt") as handle:
        return [json.loads(line) for line in handle]


def test_the_archive_keeps_every_row(store, tmp_path):
    s = store()
    _audit(s)  # p1 is parked at the gate: unsettled, and kept all the same
    ledger_id = s.write_audit(AuditEntry(proposal_id="p3", checkpoint_stage=CheckpointStage.inferred))
    s.write_transcript(ledger_id, [{"role": "user", "content": "hi"}], "hello")
    before = s._conn.execute("SELECT COUNT(*) FROM audit_ledger").fetchone()[0]

    written = archive_audit(s.path, tmp_path / "archive", "worker.i1")

    assert [p.name for p in written] == ["worker.i1.audit-archive.jsonl.gz", "worker.i1.transcripts-archive.jsonl.gz"]
    rows = _lines(written[0])
    assert len(rows) == before == 4
    assert [r["proposal_id"] for r in rows] == ["p1", "p1", "p2", "p3"]
    assert _lines(written[1])[0]["answer"] == "hello"
    assert s._conn.execute("SELECT COUNT(*) FROM audit_ledger").fetchone()[0] == before  # nothing was moved out


def test_an_archive_line_reads_back(store, tmp_path):
    s = store()
    s.write_audit(AuditEntry(
        proposal_id="p1", checkpoint_stage=CheckpointStage.executed, outcome=LedgerOutcome.success, timestamp=T0,
        cycle_id="c1", context_ref="ctx", model_output={"method": "m", "params": {"a": [1, 2]}},
        validation_result={"ok": True}, token_usage={"prompt_tokens": 7}, gen_ai_request_model="m1",
        gen_ai_response_model="m2", gen_ai_usage_input_tokens=7, gen_ai_usage_output_tokens=3,
        gen_ai_provider_name="local", gen_ai_client_operation_duration=1.5,
    ))
    s.write_audit(AuditEntry(proposal_id="p2", checkpoint_stage=CheckpointStage.proposed, timestamp=T0))

    [archive] = archive_audit(s.path, tmp_path / "archive", "worker.i1")

    # The cold file is the ledger's own format: its reader takes a parsed line as it takes a row.
    assert [row_to_entry(line) for line in _lines(archive)] == s.query_audit()


def test_a_cold_file_is_whole_or_absent(tmp_path):
    dest = write_cold_file([{"id": 1, "x": "a"}, {"id": 2, "x": "b"}], tmp_path / "rows.jsonl.gz")

    assert dest == tmp_path / "rows.jsonl.gz" and _lines(dest) == [{"id": 1, "x": "a"}, {"id": 2, "x": "b"}]
    assert [p.name for p in tmp_path.iterdir()] == ["rows.jsonl.gz"]  # no half-written sibling is left behind
    with pytest.raises(OSError):
        write_cold_file([{"id": 1}], tmp_path / "no-such-folder" / "rows.jsonl.gz")


def test_no_transcripts_no_second_file(store, tmp_path):
    s = store()
    written = archive_audit(s.path, tmp_path / "archive", "w.i")
    assert [p.name for p in written] == ["w.i.audit-archive.jsonl.gz"] and _lines(written[0]) == []


def test_children_live_beside_the_store(tmp_path):
    bundle = make_bundle("boss")
    assert children_dir(bundle, tmp_path) == tmp_path / "children" / "boss"
    with_path = make_bundle("boss", storage={"options": {"path": str(tmp_path / "elsewhere" / "b.sqlite3")}})
    assert children_dir(with_path) == tmp_path / "elsewhere" / "children" / "boss"

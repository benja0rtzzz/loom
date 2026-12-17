"""The chat kind's store side (`core.chat`): a conversation's channel and customer, who holds it
(agent, waiting, operator) moved by compare-and-set, close, idle and erasure of its text. Each method is
one bounded query. The migration from a version-15 file keeps every turn and widens `turns.role`."""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import pytest

from loom.audit import AuditEntry, CheckpointStage, LedgerOutcome
from loom.storage import SessionOwner, SqliteStorageBackend
from loom.storage import sqlite_backend

from .support import make_bundle
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_T0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)


def _bundle(db_path):
    return make_bundle("conversation-state-test", storage={"options": {"path": str(db_path)}})


def _store(tmp_path, name="s.sqlite3"):
    return SqliteStorageBackend(_bundle(tmp_path / name), shared_across_threads=True)


def _open(storage, cid, *, channel="web", customer="cust-1", at=_T0):
    storage.open_conversation(cid, opened_at=at, opened_by=customer, channel=channel, customer=customer)


def test_part_one_conversation_is_agents(tmp_path):
    storage = _store(tmp_path)
    storage.open_conversation("c0", opened_at=_T0, opened_by="caller")
    state = storage.conversation_state("c0")
    assert (state.state, state.operator, state.closed_at, state.deleted_at) == ("agent", None, None, None)
    assert storage.conversation_state("nope") is None


def test_find_open_is_newest_not_ended(tmp_path):
    storage = _store(tmp_path)
    assert storage.find_open_conversation("web", "cust-1") is None
    _open(storage, "old", at=_T0)
    _open(storage, "new", at=_T0 + timedelta(hours=1))
    _open(storage, "other-customer", customer="cust-2", at=_T0 + timedelta(hours=2))
    _open(storage, "other-channel", channel="sms", at=_T0 + timedelta(hours=3))
    assert storage.find_open_conversation("web", "cust-1") == "new"
    storage.close_conversation("new", _T0 + timedelta(hours=4))
    assert storage.find_open_conversation("web", "cust-1") == "old"
    storage.delete_conversation_text("old", _T0 + timedelta(hours=5))
    assert storage.find_open_conversation("web", "cust-1") is None


def test_close_keeps_first_time(tmp_path):
    storage = _store(tmp_path)
    _open(storage, "c1")
    storage.close_conversation("c1", _T0 + timedelta(hours=1))
    storage.close_conversation("c1", _T0 + timedelta(hours=2))
    assert storage.conversation_state("c1").closed_at == _T0 + timedelta(hours=1)
    with pytest.raises(ValueError, match="not open"):
        storage.close_conversation("ghost", _T0)


def test_compare_and_set_refuses_stale(tmp_path):
    storage = _store(tmp_path)
    _open(storage, "c1")
    assert storage.set_conversation_state("c1", expect="agent", state="operator", operator="op-1") is True
    assert storage.set_conversation_state("c1", expect="agent", state="operator", operator="op-2") is False
    held = storage.conversation_state("c1")
    assert (held.state, held.operator) == ("operator", "op-1")
    assert storage.set_conversation_state("c1", expect="operator", state="agent", operator=None) is True
    assert storage.conversation_state("c1").operator is None
    assert storage.set_conversation_state("ghost", expect="agent", state="waiting", operator=None) is False
    with pytest.raises(ValueError, match="unknown conversation state"):
        storage.set_conversation_state("c1", expect="agent", state="bogus", operator=None)


def test_two_operators_one_wins(tmp_path):
    first = _store(tmp_path)
    _open(first, "c1")
    second = _store(tmp_path)
    barrier = threading.Barrier(2)
    results: dict[str, bool] = {}

    def take(storage, who):
        barrier.wait()
        results[who] = storage.set_conversation_state("c1", expect="agent", state="operator", operator=who)

    threads = [threading.Thread(target=take, args=(s, who)) for s, who in ((first, "op-a"), (second, "op-b"))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results.values()) == [False, True]
    winner = next(who for who, applied in results.items() if applied)
    assert first.conversation_state("c1").operator == winner


def test_operator_turn_sets_last_turn_at(tmp_path):
    storage = _store(tmp_path)
    _open(storage, "c1")
    storage.append_turn("c1", turn_id="t1", role="customer", text="hi", ts=_T0 + timedelta(minutes=1))
    storage.append_turn("c1", turn_id="t2", role="operator", text="I have this", ts=_T0 + timedelta(minutes=5))
    assert [t.role for t in storage.read_turns("c1")] == ["customer", "operator"]
    row = storage._conn.execute("SELECT last_turn_at FROM conversations WHERE id = 'c1'").fetchone()
    assert row[0] == "2026-12-01T09:05:00Z" or row[0].startswith("2026-12-01T09:05:00")


def test_count_customer_turns_since(tmp_path):
    storage = _store(tmp_path)
    _open(storage, "a1", at=_T0)
    _open(storage, "a2", at=_T0 + timedelta(hours=1))
    _open(storage, "b1", customer="cust-2")
    _open(storage, "s1", channel="sms")
    for cid, role, minute in [
        ("a1", "customer", 0), ("a1", "agent", 1), ("a1", "customer", 2),
        ("a2", "customer", 61), ("a2", "operator", 62), ("b1", "customer", 3), ("s1", "customer", 4),
    ]:
        storage.append_turn(cid, turn_id=f"{cid}-{minute}", role=role, text="x", ts=_T0 + timedelta(minutes=minute))
    assert storage.count_customer_turns("web", "cust-1", _T0) == 3
    assert storage.count_customer_turns("web", "cust-1", _T0 + timedelta(minutes=2)) == 2
    assert storage.count_customer_turns("web", "cust-1", _T0 + timedelta(hours=3)) == 0
    assert storage.count_customer_turns("web", "nobody", _T0) == 0


def test_idle_conversations_are_stale_open(tmp_path):
    storage = _store(tmp_path)
    _open(storage, "stale", at=_T0)
    _open(storage, "fresh", at=_T0)
    _open(storage, "closed", at=_T0)
    _open(storage, "silent", at=_T0 - timedelta(days=2))
    storage.append_turn("stale", turn_id="s", role="customer", text="x", ts=_T0 + timedelta(minutes=1))
    storage.append_turn("fresh", turn_id="f", role="customer", text="x", ts=_T0 + timedelta(hours=5))
    storage.append_turn("closed", turn_id="c", role="customer", text="x", ts=_T0 + timedelta(minutes=1))
    storage.close_conversation("closed", _T0 + timedelta(minutes=2))
    cutoff = _T0 + timedelta(hours=1)
    assert storage.idle_conversations(cutoff) == ["silent", "stale"]
    assert storage.idle_conversations(cutoff, limit=1) == ["silent"]


def test_closed_conversations_are_stale(tmp_path):
    storage = _store(tmp_path)
    for name in ("old", "new", "open", "gone", "silent"):
        _open(storage, name, at=_T0 - timedelta(days=2) if name == "silent" else _T0)
    for name, minutes in (("old", 1), ("new", 300), ("open", 1), ("gone", 1)):
        storage.append_turn(name, turn_id=name, role="customer", text="x", ts=_T0 + timedelta(minutes=minutes))
    for name in ("old", "new", "gone", "silent"):
        storage.close_conversation(name, _T0 + timedelta(minutes=400))
    storage.delete_conversation_text("gone", _T0 + timedelta(minutes=401))
    cutoff = _T0 + timedelta(hours=1)
    assert storage.closed_conversations(cutoff) == ["silent", "old"]
    assert storage.closed_conversations(cutoff, limit=1) == ["silent"]


def _call_row(conversation_id):
    return AuditEntry(
        proposal_id=f"call-{conversation_id}", checkpoint_stage=CheckpointStage.inferred,
        outcome=LedgerOutcome.success, gen_ai_conversation_id="sess-1",
    )


def test_delete_text_keeps_audit_rows(tmp_path):
    storage = _store(tmp_path)
    _open(storage, "gone")
    _open(storage, "kept")
    for cid in ("gone", "kept"):
        storage.append_turn(cid, turn_id=f"{cid}-1", role="customer", text="secret", ts=_T0)
        storage.write_model_call(_call_row(cid), prompt=[], answer="a", conversation=SessionOwner(cid, "rev-1"))
    assert storage.conversation_session("gone") is not None
    audit_before = storage.query_audit(proposal_id="call-gone")
    assert len(audit_before) == 1

    storage.delete_conversation_text("gone", _T0 + timedelta(days=1))

    assert storage.read_turns("gone") == []
    assert storage.conversation_session("gone") is None
    assert storage._conn.execute("SELECT COUNT(*) FROM turn_journal WHERE conversation_id = 'gone'").fetchone()[0] == 0
    assert storage.conversation_state("gone").deleted_at == _T0 + timedelta(days=1)
    assert storage.query_audit(proposal_id="call-gone") == audit_before
    assert [t.text for t in storage.read_turns("kept")] == ["secret"]
    assert storage.conversation_session("kept") is not None
    with pytest.raises(ValueError, match="not open"):
        storage.delete_conversation_text("ghost", _T0)


def test_no_new_query_scans_a_table(tmp_path):
    """The two lookups made per message (the open conversation, the customer's turn count) are a SEARCH on an index."""
    storage = _store(tmp_path)
    queries = {
        "find": ("SELECT id FROM conversations WHERE channel = ? AND customer = ? AND closed_at IS NULL "
                 "AND deleted_at IS NULL ORDER BY opened_at DESC, rowid DESC LIMIT 1", ("web", "c")),
        "count": ("SELECT COUNT(*) FROM conversations c JOIN turns t ON t.conversation_id = c.id "
                  "WHERE c.channel = ? AND c.customer = ? AND t.role = 'customer' AND t.ts >= ?", ("web", "c", "x")),
    }
    for name, (sql, params) in queries.items():
        plan = " ".join(r[3] for r in storage._conn.execute(f"EXPLAIN QUERY PLAN {sql}", params))
        assert "SCAN conversations" not in plan, (name, plan)


_V15_CONVERSATIONS = (
    "CREATE TABLE conversations (id TEXT PRIMARY KEY, opened_at TEXT NOT NULL, opened_by TEXT NOT NULL)"
)
_V15_TURNS = (
    "CREATE TABLE turns (conversation_id TEXT NOT NULL REFERENCES conversations(id), "
    "seq INTEGER NOT NULL CHECK (seq >= 1), turn_id TEXT NOT NULL, "
    "role TEXT NOT NULL CHECK (role IN ('customer', 'agent', 'event')), text TEXT NOT NULL, "
    "output TEXT, actions TEXT, error TEXT, ts TEXT NOT NULL, PRIMARY KEY (conversation_id, seq)) WITHOUT ROWID"
)


def _version_15_store(tmp_path):
    db_path = tmp_path / "v15.sqlite3"
    SqliteStorageBackend(_bundle(db_path)).close()
    conn = sqlite3.connect(str(db_path))
    for table in ("turns", "conversations"):
        conn.execute(f"DROP TABLE {table}")
    conn.execute(_V15_CONVERSATIONS)
    conn.execute(_V15_TURNS)
    conn.execute("INSERT INTO conversations VALUES ('old', '2026-11-30T10:00:00Z', 'cust-1')")
    for seq, role in enumerate(["customer", "agent", "event"], start=1):
        conn.execute(
            "INSERT INTO turns VALUES ('old', ?, ?, ?, ?, '{\"k\": 1}', NULL, NULL, '2026-11-30T10:00:00Z')",
            (seq, f"t{seq}", role, f"said {seq}"),
        )
    conn.execute("PRAGMA user_version = 15")
    conn.commit()
    conn.close()
    return db_path


def test_version_15_migration_keeps_turns(tmp_path):
    db_path = _version_15_store(tmp_path)
    # the nine columns a version-15 store has: `choice` (version 20) is a new column, NULL on these rows
    columns = "conversation_id, seq, turn_id, role, text, output, actions, error, ts"
    before = sqlite3.connect(str(db_path)).execute(f"SELECT {columns} FROM turns ORDER BY seq").fetchall()

    storage = SqliteStorageBackend(_bundle(db_path))
    assert [tuple(r) for r in storage._conn.execute(f"SELECT {columns} FROM turns ORDER BY seq")] == before
    assert storage.conversation_state("old").state == "agent"
    assert storage.append_turn("old", turn_id="t4", role="operator", text="taking over", ts=_T0) == 4
    storage.open_conversation("new", opened_at=_T0, opened_by="c", channel="web", customer="cust-9")
    assert storage.find_open_conversation("web", "cust-9") == "new"
    assert storage._conn.execute("PRAGMA user_version").fetchone()[0] == sqlite_backend._STORE_VERSION == 20
    assert storage._conn.execute("SELECT name FROM sqlite_master WHERE name = 'turns_v16'").fetchone() is None
    pk = [r[1] for r in storage._conn.execute("PRAGMA table_info(turns)") if r[5]]
    assert pk == ["conversation_id", "seq"]
    storage.close()
    SqliteStorageBackend(_bundle(db_path)).close()  # a second open migrates nothing


def test_v15_migration_backfills_last_turn(tmp_path):
    db_path = _version_15_store(tmp_path)
    conn = sqlite3.connect(str(db_path))
    conn.execute("INSERT INTO conversations VALUES ('empty', '2026-11-30T09:00:00Z', 'cust-2')")
    conn.execute("UPDATE turns SET ts = '2026-11-30T11:30:00Z' WHERE seq = 3")
    conn.commit()
    conn.close()

    storage = SqliteStorageBackend(_bundle(db_path))
    rows = dict(storage._conn.execute("SELECT id, last_turn_at FROM conversations"))

    assert rows == {"old": "2026-11-30T11:30:00Z", "empty": None}
    assert storage.idle_conversations(datetime(2026, 11, 30, 11, 0, tzinfo=timezone.utc), limit=10) == ["empty"]


def test_failed_rebuild_leaves_old_store(tmp_path, monkeypatch):
    db_path = _version_15_store(tmp_path)

    def boom(self):
        self._conn.execute("DROP TABLE turns")
        raise RuntimeError("disk full")

    monkeypatch.setattr(SqliteStorageBackend, "_rebuild_turns_for_operator", boom)
    with pytest.raises(RuntimeError, match="disk full"):
        SqliteStorageBackend(_bundle(db_path))
    monkeypatch.undo()
    conn = sqlite3.connect(str(db_path))
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 15
    assert conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0] == 3
    conn.close()


def test_delete_text_removes_transcripts(tmp_path):
    storage = _store(tmp_path)
    _open(storage, "gone")
    _open(storage, "kept")
    ids = {}
    for cid in ("gone", "kept"):
        storage.append_turn(cid, turn_id=f"turn-{cid}", role="customer", text="secret", ts=_T0)
        entry = _call_row(cid).model_copy(update={"cycle_id": f"turn-{cid}"})
        ids[cid] = storage.write_model_call(entry, prompt=[{"role": "user", "content": "secret"}], answer="a")
    storage.delete_conversation_text("gone", _T0 + timedelta(days=1))
    assert storage.get_transcript(ids["gone"]) is None
    assert storage.get_transcript(ids["kept"]) is not None
    assert len(storage.query_audit(proposal_id="call-gone")) == 1


def test_stale_handback_does_not_apply(tmp_path):
    storage = _store(tmp_path)
    _open(storage, "c1")
    assert storage.set_conversation_state("c1", expect="agent", state="operator", operator="op-a") is True
    # op-a hands back, op-c takes over before op-a's own move is applied
    assert storage.set_conversation_state("c1", expect="operator", state="agent", operator=None) is True
    assert storage.set_conversation_state("c1", expect="agent", state="operator", operator="op-c") is True

    stale = storage.set_conversation_state(
        "c1", expect="operator", state="agent", operator=None, expect_operator="op-a",
    )
    holder = storage.set_conversation_state(
        "c1", expect="operator", state="agent", operator=None, expect_operator="op-c",
    )

    assert stale is False and holder is True
    assert storage.conversation_state("c1").state == "agent"

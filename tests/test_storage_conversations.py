"""`conversations` and `turns` (`core.chat`): append-only rows, `seq` counting from 1 per conversation and
assigned in the append's own transaction, a turn's output and proposals read back as written, and a store
from before version 13 gains both tables on open. The turn itself is `tests/test_chat_turns.py`."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

import pytest

from loom.storage import SqliteStorageBackend
from loom.storage import sqlite_backend

from .support import make_bundle
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_T0 = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)


def _bundle(db_path):
    return make_bundle("conversations-store-test", storage={"options": {"path": str(db_path)}})


def _open(tmp_path):
    storage = SqliteStorageBackend(_bundle(tmp_path / "s.sqlite3"))
    storage.open_conversation("conv-a", opened_at=_T0, opened_by="customer-1")
    return storage


def test_turns_read_back_in_seq_order(tmp_path):
    storage = _open(tmp_path)
    for i, role in enumerate(["customer", "agent", "customer"], start=1):
        seq = storage.append_turn("conv-a", turn_id=f"t{i}", role=role, text=f"said {i}", ts=_T0)
        assert seq == i
    turns = storage.read_turns("conv-a")
    assert [(t.seq, t.role, t.text) for t in turns] == [
        (1, "customer", "said 1"), (2, "agent", "said 2"), (3, "customer", "said 3"),
    ]
    assert [t.seq for t in storage.read_turns("conv-a", after_seq=1)] == [2, 3]


def test_seq_counts_per_conversation(tmp_path):
    storage = _open(tmp_path)
    storage.open_conversation("conv-b", opened_at=_T0, opened_by="customer-2")
    storage.append_turn("conv-a", turn_id="a1", role="customer", text="a", ts=_T0)
    storage.append_turn("conv-a", turn_id="a2", role="agent", text="a", ts=_T0)
    assert storage.append_turn("conv-b", turn_id="b1", role="customer", text="b", ts=_T0) == 1
    assert [t.conversation_id for t in storage.read_turns("conv-b")] == ["conv-b"]


def test_output_and_actions_read_back(tmp_path):
    storage = _open(tmp_path)
    output = {"recommendation": "flag", "rationale": "late"}
    actions = [{"method": "append_note", "params": {"note": "x"}, "outcome": "not_run"}]
    storage.append_turn("conv-a", turn_id="t1", role="agent", text="flag", ts=_T0, output=output, actions=actions)
    storage.append_turn("conv-a", turn_id="t2", role="agent", text="", ts=_T0, error="model_failed")
    first, second = storage.read_turns("conv-a")
    assert first.output == output and first.actions == actions and first.error is None
    assert second.output is None and second.actions is None and second.error == "model_failed"


def test_unopened_append_writes_nothing(tmp_path):
    storage = _open(tmp_path)
    with pytest.raises(ValueError, match="not open"):
        storage.append_turn("nobody", turn_id="t1", role="customer", text="hi", ts=_T0)
    assert storage.read_turns("nobody") == []
    assert not storage.conversation_exists("nobody")


def test_conversation_opens_once(tmp_path):
    storage = _open(tmp_path)
    assert storage.conversation_exists("conv-a")
    with pytest.raises(ValueError, match="already open"):
        storage.open_conversation("conv-a", opened_at=_T0, opened_by="someone-else")
    storage.append_turn("conv-a", turn_id="t1", role="customer", text="still here", ts=_T0)
    assert [t.text for t in storage.read_turns("conv-a")] == ["still here"]


def test_store_at_twelve_gains_the_tables(tmp_path):
    db_path = tmp_path / "v12.sqlite3"
    SqliteStorageBackend(_bundle(db_path)).close()
    conn = sqlite3.connect(str(db_path))
    conn.execute("DROP TABLE turns")
    conn.execute("DROP TABLE conversations")
    conn.execute("PRAGMA user_version = 12")
    conn.commit()
    conn.close()

    storage = SqliteStorageBackend(_bundle(db_path))
    storage.open_conversation("conv-a", opened_at=_T0, opened_by="customer-1")
    assert storage.append_turn("conv-a", turn_id="t1", role="customer", text="hi", ts=_T0) == 1
    storage.close()
    conn = sqlite3.connect(str(db_path))
    assert conn.execute("PRAGMA user_version").fetchone()[0] == sqlite_backend._STORE_VERSION == 17
    conn.close()


def test_store_at_thirteen_gains_the_rest(tmp_path):
    """A version-13 store lacks the turn journal and the conversation session: opening it creates both, bumps to the current
    version once, and a turn appended after the upgrade is journaled."""
    db_path = tmp_path / "v13.sqlite3"
    SqliteStorageBackend(_bundle(db_path)).close()
    conn = sqlite3.connect(str(db_path))
    conn.execute("DROP TABLE turn_journal")
    conn.execute("DROP TABLE conversation_session")
    conn.execute("PRAGMA user_version = 13")
    conn.commit()
    conn.close()

    storage = SqliteStorageBackend(_bundle(db_path))
    storage.open_conversation("conv-a", opened_at=_T0, opened_by="customer-1")
    assert storage.append_turn("conv-a", turn_id="t1", role="customer", text="hi", ts=_T0) == 1
    storage.close()
    conn = sqlite3.connect(str(db_path))
    assert conn.execute("PRAGMA user_version").fetchone()[0] == sqlite_backend._STORE_VERSION == 17
    assert conn.execute("SELECT COUNT(*) FROM turn_journal").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM conversation_session").fetchone()[0] == 0
    conn.close()

    reopened = SqliteStorageBackend(_bundle(db_path))
    reopened.close()
    conn = sqlite3.connect(str(db_path))
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 17
    conn.close()

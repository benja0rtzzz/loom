"""Store migration keyed on ``PRAGMA user_version`` (ADR 0005 §9).

A store written at version 0 has an ``audit_ledger`` whose ``CHECK``s refuse
``inferred``/``transport_error``. SQLite widens a ``CHECK`` only by rebuilding
the table, so `SqliteStorageBackend._migrate` rebuilds it once, in one
transaction (`audit.ledger.rebuild_table`). Pinned here against a populated
old-schema store: every row is preserved verbatim, the AUTOINCREMENT
high-water mark survives, a new store is never rebuilt, a reopen never
rebuilds again, and a rebuild that fails part-way leaves the old store intact.
Steps 2 (`cycle_id`), 3 (`gen_ai.provider.name`), 4 (duration)
and 6 (observations' `extracted`/`unextracted`) each only add a column,
so `ALTER TABLE ADD COLUMN` suffices, never a rebuild. Step 5
(transcripts) and step 4's three tables are brand-new instead: `bootstrap`'s own
`CREATE TABLE IF NOT EXISTS` creates each unconditionally -- no fixture needed.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

import pytest

from loom.audit import AuditEntry, CheckpointStage, LedgerOutcome
from loom.audit import ledger as audit_ledger
from loom.contracts import Bundle, Notification, Severity
from loom.storage import ObjectiveStatus, SkipRecord, SqliteStorageBackend, StatusRecord
from loom.storage import sqlite_backend

from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

# The audit_ledger DDL every store was created with before version 1 — a fixture of
# history, deliberately not derived from the live module.
_PRE_106_LEDGER_DDL = """
CREATE TABLE audit_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    proposal_id TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    checkpoint_stage TEXT NOT NULL CHECK (checkpoint_stage IN
        ('proposed','validated','approved','executed','failed')),
    context_ref TEXT,
    model_output TEXT,
    validation_result TEXT,
    outcome TEXT CHECK (outcome IS NULL OR outcome IN
        ('invalid','rejected','pending','handler_error','invalid_result','success')),
    erasure_key_id TEXT,
    token_usage TEXT,
    "gen_ai.request.model" TEXT,
    "gen_ai.response.model" TEXT,
    "gen_ai.usage.input_tokens" INTEGER,
    "gen_ai.usage.output_tokens" INTEGER
);
CREATE INDEX IF NOT EXISTS idx_audit_ledger_proposal ON audit_ledger(proposal_id, id);
"""

_TS = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)


def _bundle() -> Bundle:
    return Bundle.model_validate(
        {
            "name": "migrate",
            "schema_version": "v1",
            "goal": {"objectives": {"o": "m.n >= 0"}},
            "measures": {"n": {"aggregation": "count", "default": 0}},
            "behavior": {"directive": "d"},
            "inference": {"provider": "openai", "model": "m"},
        }
    )


def _old_rows() -> list[AuditEntry]:
    """Every version-0 stage and outcome, payload and telemetry columns set and unset."""
    rows = [
        AuditEntry(
            proposal_id="p-full", timestamp=_TS, checkpoint_stage=CheckpointStage.proposed,
            context_ref="cycle-1", model_output={"method": "m", "params": {"x": [1, "two"]}},
            token_usage={"prompt_tokens": 3, "cost": 0.5}, gen_ai_request_model="req",
            gen_ai_response_model="resp", gen_ai_usage_input_tokens=3, gen_ai_usage_output_tokens=4,
        ),
        AuditEntry(proposal_id="p-parked", timestamp=_TS, checkpoint_stage=CheckpointStage.proposed),
    ]
    rows += [
        AuditEntry(
            proposal_id=f"p-{outcome.value}", timestamp=_TS,
            checkpoint_stage=CheckpointStage.executed if outcome is LedgerOutcome.success else CheckpointStage.failed,
            outcome=outcome, validation_result={"errors": [f"{outcome.value} happened"]},
        )
        for outcome in (
            LedgerOutcome.invalid, LedgerOutcome.rejected, LedgerOutcome.handler_error,
            LedgerOutcome.invalid_result, LedgerOutcome.success,
        )
    ]
    rows += [
        AuditEntry(proposal_id="p-pending", timestamp=_TS, checkpoint_stage=CheckpointStage.validated),
        AuditEntry(
            proposal_id="p-pending", timestamp=_TS, checkpoint_stage=CheckpointStage.validated,
            outcome=LedgerOutcome.pending,
        ),
        AuditEntry(proposal_id="p-approved", timestamp=_TS, checkpoint_stage=CheckpointStage.approved),
        AuditEntry(proposal_id="p-archived", timestamp=_TS, checkpoint_stage=CheckpointStage.failed),
    ]
    return rows


# The version-0 ledger predates both `cycle_id` and `gen_ai_provider_name`
# -- its own INSERT shape, not the live `audit_ledger.INSERT_SQL` (which
# now has two more columns than this table does).
_PRE_106_INSERT_SQL = """
INSERT INTO audit_ledger (
    proposal_id, timestamp, checkpoint_stage, context_ref, model_output,
    validation_result, outcome, erasure_key_id, token_usage,
    "gen_ai.request.model", "gen_ai.response.model",
    "gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens"
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def _pre_106_params(entry: AuditEntry) -> tuple:
    """`entry_params(entry)` minus `cycle_id` (index 4) and the six
    trailing columns, `gen_ai_provider_name`,
    `gen_ai_client_operation_duration`, `gen_ai_conversation_id` and the three
    token counts -- the version-0 shape predates all of them."""
    full = audit_ledger.entry_params(entry)
    return full[:4] + full[5:-6]


def _pre_106_store(tmp_path) -> sqlite3.Connection:
    """A populated store as a version-0 Loom left it: every other table as today,
    the ledger under its old DDL, ``user_version`` 0, and its top-id row gone
    (archived) so the AUTOINCREMENT high-water mark sits above the max id."""
    bundle = _bundle()
    SqliteStorageBackend(bundle, base_dir=tmp_path).close()
    conn = sqlite3.connect(tmp_path / "migrate.sqlite3")
    conn.executescript("DROP TABLE audit_ledger;" + _PRE_106_LEDGER_DDL)
    for entry in _old_rows():
        conn.execute(_PRE_106_INSERT_SQL, _pre_106_params(entry))
    conn.execute("DELETE FROM audit_ledger WHERE proposal_id = 'p-archived'")
    conn.execute("PRAGMA user_version = 0")
    conn.commit()
    return conn


def _snapshot(conn: sqlite3.Connection) -> tuple[list[tuple], int, int]:
    rows = [tuple(r) for r in conn.execute("SELECT * FROM audit_ledger ORDER BY id")]
    seq = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'audit_ledger'").fetchone()[0]
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    return rows, seq, version


def _with_cycle_id(rows: list[tuple]) -> list[tuple]:
    """A version-0 row tuple (14 columns), with the `cycle_id` column
    spliced in at index 5 -- right after `context_ref`, its
    position in the live `_COLUMNS_DDL` -- always NULL on an old row. Only
    valid for a row that went through the version-0 `rebuild_table` path
    (`_pre_106_store` below): that path rewrites the whole table from the
    current DDL, so `cycle_id` lands wherever that DDL puts it, not appended
    at the end the way a plain `ALTER TABLE ADD COLUMN` would leave it."""
    return [(*r[:5], None, *r[5:]) for r in rows]


def _admits_inferred(conn: sqlite3.Connection) -> bool:
    try:
        conn.execute(
            "INSERT INTO audit_ledger (proposal_id, timestamp, checkpoint_stage, outcome) "
            "VALUES ('probe', '2026-01-01T00:00:00+00:00', 'inferred', 'transport_error')"
        )
    except sqlite3.IntegrityError:
        return False
    conn.rollback()
    return True


def test_old_store_rebuilt_once(tmp_path):
    old = _pre_106_store(tmp_path)
    rows, seq, version = _snapshot(old)
    assert (len(rows), version) == (len(_old_rows()) - 1, 0)
    assert seq == rows[-1][0] + 1  # the archived row's id stays spent
    assert not _admits_inferred(old)  # the fixture really is the old schema
    recoverable = audit_ledger.recoverable_proposals(old)
    old.close()

    storage = SqliteStorageBackend(_bundle(), base_dir=tmp_path)

    # A 0 -> current jump lands on today's full DDL in one rebuild: every old row gains `cycle_id` spliced in at its live-DDL
    # position, plus six trailing NULLs for the new gen_ai.provider.name,
    # gen_ai.client.operation.duration, gen_ai.conversation.id and three token-count columns it never had.
    migrated_rows = [row + (None,) * 6 for row in _with_cycle_id(rows)]
    assert _snapshot(storage._conn) == (migrated_rows, seq, sqlite_backend._STORE_VERSION)
    assert storage.recoverable_proposals() == recoverable
    assert storage.pending_release() == ["p-pending"]
    # Every store, old schema included, now also carries the
    # cycle_id index -- created after this same `_migrate()` call, in
    # `SqliteStorageBackend.bootstrap`, once the rebuild above has given
    # `audit_ledger` its `cycle_id` column.
    indexes = {r["name"] for r in storage._conn.execute("PRAGMA index_list(audit_ledger)")}
    assert indexes == {"idx_audit_ledger_proposal", "idx_audit_ledger_cycle"}
    assert storage._conn.execute("SELECT name FROM sqlite_master WHERE name LIKE '%rebuild%'").fetchall() == []
    # The widened vocabulary lands, and ids continue past the spent one.
    new_id = storage.write_audit(
        AuditEntry(
            proposal_id="call-1", timestamp=_TS, checkpoint_stage=CheckpointStage.inferred,
            outcome=LedgerOutcome.transport_error,
        )
    )
    assert new_id == seq + 1
    storage.close()


def test_migrated_store_not_rebuilt(tmp_path, monkeypatch):
    _pre_106_store(tmp_path).close()
    SqliteStorageBackend(_bundle(), base_dir=tmp_path).close()

    def _boom(conn):
        raise AssertionError("rebuild_table ran on a store already at the current version")

    monkeypatch.setattr(audit_ledger, "rebuild_table", _boom)
    storage = SqliteStorageBackend(_bundle(), base_dir=tmp_path)
    assert storage._conn.execute("PRAGMA user_version").fetchone()[0] == sqlite_backend._STORE_VERSION
    storage.close()


def test_new_store_current_no_rebuild(tmp_path, monkeypatch):
    def _boom(conn):
        raise AssertionError("rebuild_table ran on a store created under the current DDL")

    monkeypatch.setattr(audit_ledger, "rebuild_table", _boom)
    storage = SqliteStorageBackend(_bundle(), base_dir=tmp_path)
    assert storage._conn.execute("PRAGMA user_version").fetchone()[0] == sqlite_backend._STORE_VERSION
    assert _admits_inferred(storage._conn)
    storage.close()


def test_failed_rebuild_keeps_old_store(tmp_path, monkeypatch):
    old = _pre_106_store(tmp_path)
    before = _snapshot(old)
    old.close()
    # Fails after the old table is dropped and the new one renamed into place.
    monkeypatch.setattr(audit_ledger, "_INDEX_DDL", "CREATE INDEX broken ON no_such_table(x)")

    with pytest.raises(sqlite3.OperationalError):
        SqliteStorageBackend(_bundle(), base_dir=tmp_path)

    conn = sqlite3.connect(tmp_path / "migrate.sqlite3")
    assert _snapshot(conn) == before
    assert not _admits_inferred(conn)
    assert conn.execute("SELECT name FROM sqlite_master WHERE name LIKE '%rebuild%'").fetchall() == []
    conn.close()

    monkeypatch.undo()
    storage = SqliteStorageBackend(_bundle(), base_dir=tmp_path)
    migrated_rows = [row + (None,) * 6 for row in _with_cycle_id(before[0])]
    assert _snapshot(storage._conn) == (migrated_rows, before[1], sqlite_backend._STORE_VERSION)
    storage.close()


# --- v1 -> v2: `cycle_id` added to every table a cycle writes -----------------------------------------

# Every table's DDL exactly as `_STORE_VERSION = 1` left it (after the CHECK
# widening, before `cycle_id`) -- deliberately frozen copies, not derived from
# the live module (same convention as `_PRE_106_LEDGER_DDL` above).
# `audit_ledger`'s v1 shape already admits `inferred`/`transport_error` but has
# no `cycle_id` yet.
_PRE_150_LEDGER_DDL = """
CREATE TABLE audit_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    proposal_id TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    checkpoint_stage TEXT NOT NULL CHECK (checkpoint_stage IN
        ('proposed','validated','approved','executed','failed','inferred')),
    context_ref TEXT,
    model_output TEXT,
    validation_result TEXT,
    outcome TEXT CHECK (outcome IS NULL OR outcome IN
        ('invalid','rejected','pending','handler_error','invalid_result','success','transport_error')),
    erasure_key_id TEXT,
    token_usage TEXT,
    "gen_ai.request.model" TEXT,
    "gen_ai.response.model" TEXT,
    "gen_ai.usage.input_tokens" INTEGER,
    "gen_ai.usage.output_tokens" INTEGER
);
CREATE INDEX IF NOT EXISTS idx_audit_ledger_proposal ON audit_ledger(proposal_id, id);
"""

_PRE_150_OBSERVATIONS_DDL = """
CREATE TABLE observations (
    source TEXT NOT NULL,
    id TEXT NOT NULL,
    type TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    ingested_at TEXT NOT NULL,
    timestamp_imputed INTEGER NOT NULL DEFAULT 0,
    fields TEXT NOT NULL DEFAULT '{}',
    tags TEXT NOT NULL DEFAULT '[]',
    raw_ref TEXT,
    PRIMARY KEY (source, id)
);
"""

_PRE_150_STATUS_DDL = """
CREATE TABLE status (
    objective TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('pass','fail','no_data')),
    lifecycle TEXT NOT NULL DEFAULT 'active' CHECK (lifecycle IN ('active','met','expired','served')),
    evaluated_at TEXT NOT NULL,
    activated_at TEXT,
    updated_at TEXT NOT NULL
);
"""

_PRE_150_STATS_DDL = """
CREATE TABLE stats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    fidelity TEXT NOT NULL CHECK (fidelity IN ('proxy','faithful')),
    goal_present INTEGER NOT NULL CHECK (goal_present IN (0,1)),
    objective_status TEXT NOT NULL CHECK (objective_status IN ('pass','fail','no_data')),
    model TEXT,
    context_ref TEXT,
    dim INTEGER NOT NULL,
    vector BLOB NOT NULL,
    l2_norm REAL NOT NULL,
    running_count INTEGER NOT NULL,
    running_mean BLOB NOT NULL,
    running_m2 BLOB NOT NULL
);
"""

_PRE_150_NOTIFICATIONS_DDL = """
CREATE TABLE notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rule TEXT NOT NULL,
    severity TEXT NOT NULL CHECK (severity IN ('info','warning','critical')),
    text TEXT NOT NULL,
    ts TEXT NOT NULL,
    context TEXT NOT NULL DEFAULT '{}'
);
"""


def _pre_150_store(tmp_path) -> None:
    """A populated store exactly as `_STORE_VERSION = 1` left it: every
    table under its pre-`cycle_id` DDL, one row each, `user_version = 1`."""
    bundle = _bundle()
    SqliteStorageBackend(bundle, base_dir=tmp_path).close()
    conn = sqlite3.connect(tmp_path / "migrate.sqlite3")
    conn.executescript(
        "DROP TABLE audit_ledger;" + _PRE_150_LEDGER_DDL
        + "DROP TABLE observations;" + _PRE_150_OBSERVATIONS_DDL
        + "DROP TABLE status;" + _PRE_150_STATUS_DDL
        + "DROP TABLE stats;" + _PRE_150_STATS_DDL
        + "DROP TABLE notifications;" + _PRE_150_NOTIFICATIONS_DDL
    )
    conn.execute(
        "INSERT INTO observations (source, id, type, timestamp, ingested_at, fields, tags) "
        "VALUES ('s', 'o1', 'x', ?, ?, '{}', '[]')",
        (_TS.isoformat(), _TS.isoformat()),
    )
    conn.execute(
        "INSERT INTO status (objective, status, evaluated_at, updated_at) VALUES ('o', 'pass', ?, ?)",
        (_TS.isoformat(), _TS.isoformat()),
    )
    conn.execute(
        "INSERT INTO stats (timestamp, fidelity, goal_present, objective_status, dim, vector, "
        "l2_norm, running_count, running_mean, running_m2) VALUES "
        "(?, 'proxy', 1, 'pass', 1, X'00000000', 0.0, 1, X'00000000', X'00000000')",
        (_TS.isoformat(),),
    )
    conn.execute(
        "INSERT INTO notifications (rule, severity, text, ts) VALUES ('r', 'info', 't', ?)",
        (_TS.isoformat(),),
    )
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()


def test_pre_cycle_id_store_migrates(tmp_path):
    """A store written before `cycle_id`
    existed (version 1) migrates forward through the same `PRAGMA
    user_version` ladder -- old rows across every table stay null, the
    column exists on all five, and a write made after migration (inside a
    cycle) gets the real id."""
    _pre_150_store(tmp_path)

    storage = SqliteStorageBackend(_bundle(), base_dir=tmp_path)
    assert storage._conn.execute("PRAGMA user_version").fetchone()[0] == sqlite_backend._STORE_VERSION

    for table in ("observations", "status", "audit_ledger", "stats", "notifications"):
        columns = [r[1] for r in storage._conn.execute(f"PRAGMA table_info({table})")]
        assert "cycle_id" in columns, f"{table} missing cycle_id after migration"

    assert storage._conn.execute("SELECT cycle_id FROM observations WHERE id = 'o1'").fetchone()[0] is None
    assert storage._conn.execute("SELECT cycle_id FROM status WHERE objective = 'o'").fetchone()[0] is None
    assert storage._conn.execute("SELECT cycle_id FROM stats").fetchone()[0] is None
    assert storage._conn.execute("SELECT cycle_id FROM notifications").fetchone()[0] is None

    # A write made after migration, inside a cycle, gets the real id --
    # the column isn't just present, it's live.
    storage.write_status(
        StatusRecord(objective="o", status=ObjectiveStatus.passed, evaluated_at=_TS),
        cycle_id="cycle-after-migration",
    )
    assert storage.get_status("o").cycle_id == "cycle-after-migration"
    storage.close()


# --- v2 -> v3: `gen_ai.provider.name` added to audit_ledger ----------------------------

# The audit_ledger DDL every store was created with at version 2
# (CHECKs widened, `cycle_id` present, no `gen_ai.provider.name` yet) — a
# fixture of history, deliberately not derived from the live module.
_V2_LEDGER_DDL = """
CREATE TABLE audit_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    proposal_id TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    checkpoint_stage TEXT NOT NULL CHECK (checkpoint_stage IN
        ('proposed','validated','approved','executed','failed','inferred')),
    context_ref TEXT,
    cycle_id TEXT,
    model_output TEXT,
    validation_result TEXT,
    outcome TEXT CHECK (outcome IS NULL OR outcome IN
        ('invalid','rejected','pending','handler_error','invalid_result','success','transport_error')),
    erasure_key_id TEXT,
    token_usage TEXT,
    "gen_ai.request.model" TEXT,
    "gen_ai.response.model" TEXT,
    "gen_ai.usage.input_tokens" INTEGER,
    "gen_ai.usage.output_tokens" INTEGER
);
CREATE INDEX IF NOT EXISTS idx_audit_ledger_proposal ON audit_ledger(proposal_id, id);
"""

_V2_INSERT_SQL = """
INSERT INTO audit_ledger (
    proposal_id, timestamp, checkpoint_stage, context_ref, cycle_id, model_output,
    validation_result, outcome, erasure_key_id, token_usage,
    "gen_ai.request.model", "gen_ai.response.model",
    "gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens"
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def _v2_params(entry: AuditEntry) -> tuple:
    """`entry_params(entry)` minus the six trailing columns,
    `gen_ai_provider_name`, `gen_ai_client_operation_duration`,
    `gen_ai_conversation_id` and the three token counts -- a v2 store already has
    `cycle_id`, just not any of those."""
    return audit_ledger.entry_params(entry)[:-6]


def _v2_store(tmp_path) -> sqlite3.Connection:
    """A populated store as version 2 left it: today's DDL minus
    `gen_ai.provider.name`, ``user_version`` 2."""
    bundle = _bundle()
    SqliteStorageBackend(bundle, base_dir=tmp_path).close()
    conn = sqlite3.connect(tmp_path / "migrate.sqlite3")
    conn.executescript("DROP TABLE audit_ledger;" + _V2_LEDGER_DDL)
    conn.execute(
        _V2_INSERT_SQL,
        _v2_params(
            AuditEntry(
                proposal_id="p-inferred", timestamp=_TS, checkpoint_stage=CheckpointStage.inferred,
                outcome=LedgerOutcome.success, cycle_id="cycle-before-migration",
                gen_ai_request_model="m", gen_ai_response_model="m",
            )
        ),
    )
    conn.execute("PRAGMA user_version = 2")
    conn.commit()
    return conn


def test_v2_gains_columns_no_rebuild(tmp_path, monkeypatch):
    _v2_store(tmp_path).close()

    def _boom(conn):
        raise AssertionError("rebuild_table ran on a store already past the CHECK-widening step")

    monkeypatch.setattr(audit_ledger, "rebuild_table", _boom)
    storage = SqliteStorageBackend(_bundle(), base_dir=tmp_path)

    assert storage._conn.execute("PRAGMA user_version").fetchone()[0] == sqlite_backend._STORE_VERSION
    row = storage._conn.execute(
        'SELECT "gen_ai.request.model", "gen_ai.provider.name", '
        '"gen_ai.client.operation.duration", cycle_id FROM audit_ledger WHERE proposal_id = ?',
        ("p-inferred",),
    ).fetchone()
    # both new columns read NULL, never backfilled; the existing cycle_id is untouched
    assert tuple(row) == ("m", None, None, "cycle-before-migration")
    storage.close()


# --- v3 -> v4: `gen_ai.client.operation.duration` added to audit_ledger ---------------------------

# The audit_ledger DDL every store was created with at version 3
# (CHECKs widened, `cycle_id` + `gen_ai.provider.name` present, no duration
# column yet) -- a fixture of history, deliberately not derived from the live
# module.
_V3_LEDGER_DDL = """
CREATE TABLE audit_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    proposal_id TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    checkpoint_stage TEXT NOT NULL CHECK (checkpoint_stage IN
        ('proposed','validated','approved','executed','failed','inferred')),
    context_ref TEXT,
    cycle_id TEXT,
    model_output TEXT,
    validation_result TEXT,
    outcome TEXT CHECK (outcome IS NULL OR outcome IN
        ('invalid','rejected','pending','handler_error','invalid_result','success','transport_error')),
    erasure_key_id TEXT,
    token_usage TEXT,
    "gen_ai.request.model" TEXT,
    "gen_ai.response.model" TEXT,
    "gen_ai.usage.input_tokens" INTEGER,
    "gen_ai.usage.output_tokens" INTEGER,
    "gen_ai.provider.name" TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_ledger_proposal ON audit_ledger(proposal_id, id);
"""

_V3_INSERT_SQL = """
INSERT INTO audit_ledger (
    proposal_id, timestamp, checkpoint_stage, context_ref, cycle_id, model_output,
    validation_result, outcome, erasure_key_id, token_usage,
    "gen_ai.request.model", "gen_ai.response.model",
    "gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens", "gen_ai.provider.name"
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def _v3_params(entry: AuditEntry) -> tuple:
    """`entry_params(entry)` minus the five trailing columns,
    `gen_ai_client_operation_duration`, `gen_ai_conversation_id` and the three
    token counts -- a v3 store already has `gen_ai.provider.name`, just
    not those."""
    return audit_ledger.entry_params(entry)[:-5]


def _v3_store(tmp_path) -> sqlite3.Connection:
    """A populated store as version 3 left it: today's DDL minus
    `gen_ai.client.operation.duration`, ``user_version`` 3."""
    bundle = _bundle()
    SqliteStorageBackend(bundle, base_dir=tmp_path).close()
    conn = sqlite3.connect(tmp_path / "migrate.sqlite3")
    conn.executescript("DROP TABLE audit_ledger;" + _V3_LEDGER_DDL)
    conn.execute(
        _V3_INSERT_SQL,
        _v3_params(
            AuditEntry(
                proposal_id="p-inferred", timestamp=_TS, checkpoint_stage=CheckpointStage.inferred,
                outcome=LedgerOutcome.success, cycle_id="cycle-before-migration",
                gen_ai_request_model="m", gen_ai_response_model="m", gen_ai_provider_name="openai",
            )
        ),
    )
    conn.execute("PRAGMA user_version = 3")
    conn.commit()
    return conn


def test_v3_gains_duration_no_rebuild(tmp_path, monkeypatch):
    _v3_store(tmp_path).close()

    def _boom(conn):
        raise AssertionError("rebuild_table ran on a store already past the CHECK-widening step")

    monkeypatch.setattr(audit_ledger, "rebuild_table", _boom)
    storage = SqliteStorageBackend(_bundle(), base_dir=tmp_path)

    assert storage._conn.execute("PRAGMA user_version").fetchone()[0] == sqlite_backend._STORE_VERSION
    row = storage._conn.execute(
        'SELECT "gen_ai.provider.name", "gen_ai.client.operation.duration", cycle_id '
        "FROM audit_ledger WHERE proposal_id = ?",
        ("p-inferred",),
    ).fetchone()
    # the new column reads NULL, never backfilled; the existing columns are untouched
    assert tuple(row) == ("openai", None, "cycle-before-migration")
    storage.close()


def test_migrated_store_never_altered(tmp_path, monkeypatch):
    _v2_store(tmp_path).close()
    SqliteStorageBackend(_bundle(), base_dir=tmp_path).close()  # migrates 2 -> current

    def _boom(self, table, column, sql_type):
        raise AssertionError("_add_column_if_absent ran on a store already at _STORE_VERSION")

    monkeypatch.setattr(sqlite_backend.SqliteStorageBackend, "_add_column_if_absent", _boom)
    storage = SqliteStorageBackend(_bundle(), base_dir=tmp_path)
    assert storage._conn.execute("PRAGMA user_version").fetchone()[0] == sqlite_backend._STORE_VERSION
    storage.close()


# --- v4 -> v5: model_call_transcripts table added ----------------------------


def _v4_store(tmp_path) -> sqlite3.Connection:
    """A populated store as version 4 left it: today's full schema (the live backend
    creates every table, `model_call_transcripts` included), minus that one
    table -- there is no old *shape* of a table that didn't exist yet, unlike
    the ALTER-TABLE steps above, so dropping it is the whole fixture --
    ``user_version`` 4."""
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    storage.write_audit(
        AuditEntry(
            proposal_id="p-inferred", timestamp=_TS, checkpoint_stage=CheckpointStage.inferred,
            outcome=LedgerOutcome.success, cycle_id="cycle-before-migration",
        )
    )
    storage.close()
    conn = sqlite3.connect(tmp_path / "migrate.sqlite3")
    conn.execute("DROP TABLE model_call_transcripts")
    conn.execute("PRAGMA user_version = 4")
    conn.commit()
    return conn


def test_v4_transcripts_no_rebuild_alter(tmp_path, monkeypatch):
    _v4_store(tmp_path).close()

    def _boom_rebuild(conn):
        raise AssertionError("rebuild_table ran on a store already past the CHECK-widening step")

    # A v4 store also crosses the v6 step (observations' columns) in
    # this same migration pass -- that one DOES alter a table, legitimately,
    # so only `model_call_transcripts` itself is boomed; every other call
    # passes through to the real implementation.
    _real_add_column = sqlite_backend.SqliteStorageBackend._add_column_if_absent

    def _boom_alter(self, table, column, sql_type):
        if table == "model_call_transcripts":
            raise AssertionError(
                "_add_column_if_absent ran for model_call_transcripts -- it's a new table "
                "(bootstrap's own CREATE TABLE IF NOT EXISTS), never an ALTER TABLE"
            )
        _real_add_column(self, table, column, sql_type)

    monkeypatch.setattr(audit_ledger, "rebuild_table", _boom_rebuild)
    monkeypatch.setattr(sqlite_backend.SqliteStorageBackend, "_add_column_if_absent", _boom_alter)
    storage = SqliteStorageBackend(_bundle(), base_dir=tmp_path)

    assert storage._conn.execute("PRAGMA user_version").fetchone()[0] == sqlite_backend._STORE_VERSION
    tables = {r[0] for r in storage._conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "model_call_transcripts" in tables
    # The pre-existing inferred row survived untouched (no rebuild touched it).
    assert [r.proposal_id for r in storage.query_audit()] == ["p-inferred"]
    # A write made after migration round-trips cleanly through the new table.
    ledger_id = storage.write_audit(
        AuditEntry(
            proposal_id="p-after", timestamp=_TS, checkpoint_stage=CheckpointStage.inferred,
            outcome=LedgerOutcome.success,
        )
    )
    storage.write_transcript(ledger_id, [{"role": "user", "content": "hi"}], "hello")
    transcript = storage.get_transcript(ledger_id)
    assert transcript is not None
    assert (transcript.prompt, transcript.answer) == ([{"role": "user", "content": "hi"}], "hello")
    storage.close()


def test_v5_no_second_transcripts_table(tmp_path, monkeypatch):
    _v4_store(tmp_path).close()
    SqliteStorageBackend(_bundle(), base_dir=tmp_path).close()  # migrates 4 -> 5

    # A second open must find the table already present -- CREATE TABLE IF NOT
    # EXISTS is naturally idempotent, so this only pins that the migration
    # fixture above actually reached a stable, fully-migrated state.
    storage = SqliteStorageBackend(_bundle(), base_dir=tmp_path)
    assert storage._conn.execute("PRAGMA user_version").fetchone()[0] == sqlite_backend._STORE_VERSION
    tables = {r[0] for r in storage._conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "model_call_transcripts" in tables
    storage.close()


# --- v5 -> v6: `extracted`/`unextracted` added to observations ---------------------

# `observations`' shape exactly as version 5 left it: today's DDL minus the two
# extraction-provenance columns -- a fixture of history, deliberately not
# derived from the live module (same convention as the DDL fixtures above).
_V5_OBSERVATIONS_DDL = """
CREATE TABLE observations (
    source TEXT NOT NULL,
    id TEXT NOT NULL,
    type TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    ingested_at TEXT NOT NULL,
    timestamp_imputed INTEGER NOT NULL DEFAULT 0,
    fields TEXT NOT NULL DEFAULT '{}',
    tags TEXT NOT NULL DEFAULT '[]',
    raw_ref TEXT,
    cycle_id TEXT,
    PRIMARY KEY (source, id)
);
CREATE INDEX IF NOT EXISTS idx_observations_type_ts ON observations(type, timestamp);
"""


def _v5_store(tmp_path) -> sqlite3.Connection:
    """A populated store as version 5 left it: today's DDL minus
    `extracted`/`unextracted`, one pre-existing observation row, ``user_version`` 5."""
    bundle = _bundle()
    SqliteStorageBackend(bundle, base_dir=tmp_path).close()
    conn = sqlite3.connect(tmp_path / "migrate.sqlite3")
    conn.executescript("DROP TABLE observations;" + _V5_OBSERVATIONS_DDL)
    conn.execute(
        "INSERT INTO observations (source, id, type, timestamp, ingested_at, fields, tags, cycle_id) "
        "VALUES ('s', 'o1', 'x', ?, ?, '{\"a\": 1}', '[]', 'cycle-before-migration')",
        (_TS.isoformat(), _TS.isoformat()),
    )
    conn.execute("PRAGMA user_version = 5")
    conn.commit()
    return conn


def test_v5_gains_extracted_keeps_rows(tmp_path, monkeypatch):
    _v5_store(tmp_path).close()

    def _boom_rebuild(conn):
        raise AssertionError("rebuild_table ran on a store already past the CHECK-widening step")

    monkeypatch.setattr(audit_ledger, "rebuild_table", _boom_rebuild)
    storage = SqliteStorageBackend(_bundle(), base_dir=tmp_path)

    assert storage._conn.execute("PRAGMA user_version").fetchone()[0] == sqlite_backend._STORE_VERSION
    columns = [r[1] for r in storage._conn.execute("PRAGMA table_info(observations)")]
    assert "extracted" in columns and "unextracted" in columns

    # The pre-existing row survives, its own fields/cycle_id untouched, and the
    # two new columns default to '{}' rather than NULL (an old row was never
    # extracted at all, which is a different state from "the check failed").
    envelope = storage.get_envelope("s", "o1")
    assert envelope is not None
    assert envelope.fields == {"a": 1}
    assert (envelope.extracted, envelope.unextracted) == ({}, {})
    row = storage._conn.execute(
        "SELECT extracted, unextracted, cycle_id FROM observations WHERE id = 'o1'"
    ).fetchone()
    assert tuple(row) == ("{}", "{}", "cycle-before-migration")

    # A write made after migration round-trips both new columns.
    from loom.contracts.envelope import Envelope

    storage.write_envelope(
        Envelope(
            id="o2", source="s", type="x", timestamp=_TS, ingested_at=_TS,
            fields={"amount": 45.0}, extracted={"amount": "45.00"}, unextracted={"merchant": "no model"},
        )
    )
    after = storage.get_envelope("s", "o2")
    assert after is not None
    assert (after.extracted, after.unextracted) == ({"amount": "45.00"}, {"merchant": "no model"})
    storage.close()


def test_v5_not_rebuilt_for_extracted(tmp_path, monkeypatch):
    """Two nullable `ALTER TABLE ADD COLUMN`s suffice (same as `cycle_id`'s
    own v1 -> v2 step) -- this never needs the CHECK-widening rebuild path."""
    _v5_store(tmp_path).close()

    def _boom_rebuild(conn):
        raise AssertionError("rebuild_table ran for a column-only migration step")

    monkeypatch.setattr(audit_ledger, "rebuild_table", _boom_rebuild)
    SqliteStorageBackend(_bundle(), base_dir=tmp_path).close()


# --- v6 -> v7: cycle_skips table added -------------------------------------------------


def _v6_store(tmp_path) -> None:
    """A populated store as version 6 left it: today's full schema minus the one
    brand-new `cycle_skips` table (no old *shape* of it exists, so dropping it
    is the whole fixture), one pre-existing cycle record, ``user_version`` 6."""
    storage = SqliteStorageBackend(_bundle(), base_dir=tmp_path)
    storage.write_cycle_record(
        _bundle(), cycle_id="cycle-before-migration", started_at=_TS, ended_at=_TS,
        measures={}, objective_status={}, definition={},
    )
    storage.close()
    conn = sqlite3.connect(tmp_path / "migrate.sqlite3")
    conn.execute("DROP TABLE cycle_skips")
    conn.execute("PRAGMA user_version = 6")
    conn.commit()
    conn.close()


def test_v6_cycle_skips_no_rebuild_alter(tmp_path, monkeypatch):
    _v6_store(tmp_path)

    def _boom_rebuild(conn):
        raise AssertionError("rebuild_table ran for a brand-new table")

    def _boom_alter(self, table, column, sql_type):
        if column in (
            audit_ledger.GEN_AI_CONVERSATION_ID, "changed_at", "changed_cycle",
            "unextracted_reason", "error_kind", "error_type", "summary",
            *_V17_COLUMNS,
        ) or (table == "conversations" and column in (
            "channel", "customer", "state", "operator", "last_turn_at", "closed_at", "deleted_at",
        )) or (table == "notifications" and column == "suppressed") or (table == "turns" and column == "choice"):
            return  # v10's, v11's, v12's, v16's, v19's and v20's own steps: a store made from today's schema already has the column
        raise AssertionError(
            f"_add_column_if_absent ran for {table}.{column} -- cycle_skips is a new table "
            "(bootstrap's own CREATE TABLE IF NOT EXISTS), never an ALTER TABLE"
        )

    monkeypatch.setattr(audit_ledger, "rebuild_table", _boom_rebuild)
    monkeypatch.setattr(sqlite_backend.SqliteStorageBackend, "_add_column_if_absent", _boom_alter)
    storage = SqliteStorageBackend(_bundle(), base_dir=tmp_path)

    assert sqlite_backend._STORE_VERSION >= 7
    assert storage._conn.execute("PRAGMA user_version").fetchone()[0] == sqlite_backend._STORE_VERSION
    tables = {r[0] for r in storage._conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "cycle_skips" in tables
    # The pre-existing cycle record survived, and a skip written after
    # migration round-trips through the new table.
    assert [r.cycle_id for r in storage.query_cycle_records()] == ["cycle-before-migration"]
    assert storage.query_skips("cycle-before-migration") == []
    storage.write_cycle_record(
        _bundle(), cycle_id="cycle-after", started_at=_TS, ended_at=_TS,
        measures={}, objective_status={}, definition={},
        skips=[SkipRecord(adapter="anki", stream="leeches", count=2, first_record_id="r1")],
    )
    assert storage.query_skips("cycle-after") == [
        SkipRecord(adapter="anki", stream="leeches", count=2, first_record_id="r1")
    ]
    storage.close()


# --- per-cycle read indexes (ADR 0005 §5) ----------------------------


def test_pre_cycle_id_gains_cycle_indexes(tmp_path):
    """`cycle_id` itself is migrated in by the version-2 step (`_pre_150_store`
    predates it on every table); this pins that the brand-new per-cycle
    indexes land right alongside it, on the very first open after this
    issue, and that no pre-existing row is lost getting there."""
    _pre_150_store(tmp_path)

    storage = SqliteStorageBackend(_bundle(), base_dir=tmp_path)

    assert [tuple(r) for r in storage._conn.execute("SELECT id FROM observations")] == [("o1",)]
    assert [tuple(r) for r in storage._conn.execute("SELECT objective FROM status")] == [("o",)]

    assert {r["name"] for r in storage._conn.execute("PRAGMA index_list(observations)")} == {
        "idx_observations_type_ts", "idx_observations_cycle", "sqlite_autoindex_observations_1",
    }
    assert {r["name"] for r in storage._conn.execute("PRAGMA index_list(status_history)")} == {
        "idx_status_history_objective", "idx_status_history_cycle",
    }
    assert {r["name"] for r in storage._conn.execute("PRAGMA index_list(audit_ledger)")} == {
        "idx_audit_ledger_proposal", "idx_audit_ledger_cycle",
    }
    storage.close()


def test_current_store_gains_indexes(tmp_path):
    """A store that already ran under last unit's Loom (every table/column
    present, `PRAGMA user_version` already at `_STORE_VERSION`) never
    revisits `_migrate`'s own version ladder on a later open -- these
    indexes must still appear on such a store's *next* open, which only
    holds if their `CREATE INDEX IF NOT EXISTS` runs unconditionally in
    `bootstrap()`, never gated by `PRAGMA user_version` the way a real
    migration step is."""
    SqliteStorageBackend(_bundle(), base_dir=tmp_path).close()
    conn = sqlite3.connect(tmp_path / "migrate.sqlite3")
    for index in ("idx_observations_cycle", "idx_status_history_cycle", "idx_audit_ledger_cycle"):
        conn.execute(f"DROP INDEX {index}")
    conn.commit()
    conn.close()

    storage = SqliteStorageBackend(_bundle(), base_dir=tmp_path)
    for table, index in (
        ("observations", "idx_observations_cycle"),
        ("status_history", "idx_status_history_cycle"),
        ("audit_ledger", "idx_audit_ledger_cycle"),
    ):
        names = {r["name"] for r in storage._conn.execute(f"PRAGMA index_list({table})")}
        assert index in names, f"{index} missing from {table} after reopen"
    storage.close()


# --- v16 -> v17: the cache-read, cache-creation and reasoning token counts ----

_V17_COLUMNS = (
    "gen_ai.usage.cache_read.input_tokens",
    "gen_ai.usage.cache_creation.input_tokens",
    "gen_ai.usage.reasoning.output_tokens",
)


def _v16_store(tmp_path) -> None:
    """A populated store as version 16 left it: today's ledger minus the three token columns,
    ``user_version`` 16, with one model-call row written before they existed."""
    SqliteStorageBackend(_bundle(), base_dir=tmp_path).close()
    conn = sqlite3.connect(tmp_path / "migrate.sqlite3")
    for column in _V17_COLUMNS:
        conn.execute(f'ALTER TABLE audit_ledger DROP COLUMN "{column}"')
    conn.execute(
        "INSERT INTO audit_ledger (proposal_id, timestamp, checkpoint_stage, outcome, "
        '"gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens") '
        "VALUES ('call-old', '2026-01-01T00:00:00+00:00', 'inferred', 'success', 10, 5)"
    )
    conn.execute("PRAGMA user_version = 16")
    conn.commit()
    conn.close()


def test_v16_gains_token_columns_no_rebuild(tmp_path, monkeypatch):
    _v16_store(tmp_path)

    def _boom(conn):
        raise AssertionError("rebuild_table ran on a store past the CHECK-widening step")

    monkeypatch.setattr(audit_ledger, "rebuild_table", _boom)
    storage = SqliteStorageBackend(_bundle(), base_dir=tmp_path)

    assert storage._conn.execute("PRAGMA user_version").fetchone()[0] == sqlite_backend._STORE_VERSION == 20
    columns = {r[1] for r in storage._conn.execute("PRAGMA table_info(audit_ledger)")}
    assert set(_V17_COLUMNS) <= columns
    # the old row reads its existing counts, and the new ones as NULL -- never backfilled
    [old] = [e for e in storage.query_audit() if e.proposal_id == "call-old"]
    assert (old.gen_ai_usage_input_tokens, old.gen_ai_usage_output_tokens) == (10, 5)
    assert (
        old.gen_ai_usage_cache_read_input_tokens,
        old.gen_ai_usage_cache_creation_input_tokens,
        old.gen_ai_usage_reasoning_output_tokens,
    ) == (None, None, None)
    # and a row written after the upgrade keeps all three
    storage.write_audit(
        AuditEntry(
            proposal_id="call-new", timestamp=_TS, checkpoint_stage=CheckpointStage.inferred,
            outcome=LedgerOutcome.success, gen_ai_usage_cache_read_input_tokens=4,
            gen_ai_usage_cache_creation_input_tokens=2, gen_ai_usage_reasoning_output_tokens=3,
        )
    )
    [new] = [e for e in storage.query_audit() if e.proposal_id == "call-new"]
    assert (
        new.gen_ai_usage_cache_read_input_tokens,
        new.gen_ai_usage_cache_creation_input_tokens,
        new.gen_ai_usage_reasoning_output_tokens,
    ) == (4, 2, 3)
    storage.close()


def test_v18_store_gains_suppressed_column(tmp_path):
    # A store written before `notifications.suppressed` (user_version 18): the v19 step adds the column,
    # and its rows read as delivered (suppressed = 0), so they still seed cooldown.
    ts = datetime(2026, 8, 6, 12, 0, 0, tzinfo=timezone.utc)
    storage = SqliteStorageBackend(_bundle(), base_dir=tmp_path)
    storage.write_notification(Notification(rule="r", severity=Severity.warning, text="t", ts=ts, context={}))
    storage._conn.execute("ALTER TABLE notifications DROP COLUMN suppressed")
    storage._conn.execute("PRAGMA user_version = 18")
    storage._conn.commit()
    storage.close()

    reopened = SqliteStorageBackend(_bundle(), base_dir=tmp_path)
    assert reopened._conn.execute("PRAGMA user_version").fetchone()[0] == sqlite_backend._STORE_VERSION == 20
    columns = {r[1] for r in reopened._conn.execute("PRAGMA table_info(notifications)")}
    assert "suppressed" in columns
    assert reopened.last_notification_times() == {"r": ts}

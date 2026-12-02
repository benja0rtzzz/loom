"""Audit ledger — the append-only propose -> validate -> approve -> execute
flight recorder, plus one ``inferred`` row per model-call attempt (ADR 0013,
DESIGN.md §8), and its companion :class:`ModelCallTranscript` table: each
``inferred`` row's exact prompt/answer, when ``audit.transcripts``
is on. Reached on-demand via query, never dumped wholesale (CLAUDE.md
"structured data is queried, not loaded wholesale").

Base columns (DESIGN.md §8) plus two decided additions (ADR 0013 §1, §3): the
``checkpoint_stage``/``proposal_id`` crash-recovery pair (see
:func:`recoverable_proposals`) and OpenTelemetry ``gen_ai.*``-named columns
(``gen_ai.client.operation.duration``, seconds, included). See
ADR 0013 for both, and for the transcripts table.

Both tables live in the per-bundle SQLite file (`sqlite_backend.py` owns the
connection, calling back here for DDL + row (un)packing) — one source of truth.
"""

from __future__ import annotations

import gzip
import json
import os
import sqlite3
from collections.abc import Iterable, Mapping
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, field_validator

from ..util.time import from_utc_iso, now_utc, require_utc, to_utc_iso

# OTel gen_ai.* semantic-convention column names — the single source of truth for
# both the DDL and every INSERT/SELECT below (never hand-duplicated as a literal).
GEN_AI_REQUEST_MODEL = "gen_ai.request.model"
GEN_AI_RESPONSE_MODEL = "gen_ai.response.model"
GEN_AI_USAGE_INPUT_TOKENS = "gen_ai.usage.input_tokens"
GEN_AI_USAGE_OUTPUT_TOKENS = "gen_ai.usage.output_tokens"
GEN_AI_PROVIDER_NAME = "gen_ai.provider.name"  # every provider, not just 'host'
GEN_AI_CLIENT_OPERATION_DURATION = "gen_ai.client.operation.duration"  # seconds, per attempt
GEN_AI_CONVERSATION_ID = "gen_ai.conversation.id"  # the agent session a call used (`inference.session: keep`; ADR 0013 §3)
GEN_AI_USAGE_CACHE_READ_INPUT_TOKENS = "gen_ai.usage.cache_read.input_tokens"  # prompt tokens served from cache
GEN_AI_USAGE_CACHE_CREATION_INPUT_TOKENS = "gen_ai.usage.cache_creation.input_tokens"  # prompt tokens written to cache
GEN_AI_USAGE_REASONING_OUTPUT_TOKENS = "gen_ai.usage.reasoning.output_tokens"  # reasoning tokens inside the output count

# The `validation_result` key of a call whose session was gone: the session it named is dead.
SESSION_LOST = "session_lost"


class CheckpointStage(str, Enum):
    """Where one proposal sits in propose -> validate -> approve -> execute.
    ``failed`` covers both a validation/policy rejection and an execution error —
    ``outcome`` carries which. ``inferred`` is not a proposal stage: it is the
    one row a model-call attempt writes (`core/loop.py`), terminal on its own,
    with ``outcome`` carrying the reply's verdict — the rows the ``limits``
    breaker counts (ADR 0013 §5)."""

    proposed = "proposed"  # the model's proposal, written before anything checks it
    validated = "validated"  # the registry accepted it; a parked proposal gets a second row with outcome `pending`
    approved = "approved"  # approval is given, by the gate or a release, and the handler is about to run
    executed = "executed"  # the handler ran, and its result passed the capability's `returns` when one is declared
    failed = "failed"  # the proposal was invalid or denied, or the handler or its result failed; `outcome` says which
    inferred = "inferred"  # one model-call attempt, not a proposal stage; `outcome` carries the reply's verdict


# Stages a recovery scan treats as "nothing left to resume" — see recoverable_proposals().
TERMINAL_STAGES = frozenset(
    {CheckpointStage.executed, CheckpointStage.failed, CheckpointStage.inferred}
)


class LedgerOutcome(str, Enum):
    """The closed `outcome` vocabulary a ledger row carries at the `failed`/
    parked/`executed`/`inferred` stages (ADR 0013 §2). ``invalid``/``rejected``/
    ``handler_error``/``invalid_result``/``pending`` are the five
    failure/park dispositions ADR 0013 §2 names for
    stage-4 (`safety/executor.py`); ``success`` is the executed path's own
    terminal outcome, the sixth member the same text implies but does not
    spell. An ``inferred`` row reuses ``success``/``invalid`` for an
    accepted/rejected reply and adds ``transport_error`` for a call that
    produced no reply. Graduated from scattered string literals
    per ADR 0007 §3 — a rule stated at every call site becomes a type.
    """

    invalid = "invalid"  # the proposal failed validation; on an `inferred` row, the reply was rejected
    rejected = "rejected"  # the gate denied the proposal
    pending = "pending"  # parked: the proposal waits for a human or parent release
    handler_error = "handler_error"  # the handler raised
    invalid_result = "invalid_result"  # the handler's result broke the capability's `returns` schema
    success = "success"  # the handler ran and returned; on an `inferred` row, the reply was accepted
    transport_error = "transport_error"  # a model call produced no reply


class AuditEntry(BaseModel):
    """One append-only ledger row. ``proposal_id`` correlates every stage transition
    of the same action, so a crash-recovery scan can find "the latest stage per
    proposal" without ever mutating a row in place.

    ``cycle_id`` is the plain, ungated correlator (ADR 0013 §6): the one
    `run_cycle` turn's own minted id, carried on every row it writes --
    every ``checkpoint_stage``, ``inferred`` included -- unlike ``context_ref``
    it is never gated by ``AuditConfig.payloads`` (ADR 0013 §6: "an opaque
    correlator, not payload"). Set explicitly by whoever builds the entry
    (`safety.executor.Executor`, `core.loop._LedgeredTransport`) from the id
    their own caller passed them -- never ambient instance state, so a
    `StorageBackend` reused across cycles (or by a later out-of-cycle write,
    e.g. a human release through `/proposals`) can't leak one row's id onto
    another's."""

    id: int | None = None
    proposal_id: str
    timestamp: datetime = Field(default_factory=now_utc)
    checkpoint_stage: CheckpointStage
    context_ref: str | None = None
    cycle_id: str | None = None
    model_output: dict[str, Any] | None = None
    validation_result: dict[str, Any] | None = None
    outcome: LedgerOutcome | None = None
    erasure_key_id: str | None = None
    token_usage: dict[str, Any] | None = Field(
        default=None, description="Raw provider usage payload — the sufficient-statistic capture."
    )
    gen_ai_request_model: str | None = None
    gen_ai_response_model: str | None = None
    gen_ai_usage_input_tokens: int | None = None
    gen_ai_usage_output_tokens: int | None = None
    gen_ai_provider_name: str | None = None
    gen_ai_client_operation_duration: float | None = Field(
        default=None,
        description=(
            "Wall-clock seconds of one model-call attempt, monotonic-clock "
            "measured around the call; null for every "
            "non-`inferred` row and for an `inferred` row written before the column existed."
        ),
    )
    gen_ai_conversation_id: str | None = Field(
        default=None,
        description=(
            "The coding-agent session an `inferred` row's call used (resumed, or begun there) "
            "under `inference.session: keep`; null for every other row."
        ),
    )
    gen_ai_usage_cache_read_input_tokens: int | None = Field(
        default=None,
        description=(
            "Prompt tokens an `inferred` row's call read from the provider's cache, as reported; "
            "null when the provider reported none."
        ),
    )
    gen_ai_usage_cache_creation_input_tokens: int | None = Field(
        default=None,
        description=(
            "Prompt tokens an `inferred` row's call wrote to the provider's cache, as reported; "
            "null when the provider reported none."
        ),
    )
    gen_ai_usage_reasoning_output_tokens: int | None = Field(
        default=None,
        description=(
            "Reasoning tokens an `inferred` row's call spent inside its output, as reported; "
            "null when the provider reported none."
        ),
    )

    @field_validator("timestamp")
    @classmethod
    def _require_utc(cls, dt: datetime) -> datetime:
        return require_utc(dt)  # type: ignore[return-value]  # field is required, never None


class ModelCallTranscript(BaseModel):
    """One model-call attempt's exact prompt and answer (ADR 0013 §8), kept only
    when ``AuditConfig.transcripts`` is true. Keyed to its own ``inferred`` ledger
    row by ``ledger_id`` -- the ``audit_ledger.id`` ``write_audit`` returns for it
    -- never the ledger's own ``model_output`` column: that column stays reserved
    for a *proposal*'s ``{method, params, rationale}`` at the ``proposed`` stage
    (``core.loop._LedgeredTransport._write`` deliberately writes neither
    ``model_output`` nor ``context_ref`` on an ``inferred`` row, ADR 0013 §5). A
    separate table, queried by ``ledger_id``, never loaded wholesale (CLAUDE.md
    "structured data is queried, not loaded wholesale").

    ``prompt`` is the exact message list sent (wire-shape ``{role, content}``
    dicts -- this module stays transport-neutral, so it never imports
    ``inference.types.Message`` itself; the caller serializes). ``answer`` is the
    raw completion text, or ``None`` for an attempt that raised before any reply
    existed (``transport_error``) -- the prompt is still worth keeping even then.
    """

    id: int | None = None
    ledger_id: int
    timestamp: datetime = Field(default_factory=now_utc)
    prompt: list[dict[str, Any]]
    answer: str | None = None

    @field_validator("timestamp")
    @classmethod
    def _require_utc(cls, dt: datetime) -> datetime:
        return require_utc(dt)  # type: ignore[return-value]  # field is required, never None


_TRANSCRIPT_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS idx_model_call_transcripts_ledger ON model_call_transcripts(ledger_id)"
)

# A brand-new table -- created via the same
# ``CREATE TABLE IF NOT EXISTS`` "table bootstrap" idiom `SqliteStorageBackend.
# bootstrap` already uses for every other table, not an ``ALTER TABLE`` (there is
# no old shape of this table to widen).
TRANSCRIPT_DDL = f"""
CREATE TABLE IF NOT EXISTS model_call_transcripts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ledger_id INTEGER NOT NULL,
    timestamp TEXT NOT NULL,
    prompt TEXT NOT NULL,
    answer TEXT
);
{_TRANSCRIPT_INDEX_DDL};
"""

TRANSCRIPT_INSERT_SQL = """
INSERT INTO model_call_transcripts (ledger_id, timestamp, prompt, answer) VALUES (?, ?, ?, ?)
"""


def transcript_params(t: ModelCallTranscript) -> tuple[Any, ...]:
    """``t`` -> the positional params `TRANSCRIPT_INSERT_SQL` expects."""
    return (t.ledger_id, to_utc_iso(t.timestamp), json.dumps(t.prompt), t.answer)


def row_to_transcript(row: sqlite3.Row) -> ModelCallTranscript:
    """The inverse of :func:`transcript_params` -- a raw `sqlite3.Row` -> `ModelCallTranscript`."""
    return ModelCallTranscript(
        id=row["id"],
        ledger_id=row["ledger_id"],
        timestamp=from_utc_iso(row["timestamp"]),
        prompt=json.loads(row["prompt"]),
        answer=row["answer"],
    )


def query_transcript(conn: sqlite3.Connection, ledger_id: int) -> ModelCallTranscript | None:
    """The transcript for one ``inferred`` ledger row, or ``None`` when
    ``audit.transcripts`` was off (or this row predates it). A single keyed
    lookup via the ``idx_model_call_transcripts_ledger`` index, never a scan --
    exactly one row is ever written per ``ledger_id`` (`write_transcript` is
    called at most once per `write_audit` call), but ``ORDER BY id DESC LIMIT 1``
    is the defensive read, not an assumption enforced by a ``UNIQUE`` constraint.
    """
    row = conn.execute(
        "SELECT * FROM model_call_transcripts WHERE ledger_id = ? ORDER BY id DESC LIMIT 1",
        (ledger_id,),
    ).fetchone()
    return row_to_transcript(row) if row is not None else None


def _sql_in(vocabulary: type[Enum]) -> str:
    """A closed vocabulary as the SQL ``IN`` list its column's ``CHECK`` admits —
    derived from the enum, so the two can never be spelled apart."""
    return ",".join(f"'{member.value}'" for member in vocabulary)


# The column list, shared by `DDL` and `rebuild_table` — a store written under
# an older CHECK is rebuilt from exactly this text, never a hand-copied variant.
_COLUMNS_DDL = f"""
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    proposal_id TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    checkpoint_stage TEXT NOT NULL CHECK (checkpoint_stage IN ({_sql_in(CheckpointStage)})),
    context_ref TEXT,
    cycle_id TEXT,
    model_output TEXT,
    validation_result TEXT,
    outcome TEXT CHECK (outcome IS NULL OR outcome IN ({_sql_in(LedgerOutcome)})),
    erasure_key_id TEXT,
    token_usage TEXT,
    "{GEN_AI_REQUEST_MODEL}" TEXT,
    "{GEN_AI_RESPONSE_MODEL}" TEXT,
    "{GEN_AI_USAGE_INPUT_TOKENS}" INTEGER,
    "{GEN_AI_USAGE_OUTPUT_TOKENS}" INTEGER,
    "{GEN_AI_PROVIDER_NAME}" TEXT,
    "{GEN_AI_CLIENT_OPERATION_DURATION}" REAL,
    "{GEN_AI_CONVERSATION_ID}" TEXT,
    "{GEN_AI_USAGE_CACHE_READ_INPUT_TOKENS}" INTEGER,
    "{GEN_AI_USAGE_CACHE_CREATION_INPUT_TOKENS}" INTEGER,
    "{GEN_AI_USAGE_REASONING_OUTPUT_TOKENS}" INTEGER
"""

_INDEX_DDL = "CREATE INDEX IF NOT EXISTS idx_audit_ledger_proposal ON audit_ledger(proposal_id, id)"

# The per-cycle read's own index (ADR 0005 §5): a
# historical "one cycle's ledger rows" read (`core.history`) narrows by
# `cycle_id` alone, never `proposal_id` -- `_INDEX_DDL` above doesn't serve
# that lookup. Deliberately NOT folded into `DDL` below: `cycle_id` is a
# column an old store *migrated in* (`SqliteStorageBackend._migrate`),
# so creating this index must wait until that step has run -- `sqlite_backend.
# bootstrap()` runs this statement itself, after `_migrate()`, never through
# `DDL`'s own `executescript` (which runs *before* it).
CYCLE_INDEX_DDL = "CREATE INDEX IF NOT EXISTS idx_audit_ledger_cycle ON audit_ledger(cycle_id)"

DDL = f"""
CREATE TABLE IF NOT EXISTS audit_ledger ({_COLUMNS_DDL});
{_INDEX_DDL};
"""


def rebuild_table(conn: sqlite3.Connection) -> None:
    """Recreate ``audit_ledger`` under the current `DDL` — the only way SQLite
    widens a ``CHECK`` (``inferred``/``transport_error``). Every
    row is copied by column name, verbatim; the AUTOINCREMENT high-water mark
    is carried over, so ids stay never-reused (`archive_settled` names cold
    files by id range). Runs inside the caller's transaction and commits
    nothing — `SqliteStorageBackend` keys it on ``PRAGMA user_version``."""
    columns = ", ".join(f'"{row[1]}"' for row in conn.execute("PRAGMA table_info(audit_ledger)"))
    seq = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'audit_ledger'").fetchone()
    conn.execute(f"CREATE TABLE audit_ledger_rebuild ({_COLUMNS_DDL})")
    conn.execute(
        f"INSERT INTO audit_ledger_rebuild ({columns}) SELECT {columns} FROM audit_ledger ORDER BY id"
    )
    conn.execute("DROP TABLE audit_ledger")
    conn.execute("ALTER TABLE audit_ledger_rebuild RENAME TO audit_ledger")
    conn.execute(_INDEX_DDL)
    conn.execute("DELETE FROM sqlite_sequence WHERE name = 'audit_ledger'")
    if seq is not None:
        conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('audit_ledger', ?)", (seq[0],))


INSERT_SQL = f"""
INSERT INTO audit_ledger (
    proposal_id, timestamp, checkpoint_stage, context_ref, cycle_id, model_output,
    validation_result, outcome, erasure_key_id, token_usage,
    "{GEN_AI_REQUEST_MODEL}", "{GEN_AI_RESPONSE_MODEL}",
    "{GEN_AI_USAGE_INPUT_TOKENS}", "{GEN_AI_USAGE_OUTPUT_TOKENS}",
    "{GEN_AI_PROVIDER_NAME}", "{GEN_AI_CLIENT_OPERATION_DURATION}", "{GEN_AI_CONVERSATION_ID}",
    "{GEN_AI_USAGE_CACHE_READ_INPUT_TOKENS}", "{GEN_AI_USAGE_CACHE_CREATION_INPUT_TOKENS}",
    "{GEN_AI_USAGE_REASONING_OUTPUT_TOKENS}"
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def entry_params(entry: AuditEntry) -> tuple[Any, ...]:
    """``entry`` -> the positional params `INSERT_SQL` expects (JSON-encodes the
    dict-shaped columns; leaves the rest as plain SQLite-native types)."""
    return (
        entry.proposal_id,
        to_utc_iso(entry.timestamp),
        entry.checkpoint_stage.value,
        entry.context_ref,
        entry.cycle_id,
        json.dumps(entry.model_output) if entry.model_output is not None else None,
        json.dumps(entry.validation_result) if entry.validation_result is not None else None,
        entry.outcome.value if entry.outcome is not None else None,
        entry.erasure_key_id,
        json.dumps(entry.token_usage) if entry.token_usage is not None else None,
        entry.gen_ai_request_model,
        entry.gen_ai_response_model,
        entry.gen_ai_usage_input_tokens,
        entry.gen_ai_usage_output_tokens,
        entry.gen_ai_provider_name,
        entry.gen_ai_client_operation_duration,
        entry.gen_ai_conversation_id,
        entry.gen_ai_usage_cache_read_input_tokens,
        entry.gen_ai_usage_cache_creation_input_tokens,
        entry.gen_ai_usage_reasoning_output_tokens,
    )


def row_to_entry(row: sqlite3.Row) -> AuditEntry:
    """The inverse of :func:`entry_params` — a raw `sqlite3.Row` -> `AuditEntry`."""
    return AuditEntry(
        id=row["id"],
        proposal_id=row["proposal_id"],
        timestamp=from_utc_iso(row["timestamp"]),
        checkpoint_stage=CheckpointStage(row["checkpoint_stage"]),
        context_ref=row["context_ref"],
        cycle_id=row["cycle_id"],
        model_output=json.loads(row["model_output"]) if row["model_output"] is not None else None,
        validation_result=(
            json.loads(row["validation_result"]) if row["validation_result"] is not None else None
        ),
        outcome=LedgerOutcome(row["outcome"]) if row["outcome"] is not None else None,
        erasure_key_id=row["erasure_key_id"],
        token_usage=json.loads(row["token_usage"]) if row["token_usage"] is not None else None,
        gen_ai_request_model=row[GEN_AI_REQUEST_MODEL],
        gen_ai_response_model=row[GEN_AI_RESPONSE_MODEL],
        gen_ai_usage_input_tokens=row[GEN_AI_USAGE_INPUT_TOKENS],
        gen_ai_usage_output_tokens=row[GEN_AI_USAGE_OUTPUT_TOKENS],
        gen_ai_provider_name=row[GEN_AI_PROVIDER_NAME],
        gen_ai_client_operation_duration=row[GEN_AI_CLIENT_OPERATION_DURATION],
        gen_ai_conversation_id=row[GEN_AI_CONVERSATION_ID],
        gen_ai_usage_cache_read_input_tokens=row[GEN_AI_USAGE_CACHE_READ_INPUT_TOKENS],
        gen_ai_usage_cache_creation_input_tokens=row[GEN_AI_USAGE_CACHE_CREATION_INPUT_TOKENS],
        gen_ai_usage_reasoning_output_tokens=row[GEN_AI_USAGE_REASONING_OUTPUT_TOKENS],
    )


_RECOVERABLE_SQL = """
SELECT proposal_id, checkpoint_stage FROM (
    SELECT proposal_id, checkpoint_stage,
           ROW_NUMBER() OVER (PARTITION BY proposal_id ORDER BY id DESC) AS rn
    FROM audit_ledger
) WHERE rn = 1
"""


def recoverable_proposals(conn: sqlite3.Connection) -> dict[str, CheckpointStage]:
    """``{proposal_id: latest_stage}`` for every proposal whose latest ledger row is
    NOT a terminal stage (`executed`/`failed`) — what a crash-recovery scan resumes.
    """
    cur = conn.execute(_RECOVERABLE_SQL)
    out: dict[str, CheckpointStage] = {}
    for proposal_id, stage in cur.fetchall():
        cs = CheckpointStage(stage)
        if cs not in TERMINAL_STAGES:
            out[proposal_id] = cs
    return out


_PENDING_RELEASE_SQL = """
SELECT proposal_id, checkpoint_stage, outcome FROM (
    SELECT proposal_id, checkpoint_stage, outcome,
           ROW_NUMBER() OVER (PARTITION BY proposal_id ORDER BY id DESC) AS rn
    FROM audit_ledger
) WHERE rn = 1
"""


def pending_release(conn: sqlite3.Connection) -> list[str]:
    """``proposal_id``s parked at the gate — the narrower, exact-state subset of
    `recoverable_proposals`: a `human`/`parent` gate decision writes a
    *second* ``validated`` row carrying ``outcome=pending`` (`safety/executor.py`'s
    "fail-closed by construction" branch; ADR 0013 §2 "a human gate decision parks");
    a mid-flight crash (latest row ``proposed``, no ``validated`` reached yet) is
    recoverable but not release-able — there is no `GateDecision` to act on, only
    a resumable cycle. Sorted for a deterministic listing order."""
    cur = conn.execute(_PENDING_RELEASE_SQL)
    return sorted(
        proposal_id
        for proposal_id, stage, outcome in cur.fetchall()
        if CheckpointStage(stage) is CheckpointStage.validated and outcome == LedgerOutcome.pending.value
    )


_SETTLED_BEFORE_SQL = f"""
SELECT proposal_id FROM (
    SELECT proposal_id, checkpoint_stage,
           ROW_NUMBER() OVER (PARTITION BY proposal_id ORDER BY id DESC) AS rn,
           MAX(timestamp) OVER (PARTITION BY proposal_id) AS last_ts
    FROM audit_ledger
) WHERE rn = 1 AND last_ts < ?
  AND checkpoint_stage IN ({",".join(f"'{s.value}'" for s in sorted(TERMINAL_STAGES))})
"""


def write_cold_file(rows: Iterable[Mapping[str, Any]], dest: Path) -> Path:
    """Write `rows` to `dest` as a gzip'd JSONL cold file: one JSON object per row, keyed by
    column name, stored values verbatim (:func:`row_to_entry` reads a parsed line back). The
    file is written beside `dest`, fsynced and renamed into place, so `dest` is either whole or
    absent, and a caller that removes the source afterwards has the record. Archiving an
    `audit_ledger` row anywhere (`archive_settled` here, `storage.archive_audit` for a reaped
    child's) goes through this one writer. `dest`'s folder must exist."""
    tmp = dest.with_name(dest.name + ".tmp")
    with open(tmp, "wb") as raw:
        with gzip.GzipFile(fileobj=raw, mode="wb") as gz:
            for row in rows:
                gz.write(json.dumps(dict(row), sort_keys=True).encode() + b"\n")
        raw.flush()
        os.fsync(raw.fileno())
    os.replace(tmp, dest)
    return dest


def archive_settled(conn: sqlite3.Connection, before: datetime, dest_dir: Path, stem: str) -> Path | None:
    """Move every row of each *settled* proposal -- latest stage terminal (so
    never one `recoverable_proposals` would resume) and no row at/after
    ``before`` -- out to a new gzip'd JSONL cold file in ``dest_dir``, then
    delete exactly those rows. Archived, never deleted (ADR 0013 §9): the file is
    written, fsynced, and renamed into place *before* the DELETE, so a crash
    between leaves a row in both places, never in neither. One JSON object per
    row, keyed by column name with the stored values verbatim --
    :func:`row_to_entry` reads a parsed line back. ``None`` when nothing is
    settled."""
    rows = conn.execute(
        f"SELECT * FROM audit_ledger WHERE proposal_id IN ({_SETTLED_BEFORE_SQL}) ORDER BY id",
        (to_utc_iso(before),),
    ).fetchall()
    if not rows:
        return None
    ids = [r["id"] for r in rows]
    # AUTOINCREMENT ids are never reused, so the id range names a file no
    # earlier archive can have claimed.
    dest = write_cold_file(rows, dest_dir / f"{stem}.audit-archive.{ids[0]}-{ids[-1]}.jsonl.gz")
    conn.execute("DELETE FROM audit_ledger WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(ids),))
    conn.commit()
    return dest


def query_export(
    conn: sqlite3.Connection,
    *,
    checkpoint_stage: list[CheckpointStage] | None = None,
    outcome: list[LedgerOutcome] | None = None,
) -> list[AuditEntry]:
    """SELECT-only read for the exporter engine (`src/loom/export/engine.py`):
    ``checkpoint_stage``/
    ``outcome`` IN-filters AND-compose (unset = no filter on that column). Ordered
    by ``timestamp`` ascending, ``id`` (insertion order) breaking a same-timestamp
    tie — the same tie-break ADR 0004 already names for measures — so export
    output is deterministic even when two rows share a stored timestamp. Reuses
    this module's own ``row_to_entry`` — never a second copy of the row shape.
    """
    clauses: list[str] = []
    params: list[Any] = []
    if checkpoint_stage:
        placeholders = ",".join("?" for _ in checkpoint_stage)
        clauses.append(f"checkpoint_stage IN ({placeholders})")
        params.extend(cs.value for cs in checkpoint_stage)
    if outcome:
        placeholders = ",".join("?" for _ in outcome)
        clauses.append(f"outcome IN ({placeholders})")
        params.extend(o.value for o in outcome)
    sql = "SELECT * FROM audit_ledger"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY timestamp ASC, id ASC"
    rows = conn.execute(sql, params).fetchall()
    return [row_to_entry(r) for r in rows]

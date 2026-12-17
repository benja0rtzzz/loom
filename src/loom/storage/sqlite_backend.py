"""``SqliteStorageBackend`` — the SQLite reference implementation of
:class:`~loom.storage.backend.StorageBackend` (ADR 0005, DESIGN.md §7). Stdlib
``sqlite3`` only; ``sqlite-vec`` is deliberately NOT pulled in here — nothing in
Chunk 1 needs a vector index (that's the memory/retrieval policy's concern, later
chunks).

One SQLite file per bundle, confined to Loom's own namespace (CLAUDE.md "Loom is a
tenant"): every table this module creates is prefixed with nothing special (the
whole *file* is the tenant boundary), and every DDL statement is ``CREATE ... IF
NOT EXISTS`` / additive — this module never touches a table it did not create.
"""

from __future__ import annotations

import array
import json
import logging
import math
import re
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AbstractContextManager, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from ..audit import ledger as audit_ledger
from ..contracts.adapter import OnConflict
from ..contracts.bundle import (
    HOST_TIMEZONE,
    Bundle,
    MeasureSpec,
    NotificationTransport,
    OnFull,
    Severity,
)
from ..contracts.bundle import StorageBackend as StorageEngine  # the `backend` enum (sqlite/postgres)
from ..contracts.duration import parse_duration
from ..contracts.envelope import Envelope
from ..contracts.runtime import Notification
from ..util.time import from_utc_iso, now_utc, to_utc, to_utc_iso
from .backend import (
    AuditWindowUsage,
    TokenCounts,
    turn_cycle_id,
    CycleCursor,
    CyclePage,
    KeptSession,
    ObservationCursor,
    ObservationPage,
    ObservationQueryError,
    ObservationTally,
    StorageBackend,
    SessionOwner,
    StorageFull,
    session_after,
)
from . import add_lock, cycle_lock
from .margin import compute_margin
from .records import (
    CONVERSATION_STATES,
    ConversationState,
    ChildExit,
    CycleCommandRecord,
    CycleRecord,
    DeliveryRecord,
    LimitsCap,
    LimitTripRecord,
    LineageRecord,
    NotificationRow,
    MeasureSample,
    ObjectiveOutcome,
    ObjectiveStatus,
    RevisionRecord,
    SkipRecord,
    StatsFidelity,
    StatsRow,
    StatusRecord,
    TerminalState,
    TurnRecord,
)
from .rollup import RollupPlan, RollupState, compact_observations, compile_row_predicate, describe_rollup, row_matches

_log = logging.getLogger(__name__)

DEFAULT_DATA_DIR = Path(".loom") / "data"

_FIELDS_PREFIX = "fields."

# Over-cap damping: a `compact`/`grow` breaker that fired and left
# the store still over cap stays quiet until the footprint grows another
# cap // _REARM_FRACTION bytes -- one sweep/warning per 10% of growth, not per write.
_REARM_FRACTION = 10

# Tombstone prune horizon floor: a rolled-up key is remembered at
# least this long of wall clock, or the raw window when longer.
_TOMBSTONE_MIN_FLOOR = timedelta(days=1)

# `PRAGMA user_version` is this store's schema version: 0 = written before any
# migration existed. `_migrate` runs each step a store is behind, once, in one
# transaction. 1 = the audit ledger's CHECKs admit `inferred`/`transport_error`
# -- growing either vocabulary again means a new step here. 2 =
# a nullable `cycle_id` column on every table a cycle writes to -- observations,
# status, audit_ledger, stats, notifications. 3 = the audit
# ledger gains `gen_ai.provider.name`. 4 = the audit ledger gains
# `gen_ai.client.operation.duration`; the three brand-new tables that
# step also adds (`status_history`, `limit_trips`, `notification_deliveries`)
# need no migration step of their own -- `bootstrap`'s own `CREATE TABLE IF NOT
# EXISTS` already creates a table that never existed before, on any store, old
# or new (only an ALTER on an EXISTING table needs a version-gated step). 5 =
# the `model_call_transcripts` table -- another brand-new table, same
# reason: no migration step of its own, this just records the version bump.
# `cycle_records`/`bundle_revisions` are two more brand-new tables,
# same reason again -- no step added here, `bootstrap`'s own `CREATE TABLE
# IF NOT EXISTS` already covers every store, old or new. 6 = observations
# gain `extracted`/`unextracted` (Envelope's own new columns) --
# a real ALTER on an existing table, so it needs a step. 7 = the `cycle_skips`
# table -- one more brand-new table, same reason as 4 and 5: no step of
# its own, this just records the version bump. 8 = the `cycle_commands` table,
# the same again. 9 = the `objective_state` and `child_lineage` tables, the same again.
# 10 = the audit ledger gains `gen_ai.conversation.id`, the session a kept-session call used.
# 11 = observations gain `changed_at`/`changed_cycle` (when and in which cycle a record's content
# last changed), and the `kept_session` table: the session a bundle's model calls keep.
# 12 = observations gain `unextracted_reason` (the closed reason beside each held field's text), and
# `cycle_commands` gain `error_kind`/`error_type`/`summary` (how a command ended, kept for a resend).
# 13 = the `conversations` and `turns` tables (`core.chat`) -- brand-new tables, so no step of their
# own (`bootstrap` creates them on every store); this records the version bump.
# 14 = the `turn_journal` table: one row per turn appended, in append order, the store-wide cursor
# the stream tails turns by (`turns` alone has no such order). Brand-new too, so no step of its own.
# 15 = the `conversation_session` table, one kept session per conversation -- brand-new, so no step of its own.
# 16 = `conversations` gain channel/customer/state/operator/last_turn_at/closed_at/deleted_at (ALTERs), and
# `turns.role` also admits `operator`: a CHECK cannot be altered, so the table is rebuilt (the migration's one DROP).
# 17 = the audit ledger gains the cache-read, cache-creation and reasoning token counts (ALTERs, like 10).
# 18 = `delegated_leases` gains `change_seq`, the store-wide counter every lease write stamps: the
# cursor `WS /stream` tails lease changes by. An ALTER on an existing table, so it needs a step.
# 19 = `notifications` gain `suppressed`: a firing a rule's `max_per_day` capped is stored (ADR 0010 §1)
# and delivered to no channel. An ALTER on an existing table, so it needs a step.
# 20 = `turns` gain `choice`: the option a customer picked, `{id, label}` as JSON (`core.chat`). An ALTER on
# an existing table, so it needs a step; old turns read NULL, no pick.
_STORE_VERSION = 20

# The closed `select` vocabulary: the envelope's own
# columns (including the raw `fields` JSON blob, selectable whole) plus any
# `fields.<path>` -- validated separately below. Deliberately its own constant
# rather than importing `safety.measures._ENVELOPE_COLUMNS`: that set serves a
# different, narrower concern (only columns a measure's `field`/`group_by` may
# aggregate over, no bare `fields`) and storage must not import safety at
# module level anyway (see the lazy import in `query_observations` below).
# Public (no leading underscore): the WS stream reuses this exact set
# as its connection default rather than restating the closed vocabulary a
# second place (CLAUDE.md "no second sources of truth").
SELECTABLE_ENVELOPE_COLUMNS = frozenset(
    {
        "source", "id", "type", "timestamp", "ingested_at", "timestamp_imputed", "raw_ref", "tags", "fields",
        # The cycle correlator -- a plain literal column, never a
        # generated one, so it can never collide with a `fields.<path>`-derived
        # column: every generated column is named via `_column_name` below,
        # which always prefixes `gc_` (reserved there for exactly this reason).
        "cycle_id",
        # `extracted`/`unextracted` -- for clients: a value a model
        # filled (with its snippet) or a declared field that has none yet (with
        # a reason), readable like every other envelope column, including as the
        # WS stream's default projection (which reuses this exact frozenset,
        # module docstring).
        "extracted", "unextracted", "unextracted_reason",
    }
)

# One or more dot-separated identifier segments -- the path after "fields.".
_FIELDS_PATH_RE = re.compile(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*")

_OBSERVATIONS_DDL = """
CREATE TABLE IF NOT EXISTS observations (
    source TEXT NOT NULL,
    id TEXT NOT NULL,
    type TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    ingested_at TEXT NOT NULL,
    timestamp_imputed INTEGER NOT NULL DEFAULT 0,
    fields TEXT NOT NULL DEFAULT '{}',
    extracted TEXT NOT NULL DEFAULT '{}',
    unextracted TEXT NOT NULL DEFAULT '{}',
    unextracted_reason TEXT NOT NULL DEFAULT '{}',
    tags TEXT NOT NULL DEFAULT '[]',
    raw_ref TEXT,
    cycle_id TEXT,
    changed_at TEXT,
    changed_cycle TEXT,
    PRIMARY KEY (source, id)
);
CREATE INDEX IF NOT EXISTS idx_observations_type_ts ON observations(type, timestamp);
"""

_INSERT_OBSERVATION_SQL = """
INSERT INTO observations
    (source, id, type, timestamp, ingested_at, timestamp_imputed, fields, extracted, unextracted,
     unextracted_reason, tags, raw_ref, cycle_id, changed_at, changed_cycle)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_STATUS_DDL = """
CREATE TABLE IF NOT EXISTS status (
    objective TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('pass','fail','no_data')),
    lifecycle TEXT NOT NULL DEFAULT 'active' CHECK (lifecycle IN ('active','met','expired','served')),
    evaluated_at TEXT NOT NULL,
    activated_at TEXT,
    updated_at TEXT NOT NULL,
    cycle_id TEXT
);
"""

_STATS_DDL = """
CREATE TABLE IF NOT EXISTS stats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    fidelity TEXT NOT NULL CHECK (fidelity IN ('proxy','faithful')),
    goal_present INTEGER NOT NULL CHECK (goal_present IN (0,1)),
    objective_status TEXT NOT NULL CHECK (objective_status IN ('pass','fail','no_data')),
    model TEXT,
    context_ref TEXT,
    cycle_id TEXT,
    dim INTEGER NOT NULL,
    vector BLOB NOT NULL,
    l2_norm REAL NOT NULL,
    running_count INTEGER NOT NULL,
    running_mean BLOB NOT NULL,
    running_m2 BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_stats_group ON stats(fidelity, goal_present, objective_status, id);
"""

_NOTIFICATIONS_DDL = """
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rule TEXT NOT NULL,
    severity TEXT NOT NULL CHECK (severity IN ('info','warning','critical')),
    text TEXT NOT NULL,
    ts TEXT NOT NULL,
    context TEXT NOT NULL DEFAULT '{}',
    cycle_id TEXT,
    suppressed INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_notifications_rule_ts ON notifications(rule, ts);
"""

# Append-only per-cycle objective-status history (ADR 0005 §4): `status` stays
# the latest-value view (upserted every cycle); this table gains one row per
# `write_status` call instead, so the DoD ("each of the four facts can be
# queried back, tagged with the cycle") has something to query for status
# that a plain upsert can never answer -- "what did this objective evaluate to
# three cycles ago". Never rolled up (ADR 0005 §2).
_STATUS_HISTORY_DDL = """
CREATE TABLE IF NOT EXISTS status_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    objective TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pass','fail','no_data')),
    lifecycle TEXT NOT NULL DEFAULT 'active' CHECK (lifecycle IN ('active','met','expired','served')),
    evaluated_at TEXT NOT NULL,
    activated_at TEXT,
    updated_at TEXT NOT NULL,
    cycle_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_status_history_objective ON status_history(objective, id);
"""

# Append-only durable record of a tripped `limits` breaker check
# -- today printed once by the CLI's own `_report` (`core/__main__.py`) and
# otherwise lost the moment the process exits. `cap`'s vocabulary mirrors
# `LimitsCap` (`storage/records.py`) 1:1 -- a third `Limits` cap would need a
# new step here too (ADR 0007: closed vocabularies grow additively, never a
# free string).
_LIMIT_TRIPS_DDL = """
CREATE TABLE IF NOT EXISTS limit_trips (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    cap TEXT NOT NULL CHECK (cap IN ('max_calls','max_tokens')),
    window TEXT NOT NULL,
    reason TEXT NOT NULL,
    cycle_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_limit_trips_cycle ON limit_trips(cycle_id);
"""

# Append-only per-channel delivery outcome (ADR 0010 §1: each channel's
# delivery outcome is recorded durably -- this is that table).
# `notification_id` keys to the `notifications` row
# `write_notification` returned the id for; no `FOREIGN KEY` constraint (this
# file never adds one elsewhere either -- `audit_ledger.proposal_id` is an
# uncomparable correlator for the same reason). `transport`'s CHECK mirrors
# `NotificationTransport` (`contracts/bundle.py`) 1:1.
_NOTIFICATION_DELIVERIES_DDL = """
CREATE TABLE IF NOT EXISTS notification_deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    notification_id INTEGER NOT NULL,
    channel TEXT NOT NULL,
    transport TEXT NOT NULL CHECK (transport IN ('stdout','webhook')),
    ok INTEGER NOT NULL CHECK (ok IN (0,1)),
    error TEXT,
    ts TEXT NOT NULL,
    cycle_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_notification_deliveries_notification ON notification_deliveries(notification_id);
"""

# One row per `run_cycle` turn (ADR 0005 §5): what it saw (`measures`, JSON --
# `records.MeasureSample` per entry) and what it ran under (`revision`),
# alongside each objective's status + margin (`objectives`, JSON --
# `records.ObjectiveOutcome` per entry). Never rolled up (ADR 0005 §2,
# same as `stats`/`limit_trips`): a cycle's own observed
# values are never recomputable later (unlike a measure's raw rows, nothing
# here survives in `_rollup_state`). `error` (governor SCOPE amendment) is
# non-null only when the cycle raised after this row's inputs were already
# final -- a `TransportError` mid-reasoning is the case a host hits first.
_CYCLE_RECORDS_DDL = """
CREATE TABLE IF NOT EXISTS cycle_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_id TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT NOT NULL,
    revision TEXT NOT NULL,
    measures TEXT NOT NULL,
    objectives TEXT NOT NULL,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_cycle_records_cycle ON cycle_records(cycle_id);
"""

# What one cycle skipped for streams its adapter never declared (ADR 0005 §6):
# one row per `(cycle_id, adapter, stream)` -- the count and the first-seen
# record's id, sufficient statistics rather than a row per record. The primary
# key makes "one tally per cycle, adapter and stream" unspellable to break, and
# leads with `cycle_id`, so a per-cycle read (`query_skips`) is a key search
# with no separate index (ADR 0005 §5: every `cycle_id` read is an index search); WITHOUT ROWID
# keeps it one b-tree, the whole footprint of the table. Written inside `write_cycle_record`'s own transaction, never on its own, so a
# reader sees a cycle's record and its skips together or neither. Append-only,
# never rolled up (ADR 0005 §2).
_CYCLE_SKIPS_DDL = """
CREATE TABLE IF NOT EXISTS cycle_skips (
    cycle_id TEXT NOT NULL,
    adapter TEXT NOT NULL,
    stream TEXT NOT NULL,
    count INTEGER NOT NULL CHECK (count >= 1),
    first_record_id TEXT NOT NULL,
    PRIMARY KEY (cycle_id, adapter, stream)
) WITHOUT ROWID;
"""

# A keyed run-now command (`core.commands`): the key a caller names, the cycle it
# ran, and how it ended. The PRIMARY KEY and the UNIQUE `cycle_id` make "one
# cycle per command, one command per cycle" unspellable to break. `finished_at`
# is NULL while the cycle runs and for good if its process died; `error` only ever sits
# beside `finished_at` (the CHECK). `error_kind`, `error_type` and `summary` arrive by ALTER
# on a store from before version 12, which cannot carry a CHECK, so `finish_cycle_command` writes
# them with `finished_at` and `error` alike on every store. `summary` is the result's JSON,
# kept so a resend returns what the first call did. Claimed once and
# finished once, deleted 30 days after the claim (ADR 0005 §2).
_CYCLE_COMMANDS_DDL = """
CREATE TABLE IF NOT EXISTS cycle_commands (
    key TEXT PRIMARY KEY,
    cycle_id TEXT NOT NULL UNIQUE,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    error TEXT,
    error_kind TEXT,
    error_type TEXT,
    summary TEXT,
    CHECK (error IS NULL OR finished_at IS NOT NULL)
) WITHOUT ROWID;
"""

# What the engine keeps to resolve a terminal objective (DESIGN.md §5), one row per
# objective label, written in `write_status`'s own transaction: the `condition` the
# deadline clock is pinned to, the pinned absolute `deadline_at`, the run of passing
# evaluations so far, and the bundle revision a met or expired objective resolved under.
# A row whose `condition` is NULL belongs to an objective that is no longer terminal.
# Not history: `status_history` carries each cycle's lifecycle, never these pins.
_OBJECTIVE_STATE_DDL = """
CREATE TABLE IF NOT EXISTS objective_state (
    objective TEXT PRIMARY KEY,
    condition TEXT,
    deadline_at TEXT,
    streak_since TEXT,
    streak_count INTEGER NOT NULL DEFAULT 0,
    resolved_revision TEXT
);
"""

# A conversation a customer and the agent hold (`core.chat`), append-only: a row opened once, by the
# actor that opened it. The turns are its own table, below.
_CONVERSATIONS_DDL = """
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    opened_at TEXT NOT NULL,
    opened_by TEXT NOT NULL,
    channel TEXT,
    customer TEXT,
    state TEXT NOT NULL DEFAULT 'agent' CHECK (state IN ('agent', 'waiting', 'operator')),
    operator TEXT,
    last_turn_at TEXT,
    closed_at TEXT,
    deleted_at TEXT
);
"""

# The columns version 16 adds to a `conversations` table an older store already has, as `ALTER` text.
_CONVERSATION_COLUMNS_V16 = (
    ("channel", "TEXT"),
    ("customer", "TEXT"),
    ("state", "TEXT NOT NULL DEFAULT 'agent' CHECK (state IN ('agent', 'waiting', 'operator'))"),
    ("operator", "TEXT"),
    ("last_turn_at", "TEXT"),
    ("closed_at", "TEXT"),
    ("deleted_at", "TEXT"),
)

# The index on those columns, created on every open after `_migrate` (an old store has no such column until
# its step has run): a customer's open conversation and their turn count are a SEARCH, not a SCAN. It is the
# only one: the idle sweep and an erasure read the small `conversations` and a journal once, and each index
# adds a page-sized step to a fresh store against the retention fixture's byte cap.
_CONVERSATION_INDEXES_DDL = """
CREATE INDEX IF NOT EXISTS idx_conversations_customer ON conversations(channel, customer, opened_at);
"""

# Every turn appended, in append order: `id` is the store-wide cursor (AUTOINCREMENT, never reused), and
# the row names the turn it journals by `(conversation_id, seq)`. Written in the turn's own transaction.
_TURN_JOURNAL_DDL = """
CREATE TABLE IF NOT EXISTS turn_journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    seq INTEGER NOT NULL
);
"""

# One turn of a conversation, `seq` counting from 1 per conversation (the primary key makes
# "one seq per conversation" unspellable to break). `role` is a closed vocabulary; `error` is set
# only on an agent turn that gave no reply (the CHECK-free kind string, `ErrorKind`). Written by
# `append_turn`'s single INSERT ... SELECT, so the seq and the row commit together.
_TURNS_DDL = """
CREATE TABLE IF NOT EXISTS turns (
    conversation_id TEXT NOT NULL REFERENCES conversations(id),
    seq INTEGER NOT NULL CHECK (seq >= 1),
    turn_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('customer', 'agent', 'event', 'operator')),
    text TEXT NOT NULL,
    output TEXT,
    actions TEXT,
    error TEXT,
    choice TEXT,
    ts TEXT NOT NULL,
    PRIMARY KEY (conversation_id, seq)
) WITHOUT ROWID;
"""

# The session a bundle's model calls keep (`inference.session: keep`): one row, kept up to date in
# the transaction of each `inferred` ledger row that names a session (`session_after`); a NULL `id`
# says the last one was found gone. It is a row of its own, not read off the ledger, because
# archiving settled ledger rows (ADR 0013 §9) must not end a session that is still resumed.
_KEPT_SESSION_DDL = """
CREATE TABLE IF NOT EXISTS kept_session (
    slot INTEGER PRIMARY KEY CHECK (slot = 1),
    id TEXT,
    replied_at TEXT,
    replied_cycle TEXT,
    cycle TEXT,
    failures INTEGER NOT NULL DEFAULT 0 CHECK (failures >= 0)
);
"""

# The session one conversation's turns keep (`core.chat`): one row per conversation, folded in the
# transaction of each ledger row a turn writes under it (`SessionOwner`), with the bundle revision it
# began under. A NULL `id` says the last one was found gone, as in `kept_session`.
_CONVERSATION_SESSION_DDL = """
CREATE TABLE IF NOT EXISTS conversation_session (
    conversation_id TEXT PRIMARY KEY,
    id TEXT,
    replied_at TEXT,
    replied_cycle TEXT,
    cycle TEXT,
    failures INTEGER NOT NULL DEFAULT 0 CHECK (failures >= 0),
    revision TEXT
) WITHOUT ROWID;
"""

# The delegated-execution leases (`loom.delegated.leases`): one row per lease Loom issued to a delegated
# agent. `epoch` starts at 1 and a revoke bumps it, so a policy IR stamped with an older epoch is refused;
# `revoked` says the lease was taken back. Written by its own short transactions, never inside a turn.
_DELEGATED_LEASES_DDL = """
CREATE TABLE IF NOT EXISTS delegated_leases (
    id TEXT PRIMARY KEY,
    capability TEXT NOT NULL,
    epoch INTEGER NOT NULL CHECK (epoch >= 1),
    issued_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0 CHECK (revoked IN (0, 1)),
    change_seq INTEGER NOT NULL DEFAULT 0
);
"""

# The children a parent spawned (`core.children`), one row per spawn, in the parent's own
# store. `instance` is the per-spawn identity and `alias` the one restrictions attach to.
# A row is open until `reaped_at` and `exit_state` are set together (the CHECK), once;
# whether an open row's child lives is the runner's to say, so no column records it.
# `exit_state` mirrors `ChildExit` 1:1. Never rolled up: a spawn is not recomputable.
_CHILD_LINEAGE_DDL = f"""
CREATE TABLE IF NOT EXISTS child_lineage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alias TEXT NOT NULL,
    instance TEXT NOT NULL UNIQUE,
    bundle TEXT NOT NULL,
    revision TEXT NOT NULL,
    composed_revision TEXT NOT NULL,
    handle TEXT NOT NULL,
    api TEXT,
    store TEXT,
    depth_remaining INTEGER NOT NULL CHECK (depth_remaining >= 0),
    spawned_at TEXT NOT NULL,
    reaped_at TEXT,
    exit_state TEXT CHECK (exit_state IS NULL OR exit_state IN ({",".join(f"'{e.value}'" for e in ChildExit)})),
    archive TEXT,
    CHECK ((reaped_at IS NULL) = (exit_state IS NULL))
);
CREATE INDEX IF NOT EXISTS idx_child_lineage_open ON child_lineage(reaped_at);
"""

# A `bundle.revision`'s definition (ADR 0005 §8), stored once however many
# cycles run under it -- `write_cycle_record` inserts via `INSERT OR IGNORE`
# keyed on `revision` itself (the content hash, `contracts/bundle.py`), so
# "once" holds by construction rather than a caller-side existence check.
_BUNDLE_REVISIONS_DDL = """
CREATE TABLE IF NOT EXISTS bundle_revisions (
    revision TEXT PRIMARY KEY,
    definition TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
"""

_GENERATED_COLUMNS_META_DDL = """
CREATE TABLE IF NOT EXISTS _loom_generated_columns (
    path TEXT PRIMARY KEY,
    column_name TEXT NOT NULL UNIQUE
);
"""

_ROLLUP_STATE_DDL = """
CREATE TABLE IF NOT EXISTS _rollup_state (
    measure TEXT NOT NULL,
    group_key TEXT NOT NULL DEFAULT '',
    preserve TEXT NOT NULL,
    value_num REAL,
    value_num2 REAL,
    value_text TEXT,
    value_ts TEXT,
    PRIMARY KEY (measure, group_key)
);
"""

# Keys `compact_observations` rolled up; written and pruned there,
# consulted by `write_envelope`. `seen_gen` indexed: every sweep and every
# tombstone hit reads its MAX.
_ROLLED_UP_KEYS_DDL = """
CREATE TABLE IF NOT EXISTS _rolled_up_keys (
    source TEXT NOT NULL,
    id TEXT NOT NULL,
    seen_gen INTEGER NOT NULL,
    PRIMARY KEY (source, id)
);
CREATE INDEX IF NOT EXISTS idx_rolled_up_keys_gen ON _rolled_up_keys(seen_gen);
CREATE TABLE IF NOT EXISTS _rolled_up_gens (
    gen INTEGER PRIMARY KEY,
    swept_at TEXT NOT NULL
);
"""


def _resolve_db_path(
    bundle: Bundle, base_dir: str | Path | None, *, create: bool = True
) -> Path:
    """``storage.options["path"]`` wins when set; otherwise ``<base_dir>/<name>.sqlite3``
    (``base_dir`` defaults to ``./.loom/data`` — Loom's own namespace, never a path it
    did not create). Neither the schema's `StorageConfig.location` (the local/remote
    guardrail) nor any other Bundle field carries a filesystem path today, so this
    resolution rule is this module's own design decision, not a restated schema field.
    ``create=False`` only resolves (``workspace.py`` asks where the store lives without
    creating anything); a store opening itself always creates.
    """
    # `options` is `dict` (not `Optional`), `Field(default_factory=dict)` — Pydantic
    # guarantees a real dict here, never None, so there is nothing to coalesce.
    configured = bundle.storage.options.get("path")
    if configured:
        return Path(configured).expanduser()
    root = Path(base_dir) if base_dir is not None else DEFAULT_DATA_DIR
    if create:
        root.mkdir(parents=True, exist_ok=True)
    return root / f"{bundle.name}.sqlite3"


def _extract_field_paths(measures: dict[str, MeasureSpec]) -> set[str]:
    """Every literal ``fields.<path>`` a measure's ``field``/``group_by`` names
    (v0 scope: CEL-embedded ``fields.*`` refs inside ``filter``/``of`` are a
    nice-to-have, not required)."""
    paths: set[str] = set()
    for m in measures.values():
        refs: list[str] = []
        if m.field:
            refs.append(m.field)
        if m.group_by:
            refs.extend(m.group_by if isinstance(m.group_by, list) else [m.group_by])
        for r in refs:
            if r.startswith(_FIELDS_PREFIX):
                paths.add(r[len(_FIELDS_PREFIX) :])
    return paths


def _column_name(path: str, taken: set[str]) -> str:
    # The `gc_` prefix is this table's reservation scheme: every generated
    # (field-derived) column carries it, so it can never collide with a plain
    # literal system column added later -- none of those are ever named
    # `gc_*` (the `cycle_id` column relies on exactly this when it reserves
    # a literal column of its own, `SELECTABLE_ENVELOPE_COLUMNS` above).
    base = "gc_" + re.sub(r"[^0-9a-zA-Z_]", "_", path)
    name, n = base, 1
    while name in taken:
        n += 1
        name = f"{base}_{n}"
    return name


def _select_expr(ref: str, generated_columns: dict[str, str]) -> str:
    """One ``query_observations`` ``select`` entry -> its SQL expression, aliased
    to ``ref`` itself so the result row's key matches what the caller asked for.
    Raises `ObservationQueryError` for anything outside the closed vocabulary
    (`SELECTABLE_ENVELOPE_COLUMNS` plus a well-formed ``fields.<path>``) --
    checked before any query runs, so an unknown selection never touches the DB."""
    if ref in SELECTABLE_ENVELOPE_COLUMNS:
        return f'"{ref}"'
    path = ref[len(_FIELDS_PREFIX) :] if ref.startswith(_FIELDS_PREFIX) else None
    if path and _FIELDS_PATH_RE.fullmatch(path):
        col = generated_columns.get(path)
        # Watch: selection must work whether or not a generated
        # column exists for this path yet -- fall back to inline `json_extract`
        # (mirrors `safety.measures._value_sql`'s same fallback) rather than
        # requiring `_reconcile_generated_columns` to have run for it.
        expr = f'"{col}"' if col else "json_extract(fields, '$.{}')".format(path.replace("'", "''"))
        return f'{expr} AS "{ref}"'
    raise ObservationQueryError(
        f"unknown selection {ref!r}; use one of {sorted(SELECTABLE_ENVELOPE_COLUMNS)} "
        "or 'fields.<path>'"
    )


def _decode_selected(ref: str, value: Any) -> Any:
    """One selected raw SQLite value -> its Python-native form, matching
    `get_envelope`'s own decoding for envelope columns; a ``fields.<path>``
    value passes through exactly as `json_extract` (or the generated column
    mirroring it) already produced -- the same scalar a generated column
    stores, never re-decoded."""
    if ref in ("timestamp", "ingested_at"):
        return from_utc_iso(value) if value is not None else None
    if ref == "timestamp_imputed":
        return bool(value)
    if ref == "tags":
        return json.loads(value) if value is not None else []
    if ref in ("fields", "extracted", "unextracted", "unextracted_reason"):
        return json.loads(value) if value is not None else {}
    return value


def _same_content(stored: sqlite3.Row, new: Envelope, timestamp: str, fields: str) -> bool:
    """Whether `new` says what the stored row says to a reader of the log: the type, the fields and the
    event time (an imputed time is the arrival time, so two imputed ones are the same), as the context
    layer shows them. Not `core.loop._same_record`: that one decides a resend is dropped, this one
    only whether the row's `changed_at` moves."""
    return (
        stored["type"] == new.type
        and stored["fields"] == fields
        and (stored["timestamp"] == timestamp or (bool(stored["timestamp_imputed"]) and new.timestamp_imputed))
    )


def _turn_of(r: sqlite3.Row) -> TurnRecord:
    """One `turns` row as its record: the JSON columns decoded, the timestamp read back."""
    return TurnRecord(
        conversation_id=r["conversation_id"], seq=r["seq"], turn_id=r["turn_id"], role=r["role"],
        text=r["text"],
        output=json.loads(r["output"]) if r["output"] is not None else None,
        actions=json.loads(r["actions"]) if r["actions"] is not None else None,
        error=r["error"],
        choice=json.loads(r["choice"]) if r["choice"] is not None else None,
        ts=from_utc_iso(r["ts"]),
    )


def _kept_from_row(row: sqlite3.Row | None) -> KeptSession | None:
    """A kept-session row as `KeptSession`; a row with no id (its session found gone) is no session."""
    if row is None or row["id"] is None:
        return None
    replied_at = from_utc_iso(row["replied_at"]) if row["replied_at"] is not None else None
    revision = row["revision"] if "revision" in row.keys() else None
    return KeptSession(row["id"], replied_at, row["replied_cycle"], row["cycle"], row["failures"], revision)


class SqliteStorageBackend(StorageBackend):
    """stdlib-``sqlite3`` reference implementation — one file per bundle."""

    def __init__(
        self,
        bundle: Bundle,
        base_dir: str | Path | None = None,
        *,
        read_only: bool = False,
        shared_across_threads: bool = False,
    ) -> None:
        if bundle.storage.backend is not StorageEngine.sqlite:
            raise ValueError(
                f"SqliteStorageBackend requires storage.backend='sqlite', got "
                f"'{bundle.storage.backend.value}'"
            )
        self.path = _resolve_db_path(bundle, base_dir)
        self.read_only = read_only
        # The retention circuit breaker (`_enforce_retention`) reads this on every
        # `write_envelope` call — kept in sync by `bootstrap()` too, since that is
        # the documented re-sync entry point when a bundle revision's measures
        # change.
        self._bundle = bundle
        # Over-cap damping: `_enforce_retention` stays quiet while
        # the footprint is below this; `None` = armed.
        self._breaker_quiet_below: int | None = None
        # Steady-state rollup damping: no sweep before this instant;
        # `None` = the next write sweeps.
        self._next_sweep_at: datetime | None = None
        # `shared_across_threads=True` (the Agent API's own construction,
        # `api/lazy_storage.py`) means this instance is handed to FastAPI, which
        # dispatches sync route functions -- and `api/stream.py`'s
        # `asyncio.to_thread` calls -- onto a different OS thread per call. Only
        # that caller needs `check_same_thread=False`, and only that caller needs
        # the linked SQLite library to itself be thread-safe ("serialized" mode,
        # `sqlite3.threadsafety == 3`) -- checked below, not just narrated in a
        # comment (CLAUDE.md discriminator: a rule stated twice becomes a hook,
        # test, or type; here, a check). Every other caller (the CLI's
        # `run_cycle`, an embedding host calling `run_cycle`/`release.py` from one
        # serial queue) never shares this connection across threads,
        # so it opens with `check_same_thread=True` and needs no particular
        # `threadsafety`: Python itself then refuses cross-thread use, failing
        # loudly instead of silently corrupting the store on a platform (iOS)
        # whose system SQLite is multi-thread (ADR 0012: a host's platform
        # narrows Loom only where a capability is missing).
        self.shared_across_threads = shared_across_threads
        if shared_across_threads and sqlite3.threadsafety != 3:
            raise ValueError(
                "sqlite3.threadsafety="
                f"{sqlite3.threadsafety}, not 3 (serialized) — this Python's linked "
                "SQLite was not built thread-safe, so SqliteStorageBackend cannot "
                "safely share one connection across FastAPI's threadpool "
                "(check_same_thread=False below). Use a Python built against a "
                "serialized-mode libsqlite3, or construct without "
                "shared_across_threads=True."
            )
        if read_only:
            # A `mode=ro` URI connection -- the same idiom `export.engine`'s
            # ledger-only open already established -- makes "this connection
            # cannot write" mechanically true (SQLite itself refuses any write
            # on it), not merely asserted by a wrapper. `mode=ro` also refuses
            # to create a missing file, unlike the write-mode `sqlite3.connect`
            # below -- exactly the behavior wanted here: a read-only open
            # against a bundle whose loop has never run is a clear error,
            # never a silently-created empty store.
            try:
                self._conn = sqlite3.connect(
                    self._read_only_uri(), uri=True, check_same_thread=not shared_across_threads
                )
                self._conn.row_factory = sqlite3.Row
                # `mode=ro` connect() itself can succeed lazily; force the file
                # open now so a missing file fails here, not on the caller's
                # first query.
                self._conn.execute("SELECT 1")
            except sqlite3.OperationalError as exc:
                raise ValueError(
                    f"no storage found at {self.path} for bundle '{bundle.name}' -- "
                    "read-only open requires an existing file (it never creates "
                    "one); has `python -m loom.core` ever run against this bundle?"
                ) from exc
            # Generated columns / all tables were written by whichever write-mode
            # process created this file -- a read-only connection cannot run DDL,
            # so `bootstrap` (CREATE TABLE / ALTER TABLE) is never called here.
        else:
            self._conn = sqlite3.connect(
                str(self.path), check_same_thread=not shared_across_threads
            )
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self.bootstrap(bundle)

    def _read_only_uri(self) -> str:
        return f"file:{quote(str(self.path))}?mode=ro"

    # --- bootstrap / generated columns ----------------------------------------

    def bootstrap(self, bundle: Bundle) -> None:
        self._bundle = bundle
        # No table yet = a new store: the DDL below creates it at `_STORE_VERSION`.
        fresh = self._conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'").fetchone() is None
        self._conn.executescript(_OBSERVATIONS_DDL)
        self._conn.executescript(_STATUS_DDL)
        self._conn.executescript(audit_ledger.DDL)
        self._conn.executescript(audit_ledger.TRANSCRIPT_DDL)
        self._conn.executescript(_STATS_DDL)
        self._conn.executescript(_NOTIFICATIONS_DDL)
        self._conn.executescript(_STATUS_HISTORY_DDL)
        self._conn.executescript(_LIMIT_TRIPS_DDL)
        self._conn.executescript(_NOTIFICATION_DELIVERIES_DDL)
        self._conn.executescript(_CYCLE_RECORDS_DDL)
        self._conn.executescript(_BUNDLE_REVISIONS_DDL)
        self._conn.executescript(_CYCLE_SKIPS_DDL)
        self._conn.executescript(_CYCLE_COMMANDS_DDL)
        self._conn.executescript(_OBJECTIVE_STATE_DDL)
        self._conn.executescript(_KEPT_SESSION_DDL)
        self._conn.executescript(_CONVERSATION_SESSION_DDL)
        self._conn.executescript(_CONVERSATIONS_DDL)
        self._conn.executescript(_TURNS_DDL)
        self._conn.executescript(_TURN_JOURNAL_DDL)
        self._conn.executescript(_CHILD_LINEAGE_DDL)
        self._conn.executescript(_DELEGATED_LEASES_DDL)
        self._conn.executescript(_GENERATED_COLUMNS_META_DDL)
        self._conn.executescript(_ROLLUP_STATE_DDL)
        self._conn.executescript(_ROLLED_UP_KEYS_DDL)
        if fresh:
            self._conn.execute(f"PRAGMA user_version = {_STORE_VERSION}")
        self._conn.commit()
        self._migrate()
        # Per-cycle reads over months of cycles (ADR 0005 §5): `cycle_id` is now
        # indexed on every table a per-cycle read narrows by, so `core.history`'s own queries stay a `SEARCH ...
        # USING INDEX` as the store grows, never a `SCAN` of the whole
        # table/ledger. Run here, after `_migrate()`, not folded into the
        # per-table DDL above (`_OBSERVATIONS_DDL`/`audit_ledger.DDL`) or
        # into `_migrate`'s own version ladder: an old store's `cycle_id`
        # column on `observations`/`audit_ledger` doesn't exist until the
        # ALTER/rebuild step just above runs, and `_migrate` returns early
        # once a store is already at `_STORE_VERSION` -- this must still run
        # on *every* open, unconditionally, to retrofit a store written
        # before this issue landed (same `CREATE INDEX IF NOT EXISTS`
        # idiom `_OBSERVATIONS_DDL`'s own `idx_observations_type_ts` already
        # uses, just placed after the column it indexes is guaranteed to
        # exist). `status_history`'s `cycle_id` has no such ordering
        # dependency (the table was introduced already carrying it) but
        # lives here too -- one place for every cycle_id index.
        # `cycle_records` is already keyed by `cycle_id`
        # (`idx_cycle_records_cycle`) -- nothing to add there.
        self._conn.executescript(
            "CREATE INDEX IF NOT EXISTS idx_observations_cycle ON observations(cycle_id);"
            "CREATE INDEX IF NOT EXISTS idx_status_history_cycle ON status_history(cycle_id);"
            f"{audit_ledger.CYCLE_INDEX_DDL};"
            f"{_CONVERSATION_INDEXES_DDL}"
        )
        self._conn.commit()
        self._reconcile_generated_columns(bundle.measures)

    def _migrate(self) -> None:
        """Bring a store written by an older Loom up to `_STORE_VERSION`. Only
        a table rebuild changes a ``CHECK`` in SQLite, and DDL there is
        transactional: the rebuild and the version bump commit together or not
        at all. ``BEGIN IMMEDIATE`` takes the write lock before the version is
        re-read, so two processes opening one old store migrate it once."""
        if self._conn.execute("PRAGMA user_version").fetchone()[0] >= _STORE_VERSION:
            return
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            version = self._conn.execute("PRAGMA user_version").fetchone()[0]
            if version < 1:
                audit_ledger.rebuild_table(self._conn)
            if version < 2:
                # cycle_id: nullable on every table a cycle
                # writes to. Checked per table, not inferred from `version`,
                # against a duplicate-column error: `audit_ledger` may already
                # carry it when the `version < 1` rebuild above just ran under
                # the current `_COLUMNS_DDL` (which already includes it).
                for table in ("observations", "status", "audit_ledger", "stats", "notifications"):
                    self._add_column_if_absent(table, "cycle_id", "TEXT")
            if version < 3:
                # gen_ai.provider.name: same idempotent helper as
                # cycle_id above -- a 0 -> 3 jump already has it via the
                # version-0 rebuild's current `_COLUMNS_DDL`, so this is a
                # safe no-op in that case rather than a duplicate-column error.
                self._add_column_if_absent("audit_ledger", audit_ledger.GEN_AI_PROVIDER_NAME, "TEXT")
            if version < 4:
                # gen_ai.client.operation.duration: same idempotent
                # helper as cycle_id/gen_ai.provider.name above -- a 0 -> 4
                # jump already has it via the version-0 rebuild's current
                # `_COLUMNS_DDL`, a safe no-op in that case. `status_history`/
                # `limit_trips`/`notification_deliveries` need no step here:
                # `bootstrap`'s own `CREATE TABLE IF NOT EXISTS`, run before
                # `_migrate` on every open, already created them fresh.
                self._add_column_if_absent(
                    "audit_ledger", audit_ledger.GEN_AI_CLIENT_OPERATION_DURATION, "REAL"
                )
            if version < 5:
                # model_call_transcripts: a brand-new table, not an
                # ALTER TABLE -- `bootstrap()`'s own `CREATE TABLE IF NOT
                # EXISTS` (via `audit_ledger.TRANSCRIPT_DDL`) already created
                # it above, for every store regardless of version, before
                # `_migrate` ever runs. Nothing to do here but let the
                # version bump below record that every store at
                # `_STORE_VERSION` has it.
                pass
            if version < 6:
                # extracted/unextracted: same idempotent helper
                # as cycle_id above -- a 0 -> 6 jump already has both columns
                # via the version-0 rebuild's current `_OBSERVATIONS_DDL`, a
                # safe no-op in that case.
                self._add_column_if_absent("observations", "extracted", "TEXT NOT NULL DEFAULT '{}'")
                self._add_column_if_absent("observations", "unextracted", "TEXT NOT NULL DEFAULT '{}'")
            if version < 7:
                # cycle_skips: a brand-new table, not an ALTER TABLE --
                # `bootstrap()`'s own `CREATE TABLE IF NOT EXISTS` already
                # created it above, for every store regardless of version,
                # before `_migrate` ever runs (same as v4's and v5's tables).
                # Nothing to do here but let the version bump below record that
                # every store at `_STORE_VERSION` has it.
                pass
            if version < 10:
                # gen_ai.conversation.id: the same idempotent helper as the other
                # ledger columns -- a rebuilt store already has it.
                self._add_column_if_absent("audit_ledger", audit_ledger.GEN_AI_CONVERSATION_ID, "TEXT")
            if version < 11:
                # changed_at/changed_cycle: a record read before the columns existed last changed
                # when it was last written. (`kept_session` is a brand-new table: bootstrap made it.)
                self._add_column_if_absent("observations", "changed_at", "TEXT")
                self._add_column_if_absent("observations", "changed_cycle", "TEXT")
                self._conn.execute(
                    "UPDATE observations SET changed_at = ingested_at, changed_cycle = cycle_id WHERE changed_at IS NULL"
                )
            if version < 12:
                # unextracted_reason: a record held before reasons were recorded reads each held
                # field as `unrecorded` (Envelope fills it), so the default '{}' needs no backfill.
                # How a command ended is kept beside its row for a resend; old rows read NULL.
                self._add_column_if_absent("observations", "unextracted_reason", "TEXT NOT NULL DEFAULT '{}'")
                for column in ("error_kind", "error_type", "summary"):
                    self._add_column_if_absent("cycle_commands", column, "TEXT")
            if version < 16:
                for column, sql_type in _CONVERSATION_COLUMNS_V16:
                    self._add_column_if_absent("conversations", column, sql_type)
                self._rebuild_turns_for_operator()
                # a conversation with turns is as idle as its newest turn, never as old as its opening
                self._conn.execute(
                    "UPDATE conversations SET last_turn_at = "
                    "(SELECT MAX(ts) FROM turns WHERE turns.conversation_id = conversations.id) "
                    "WHERE last_turn_at IS NULL"
                )
            if version < 17:
                # The three token counts: the same idempotent helper as the other ledger
                # columns -- a store rebuilt under the version-0 step already carries them.
                for column in (
                    audit_ledger.GEN_AI_USAGE_CACHE_READ_INPUT_TOKENS,
                    audit_ledger.GEN_AI_USAGE_CACHE_CREATION_INPUT_TOKENS,
                    audit_ledger.GEN_AI_USAGE_REASONING_OUTPUT_TOKENS,
                ):
                    self._add_column_if_absent("audit_ledger", column, "INTEGER")
            if version == 17:
                # change_seq: only a store at 17 can hold `delegated_leases` without it (the table came after 17;
                # an older store's bootstrap creates it whole). Rows written before it read 0, never tailed.
                self._add_column_if_absent("delegated_leases", "change_seq", "INTEGER NOT NULL DEFAULT 0")
            if version < 19:
                # suppressed: a firing capped by `max_per_day`, stored for the record and never delivered.
                # Old rows read 0 -- every one of them was delivered.
                self._add_column_if_absent("notifications", "suppressed", "INTEGER NOT NULL DEFAULT 0")
            if version < 20:
                # choice: a customer's pick, NULL on every turn written before it (no pick).
                self._add_column_if_absent("turns", "choice", "TEXT")
            if version < _STORE_VERSION:
                self._conn.execute(f"PRAGMA user_version = {_STORE_VERSION}")
            self._conn.commit()
        except BaseException:
            self._conn.rollback()
            raise

    def _rebuild_turns_for_operator(self) -> None:
        """Widen `turns.role` to admit `operator`: create the new table, copy every row, drop the old one,
        rename. Runs inside `_migrate`'s transaction, so a failure leaves the old table whole. Skipped
        when the stored DDL already admits the role (a store `bootstrap` just made)."""
        (ddl,) = self._conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'turns'").fetchone()
        if "'operator'" in ddl:
            return
        self._conn.execute("DROP TABLE IF EXISTS turns_v16")
        self._conn.execute(_TURNS_DDL.replace("CREATE TABLE IF NOT EXISTS turns", "CREATE TABLE turns_v16"))
        self._conn.execute(
            "INSERT INTO turns_v16 (conversation_id, seq, turn_id, role, text, output, actions, error, ts) "
            "SELECT conversation_id, seq, turn_id, role, text, output, actions, error, ts FROM turns"
        )
        self._conn.execute("DROP TABLE turns")
        self._conn.execute("ALTER TABLE turns_v16 RENAME TO turns")

    def _add_column_if_absent(self, table: str, column: str, sql_type: str) -> None:
        """A nullable ``ALTER TABLE ADD COLUMN``, skipped when ``column``
        already exists -- idempotent per table rather than inferred from the
        store's `PRAGMA user_version` (the `cycle_id` step): a
        rebuild-then-add sequence within one `_migrate` pass can leave a
        table already carrying the column the next step would otherwise
        blindly re-add, which SQLite refuses as a duplicate-column error."""
        columns = {row[1] for row in self._conn.execute(f"PRAGMA table_info({table})")}
        if column not in columns:
            self._conn.execute(f'ALTER TABLE {table} ADD COLUMN "{column}" {sql_type}')

    def _reconcile_generated_columns(self, measures: dict[str, MeasureSpec]) -> None:
        desired = _extract_field_paths(measures)
        existing = dict(self._conn.execute("SELECT path, column_name FROM _loom_generated_columns").fetchall())
        to_add = desired - existing.keys()
        to_drop = existing.keys() - desired
        taken = set(existing.values())
        for path in sorted(to_add):
            colname = _column_name(path, taken)
            taken.add(colname)
            json_path_sql = ("$." + path).replace("'", "''")
            self._conn.execute(
                f'ALTER TABLE observations ADD COLUMN "{colname}" '
                f"GENERATED ALWAYS AS (json_extract(fields, '{json_path_sql}')) VIRTUAL"
            )
            self._conn.execute(f'CREATE INDEX IF NOT EXISTS "idx_{colname}" ON observations("{colname}")')
            self._conn.execute(
                "INSERT INTO _loom_generated_columns (path, column_name) VALUES (?, ?)", (path, colname)
            )
        for path in sorted(to_drop):
            colname = existing[path]
            # A generated column is derived from `fields`; dropping it loses no data.
            self._conn.execute(f'DROP INDEX IF EXISTS "idx_{colname}"')
            self._conn.execute(f'ALTER TABLE observations DROP COLUMN "{colname}"')
            self._conn.execute("DELETE FROM _loom_generated_columns WHERE path = ?", (path,))
        if to_add or to_drop:
            self._conn.commit()

    def generated_columns(self, conn: sqlite3.Connection | None = None) -> dict[str, str]:
        """``{fields.<path> suffix: column_name}`` currently materialized — test/inspection hook,
        and read by a snapshot on its own connection (`compute_measures`)."""
        return dict((conn or self._conn).execute("SELECT path, column_name FROM _loom_generated_columns").fetchall())

    # --- retention circuit breaker --------------------------------

    def _disk_bytes(self) -> int:
        """The tenant's on-disk footprint for this one SQLite file — the main
        file plus its WAL/SHM sidecars (``journal_mode=WAL`` means committed
        rows can live in ``-wal`` for a while before a checkpoint folds them
        into the main file, so a main-file-only count would under-report a
        real, already-committed disk cost)."""
        total = self.path.stat().st_size if self.path.exists() else 0
        for suffix in ("-wal", "-shm"):
            sidecar = self.path.with_name(self.path.name + suffix)
            if sidecar.exists():
                total += sidecar.stat().st_size
        return total

    def _stated_raw_window(self) -> timedelta | None:
        """``retention.raw_window`` when set; otherwise derived from the longest
        declared measure *reach* (`MeasureSpec.reach`: ``window + offset`` -- a
        shifted window scans back that far -- or a calendar ``period``'s longest
        span; the same floor `Bundle._validate_and_derive` enforces against an
        explicit ``raw_window``, which is where the ``None`` case actually gets
        *derived*). ``None`` when neither exists: the bundle states no window at
        all, so steady-state rollup never runs. A period measure that
        left this out would let a sweep roll up the very rows it still reads."""
        raw_window = self._bundle.storage.retention.raw_window
        if raw_window is not None:
            return parse_duration(raw_window)
        reaches = [r for m in self._bundle.measures.values() if (r := m.reach()) is not None]
        return max(reaches) if reaches else None

    def _effective_raw_window(self) -> timedelta:
        """The breaker's cutoff lag: `_stated_raw_window`, or zero when there is
        none -- nothing needs raw rows kept, so an over-cap `compact` may roll up
        everything older than `now`."""
        return self._stated_raw_window() or timedelta(0)

    def _steady_state_rollup(self, now: datetime) -> None:
        """``raw_window`` honored without cap pressure: roll up rows
        older than the declared or derived window, at most once per
        `_REARM_FRACTION` of that window (the breaker's damping, in wall clock),
        so a cycle's writes trigger one sweep, not one per write. No window
        stated -> no sweep: a derived zero would empty the hot tier and
        ``/observations`` every cycle."""
        window = self._stated_raw_window()
        if not window:
            return
        if self._next_sweep_at is not None and now < self._next_sweep_at:
            return
        self._sweep(self._bundle.measures, now - window, now)
        self._next_sweep_at = now + window / _REARM_FRACTION

    def _reclaim(self) -> None:
        """Hand freed pages back to the filesystem: a DELETE alone leaves the
        file (and its WAL) at their high-water size, so `_disk_bytes` would never
        see a sweep's effect. Breaker-only (already damped): VACUUM rewrites the file."""
        self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self._conn.execute("VACUUM")
        self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def _enforce_retention(self, now: datetime) -> None:
        """The storage circuit breaker's single choke point: every
        `write_envelope` call passes through here first. Checked *before* this
        write's own bytes land, so `block` can refuse the write itself rather
        than accept it and complain after the fact. Over-cap `compact`/`grow`
        act once, then stay quiet until the footprint grows another
        `_REARM_FRACTION` of the cap -- the degenerate over-cap
        steady state must not sweep or warn on every write."""
        retention = self._bundle.storage.retention
        cap = int(retention.max_bytes)
        size = self._disk_bytes()
        if size < cap:
            self._breaker_quiet_below = None
            return
        if retention.on_full is OnFull.block:
            raise StorageFull(
                f"storage at {self.path} is at/over its retention.max_bytes cap "
                f"({cap} bytes) and on_full='block' -- write refused; "
                "compact the store, raise max_bytes, or switch on_full to 'compact'/'grow'"
            )
        if self._breaker_quiet_below is not None and size < self._breaker_quiet_below:
            return
        if retention.on_full is OnFull.compact:
            self._sweep(self._bundle.measures, now - self._effective_raw_window(), now)
            self._reclaim()
            if self._disk_bytes() >= cap:
                self._archive_audit(now)
            size = self._disk_bytes()
            if size < cap:
                self._breaker_quiet_below = None
                return
            _log.warning(
                "storage at %s is still at/over its retention.max_bytes cap (%d bytes) after "
                "observation rollup and audit archival -- what remains is live (raw window, "
                "limits window, unsettled proposals) or never compacts (stats, notifications); "
                "raise max_bytes or export/prune by hand. Next attempt after %d more bytes",
                self.path, cap, cap // _REARM_FRACTION,
            )
        else:
            # OnFull.grow: ignore the cap, keep writing, warn loudly.
            _log.warning(
                "storage at %s is at/over its retention.max_bytes cap (%d bytes) and "
                "on_full='grow' -- writing anyway; raise max_bytes or switch on_full to "
                "'compact'/'block' to bound disk usage. Next warning after %d more bytes",
                self.path, cap, cap // _REARM_FRACTION,
            )
        self._breaker_quiet_below = size + cap // _REARM_FRACTION

    def _archive_audit(self, now: datetime) -> None:
        """`OnFull.compact`'s second step: settled ledger rows older than
        ``limits.window`` go to a cold file beside the store (`audit.ledger.
        archive_settled`). The limits window stays hot because
        `audit_window_usage` counts it -- archiving it would reopen a tripped
        breaker."""
        before = now - parse_duration(self._bundle.limits.window)
        archive = audit_ledger.archive_settled(self._conn, before, self.path.parent, self.path.name)
        if archive is None:
            return
        self._reclaim()
        _log.warning(
            "storage at %s hit its retention.max_bytes cap; settled audit-ledger rows were "
            "archived to %s -- export or move it: the cold file is outside the store and "
            "outside the cap",
            self.path, archive,
        )

    # --- observation log ----------------------------------------------------------

    def write_envelope(
        self,
        envelope: Envelope,
        on_conflict: OnConflict = OnConflict.update,
        *,
        now: datetime | None = None,
        cycle_id: str | None = None,
    ) -> None:
        if envelope.pending_extraction is not None:
            # Illegal states unspellable (ADR 0007 §1): a record mid gate/`_consume`
            # handshake (ADR 0001 §8) must never be mistaken for a finished
            # observation -- refuse rather than silently drop or store it
            # half-resolved, whichever path yields one (a caller that skips
            # `_consume`, a bug that forgets to clear it).
            raise ValueError(
                f"envelope {envelope.source}/{envelope.id} still has pending_extraction "
                f"set ({sorted(envelope.pending_extraction.fields)}) -- resolve it "
                "(core/loop.py::_consume) before writing"
            )
        now = to_utc(now) if now is not None else now_utc()
        self._enforce_retention(now)
        self._steady_state_rollup(now)
        # After both sweeps, not before: either may have just rolled up this key.
        if self._suppress_rolled_up(envelope.source, envelope.id):
            return
        timestamp, ingested_at = to_utc_iso(envelope.timestamp), to_utc_iso(envelope.ingested_at)
        fields = json.dumps(envelope.fields, sort_keys=True)
        # When and in which cycle this content last changed: this write's, unless the record is
        # re-read unchanged (a polled source yields every record each cycle) -- then the stored
        # pair stands, which is how a reader that saw it before tells it from news.
        changed_at, changed_cycle = ingested_at, cycle_id
        stored = self._conn.execute(
            "SELECT type, timestamp, timestamp_imputed, fields, changed_at, changed_cycle "
            "FROM observations WHERE source = ? AND id = ?",
            (envelope.source, envelope.id),
        ).fetchone()
        if stored is not None and stored["changed_at"] is not None and _same_content(stored, envelope, timestamp, fields):
            changed_at, changed_cycle = stored["changed_at"], stored["changed_cycle"]
        row = (
            envelope.source,
            envelope.id,
            envelope.type,
            timestamp,
            ingested_at,
            int(envelope.timestamp_imputed),
            fields,
            json.dumps(envelope.extracted, sort_keys=True),
            json.dumps(envelope.unextracted, sort_keys=True),
            json.dumps({name: reason.value for name, reason in envelope.unextracted_reason.items()}, sort_keys=True),
            json.dumps(envelope.tags),
            envelope.raw_ref,
            cycle_id,
            changed_at,
            changed_cycle,
        )
        if on_conflict is OnConflict.ignore:
            sql = _INSERT_OBSERVATION_SQL + " ON CONFLICT(source, id) DO NOTHING"
        else:
            sql = _INSERT_OBSERVATION_SQL + """ ON CONFLICT(source, id) DO UPDATE SET
                type=excluded.type, timestamp=excluded.timestamp, ingested_at=excluded.ingested_at,
                timestamp_imputed=excluded.timestamp_imputed, fields=excluded.fields,
                extracted=excluded.extracted, unextracted=excluded.unextracted,
                unextracted_reason=excluded.unextracted_reason, tags=excluded.tags, raw_ref=excluded.raw_ref, cycle_id=excluded.cycle_id,
                changed_at=excluded.changed_at, changed_cycle=excluded.changed_cycle"""
        self._conn.execute(sql, row)
        self._conn.commit()

    def _suppress_rolled_up(self, source: str, id: str) -> bool:
        """True when ``(source, id)`` is tombstoned: its row is already folded into
        `_rollup_state`, so a re-emit is dropped whatever ``on_conflict`` says.
        A hit refreshes the key to the current generation -- the
        liveness signal `rollup._tombstone` prunes by -- writing only on the first
        hit per generation."""
        hit = self._conn.execute(
            "SELECT seen_gen, (SELECT MAX(seen_gen) FROM _rolled_up_keys) AS current "
            "FROM _rolled_up_keys WHERE source = ? AND id = ?",
            (source, id),
        ).fetchone()
        if hit is None:
            return False
        if hit["seen_gen"] < hit["current"]:
            self._conn.execute(
                "UPDATE _rolled_up_keys SET seen_gen = ? WHERE source = ? AND id = ?",
                (hit["current"], source, id),
            )
            self._conn.commit()
        return True

    def is_rolled_up(self, source: str, id: str) -> bool:
        return (
            self._conn.execute(
                "SELECT 1 FROM _rolled_up_keys WHERE source = ? AND id = ?", (source, id)
            ).fetchone()
            is not None
        )

    def get_envelope(self, source: str, id: str) -> Envelope | None:
        row = self._conn.execute(
            "SELECT source, id, type, timestamp, ingested_at, timestamp_imputed, fields, "
            "extracted, unextracted, unextracted_reason, tags, raw_ref FROM observations "
            "WHERE source = ? AND id = ?",
            (source, id),
        ).fetchone()
        if row is None:
            return None
        return Envelope(
            source=row["source"],
            id=row["id"],
            type=row["type"],
            timestamp=from_utc_iso(row["timestamp"]),
            ingested_at=from_utc_iso(row["ingested_at"]),
            timestamp_imputed=bool(row["timestamp_imputed"]),
            fields=json.loads(row["fields"]),
            extracted=json.loads(row["extracted"]),
            unextracted=json.loads(row["unextracted"]),
            unextracted_reason=json.loads(row["unextracted_reason"]),
            tags=json.loads(row["tags"]),
            raw_ref=row["raw_ref"],
        )

    def last_observation_at(self) -> datetime | None:
        row = self._conn.execute("SELECT MAX(timestamp) AS ts FROM observations").fetchone()
        ts = row["ts"] if row is not None else None
        return from_utc_iso(ts) if ts is not None else None

    def query_observations(
        self,
        *,
        select: list[str],
        filter: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        before: ObservationCursor | None = None,
        after: ObservationCursor | None = None,
        limit: int,
        cycle_id: str | None = None,
    ) -> ObservationPage:
        if not select:
            raise ObservationQueryError("select must name at least one column or 'fields.<path>'")
        if limit <= 0:
            raise ObservationQueryError(f"limit must be positive, got {limit}")
        if before is not None and after is not None:
            raise ObservationQueryError("before and after are mutually exclusive")

        gcs = self.generated_columns()
        select_exprs = [_select_expr(ref, gcs) for ref in select]

        # Lazy import: storage never imports safety at import time (same rule
        # `compute_measures` above follows) -- `safety.measures` imports
        # `storage.rollup` at its own module level, so a module-level import
        # here would cycle back through `loom.storage`'s own `__init__`.
        from ..safety.pushdown import narrow

        narrowing = narrow(filter, gcs)
        where: list[str] = []
        params: list[object] = []
        if narrowing is not None:
            where.append(narrowing.where)
            params.extend(narrowing.params)
        if start is not None:
            where.append("timestamp >= ?")
            params.append(to_utc_iso(start))
        if end is not None:
            where.append("timestamp <= ?")
            params.append(to_utc_iso(end))
        if before is not None:
            where.append("(timestamp < ? OR (timestamp = ? AND rowid < ?))")
            before_iso = to_utc_iso(before.timestamp)
            params.extend([before_iso, before_iso, before.rowid])
        if after is not None:
            where.append("(timestamp > ? OR (timestamp = ? AND rowid > ?))")
            after_iso = to_utc_iso(after.timestamp)
            params.extend([after_iso, after_iso, after.rowid])
        if cycle_id is not None:
            where.append("cycle_id = ?")
            params.append(cycle_id)

        # `type`/`source`/`id`/`fields`/`unextracted` are always fetched (bare, unaliased --
        # harmless duplicate of a user-selected column) whenever there's a
        # filter, so `row_matches` (the ONE row-verdict decider, ADR 0004) can
        # always read them regardless of what the caller asked to see;
        # `timestamp`/`rowid` are always fetched for the keyset cursor. Skipped
        # when already in `select` to avoid a pointless duplicate SQL column.
        internal = ["timestamp", "rowid"]
        if filter is not None:
            internal += ["type", "source", "id", "fields", "unextracted"]
        internal_cols = [c for c in internal if c not in select]
        sql = f"SELECT {', '.join(select_exprs + internal_cols)} FROM observations"
        if where:
            sql += " WHERE " + " AND ".join(where)
        # ADR 0004 canonical order, tie-broken by rowid; `after` walks the log
        # forward (oldest-first) -- the direction a live tail
        # polls in -- everything else keeps the established newest-first scan.
        sql += " ORDER BY timestamp ASC, rowid ASC" if after is not None else " ORDER BY timestamp DESC, rowid DESC"

        filter_program = compile_row_predicate(filter)
        rows_out: list[dict[str, Any]] = []
        last_cursor: ObservationCursor | None = None
        next_cursor: ObservationCursor | None = None
        for row in self._conn.execute(sql, params):
            if filter_program is not None:
                fields = json.loads(row["fields"] or "{}")
                if not row_matches(filter_program, row, fields):
                    continue
            if len(rows_out) == limit:
                # This row is the peek past `limit`: it exists, so there IS a
                # next page -- `last_cursor` (the limit-th accepted row) is
                # where it resumes. Not appended to `rows_out`.
                next_cursor = last_cursor
                break
            rows_out.append({ref: _decode_selected(ref, row[ref]) for ref in select})
            last_cursor = ObservationCursor(timestamp=from_utc_iso(row["timestamp"]), rowid=row["rowid"])
        else:
            # The scan ran to completion without a peek row past `limit` --
            # `before`'s contract treats that as "no more pages, forget the
            # cursor" (a paginator has nothing left to ask for). `after` has no
            # such terminus: a live tail must still resume from the last row
            # it saw even when nothing further is available *yet*
            # -- losing that cursor would silently drop the next poll's lower
            # bound back to the connection's original bootstrap point,
            # re-emitting everything already streamed as a duplicate burst.
            if after is not None and rows_out:
                next_cursor = last_cursor
        return ObservationPage(rows=rows_out, next_cursor=next_cursor, last_cursor=last_cursor)

    def query_changes(self, *, limit: int) -> list[dict[str, Any]]:
        if limit <= 0:
            raise ObservationQueryError(f"limit must be positive, got {limit}")
        # (a row written before the columns existed, by hand, reads as last changed when last written)
        rows = self._conn.execute(
            "SELECT timestamp, source, type, fields, COALESCE(changed_at, ingested_at) AS changed_at, "
            "CASE WHEN changed_at IS NULL THEN cycle_id ELSE changed_cycle END AS changed_cycle "
            "FROM observations ORDER BY timestamp DESC, rowid DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            {
                "timestamp": from_utc_iso(r["timestamp"]), "source": r["source"], "type": r["type"],
                "fields": json.loads(r["fields"]), "changed_at": from_utc_iso(r["changed_at"]),
                "changed_cycle": r["changed_cycle"],
            }
            for r in rows
        ]

    def describe_rollup(self, measures: dict[str, MeasureSpec]) -> RollupPlan:
        return describe_rollup(measures)

    def compact(self, measures: dict[str, MeasureSpec], cutoff: datetime) -> RollupPlan:
        return self._sweep(measures, cutoff, now_utc())

    def _sweep(self, measures: dict[str, MeasureSpec], cutoff: datetime, now: datetime) -> RollupPlan:
        """`compact` against a given clock: retention sweeps run on the write's
        cycle clock, so a replayed day (`--now`) sweeps as it did then."""
        return compact_observations(
            self._conn,
            measures,
            cutoff,
            now=now,
            tombstone_floor=max(self._effective_raw_window(), _TOMBSTONE_MIN_FLOOR),
        )

    def rollup_state(self, measures: Sequence[str], *, limit: int) -> list[RollupState]:
        if limit <= 0:
            raise ValueError(f"limit must be positive, got {limit}")
        names = list(dict.fromkeys(measures))
        if not names:
            return []
        marks = ", ".join("?" for _ in names)
        order = " ".join("WHEN ? THEN ?" for _ in names)
        rows = self._conn.execute(
            "SELECT measure, group_key, preserve, value_num, value_num2, value_text, value_ts "
            f"FROM _rollup_state WHERE measure IN ({marks}) "
            f"ORDER BY CASE measure {order} END, group_key LIMIT ?",
            [*names, *(v for i, n in enumerate(names) for v in (n, i)), limit],
        ).fetchall()
        return [RollupState(*row) for row in rows]

    def compute_measures(
        self, measures: dict[str, MeasureSpec], now: datetime | None = None
    ) -> dict[str, Any]:
        # Lazy import: safety depends on storage (it reuses the one row-verdict
        # decider in rollup.py), so storage must not import safety at module level.
        from ..safety.measures import compute_measures

        zone = self._bundle.timezone
        if zone is not None and zone != HOST_TIMEZONE and any(m.period for m in measures.values()):
            # A zone the bundle names is the bundle's, whoever asks (a cycle, an approve,
            # an API read): a `period` is read in it, whatever zone `now` arrived in
            # (ADR 0004). A `host` zone is the caller's -- `run_cycle` anchors `now`
            # itself, and an unanchored one is refused by the engine, never assumed UTC.
            now = (now if now is not None else now_utc()).astimezone(ZoneInfo(zone))
        with self._snapshot() as conn:
            return compute_measures(conn, measures, generated_columns=self.generated_columns(conn), now=now)

    @contextmanager
    def _snapshot(self) -> Iterator[sqlite3.Connection]:
        """A connection holding one read transaction, so a multi-statement read sees one
        committed state: an all-time measure reads the live rows and then `_rollup_state`,
        and a sweep committing between the two (an add writes outside the cycle lock) would
        count its rolled-up rows twice (ADR 0005 §5: rows written together are read together).
        The store is in WAL mode (`__init__`), where the snapshot holds while a writer in
        another process commits. A connection of its own, read-only and closed at the end: the
        API shares one reader across threads, and a transaction begun on it would show every
        other read on it the state the snapshot began at. A caller already in a transaction
        keeps its own, which is its snapshot; a `:memory:` store has no other connection or
        writer to see."""
        if self._conn.in_transaction or str(self.path) == ":memory:":
            yield self._conn
            return
        conn = sqlite3.connect(self._read_only_uri(), uri=True)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN")
            yield conn
        finally:
            conn.close()  # it only read: closing rolls the transaction back

    # --- status -----------------------------------------------------------------

    def write_status(self, record: StatusRecord, *, cycle_id: str | None = None) -> None:
        # The status row, its history row and a terminal objective's pins are one fact:
        # all three commit together, or a failure leaves none of them.
        try:
            self._write_status_rows(record, cycle_id)
        except BaseException:
            self._conn.rollback()
            raise
        self._conn.commit()

    def _write_status_rows(self, record: StatusRecord, cycle_id: str | None) -> None:
        params = (
            record.objective,
            record.status.value,
            record.lifecycle.value,
            to_utc_iso(record.evaluated_at),
            to_utc_iso(record.activated_at) if record.activated_at else None,
            to_utc_iso(record.updated_at),
            cycle_id,
        )
        self._conn.execute(
            """
            INSERT INTO status (objective, status, lifecycle, evaluated_at, activated_at, updated_at, cycle_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(objective) DO UPDATE SET
                status=excluded.status, lifecycle=excluded.lifecycle,
                evaluated_at=excluded.evaluated_at, activated_at=excluded.activated_at,
                updated_at=excluded.updated_at, cycle_id=excluded.cycle_id
            """,
            params,
        )
        # The same values, appended rather than upserted -- the
        # one write call keeps the latest-value table and its append-only
        # history byte-identical by construction, never two call sites that
        # could drift (one writing status without the other).
        self._conn.execute(
            """
            INSERT INTO status_history
                (objective, status, lifecycle, evaluated_at, activated_at, updated_at, cycle_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            params,
        )
        # The terminal bookkeeping rides the same transaction: a reader sees a lifecycle
        # and the pins it was resolved under together, or neither.
        terminal = record.terminal
        if terminal is not None:
            self._conn.execute(
                """
                INSERT INTO objective_state
                    (objective, condition, deadline_at, streak_since, streak_count, resolved_revision)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(objective) DO UPDATE SET
                    condition=excluded.condition, deadline_at=excluded.deadline_at,
                    streak_since=excluded.streak_since, streak_count=excluded.streak_count,
                    resolved_revision=excluded.resolved_revision
                """,
                (
                    record.objective, terminal.condition,
                    to_utc_iso(terminal.deadline_at) if terminal.deadline_at else None,
                    to_utc_iso(terminal.streak_since) if terminal.streak_since else None,
                    terminal.streak_count, terminal.resolved_revision,
                ),
            )
        else:  # no longer terminal: forget its pins (cleared, not deleted)
            self._conn.execute(
                "UPDATE objective_state SET condition = NULL, deadline_at = NULL, streak_since = NULL, "
                "streak_count = 0, resolved_revision = NULL WHERE objective = ?",
                (record.objective,),
            )

    _STATUS_JOIN = """
        SELECT s.*, o.condition AS t_condition, o.deadline_at AS t_deadline_at,
               o.streak_since AS t_streak_since, o.streak_count AS t_streak_count,
               o.resolved_revision AS t_resolved_revision
        FROM status s LEFT JOIN objective_state o ON o.objective = s.objective
    """

    def get_status(self, objective: str) -> StatusRecord | None:
        row = self._conn.execute(f"{self._STATUS_JOIN} WHERE s.objective = ?", (objective,)).fetchone()
        return self._row_to_status(row) if row is not None else None

    def list_status(self) -> list[StatusRecord]:
        rows = self._conn.execute(f"{self._STATUS_JOIN} ORDER BY s.objective").fetchall()
        return [self._row_to_status(r) for r in rows]

    def query_status_history(
        self, objective: str | None = None, limit: int | None = None, cycle_id: str | None = None
    ) -> list[StatusRecord]:
        sql = "SELECT * FROM status_history"
        clauses: list[str] = []
        params: list[Any] = []
        if objective is not None:
            clauses.append("objective = ?")
            params.append(objective)
        if cycle_id is not None:
            clauses.append("cycle_id = ?")
            params.append(cycle_id)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_status(r) for r in rows]

    def query_cycles(self, *, before: CycleCursor | None = None, limit: int) -> CyclePage:
        if limit <= 0:
            raise ValueError(f"limit must be positive, got {limit}")
        sql = """
            SELECT cycle_id, grp_ts FROM (
                SELECT cycle_id, MIN(updated_at) AS grp_ts
                FROM status_history
                WHERE cycle_id IS NOT NULL
                GROUP BY cycle_id
            )
        """
        params: list[Any] = []
        if before is not None:
            sql += " WHERE grp_ts < ? OR (grp_ts = ? AND cycle_id < ?)"
            before_iso = to_utc_iso(before.timestamp)
            params.extend([before_iso, before_iso, before.cycle_id])
        sql += " ORDER BY grp_ts DESC, cycle_id DESC LIMIT ?"
        # Peek one row past `limit` -- same "is there a next page" idiom
        # `query_observations` uses -- so `next_cursor` is `None` exactly
        # when the listing is truly exhausted, never a dangling cursor.
        params.append(limit + 1)
        rows = self._conn.execute(sql, params).fetchall()
        has_more = len(rows) > limit
        rows = rows[:limit]
        cycles = [(r["cycle_id"], from_utc_iso(r["grp_ts"])) for r in rows]
        next_cursor = (
            CycleCursor(timestamp=cycles[-1][1], cycle_id=cycles[-1][0]) if has_more and cycles else None
        )
        return CyclePage(cycles=cycles, next_cursor=next_cursor)

    @staticmethod
    def _row_to_status(row: sqlite3.Row) -> StatusRecord:
        # A history row carries no pins (it is not joined); a current row joins them.
        has_pins = "t_condition" in row.keys() and row["t_condition"] is not None
        return StatusRecord(
            objective=row["objective"],
            status=row["status"],
            lifecycle=row["lifecycle"],
            evaluated_at=from_utc_iso(row["evaluated_at"]),
            activated_at=from_utc_iso(row["activated_at"]) if row["activated_at"] else None,
            updated_at=from_utc_iso(row["updated_at"]),
            cycle_id=row["cycle_id"],
            terminal=TerminalState(
                condition=row["t_condition"],
                deadline_at=from_utc_iso(row["t_deadline_at"]) if row["t_deadline_at"] else None,
                streak_since=from_utc_iso(row["t_streak_since"]) if row["t_streak_since"] else None,
                streak_count=row["t_streak_count"],
                resolved_revision=row["t_resolved_revision"],
            ) if has_pins else None,
        )

    # --- audit ledger (append-only) -----------------------------------------------

    def _insert_audit(self, entry: audit_ledger.AuditEntry, owner: SessionOwner | None = None) -> int:
        """The ``audit_ledger`` INSERT alone, uncommitted -- shared by
        `write_audit` (commits immediately) and `write_model_call` (commits
        once, together with its transcript insert, ADR 0013 §8)."""
        cur = self._conn.execute(audit_ledger.INSERT_SQL, audit_ledger.entry_params(entry))
        assert cur.lastrowid is not None
        if entry.gen_ai_conversation_id is not None:
            self._keep_session(entry, owner)
        return cur.lastrowid

    def open_conversation(
        self,
        conversation_id: str,
        *,
        opened_at: datetime,
        opened_by: str,
        channel: str | None = None,
        customer: str | None = None,
    ) -> None:
        try:
            self._conn.execute(
                "INSERT INTO conversations (id, opened_at, opened_by, channel, customer) VALUES (?, ?, ?, ?, ?)",
                (conversation_id, to_utc_iso(opened_at), opened_by, channel, customer),
            )
        except sqlite3.IntegrityError as exc:
            self._conn.rollback()
            raise ValueError(f"conversation {conversation_id!r} is already open") from exc
        self._conn.commit()

    def find_open_conversation(self, channel: str, customer: str) -> str | None:
        row = self._conn.execute(
            "SELECT id FROM conversations WHERE channel = ? AND customer = ? "
            "AND closed_at IS NULL AND deleted_at IS NULL ORDER BY opened_at DESC, rowid DESC LIMIT 1",
            (channel, customer),
        ).fetchone()
        return str(row[0]) if row is not None else None

    def close_conversation(self, conversation_id: str, at: datetime) -> None:
        cur = self._conn.execute(
            "UPDATE conversations SET closed_at = COALESCE(closed_at, ?) WHERE id = ?",
            (to_utc_iso(at), conversation_id),
        )
        if cur.rowcount == 0:
            self._conn.rollback()
            raise ValueError(f"conversation {conversation_id!r} is not open")
        self._conn.commit()

    def conversation_state(self, conversation_id: str) -> ConversationState | None:
        row = self._conn.execute(
            "SELECT state, operator, closed_at, deleted_at FROM conversations WHERE id = ?", (conversation_id,)
        ).fetchone()
        if row is None:
            return None
        return ConversationState(
            state=row["state"], operator=row["operator"],
            closed_at=from_utc_iso(row["closed_at"]) if row["closed_at"] is not None else None,
            deleted_at=from_utc_iso(row["deleted_at"]) if row["deleted_at"] is not None else None,
        )

    def set_conversation_state(
        self, conversation_id: str, *, expect: str, state: str, operator: str | None,
        expect_operator: str | None = None,
    ) -> bool:
        # One UPDATE guarded by the state read in its own WHERE: SQLite serialises writers, so of two
        # callers that expect the same state exactly one matches a row.
        if state not in CONVERSATION_STATES:
            raise ValueError(f"unknown conversation state {state!r}")
        guard, held_by = ("", ()) if expect_operator is None else (" AND operator = ?", (expect_operator,))
        cur = self._conn.execute(
            f"UPDATE conversations SET state = ?, operator = ? WHERE id = ? AND state = ?{guard}",
            (state, operator, conversation_id, expect, *held_by),
        )
        self._conn.commit()
        return cur.rowcount == 1

    def count_customer_turns(self, channel: str, customer: str, since: datetime) -> int:
        (n,) = self._conn.execute(
            "SELECT COUNT(*) FROM conversations c JOIN turns t ON t.conversation_id = c.id "
            "WHERE c.channel = ? AND c.customer = ? AND t.role = 'customer' AND t.ts >= ?",
            (channel, customer, to_utc_iso(since)),
        ).fetchone()
        return int(n)

    def idle_conversations(self, before: datetime, *, limit: int = 500) -> list[str]:
        rows = self._conn.execute(
            "SELECT id FROM conversations WHERE closed_at IS NULL AND deleted_at IS NULL "
            "AND COALESCE(last_turn_at, opened_at) < ? ORDER BY COALESCE(last_turn_at, opened_at), rowid LIMIT ?",
            (to_utc_iso(before), limit),
        ).fetchall()
        return [str(r[0]) for r in rows]

    def closed_conversations(self, before: datetime, *, limit: int = 500) -> list[str]:
        rows = self._conn.execute(
            "SELECT id FROM conversations WHERE closed_at IS NOT NULL AND deleted_at IS NULL "
            "AND COALESCE(last_turn_at, opened_at) < ? ORDER BY COALESCE(last_turn_at, opened_at), rowid LIMIT ?",
            (to_utc_iso(before), limit),
        ).fetchall()
        return [str(r[0]) for r in rows]

    def delete_conversation_text(self, conversation_id: str, at: datetime) -> None:
        # One transaction: the text, its journal and the kept session go together; `audit_ledger` is
        # never touched (the ledger outlives a conversation's text), but its transcripts go with the text.
        cur = self._conn.execute(
            "UPDATE conversations SET deleted_at = COALESCE(deleted_at, ?) WHERE id = ?",
            (to_utc_iso(at), conversation_id),
        )
        if cur.rowcount == 0:
            self._conn.rollback()
            raise ValueError(f"conversation {conversation_id!r} is not open")
        # A turn's model calls are ledgered under its turn id as `cycle_id` (indexed); their transcripts
        # (keyed by `ledger_id`, indexed) hold the customer's words. Found before the turns go.
        self._conn.execute(
            "DELETE FROM model_call_transcripts WHERE ledger_id IN (SELECT id FROM audit_ledger WHERE cycle_id IN "
            "(SELECT turn_id FROM turns WHERE conversation_id = ?))",
            (conversation_id,),
        )
        self._conn.execute("DELETE FROM turns WHERE conversation_id = ?", (conversation_id,))
        self._conn.execute("DELETE FROM turn_journal WHERE conversation_id = ?", (conversation_id,))
        self._conn.execute("DELETE FROM conversation_session WHERE conversation_id = ?", (conversation_id,))
        self._conn.commit()

    def conversation_exists(self, conversation_id: str) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM conversations WHERE id = ?", (conversation_id,)
        ).fetchone() is not None

    def append_turn(
        self,
        conversation_id: str,
        *,
        turn_id: str,
        role: str,
        text: str,
        ts: datetime,
        output: dict[str, Any] | None = None,
        actions: list[dict[str, Any]] | None = None,
        error: str | None = None,
        choice: dict[str, Any] | None = None,
    ) -> int:
        # One statement: the seq is the conversation's next, read and written in the same
        # transaction, and a missing conversation selects no row (the rowcount says so).
        cur = self._conn.execute(
            "INSERT INTO turns (conversation_id, seq, turn_id, role, text, output, actions, error, choice, ts) "
            "SELECT c.id, COALESCE((SELECT MAX(seq) FROM turns WHERE conversation_id = c.id), 0) + 1, "
            "?, ?, ?, ?, ?, ?, ?, ? FROM conversations c WHERE c.id = ? "
            "RETURNING seq",
            (
                turn_id, role, text,
                json.dumps(output, sort_keys=True) if output is not None else None,
                json.dumps(actions, sort_keys=True) if actions is not None else None,
                error,
                json.dumps(choice, sort_keys=True) if choice is not None else None,
                to_utc_iso(ts), conversation_id,
            ),
        )
        row = cur.fetchone()
        if row is None:
            self._conn.rollback()
            raise ValueError(f"conversation {conversation_id!r} is not open")
        seq = int(row[0])
        self._conn.execute(
            "INSERT INTO turn_journal (conversation_id, seq) VALUES (?, ?)", (conversation_id, seq)
        )
        self._conn.execute(
            "UPDATE conversations SET last_turn_at = ? WHERE id = ?", (to_utc_iso(ts), conversation_id)
        )
        self._conn.commit()
        return seq

    def _tokens(self, cycle_ids: str, params: tuple[str, ...]) -> TokenCounts:
        """The five counts summed over the model-call rows whose `cycle_id` (indexed) is in `cycle_ids`, a
        parameter list or subquery. SQL's SUM is NULL when no row reports the count."""
        sums = ", ".join(f'SUM("{column}")' for column in (
            audit_ledger.GEN_AI_USAGE_INPUT_TOKENS, audit_ledger.GEN_AI_USAGE_OUTPUT_TOKENS,
            audit_ledger.GEN_AI_USAGE_CACHE_READ_INPUT_TOKENS, audit_ledger.GEN_AI_USAGE_CACHE_CREATION_INPUT_TOKENS,
            audit_ledger.GEN_AI_USAGE_REASONING_OUTPUT_TOKENS,
        ))
        row = self._conn.execute(
            f"SELECT {sums} FROM audit_ledger WHERE checkpoint_stage = ? AND cycle_id IN ({cycle_ids})",
            (audit_ledger.CheckpointStage.inferred.value, *params),
        ).fetchone()
        return TokenCounts(*row)

    def turn_tokens(self, turn_id: str) -> TokenCounts:
        return self._tokens("?, ?", (turn_id, turn_cycle_id(turn_id)))

    def conversation_tokens(self, conversation_id: str) -> TokenCounts:
        return self._tokens(
            "SELECT turn_id FROM turns WHERE conversation_id = ? "
            "UNION ALL SELECT ? || turn_id FROM turns WHERE conversation_id = ?",
            (conversation_id, turn_cycle_id(""), conversation_id),
        )

    def conversation_of_turn(self, turn_id: str) -> str | None:
        row = self._conn.execute(
            "SELECT conversation_id FROM turns WHERE turn_id = ? LIMIT 1", (turn_id,)
        ).fetchone()
        return str(row[0]) if row is not None else None

    def read_turns(self, conversation_id: str, *, after_seq: int = 0, limit: int | None = None) -> list[TurnRecord]:
        sql = (
            "SELECT conversation_id, seq, turn_id, role, text, output, actions, error, choice, ts FROM turns "
            "WHERE conversation_id = ? AND seq > ? ORDER BY seq"
        )
        params: list[Any] = [conversation_id, after_seq]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        return [_turn_of(r) for r in rows]

    def latest_turn_cursor(self) -> int | None:
        (max_id,) = self._conn.execute("SELECT MAX(id) FROM turn_journal").fetchone()
        return max_id

    def turns_after(self, cursor: int, *, limit: int) -> list[tuple[int, TurnRecord]]:
        rows = self._conn.execute(
            "SELECT j.id, t.conversation_id, t.seq, t.turn_id, t.role, t.text, t.output, t.actions, t.error, t.choice, t.ts "
            "FROM turn_journal j JOIN turns t ON t.conversation_id = j.conversation_id AND t.seq = j.seq "
            "WHERE j.id > ? ORDER BY j.id LIMIT ?",
            (cursor, limit),
        ).fetchall()
        return [(r["id"], _turn_of(r)) for r in rows]

    def kept_session(self) -> KeptSession | None:
        row = self._conn.execute(
            "SELECT id, replied_at, replied_cycle, cycle, failures FROM kept_session"
        ).fetchone()
        return _kept_from_row(row)

    def conversation_session(self, conversation_id: str) -> KeptSession | None:
        row = self._conn.execute(
            "SELECT id, replied_at, replied_cycle, cycle, failures, revision FROM conversation_session "
            "WHERE conversation_id = ?",
            (conversation_id,),
        ).fetchone()
        return _kept_from_row(row)

    def _keep_session(self, entry: audit_ledger.AuditEntry, owner: SessionOwner | None) -> None:
        """Fold `entry` into the session it belongs to, uncommitted: the bundle's own `kept_session`
        row, or, for a turn's call (`owner`), that conversation's `conversation_session` row. It
        commits or rolls back with the ledger row that carries it (`write_audit`, `write_model_call`).
        A session found gone leaves the row without an id, never deletes it."""
        if owner is None:
            before = self.kept_session()
            after = session_after(before, entry)
        else:
            before = self.conversation_session(owner.conversation_id)
            after = session_after(before, entry, revision=owner.revision)
        if after == before:
            return
        values = (None, None, None, None, 0, None) if after is None else (
            after.id, to_utc_iso(after.replied_at) if after.replied_at else None, after.replied_cycle,
            after.cycle, after.failures, after.revision,
        )
        if owner is None:
            self._conn.execute(
                "INSERT INTO kept_session (slot, id, replied_at, replied_cycle, cycle, failures) VALUES (1, ?, ?, ?, ?, ?) "
                "ON CONFLICT(slot) DO UPDATE SET id=excluded.id, replied_at=excluded.replied_at, "
                "replied_cycle=excluded.replied_cycle, cycle=excluded.cycle, failures=excluded.failures",
                values[:5],
            )
        else:
            self._conn.execute(
                "INSERT INTO conversation_session (conversation_id, id, replied_at, replied_cycle, cycle, failures, revision) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(conversation_id) DO UPDATE SET id=excluded.id, replied_at=excluded.replied_at, "
                "replied_cycle=excluded.replied_cycle, cycle=excluded.cycle, failures=excluded.failures, "
                "revision=excluded.revision",
                (owner.conversation_id, *values),
            )

    def write_audit(self, entry: audit_ledger.AuditEntry) -> int:
        # `entry.cycle_id` is written verbatim (ADR 0013 §6), exactly like
        # every other field here -- `safety.executor.Executor` sets it
        # explicitly, from the id `run_cycle` passed it, before ever
        # constructing this entry; never gated by `audit.payloads` the way
        # `context_ref`/`model_output` are (those two are gated by the
        # caller, before this call ever sees the entry). `core.loop.
        # _LedgeredTransport` writes its own `inferred` rows through
        # `write_model_call` instead (below), never here.
        ledger_id = self._insert_audit(entry)
        self._conn.commit()
        return ledger_id

    def query_audit(
        self,
        proposal_id: str | None = None,
        limit: int | None = None,
        *,
        after: int | None = None,
        cycle_id: str | None = None,
    ) -> list[audit_ledger.AuditEntry]:
        sql = "SELECT * FROM audit_ledger"
        clauses: list[str] = []
        params: list[Any] = []
        if proposal_id is not None:
            clauses.append("proposal_id = ?")
            params.append(proposal_id)
        if after is not None:
            clauses.append("id > ?")
            params.append(after)
        if cycle_id is not None:
            clauses.append("cycle_id = ?")
            params.append(cycle_id)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        return [audit_ledger.row_to_entry(r) for r in rows]

    def latest_audit_id(self) -> int | None:
        # A bare MAX() aggregate always returns exactly one row, even over zero
        # source rows -- its single column is NULL (-> None) in that case, never
        # an empty result set to guard against.
        (max_id,) = self._conn.execute("SELECT MAX(id) FROM audit_ledger").fetchone()
        return max_id

    def recoverable_proposals(self) -> dict[str, audit_ledger.CheckpointStage]:
        return audit_ledger.recoverable_proposals(self._conn)

    def pending_release(self) -> list[str]:
        return audit_ledger.pending_release(self._conn)

    def audit_window_usage(self, start: datetime, end: datetime) -> AuditWindowUsage:
        row = self._conn.execute(
            f"""
            SELECT COUNT(*),
                   COALESCE(SUM("{audit_ledger.GEN_AI_USAGE_INPUT_TOKENS}"), 0)
                     + COALESCE(SUM("{audit_ledger.GEN_AI_USAGE_OUTPUT_TOKENS}"), 0)
            FROM audit_ledger
            WHERE timestamp >= ? AND timestamp <= ? AND checkpoint_stage = ?
            """,
            (to_utc_iso(start), to_utc_iso(end), audit_ledger.CheckpointStage.inferred.value),
        ).fetchone()
        return AuditWindowUsage(calls=row[0], tokens=row[1])

    # --- limit trips (append-only) ---------------------------------------------------

    def write_limit_trip(self, record: LimitTripRecord) -> int:
        cur = self._conn.execute(
            "INSERT INTO limit_trips (timestamp, cap, window, reason, cycle_id) VALUES (?, ?, ?, ?, ?)",
            (
                to_utc_iso(record.timestamp),
                record.cap.value,
                record.window,
                record.reason,
                record.cycle_id,
            ),
        )
        self._conn.commit()
        assert cur.lastrowid is not None
        return cur.lastrowid

    def query_limit_trips(self, limit: int | None = None) -> list[LimitTripRecord]:
        sql = "SELECT * FROM limit_trips ORDER BY id"
        params: list[Any] = []
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        return [
            LimitTripRecord(
                id=r["id"],
                timestamp=from_utc_iso(r["timestamp"]),
                cap=LimitsCap(r["cap"]),
                window=r["window"],
                reason=r["reason"],
                cycle_id=r["cycle_id"],
            )
            for r in rows
        ]

    # --- model-call transcripts (append-only, ADR 0013 §8) ----------------------------

    def _insert_transcript(
        self, ledger_id: int, prompt: list[dict[str, Any]], answer: str | None, timestamp: datetime
    ) -> int:
        """The ``model_call_transcripts`` INSERT alone, uncommitted -- shared
        by `write_transcript` (commits immediately) and `write_model_call`
        (commits once, together with its ledger insert)."""
        entry = audit_ledger.ModelCallTranscript(
            ledger_id=ledger_id, timestamp=timestamp, prompt=prompt, answer=answer
        )
        cur = self._conn.execute(audit_ledger.TRANSCRIPT_INSERT_SQL, audit_ledger.transcript_params(entry))
        assert cur.lastrowid is not None
        return cur.lastrowid

    def write_transcript(
        self,
        ledger_id: int,
        prompt: list[dict[str, Any]],
        answer: str | None,
        *,
        timestamp: datetime | None = None,
    ) -> int:
        ts = to_utc(timestamp) if timestamp is not None else now_utc()
        row_id = self._insert_transcript(ledger_id, prompt, answer, ts)
        self._conn.commit()
        return row_id

    def get_transcript(self, ledger_id: int) -> audit_ledger.ModelCallTranscript | None:
        return audit_ledger.query_transcript(self._conn, ledger_id)

    def write_model_call(
        self,
        entry: audit_ledger.AuditEntry,
        *,
        prompt: list[dict[str, Any]] | None = None,
        answer: str | None = None,
        conversation: SessionOwner | None = None,
    ) -> int:
        # ADR 0013 §8: an `inferred` row and its transcript are one
        # fact -- a `/stream` reader tails by row id and never revisits one it
        # already read, so two separate commits leave a real window (between
        # them) where it could observe the ledger row with no transcript yet
        # and never come back for it. One transaction closes that window:
        # `prompt=None` (the flag was off) writes only the ledger row, exactly
        # `write_audit`; `prompt` given writes both, or -- on any failure
        # inserting the transcript -- neither: the ledger insert rolls back
        # too and the exception re-raises, the same failure mode as the store
        # failing on the ledger write by itself, just widened to cover both
        # rows (`_migrate`'s own `except BaseException: rollback(); raise`
        # is the same idiom). `entry` already carries whatever else an
        # `inferred` row needs -- `gen_ai_client_operation_duration`
        # included -- so this method needs no separate duration parameter.
        assert entry.checkpoint_stage is audit_ledger.CheckpointStage.inferred
        ledger_id = self._insert_audit(entry, conversation)
        try:
            if prompt is not None:
                self._insert_transcript(ledger_id, prompt, answer, entry.timestamp)
        except BaseException:
            self._conn.rollback()
            raise
        self._conn.commit()
        return ledger_id

    # --- stats (append-only, forward-only) ------------------------------------------

    def write_stats(
        self,
        vector: list[float],
        fidelity: StatsFidelity,
        goal_present: bool,
        objective_status: ObjectiveStatus,
        *,
        model: str | None = None,
        context_ref: str | None = None,
        cycle_id: str | None = None,
        timestamp: datetime | None = None,
    ) -> StatsRow:
        ts = to_utc(timestamp) if timestamp is not None else now_utc()
        dim = len(vector)
        l2_norm = math.sqrt(sum(x * x for x in vector))
        prev = self._conn.execute(
            "SELECT running_count, running_mean, running_m2 FROM stats "
            "WHERE fidelity = ? AND goal_present = ? AND objective_status = ? "
            "ORDER BY id DESC LIMIT 1",
            (fidelity.value, int(goal_present), objective_status.value),
        ).fetchone()
        if prev is None:
            count = 1
            mean = list(vector)
            m2 = [0.0] * dim
        else:
            prev_mean = array.array("f")
            prev_mean.frombytes(prev["running_mean"])
            prev_m2 = array.array("f")
            prev_m2.frombytes(prev["running_m2"])
            if len(prev_mean) != dim:
                raise ValueError(
                    f"stats vector dimension changed ({len(prev_mean)} -> {dim}) for "
                    f"fidelity={fidelity.value} goal_present={goal_present} "
                    f"objective_status={objective_status.value}; the running moments "
                    "assume a fixed embedding dimension per group"
                )
            count = prev["running_count"] + 1
            # Welford's online algorithm — the running (mean, M2) sufficient
            # statistics ADR 0006 §6 specifies for the stats table, scoped per
            # (fidelity, goal_present, objective_status) group, computed without
            # replaying history.
            mean = [0.0] * dim
            m2 = [0.0] * dim
            for i in range(dim):
                delta = vector[i] - prev_mean[i]
                mean[i] = prev_mean[i] + delta / count
                delta2 = vector[i] - mean[i]
                m2[i] = prev_m2[i] + delta * delta2
        vec_bytes = array.array("f", vector).tobytes()
        mean_bytes = array.array("f", mean).tobytes()
        m2_bytes = array.array("f", m2).tobytes()
        cur = self._conn.execute(
            """
            INSERT INTO stats (timestamp, fidelity, goal_present, objective_status, model,
                                context_ref, cycle_id, dim, vector, l2_norm, running_count,
                                running_mean, running_m2)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                to_utc_iso(ts), fidelity.value, int(goal_present), objective_status.value,
                model, context_ref, cycle_id, dim, vec_bytes, l2_norm, count, mean_bytes, m2_bytes,
            ),
        )
        self._conn.commit()
        return StatsRow(
            id=cur.lastrowid,
            timestamp=ts,
            fidelity=fidelity,
            goal_present=goal_present,
            objective_status=objective_status,
            model=model,
            context_ref=context_ref,
            cycle_id=cycle_id,
            vector=list(vector),
            l2_norm=l2_norm,
            running_count=count,
            running_mean=mean,
            running_m2=m2,
        )

    def query_stats(
        self,
        fidelity: StatsFidelity | None = None,
        goal_present: bool | None = None,
        objective_status: ObjectiveStatus | None = None,
        limit: int | None = None,
    ) -> list[StatsRow]:
        sql = "SELECT * FROM stats"
        clauses: list[str] = []
        params: list[Any] = []
        if fidelity is not None:
            clauses.append("fidelity = ?")
            params.append(fidelity.value)
        if goal_present is not None:
            clauses.append("goal_present = ?")
            params.append(int(goal_present))
        if objective_status is not None:
            clauses.append("objective_status = ?")
            params.append(objective_status.value)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_stats(r) for r in rows]

    @staticmethod
    def _row_to_stats(row: sqlite3.Row) -> StatsRow:
        vec = array.array("f")
        vec.frombytes(row["vector"])
        mean = array.array("f")
        mean.frombytes(row["running_mean"])
        m2 = array.array("f")
        m2.frombytes(row["running_m2"])
        return StatsRow(
            id=row["id"],
            timestamp=from_utc_iso(row["timestamp"]),
            fidelity=StatsFidelity(row["fidelity"]),
            goal_present=bool(row["goal_present"]),
            objective_status=ObjectiveStatus(row["objective_status"]),
            model=row["model"],
            context_ref=row["context_ref"],
            cycle_id=row["cycle_id"],
            vector=list(vec),
            l2_norm=row["l2_norm"],
            running_count=row["running_count"],
            running_mean=list(mean),
            running_m2=list(m2),
        )

    # --- notifications (append-only) ---------------------------------------------

    def write_notification(
        self, notification: Notification, *, cycle_id: str | None = None, suppressed: bool = False
    ) -> int:
        # `Notification` (contracts/runtime.py) carries no `cycle_id` field of
        # its own -- unlike `AuditEntry`/`StatusRecord`/`StatsRow` (all
        # storage-owned, non-contract shapes), it is out of this issue's
        # authorized scope to extend, so the id sits on this method's own
        # signature instead (`core.loop.run_cycle` passes it
        # explicitly, same as every other write it makes).
        cur = self._conn.execute(
            "INSERT INTO notifications (rule, severity, text, ts, context, cycle_id, suppressed) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                notification.rule,
                notification.severity.value,
                notification.text,
                to_utc_iso(notification.ts),
                json.dumps(notification.context, sort_keys=True),
                cycle_id,
                int(suppressed),
            ),
        )
        self._conn.commit()
        assert cur.lastrowid is not None
        return cur.lastrowid

    def query_notifications(
        self, rule: str | None = None, limit: int | None = None
    ) -> list[Notification]:
        sql = "SELECT rule, severity, text, ts, context FROM notifications"
        params: list[Any] = []
        if rule is not None:
            sql += " WHERE rule = ?"
            params.append(rule)
        sql += " ORDER BY id"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_notification(r) for r in rows]

    def last_notification_times(self) -> dict[str, datetime]:
        # `ts` sorts lexicographically the same as chronologically (ISO-8601 UTC,
        # same convention `query_observations`'s own `timestamp` comparisons rely
        # on) -- MAX(ts) is a plain string aggregate, no datetime parsing per row.
        # A suppressed row notified nobody, so it seeds no cooldown (ADR 0010 §1).
        rows = self._conn.execute(
            "SELECT rule, MAX(ts) AS ts FROM notifications WHERE suppressed = 0 GROUP BY rule"
        ).fetchall()
        return {row["rule"]: from_utc_iso(row["ts"]) for row in rows}

    def notifications_after(self, after_id: int, limit: int) -> list[NotificationRow]:
        # `id` is AUTOINCREMENT and notifications are never compacted, so the cursor never re-reads a row.
        rows = self._conn.execute(
            "SELECT id, rule, severity, text, ts, cycle_id, suppressed FROM notifications "
            "WHERE id > ? ORDER BY id LIMIT ?",
            (after_id, limit),
        ).fetchall()
        return [
            NotificationRow(
                id=row["id"],
                rule=row["rule"],
                severity=Severity(row["severity"]),
                text=row["text"],
                ts=from_utc_iso(row["ts"]),
                cycle_id=row["cycle_id"],
                suppressed=bool(row["suppressed"]),
            )
            for row in rows
        ]

    def count_notifications_since(self, rule: str, since: datetime) -> int:
        # The `max_per_day` count: delivered firings only, strictly after `since` (a rolling window).
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM notifications WHERE rule = ? AND suppressed = 0 AND ts > ?",
            (rule, to_utc_iso(since)),
        ).fetchone()
        return int(row["n"])

    @staticmethod
    def _row_to_notification(row: sqlite3.Row) -> Notification:
        return Notification(
            rule=row["rule"],
            severity=Severity(row["severity"]),
            text=row["text"],
            ts=from_utc_iso(row["ts"]),
            context=json.loads(row["context"]),
        )

    # --- notification deliveries (append-only) ------------------------------------

    def write_delivery(self, record: DeliveryRecord) -> int:
        cur = self._conn.execute(
            "INSERT INTO notification_deliveries "
            "(notification_id, channel, transport, ok, error, ts, cycle_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                record.notification_id,
                record.channel,
                record.transport.value,
                int(record.ok),
                record.error,
                to_utc_iso(record.ts),
                record.cycle_id,
            ),
        )
        self._conn.commit()
        assert cur.lastrowid is not None
        return cur.lastrowid

    def query_deliveries(
        self, notification_id: int | None = None, limit: int | None = None
    ) -> list[DeliveryRecord]:
        sql = "SELECT * FROM notification_deliveries"
        params: list[Any] = []
        if notification_id is not None:
            sql += " WHERE notification_id = ?"
            params.append(notification_id)
        sql += " ORDER BY id"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        return [
            DeliveryRecord(
                id=r["id"],
                notification_id=r["notification_id"],
                channel=r["channel"],
                transport=NotificationTransport(r["transport"]),
                ok=bool(r["ok"]),
                error=r["error"],
                ts=from_utc_iso(r["ts"]),
                cycle_id=r["cycle_id"],
            )
            for r in rows
        ]

    # --- cycle records (append-only, ADR 0005 §5) -------------------------

    def write_cycle_record(
        self,
        bundle: Bundle,
        *,
        cycle_id: str,
        started_at: datetime,
        ended_at: datetime,
        measures: Mapping[str, MeasureSample],
        objective_status: Mapping[str, ObjectiveStatus],
        definition: Mapping[str, Any],
        error: str | None = None,
        skips: Sequence[SkipRecord] = (),
    ) -> int:
        """Append one `CycleRecord` row plus, exactly once per revision, a
        `bundle_revisions` row for `bundle.revision`, plus one `cycle_skips`
        row per entry of `skips` -- one transaction, one commit (rows a later
        read needs together are written together, same idiom as `write_status`'s upsert+history pair and
        `write_model_call`'s ledger+transcript pair). `measures` is already
        sentinel-translated (no `NO_DATA` identity here -- see
        `records.MeasureSample`); `objective_status` is
        this cycle's own `evaluate_objectives()` result, never recomputed.
        Each objective's margin comes from `storage.margin.compute_margin`
        over its own `condition` (`bundle.goal.resolved()`, none for a goal-less bundle) and the concrete
        (non-`no_data`) measures only. `definition` is stored verbatim, not
        recomputed here -- see `StorageBackend.write_cycle_record`'s own
        docstring (this layer never calls `bundle.model_dump()`). `error`
        is written verbatim -- see `StorageBackend.write_cycle_record`'s own
        docstring for who sets it and when. Returns the new `cycle_records`
        row's id.
        """
        resolved = bundle.goal.resolved() if bundle.goal is not None else {}
        concrete = {name: sample.value for name, sample in measures.items() if not sample.no_data}
        objectives = {
            label: ObjectiveOutcome(
                status=status,
                margin=compute_margin(resolved[label].condition, concrete),
            )
            for label, status in objective_status.items()
        }
        measures_json = json.dumps(
            {name: sample.model_dump(mode="json") for name, sample in measures.items()},
            sort_keys=True,
        )
        objectives_json = json.dumps(
            {label: outcome.model_dump(mode="json") for label, outcome in objectives.items()},
            sort_keys=True,
        )
        definition_json = json.dumps(dict(definition), sort_keys=True)
        try:
            cur = self._conn.execute(
                """
                INSERT INTO cycle_records
                    (cycle_id, started_at, ended_at, revision, measures, objectives, error)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cycle_id,
                    to_utc_iso(started_at),
                    to_utc_iso(ended_at),
                    bundle.revision,
                    measures_json,
                    objectives_json,
                    error,
                ),
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO bundle_revisions (revision, definition, recorded_at) VALUES (?, ?, ?)",
                (bundle.revision, definition_json, to_utc_iso(ended_at)),
            )
            self._conn.executemany(
                "INSERT INTO cycle_skips (cycle_id, adapter, stream, count, first_record_id) "
                "VALUES (?, ?, ?, ?, ?)",
                [(cycle_id, s.adapter, s.stream, s.count, s.first_record_id) for s in skips],
            )
            self._conn.commit()
        except BaseException:
            # One transaction or none: a rejected skip row (a duplicate
            # `(adapter, stream)` in `skips`) must not leave the cycle record
            # inserted-but-uncommitted for the next commit on this connection.
            self._conn.rollback()
            raise
        assert cur.lastrowid is not None
        return cur.lastrowid

    def query_skips(self, cycle_id: str) -> list[SkipRecord]:
        rows = self._conn.execute(
            "SELECT adapter, stream, count, first_record_id FROM cycle_skips "
            "WHERE cycle_id = ? ORDER BY adapter, stream",
            (cycle_id,),
        ).fetchall()
        return [
            SkipRecord(
                adapter=r["adapter"],
                stream=r["stream"],
                count=r["count"],
                first_record_id=r["first_record_id"],
            )
            for r in rows
        ]

    def query_cycle_records(
        self, limit: int | None = None, cycle_id: str | None = None
    ) -> list[CycleRecord]:
        """Every cycle record ever written, oldest first, optionally capped
        at ``limit`` -- same convention as every other append-only
        ``query_*`` here (`query_limit_trips`, `query_deliveries`, ...).
        ``cycle_id`` (joining the cycle history read, `core/history.py`)
        narrows to the one row `run_cycle`'s own minted id can ever match --
        same filter shape `query_status_history` has."""
        sql = "SELECT * FROM cycle_records"
        clauses: list[str] = []
        params: list[Any] = []
        if cycle_id is not None:
            clauses.append("cycle_id = ?")
            params.append(cycle_id)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_cycle_record(r) for r in rows]

    @staticmethod
    def _row_to_cycle_record(row: sqlite3.Row) -> CycleRecord:
        return CycleRecord(
            id=row["id"],
            cycle_id=row["cycle_id"],
            started_at=from_utc_iso(row["started_at"]),
            ended_at=from_utc_iso(row["ended_at"]),
            revision=row["revision"],
            measures={
                name: MeasureSample(**sample) for name, sample in json.loads(row["measures"]).items()
            },
            objectives={
                label: ObjectiveOutcome(**outcome)
                for label, outcome in json.loads(row["objectives"]).items()
            },
            error=row["error"],
        )

    # --- the cycle lock (`storage/cycle_lock.py`) ----------------------------------

    def hold_cycle(self, cycle_id: str) -> AbstractContextManager[None]:
        return cycle_lock.hold(self.path, cycle_id)

    def hold_add(self) -> AbstractAsyncContextManager[None]:
        return add_lock.hold(self.path)

    # --- cycle commands (a keyed run-now, `core.commands`) ------------------------

    def claim_cycle_command(self, key: str, cycle_id: str, *, started_at: datetime) -> None:
        try:
            self._conn.execute(
                "INSERT INTO cycle_commands (key, cycle_id, started_at) VALUES (?, ?, ?)",
                (key, cycle_id, to_utc_iso(started_at)),
            )
        except sqlite3.IntegrityError as exc:
            self._conn.rollback()  # the failed INSERT's implicit transaction must not keep the write lock
            raise ValueError(f"command key {key!r} or cycle {cycle_id!r} is already claimed") from exc
        self._conn.commit()

    def finish_cycle_command(
        self,
        key: str,
        *,
        finished_at: datetime,
        error: str | None = None,
        error_kind: str | None = None,
        error_type: str | None = None,
        summary: dict[str, Any] | None = None,
    ) -> None:
        cur = self._conn.execute(
            "UPDATE cycle_commands SET finished_at = ?, error = ?, error_kind = ?, error_type = ?, summary = ? "
            "WHERE key = ? AND finished_at IS NULL",
            (
                to_utc_iso(finished_at), error, error_kind, error_type,
                json.dumps(summary, sort_keys=True) if summary is not None else None, key,
            ),
        )
        self._conn.commit()
        if cur.rowcount != 1:
            raise ValueError(f"command key {key!r} is not claimed, or already finished")

    def get_cycle_command(self, key: str) -> CycleCommandRecord | None:
        row = self._conn.execute("SELECT * FROM cycle_commands WHERE key = ?", (key,)).fetchone()
        if row is None:
            return None
        return CycleCommandRecord(
            key=row["key"],
            cycle_id=row["cycle_id"],
            started_at=from_utc_iso(row["started_at"]),
            finished_at=from_utc_iso(row["finished_at"]) if row["finished_at"] else None,
            error=row["error"],
            error_kind=row["error_kind"],
            error_type=row["error_type"],
            summary=json.loads(row["summary"]) if row["summary"] is not None else None,
        )

    def prune_cycle_commands(self, before: datetime) -> int:
        cur = self._conn.execute("DELETE FROM cycle_commands WHERE started_at < ?", (to_utc_iso(before),))
        self._conn.commit()
        return cur.rowcount

    def tally_cycle_observations(self, cycle_id: str) -> ObservationTally:
        by_source = self._conn.execute(
            "SELECT source, COUNT(*) FROM observations WHERE cycle_id = ? GROUP BY source ORDER BY source",
            (cycle_id,),
        ).fetchall()
        set_aside = self._conn.execute(
            "SELECT reason.value, COUNT(*) FROM observations, json_each(unextracted_reason) AS reason "
            "WHERE cycle_id = ? GROUP BY reason.value ORDER BY reason.value",
            (cycle_id,),
        ).fetchall()
        return ObservationTally(
            by_source={r[0]: r[1] for r in by_source}, set_aside={r[0]: r[1] for r in set_aside}
        )

    # --- child lineage (`core.children`) -----------------------------------------------

    def record_spawn(self, record: LineageRecord) -> LineageRecord:
        try:
            cur = self._conn.execute(
                """
                INSERT INTO child_lineage
                    (alias, instance, bundle, revision, composed_revision, handle, api, store,
                     depth_remaining, spawned_at, reaped_at, exit_state, archive)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.alias, record.instance, record.bundle, record.revision,
                    record.composed_revision, record.handle, record.api, record.store,
                    record.depth_remaining, to_utc_iso(record.spawned_at),
                    to_utc_iso(record.reaped_at) if record.reaped_at else None,
                    record.exit_state.value if record.exit_state else None, record.archive,
                ),
            )
        except sqlite3.IntegrityError as exc:
            self._conn.rollback()
            raise ValueError(f"instance {record.instance!r} already has a lineage row") from exc
        self._conn.commit()
        return record.model_copy(update={"id": cur.lastrowid})

    def update_lineage_endpoint(self, instance: str, *, handle: str, api: str | None) -> None:
        cur = self._conn.execute(
            "UPDATE child_lineage SET handle = ?, api = ? WHERE instance = ? AND reaped_at IS NULL",
            (handle, api, instance),
        )
        self._conn.commit()
        if cur.rowcount != 1:
            raise ValueError(f"instance {instance!r} has no open lineage row")

    def get_lineage(self, instance: str) -> LineageRecord | None:
        row = self._conn.execute("SELECT * FROM child_lineage WHERE instance = ?", (instance,)).fetchone()
        return self._row_to_lineage(row) if row is not None else None

    def query_lineage(self, *, open_only: bool = False) -> list[LineageRecord]:
        where = " WHERE reaped_at IS NULL" if open_only else ""
        rows = self._conn.execute(f"SELECT * FROM child_lineage{where} ORDER BY id").fetchall()
        return [self._row_to_lineage(r) for r in rows]

    def close_lineage(
        self, instance: str, *, reaped_at: datetime, exit_state: ChildExit, archive: str | None = None
    ) -> None:
        cur = self._conn.execute(
            "UPDATE child_lineage SET reaped_at = ?, exit_state = ?, archive = ? "
            "WHERE instance = ? AND reaped_at IS NULL",
            (to_utc_iso(reaped_at), exit_state.value, archive, instance),
        )
        self._conn.commit()
        if cur.rowcount != 1:
            raise ValueError(f"instance {instance!r} has no open lineage row")

    @staticmethod
    def _row_to_lineage(row: sqlite3.Row) -> LineageRecord:
        return LineageRecord(
            id=row["id"], alias=row["alias"], instance=row["instance"], bundle=row["bundle"],
            revision=row["revision"], composed_revision=row["composed_revision"],
            handle=row["handle"], api=row["api"], store=row["store"],
            depth_remaining=row["depth_remaining"], spawned_at=from_utc_iso(row["spawned_at"]),
            reaped_at=from_utc_iso(row["reaped_at"]) if row["reaped_at"] else None,
            exit_state=row["exit_state"], archive=row["archive"],
        )

    def get_revision(self, revision: str) -> RevisionRecord | None:
        row = self._conn.execute(
            "SELECT * FROM bundle_revisions WHERE revision = ?", (revision,)
        ).fetchone()
        if row is None:
            return None
        return RevisionRecord(
            revision=row["revision"],
            definition=json.loads(row["definition"]),
            recorded_at=from_utc_iso(row["recorded_at"]),
        )

    # --- lifecycle --------------------------------------------------------------

    def pending_migration(self) -> tuple[int, int] | None:
        """``(found, needed)`` when this store's ``PRAGMA user_version`` is
        behind `_STORE_VERSION`, else ``None``. A read-only connection never
        migrates (``bootstrap`` is DDL), so a reader asks this before trusting
        columns a newer step added (`api/lazy_storage.py`)."""
        found = self._conn.execute("PRAGMA user_version").fetchone()[0]
        return (found, _STORE_VERSION) if found < _STORE_VERSION else None

    def close(self) -> None:
        self._conn.close()


def read_lineage(source: Path, *, open_only: bool = True) -> list[LineageRecord]:
    """The lineage rows of the store file at `source`, read straight off the file (read-only, no
    backend, no migration): how a parent finds what a child it stopped had spawned in its own
    store. ``sqlite3.Error`` when `source` is not a store this version wrote."""
    conn = sqlite3.connect(f"file:{quote(str(source))}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        where = " WHERE reaped_at IS NULL" if open_only else ""
        rows = conn.execute(f"SELECT * FROM child_lineage{where} ORDER BY id").fetchall()
        return [SqliteStorageBackend._row_to_lineage(r) for r in rows]
    finally:
        conn.close()

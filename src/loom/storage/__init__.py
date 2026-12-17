"""Persistence — the storage seam (ADR 0005, DESIGN.md §7).

One SQLite file per bundle, behind a swappable :class:`StorageBackend` interface
(so postgres/pgvector can implement the same surface later without touching
callers). :class:`SqliteStorageBackend` is the stdlib-``sqlite3`` reference
implementation. ``rollup`` derives what the observation log's retention/compaction
must preserve per declared measure — the audit ledger and stats table are
append-only and never rolled up.
"""

from ..audit.ledger import AuditEntry, CheckpointStage
from .backend import (
    GENESIS_CURSOR,
    AuditWindowUsage,
    TokenCounts,
    CycleCursor,
    CycleLockUnavailable,
    CyclePage,
    CycleRunning,
    KeptSession,
    ObservationCursor,
    ObservationPage,
    ObservationQueryError,
    ObservationTally,
    SessionOwner,
    StorageBackend,
    StorageFull,
)
from .margin import compute_margin
from .records import (
    ChildExit,
    CycleCommandRecord,
    CycleRecord,
    DeliveryRecord,
    LimitsCap,
    LimitTripRecord,
    LineageRecord,
    NotificationRow,
    MeasureSample,
    ObjectiveLifecycle,
    ObjectiveOutcome,
    ObjectiveStatus,
    RevisionRecord,
    SkipRecord,
    StatsFidelity,
    StatsRow,
    StatusRecord,
    TerminalState,
    TurnRecord,
    CONVERSATION_STATES,
    ConversationState,
)
from .rollup import (
    MeasureRollupPlan,
    RollupPlan,
    RollupState,
    RollupStateCorruption,
    compact_observations,
    describe_rollup,
)
from .archive import archive_audit
from .sqlite_backend import SqliteStorageBackend, read_lineage
from .workspace import children_dir, workspace_dir

__all__ = [
    "AuditEntry",
    "AuditWindowUsage",
    "TokenCounts",
    "KeptSession",
    "SessionOwner",
    "CheckpointStage",
    "ChildExit",
    "CycleCursor",
    "CycleLockUnavailable",
    "CyclePage",
    "CycleRunning",
    "GENESIS_CURSOR",
    "ObservationCursor",
    "ObservationPage",
    "ObservationQueryError",
    "ObservationTally",
    "StorageBackend",
    "StorageFull",
    "SqliteStorageBackend",
    "CycleCommandRecord",
    "TurnRecord",
    "CONVERSATION_STATES",
    "ConversationState",
    "CycleRecord",
    "DeliveryRecord",
    "NotificationRow",
    "LimitsCap",
    "LimitTripRecord",
    "LineageRecord",
    "MeasureSample",
    "ObjectiveLifecycle",
    "ObjectiveOutcome",
    "ObjectiveStatus",
    "RevisionRecord",
    "SkipRecord",
    "StatusRecord",
    "StatsFidelity",
    "StatsRow",
    "TerminalState",
    "archive_audit",
    "children_dir",
    "compute_margin",
    "read_lineage",
    "RollupPlan",
    "MeasureRollupPlan",
    "RollupState",
    "RollupStateCorruption",
    "describe_rollup",
    "compact_observations",
    "workspace_dir",
]

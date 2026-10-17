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
    CycleCursor,
    CycleLockUnavailable,
    CyclePage,
    CycleRunning,
    ObservationCursor,
    ObservationPage,
    ObservationQueryError,
    StorageBackend,
    StorageFull,
)
from .margin import compute_margin
from .records import (
    CycleCommandRecord,
    CycleRecord,
    DeliveryRecord,
    LimitsCap,
    LimitTripRecord,
    MeasureSample,
    ObjectiveLifecycle,
    ObjectiveOutcome,
    ObjectiveStatus,
    RevisionRecord,
    SkipRecord,
    StatsFidelity,
    StatsRow,
    StatusRecord,
)
from .rollup import (
    MeasureRollupPlan,
    RollupPlan,
    RollupState,
    RollupStateCorruption,
    compact_observations,
    describe_rollup,
)
from .sqlite_backend import SqliteStorageBackend
from .workspace import workspace_dir

__all__ = [
    "AuditEntry",
    "AuditWindowUsage",
    "CheckpointStage",
    "CycleCursor",
    "CycleLockUnavailable",
    "CyclePage",
    "CycleRunning",
    "GENESIS_CURSOR",
    "ObservationCursor",
    "ObservationPage",
    "ObservationQueryError",
    "StorageBackend",
    "StorageFull",
    "SqliteStorageBackend",
    "CycleCommandRecord",
    "CycleRecord",
    "DeliveryRecord",
    "LimitsCap",
    "LimitTripRecord",
    "MeasureSample",
    "ObjectiveLifecycle",
    "ObjectiveOutcome",
    "ObjectiveStatus",
    "RevisionRecord",
    "SkipRecord",
    "StatusRecord",
    "StatsFidelity",
    "StatsRow",
    "compute_margin",
    "RollupPlan",
    "MeasureRollupPlan",
    "RollupState",
    "RollupStateCorruption",
    "describe_rollup",
    "compact_observations",
    "workspace_dir",
]

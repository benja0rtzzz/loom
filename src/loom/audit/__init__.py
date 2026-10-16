"""Audit log & evaluation — the scoreboard.

The audit log is a structured, append-only SQLite table (the agent's flight
recorder, ADR 0013), queried for aggregates — never dumped wholesale into a
context window, and distinct from working memory. `ledger.py` owns the row shape
(`AuditEntry`/`CheckpointStage`/`LedgerOutcome`, the OTel `gen_ai.*` telemetry
columns) and the DDL; the concrete table lives in the per-bundle SQLite file
alongside the other three (`src/loom/storage/sqlite_backend.py`). Eval = golden
cases run programmatically. See DESIGN.md §8.
"""

from .ledger import (
    GEN_AI_CLIENT_OPERATION_DURATION,
    GEN_AI_REQUEST_MODEL,
    GEN_AI_RESPONSE_MODEL,
    GEN_AI_USAGE_INPUT_TOKENS,
    GEN_AI_USAGE_OUTPUT_TOKENS,
    AuditEntry,
    CheckpointStage,
    LedgerOutcome,
)

__all__ = [
    "AuditEntry",
    "CheckpointStage",
    "GEN_AI_CLIENT_OPERATION_DURATION",
    "GEN_AI_REQUEST_MODEL",
    "GEN_AI_RESPONSE_MODEL",
    "GEN_AI_USAGE_INPUT_TOKENS",
    "GEN_AI_USAGE_OUTPUT_TOKENS",
    "LedgerOutcome",
]

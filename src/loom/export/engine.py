"""The exporter engine (ADR 0009) — turns ``(bundle, projection name)``
into stamped JSONL. Opens the bundle's storage SQLite **read-only** (a ``mode=ro``
URI connection, never a `SqliteStorageBackend`, which would bootstrap/write it) at
the same path `SqliteStorageBackend` itself resolves — no second resolution rule.
Queries via `audit.ledger.query_export` (SELECT-only). `prompt`/`completion` read
a column's value verbatim as SQLite stores it; `meta` columns take the ledger's own
typed value; every row also carries the six non-configurable `loom.*` provenance
keys ADR 0009 §4 names. `format` is matched on the `ExportFormat` enum, never a
string — `prompt_completion` is the only member today.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import quote

from ..audit import ledger as audit_ledger
from ..audit.ledger import AuditEntry
from ..contracts.bundle import Bundle, ExportColumn, ExportFormat, ExportProjection
from ..errors import LoomError
from ..storage.sqlite_backend import _resolve_db_path
from ..util.time import now_utc, to_utc_iso

__all__ = ["ExportError", "export_projection", "write_jsonl"]


class ExportError(LoomError):
    """A named export could not run — an unknown projection name or an unreadable
    ledger file. Never raised for a data fact (a null payload, an empty result)."""


def _open_ledger_readonly(bundle: Bundle, base_dir: str | Path | None) -> sqlite3.Connection:
    """Open the bundle's storage SQLite file read-only, at the path
    `SqliteStorageBackend` itself resolves (`_resolve_db_path` — the one
    resolution rule, not re-derived here). A `mode=ro` URI connection makes "this
    unit never writes the ledger" mechanically true, not merely asserted."""
    path = _resolve_db_path(bundle, base_dir)
    uri = f"file:{quote(str(path))}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.OperationalError as exc:
        raise ExportError(
            f"no ledger found at {path} for bundle '{bundle.name}' — has "
            "`python -m loom.core` (or the API) ever run against this bundle?"
        ) from exc
    conn.row_factory = sqlite3.Row
    return conn


def _stored_text_values(entry: AuditEntry) -> dict[ExportColumn, Any]:
    """Every `ExportColumn`'s value on `entry`, rendered exactly as SQLite stores
    it — the same conversions `audit.ledger.entry_params` applies when writing a
    row (a dict-typed column becomes its JSON text, not the parsed object). What a
    `prompt`/`completion` projection field reads "verbatim as stored text" from;
    contrast `_meta_value`, the entry's own typed value.
    """
    return {
        ExportColumn.timestamp: to_utc_iso(entry.timestamp),
        ExportColumn.proposal_id: entry.proposal_id,
        ExportColumn.checkpoint_stage: entry.checkpoint_stage.value,
        ExportColumn.context_ref: entry.context_ref,
        ExportColumn.model_output: (
            json.dumps(entry.model_output) if entry.model_output is not None else None
        ),
        ExportColumn.validation_result: (
            json.dumps(entry.validation_result) if entry.validation_result is not None else None
        ),
        ExportColumn.outcome: entry.outcome.value if entry.outcome is not None else None,
        ExportColumn.token_usage: (
            json.dumps(entry.token_usage) if entry.token_usage is not None else None
        ),
        ExportColumn.gen_ai_request_model: entry.gen_ai_request_model,
        ExportColumn.gen_ai_response_model: entry.gen_ai_response_model,
        ExportColumn.gen_ai_usage_input_tokens: entry.gen_ai_usage_input_tokens,
        ExportColumn.gen_ai_usage_output_tokens: entry.gen_ai_usage_output_tokens,
    }


# One getter per `ExportColumn` member for a `meta` field's value: the ledger's
# own typed value (a dict stays a dict — "token_usage emits parsed JSON since the
# entry types it"; a scalar stays a scalar) — contrast `_stored_text_values`
# above. `test_export.py` pins this dict exhaustive over `ExportColumn`.
_META_GETTERS: dict[ExportColumn, Callable[[AuditEntry], Any]] = {
    ExportColumn.timestamp: lambda e: to_utc_iso(e.timestamp),
    ExportColumn.proposal_id: lambda e: e.proposal_id,
    ExportColumn.checkpoint_stage: lambda e: e.checkpoint_stage.value,
    ExportColumn.context_ref: lambda e: e.context_ref,
    ExportColumn.model_output: lambda e: e.model_output,
    ExportColumn.validation_result: lambda e: e.validation_result,
    ExportColumn.outcome: lambda e: e.outcome.value if e.outcome is not None else None,
    ExportColumn.token_usage: lambda e: e.token_usage,
    ExportColumn.gen_ai_request_model: lambda e: e.gen_ai_request_model,
    ExportColumn.gen_ai_response_model: lambda e: e.gen_ai_response_model,
    ExportColumn.gen_ai_usage_input_tokens: lambda e: e.gen_ai_usage_input_tokens,
    ExportColumn.gen_ai_usage_output_tokens: lambda e: e.gen_ai_usage_output_tokens,
}


def _export_row(
    entry: AuditEntry,
    projection: ExportProjection,
    bundle: Bundle,
    projection_name: str,
    exported_at: str,
) -> dict[str, Any]:
    """One `entry` -> one JSONL-ready row for `projection`. `format` is matched on
    the `ExportFormat` enum ("match on the enum, not a
    string") — `prompt_completion` is the only member today; a future member
    grows this `if`, never a string comparison."""
    if projection.format is not ExportFormat.prompt_completion:
        raise ExportError(f"unsupported export format: {projection.format!r}")  # pragma: no cover

    stored = _stored_text_values(entry)
    meta: dict[str, Any] = {col.value: _META_GETTERS[col](entry) for col in projection.row.meta}
    # Non-configurable provenance stamp (ADR 0009 §4) — six keys, namespaced so they
    # can never collide with a `meta` column's own (un-prefixed) `ExportColumn` name.
    meta["loom.bundle"] = bundle.name
    meta["loom.bundle_revision"] = bundle.revision
    meta["loom.proposal_id"] = entry.proposal_id
    meta["loom.projection"] = projection_name
    meta["loom.exported_at"] = exported_at
    meta["loom.cycle_id"] = entry.cycle_id
    return {
        "prompt": stored[projection.row.prompt],
        "completion": stored[projection.row.completion],
        "meta": meta,
    }


def export_projection(
    bundle: Bundle, projection_name: str, base_dir: str | Path | None = None
) -> Iterator[dict[str, Any]]:
    """Apply `bundle.export[projection_name]` to the ledger, yielding one dict per
    row in deterministic (timestamp, then insertion) order. Raises `ExportError`
    naming the available projections if `projection_name` isn't declared — checked
    before the ledger is even opened."""
    projection = bundle.export.get(projection_name)
    if projection is None:
        available = sorted(bundle.export)
        raise ExportError(
            f"unknown export projection '{projection_name}' for bundle "
            f"'{bundle.name}' (available: {available})"
        )
    exported_at = to_utc_iso(now_utc())  # one timestamp for the whole invocation
    conn = _open_ledger_readonly(bundle, base_dir)
    try:
        entries = audit_ledger.query_export(
            conn,
            checkpoint_stage=projection.where.checkpoint_stage,
            outcome=projection.where.outcome,
        )
    finally:
        conn.close()
    for entry in entries:
        yield _export_row(entry, projection, bundle, projection_name, exported_at)


def write_jsonl(rows: Iterable[dict[str, Any]], stream: TextIO) -> int:
    """Write `rows` to `stream` as JSONL (one `json.dumps` per line), returning
    the row count written."""
    count = 0
    for row in rows:
        stream.write(json.dumps(row))
        stream.write("\n")
        count += 1
    return count

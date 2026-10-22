"""Keeping a reaped child's audit record (ADR 0013 §9: archived, never deleted).

`archive_audit` copies every ledger row, and every model-call transcript, of a child's
store into gzip'd JSONL files beside the parent's own, written by the same writer as
`audit.ledger.archive_settled`'s (`write_cold_file`: one JSON object per row, keyed by
column name, stored values verbatim). Unlike that sweep it moves nothing out of the source
and takes unsettled rows too: the child is stopped and its whole record is kept, whatever
stage its proposals reached. Each file is whole on disk before the call returns, so a caller
that then removes the child's working state has the record.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from urllib.parse import quote

from ..audit.ledger import write_cold_file

__all__ = ["archive_audit"]

_TABLES = (("audit_ledger", "audit-archive"), ("model_call_transcripts", "transcripts-archive"))


def archive_audit(source: Path, dest_dir: Path, stem: str) -> list[Path]:
    """Archive the ledger and transcripts of the store at `source` into `dest_dir` as
    `<stem>.audit-archive.jsonl.gz` and `<stem>.transcripts-archive.jsonl.gz` (the second
    only when the store holds transcripts); returns the files written, ledger first. The
    source is opened read-only and left as it was. A store with no ledger rows still
    gets its (empty) ledger file, so "archived" always has a file to point at."""
    conn = sqlite3.connect(f"file:{quote(str(source))}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    dest_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    try:
        for table, suffix in _TABLES:
            rows = conn.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
            if not rows and table != "audit_ledger":
                continue
            written.append(write_cold_file(rows, dest_dir / f"{stem}.{suffix}.jsonl.gz"))
    finally:
        conn.close()
    return written

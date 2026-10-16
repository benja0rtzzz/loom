"""``GET /observations`` — the field/filter-selective read over the
observation log, backed by
``StorageBackend.query_observations``. No second
validator: the backend is the one authority for selection vocabulary/limit
positivity (``ObservationQueryError``) and celpy is the one CEL decider (ADR
0004) — both, plus a malformed cursor, are boundary conditions this module
maps to a 4xx, never a 500 (CLAUDE.md: tolerate at the boundary).

``build_router(storage)`` is a factory, not a module-level router: it closes
over the same ``storage`` instance ``create_app`` already holds, mirroring
``/health``/``/info``/``/status`` rather than threading it through
``app.state`` (`app.py` stays a one-line ``include_router`` touch).
"""

from __future__ import annotations

import base64
import binascii
from datetime import datetime
from typing import Any

from celpy import CELParseError
from fastapi import APIRouter, HTTPException, Query

from ..storage.backend import ObservationCursor, ObservationQueryError, StorageBackend
from ..util.time import from_utc_iso, require_utc, to_utc_iso

__all__ = ["build_router", "DEFAULT_LIMIT", "MAX_LIMIT"]

# Server default + hard cap -- derived here, not dictated by any external
# spec. The cap is enforced by FastAPI's own `Query(le=...)` so an
# over-cap request 422s before reaching the backend at all (no silent clamp);
# a non-positive limit is deliberately NOT bounded here (`gt=` omitted) so it
# reaches `query_observations` and comes back as the backend's own
# `ObservationQueryError` -- the backend is the one authority on that check.
DEFAULT_LIMIT = 100
MAX_LIMIT = 1000

_CURSOR_SEP = "|"


def _encode_cursor(cursor: ObservationCursor) -> str:
    """``ObservationCursor`` -> an opaque, URL-safe wire token. Plain
    ``timestamp_iso|rowid`` under base64 -- round-trips losslessly (an ISO
    timestamp never contains ``|``) and needs no schema beyond this module."""
    raw = f"{to_utc_iso(cursor.timestamp)}{_CURSOR_SEP}{cursor.rowid}"
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")


def _decode_cursor(token: str) -> ObservationCursor:
    """The inverse of `_encode_cursor`; any failure (bad base64, missing
    separator, non-integer rowid) is a malformed cursor -- a 4xx, never a
    500 -- so every failure mode is caught by one broad `except Exception`
    deliberately (this is the boundary; the interior does not get this
    latitude)."""
    try:
        raw = base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8")
        ts_str, rowid_str = raw.rsplit(_CURSOR_SEP, 1)
        return ObservationCursor(timestamp=from_utc_iso(ts_str), rowid=int(rowid_str))
    except (binascii.Error, ValueError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail=f"malformed cursor: {token!r}") from exc


def build_router(storage: StorageBackend) -> APIRouter:
    """One route, closed over ``storage`` -- the same caller-owned instance
    ``create_app`` was handed (its lifecycle stays caller-owned, unchanged;
    this router never closes it)."""
    router = APIRouter()

    @router.get("/observations")
    def list_observations(
        select: list[str] = Query(..., description="Envelope column or 'fields.<path>', repeatable."),
        filter: str | None = Query(None, description="CEL predicate over the row."),
        start: datetime | None = Query(None),
        end: datetime | None = Query(None),
        cursor: str | None = Query(None, description="A prior page's next_cursor."),
        limit: int = Query(DEFAULT_LIMIT, le=MAX_LIMIT),
    ) -> dict[str, Any]:
        before = _decode_cursor(cursor) if cursor is not None else None
        try:
            start_utc = require_utc(start)
            end_utc = require_utc(end)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            page = storage.query_observations(
                select=select,
                filter=filter,
                start=start_utc,
                end=end_utc,
                before=before,
                limit=limit,
            )
        except ObservationQueryError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except CELParseError as exc:
            raise HTTPException(status_code=400, detail=f"malformed filter: {exc}") from exc

        return {
            "rows": page.rows,
            "next_cursor": _encode_cursor(page.next_cursor) if page.next_cursor is not None else None,
        }

    return router

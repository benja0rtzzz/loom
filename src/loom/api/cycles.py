"""``GET /cycles`` / ``GET /cycles/{cycle_id}`` — the agent API's own surface
over :mod:`loom.core.history`: the same in-process read a host
embedding Loom (iOS, ADR 0012) calls directly, now served over HTTP. Never a
second assembly — every wire shape here is `core.history`'s own
`CycleSummary`/`CycleDetail`, projected to JSON; the DoD ("the in-process
read and ``GET /cycles`` return the same data for the same store") holds by
construction, not by two independently-written code paths staying in sync.

``build_router(storage)`` is a factory, not a module-level router — mirrors
``observations.build_router``/``reports.create_reports_router``'s own
convention.
"""

from __future__ import annotations

import base64
import binascii
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from ..core import history
from ..storage.backend import CycleCursor, StorageBackend
from ..util.time import from_utc_iso, to_utc_iso

__all__ = ["build_router", "DEFAULT_LIMIT", "MAX_LIMIT"]

# Server default + hard cap -- smaller than `GET /observations`'s own
# (100/1000, `api/observations.py`) because one cycle's summary costs three
# backend round trips (status/observations/audit, each narrowed to its own
# `cycle_id`, `core.history._summarize_cycle`), not one row fetch.
DEFAULT_LIMIT = 50
MAX_LIMIT = 200

_CURSOR_SEP = "|"


def _encode_cursor(cursor: CycleCursor) -> str:
    """``CycleCursor`` -> an opaque, URL-safe wire token — same
    ``ts|rest`` + base64 convention as `api.observations._encode_cursor`
    (``cycle_id`` never contains ``|``: it is ``f"cycle-{uuid4().hex}"``,
    `core/loop.py::run_cycle`)."""
    raw = f"{to_utc_iso(cursor.timestamp)}{_CURSOR_SEP}{cursor.cycle_id}"
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")


def _decode_cursor(token: str) -> CycleCursor:
    """The inverse of `_encode_cursor`; any failure (bad base64, missing
    separator) is a malformed cursor -- a 4xx, never a 500 (mirrors
    `api.observations._decode_cursor`'s own boundary-tolerance posture)."""
    try:
        raw = base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8")
        ts_str, cycle_id = raw.rsplit(_CURSOR_SEP, 1)
        return CycleCursor(timestamp=from_utc_iso(ts_str), cycle_id=cycle_id)
    except (binascii.Error, ValueError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail=f"malformed cursor: {token!r}") from exc


def _proposal_wire(p: history.ProposalSummary) -> dict[str, Any]:
    return {
        "proposal_id": p.proposal_id,
        "method": p.method,
        "checkpoint_stage": p.checkpoint_stage,
        "outcome": p.outcome,
    }


def _measures_wire(measures: dict[str, Any] | None) -> dict[str, Any] | None:
    """A `CycleSummary`/`CycleDetail`'s `measures` -- `None` carried through
    as-is ("no record" stays "no record" over
    the wire too), else each `MeasureSample` projected to its own
    `{no_data, value}` wire shape -- mirrors `api.reports.ReportValue`'s
    convention (CLAUDE.md "no second sources of truth"), not reinvented."""
    if measures is None:
        return None
    return {name: {"no_data": s.no_data, "value": s.value} for name, s in measures.items()}


def _cycle_summary_wire(s: history.CycleSummary) -> dict[str, Any]:
    return {
        "cycle_id": s.cycle_id,
        "timestamp": s.timestamp,
        "new_records": s.new_records,
        "objective_status": s.objective_status,
        "reasoned": s.reasoned,
        "proposals": [_proposal_wire(p) for p in s.proposals],
        "measures": _measures_wire(s.measures),
        "margins": s.margins,
        "revision": s.revision,
        "error": s.error,
        "truncated": s.truncated,
    }


def _stage_wire(stage: history.CycleStage) -> dict[str, Any]:
    return {"kind": stage.kind, "data": stage.data}


def _cycle_detail_wire(detail: history.CycleDetail) -> dict[str, Any]:
    return {
        "cycle_id": detail.cycle_id,
        "stages": [_stage_wire(s) for s in detail.stages],
        "measures": _measures_wire(detail.measures),
        "margins": detail.margins,
        "revision": detail.revision,
        "error": detail.error,
        "truncated": detail.truncated,
        "skips": [s.model_dump(mode="json") for s in detail.skips],
    }


def build_router(storage: StorageBackend) -> APIRouter:
    """One router, closed over ``storage`` -- the same caller-owned instance
    ``create_app`` already holds."""
    router = APIRouter()

    @router.get("/cycles")
    def list_cycles(
        cursor: str | None = Query(None, description="A prior page's next_cursor."),
        limit: int = Query(DEFAULT_LIMIT, gt=0, le=MAX_LIMIT),
    ) -> dict[str, Any]:
        before = _decode_cursor(cursor) if cursor is not None else None
        page = history.list_cycles(storage, before=before, limit=limit)
        return {
            "cycles": [_cycle_summary_wire(c) for c in page.cycles],
            "next_cursor": _encode_cursor(page.next_cursor) if page.next_cursor is not None else None,
        }

    @router.get("/cycles/{cycle_id}")
    def get_cycle(cycle_id: str) -> dict[str, Any]:
        detail = history.cycle_detail(storage, cycle_id)
        if detail is None:
            raise HTTPException(status_code=404, detail=f"unknown cycle {cycle_id!r}")
        return _cycle_detail_wire(detail)

    return router

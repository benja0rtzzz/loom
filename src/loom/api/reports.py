"""``GET /reports`` / ``GET /reports/{name}`` — every declared measure's live
value, via ``StorageBackend.compute_measures`` (a pure deterministic read —
SQL narrows, celpy decides, no writes, no model, no
cycle — so the API can never disagree with stored state). Values are computed
per request and never cached (measure values are
stored nowhere by design; caching here would create a second source of
truth).

``NO_DATA`` (ADR 0004 §6: "nothing happened is not nothing succeeded") is a
first-class outcome, not an error — the wire shape's explicit ``no_data``
boolean is the one thing a client checks, never ``value``'s shape (a
legitimate ``latest``/``earliest`` value can itself be ``null``, and a
``group_by`` measure's own "no groups matched" is an empty map, distinct from
``no_data``).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict

from ..contracts.bundle import Bundle
from ..safety import NO_DATA, MeasureValue
from ..storage.backend import StorageBackend
from ..util.time import now_utc
from .zone import refuse_host_timezone

__all__ = ["create_reports_router"]

# The wire encoding of `MeasureValue` minus `NoData` (folded into `no_data` below).
ReportValueOut = bool | int | float | str | dict[str, Any] | None


class ReportValue(BaseModel):
    """One measure's computed value. ``no_data`` is the sole sentinel-vs-value
    discriminant (module docstring) — ``value`` is ``None`` whenever
    ``no_data`` is ``True``, and otherwise whatever `compute_measure` produced
    (which may itself legitimately be ``None``, ``0``, ``False``, or a
    ``group_by`` map)."""

    model_config = ConfigDict(extra="forbid")

    name: str
    computed_at: datetime
    no_data: bool
    value: ReportValueOut = None


def _to_report_value(name: str, value: MeasureValue, computed_at: datetime) -> ReportValue:
    if value is NO_DATA:
        return ReportValue(name=name, computed_at=computed_at, no_data=True, value=None)
    return ReportValue(name=name, computed_at=computed_at, no_data=False, value=value)


def create_reports_router(bundle: Bundle, storage: StorageBackend) -> APIRouter:
    """`bundle.measures` is read-only here — every route feeds the declared
    spec(s) straight to `storage.compute_measures`, never recomputing or
    caching a value itself (see module docstring). Mirrors `api.app.
    create_app`'s convention: `storage`'s lifecycle stays caller-owned."""
    router = APIRouter()

    @router.get("/reports")
    def list_reports() -> dict[str, ReportValue]:
        refuse_host_timezone(bundle, "GET /reports")  # no zone to anchor a period in (api/zone.py)
        now = now_utc()
        values = storage.compute_measures(bundle.measures, now=now)
        return {name: _to_report_value(name, value, now) for name, value in values.items()}

    @router.get("/reports/{name}")
    def get_report(name: str) -> ReportValue:
        refuse_host_timezone(bundle, "GET /reports/{name}")
        spec = bundle.measures.get(name)
        if spec is None:
            raise HTTPException(status_code=404, detail=f"unknown measure {name!r}")
        now = now_utc()
        value = storage.compute_measures({name: spec}, now=now)[name]
        return _to_report_value(name, value, now)

    return router

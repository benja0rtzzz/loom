"""``GET /notifications`` — the fired notifications an app reads with a cursor.

The ``notifications`` table is the queue (ADR 0010 §1): a firing is stored before it is
delivered, so this route reads the store and keeps no state of its own. A client holds the last
``id`` it saw and sends it as ``after``; the server never knows which client is asking. Rows come
back in id order, suppressed ones included and flagged, so an app can show "capped" and a
capped firing is never lost.

``build_router(storage)`` mirrors ``signals.py``: closes over the caller-owned ``storage``.
"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Query
from pydantic import BaseModel

from ..contracts.bundle import Severity
from ..storage.backend import StorageBackend
from .observations import DEFAULT_LIMIT, MAX_LIMIT

__all__ = ["build_router", "NotificationItemView"]


class NotificationItemView(BaseModel):
    """One fired notification as a client reads it. ``suppressed`` is true for a firing a
    ``max_per_day`` cap held back: recorded, delivered nowhere."""

    id: int
    rule: str
    severity: Severity
    text: str
    ts: datetime
    cycle_id: str | None
    suppressed: bool


def build_router(storage: StorageBackend) -> APIRouter:
    """One route over the caller-owned ``storage``; this router never closes it."""
    router = APIRouter()

    @router.get("/notifications", response_model=list[NotificationItemView])
    def list_notifications(
        after: int = Query(0, ge=0, description="The last id a client has seen; 0 reads from the start."),
        limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    ) -> list[NotificationItemView]:
        return [
            NotificationItemView(
                id=row.id,
                rule=row.rule,
                severity=row.severity,
                text=row.text,
                ts=row.ts,
                cycle_id=row.cycle_id,
                suppressed=row.suppressed,
            )
            for row in storage.notifications_after(after, limit)
        ]

    return router

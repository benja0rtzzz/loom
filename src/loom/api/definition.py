"""``GET /definition`` — the bundle's shape, for a client that has never seen
this agent before (DESIGN.md §12 "agent-specific, from the bundle"; a
viewer app needs to show what an agent *is* before it can show
what it *does*).

The view models and the ``definition_view`` builder live in
``loom.core.definition``, so they import and run
with the server libraries absent (ADR 0012) and so ``core.loop.run_cycle``
can build the exact same redacted shape for ``write_cycle_record``'s
revision definition. This module keeps only the FastAPI wiring.
"""

from __future__ import annotations

from fastapi import APIRouter

from ..contracts.bundle import Bundle
from ..core.definition import BundleDefinitionView, definition_view

__all__ = ["build_router"]


def build_router(bundle: Bundle) -> APIRouter:
    """Closes over the caller-owned `bundle` -- mirrors every other route
    module's `build_router(storage)` convention (`observations.py`,
    `signals.py`, `stream.py`); a bundle's definition is immutable for the
    life of one `create_app` process, so there is nothing to query per
    request beyond re-projecting the same in-memory model."""
    router = APIRouter()
    view = definition_view(bundle)

    @router.get("/definition", response_model=BundleDefinitionView)
    def definition() -> BundleDefinitionView:
        return view

    return router

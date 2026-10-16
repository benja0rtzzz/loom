"""The API's one answer for a `timezone: host` bundle (ADR 0012 §4).

`POST /proposals/{id}/approve` and `GET /reports` read measures, and a `host`
bundle's calendar periods need the embedding host's zone. The host's zone is a
fact about the person, not the process: it moves with them, and `run_cycle` and
`safety.release.approve` take it on every call for that reason. A zone given to
`create_app` once would go stale in a long-lived app and read the wrong day with
no error, so both routes refuse with a reason and the host reads and releases
in-process, where it holds the zone.
"""

from __future__ import annotations

from fastapi import HTTPException

from ..contracts.bundle import HOST_TIMEZONE, Bundle

__all__ = ["refuse_host_timezone"]


def refuse_host_timezone(bundle: Bundle, route: str) -> None:
    """501 for `route` when the bundle declares `timezone: host`, before any work.
    The API has no zone to anchor a period in, and assuming UTC is never an option
    (ADR 0004)."""
    if bundle.timezone == HOST_TIMEZONE:
        raise HTTPException(
            status_code=501,
            detail=(
                f"{route} is refused for a bundle that declares timezone {HOST_TIMEZONE!r}: "
                "the zone is the embedding host's to supply and this API is never given it "
                "(ADR 0012) -- the host reads measures from its own cycle and releases with "
                "safety.release.approve(timezone=...)"
            ),
        )

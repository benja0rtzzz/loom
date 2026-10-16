"""The host's time zone — the one check behind `timezone: host` (ADR 0012 §4,
ADR 0004 §9).

A bundle that declares `timezone: host` has its host pass the IANA zone name to
every call that reads a calendar `period` measure: `core/loop.py::run_cycle` each
cycle, `safety/release.py::approve` each release. Both call `validate_host_timezone`,
so they can never disagree about what is refused, and each refusal names the call
the host got wrong. The Agent API passes no zone, so `api/zone.py` refuses its two
measure routes for such a bundle instead (ADR 0012 §4).
"""

from __future__ import annotations

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..contracts.adapter import _ZONE_UNKNOWN, _zone_problem
from ..contracts.bundle import HOST_TIMEZONE, Bundle

__all__ = ["validate_host_timezone"]


def validate_host_timezone(bundle: Bundle, timezone: str | None, *, caller: str) -> ZoneInfo | None:
    """A missing zone, a name the tz database lacks or spells differently ("europe/paris"
    is refused naming 'Europe/Paris', on every OS), or a zone passed to a bundle that
    does not declare `host` is refused (`ValueError`) before any work, never defaulted
    or silently overridden (a UTC day is not the person's day, ADR 0004). Returns the
    host's zone, or None when the bundle does not declare `host`. `caller` names the
    function the host called ("run_cycle", "approve"), so the reason points at the
    `timezone=` it should have passed."""
    if bundle.timezone != HOST_TIMEZONE:
        if timezone is not None:
            raise ValueError(
                f"a timezone ({timezone!r}) was passed to {caller}, but the bundle's timezone is "
                f"{bundle.timezone!r}, not {HOST_TIMEZONE!r} -- a host never silently "
                "overrides a bundle's own zone (ADR 0012)"
            )
        return None
    if not timezone:
        raise ValueError(
            f"bundle declares timezone {HOST_TIMEZONE!r} but no timezone was given -- "
            f"pass the host's IANA zone name as timezone= to {caller} on every call; "
            "no zone is assumed (ADR 0012)"
        )
    # The loader's own spelling check (ADR 0012: same bundle, same answer on every OS):
    # `ZoneInfo` alone would take "europe/paris" on macOS and refuse it on Linux.
    problem = _zone_problem(timezone)
    cause: Exception | None = None
    if problem is None:
        try:
            return ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
            # `_zone_problem` lets a host with no tz database at all through (an
            # environment fact the loader leaves to preflight); here the zone is needed,
            # and cannot load, so it is refused with the advice below, not a KeyError.
            problem, cause = _ZONE_UNKNOWN, exc
    raise ValueError(
        f"timezone {timezone!r} passed to {caller} {problem} -- pass an IANA name such "
        "as 'America/Mexico_City' (and ship the `tzdata` package on a host with no system "
        "tz database) (ADR 0012)"
    ) from cause

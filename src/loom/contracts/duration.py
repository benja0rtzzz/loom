"""Shared duration scalar — one validated time-quantity for every cadence/window.

``evaluate_every``, a measure ``window``, and ``limits.window`` are the same thing: a
human-written lookback like ``24h`` / ``1d`` / ``1h30m``. We parse a small explicit
shorthand (``<int><unit>`` segments; units s/m/h/d/w/mo/y) rather than pull a
natural-language duration dependency for a ten-line need — reuse-over-rebuild cuts the
other way when the reuse target is heavier than what it replaces. Validated at load so
a malformed window is a config error, never a silent wrong query window.

``mo`` (month) and ``y`` (year) are **nominal** — 30 and 365 days — because a duration is
anchor-free and calendar months/years are irregular. That is fine for the cadence/window/
deadline uses here; if a calendar-exact deadline is ever needed it becomes an absolute
datetime, not a fuzzier duration. ``m`` stays minutes, so month is the two-letter ``mo``.
"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Annotated

from pydantic import AfterValidator

# timedelta-native units map straight to its kwargs; mo/y have no timedelta kwarg, so they
# accumulate into days at a nominal rate (see module docstring).
_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days", "w": "weeks"}
_DAYS = {"mo": 30, "y": 365}
# `mo` must precede the single-char class so '5mo' tokenizes as month, not minutes + stray.
_TOKEN = re.compile(r"(\d+)(mo|[smhdwy])")


def parse_duration(value: str) -> timedelta:
    """``'24h'`` / ``'1d'`` / ``'1h30m'`` / ``'3mo'`` / ``'1y6mo'`` -> timedelta.
    Raises ValueError on junk."""
    s = value.strip()
    parts = _TOKEN.findall(s)
    # The concatenation check rejects stray characters the token regex would skip over.
    if not parts or "".join(f"{n}{u}" for n, u in parts) != s:
        raise ValueError(
            f"invalid duration {value!r}; use forms like '24h', '1d', '1h30m', '3mo', "
            "'1y6mo' (units: s, m, h, d, w, mo, y)"
        )
    kw: dict[str, int] = {}
    for n, u in parts:
        if u in _DAYS:
            kw["days"] = kw.get("days", 0) + int(n) * _DAYS[u]
        else:
            kw[_UNITS[u]] = kw.get(_UNITS[u], 0) + int(n)
    result = timedelta(**kw)
    if result <= timedelta(0):
        raise ValueError(f"duration {value!r} must be > 0 (a zero-length duration is meaningless)")
    return result


def _validate(value: str) -> str:
    parse_duration(value)  # raises on malformed input
    return value.strip()


# Stored as its plain string (open-protocol wire format) and validated on load; the
# engine calls `parse_duration` when it needs the timedelta.
Duration = Annotated[str, AfterValidator(_validate)]

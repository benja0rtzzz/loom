"""Limits — the bundle's safety circuit breaker (rolling window).

Authority is ``contracts.bundle.Limits`` (caps, global-not-per-method, no
``max_cost``; DESIGN.md §9) and ``storage.backend.AuditWindowUsage`` (what
``max_calls``/``max_tokens`` actually count). ``check_limits`` evaluates the
current window via ``StorageBackend.audit_window_usage`` — an SQL aggregate,
never a full-ledger scan (CLAUDE.md "structured data is queried, not loaded
wholesale"). Checked before every model-call attempt, retries included
(``core/loop.py::_LedgeredTransport``; ADR 0013 §5).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from ..contracts.bundle import Limits
from ..contracts.duration import parse_duration
from ..storage.backend import StorageBackend
from ..storage.records import LimitsCap
from ..util.time import now_utc


@dataclass(frozen=True)
class LimitsDecision:
    """The breaker's verdict for the current rolling window. Mirrors
    ``safety.gate.GateDecision``'s reason-carrying shape: a consumer must see
    *why* without spelunking. ``cap`` names which configured cap
    tripped it — ``LimitsCap`` lives in ``storage.records`` so this module can
    import it without storage ever importing safety (ADR 0007 §4: a closed
    vocabulary, typed rather than parsed back out of ``reason``'s free text).
    ``None`` exactly when ``tripped`` is ``False``."""

    tripped: bool
    reason: str | None = None
    cap: LimitsCap | None = None


def check_limits(
    backend: StorageBackend, limits: Limits, *, now: datetime | None = None
) -> LimitsDecision:
    """Evaluate ``limits`` against the audit ledger's trailing ``limits.window``,
    rolling from ``now`` (defaults to the current UTC instant — inject ``now``
    in tests rather than sleeping across a window boundary).

    Reaching a cap trips the breaker (``count >= cap``, not only exceeding it):
    "max N per window" reads as "no more than N", so the (N+1)th call is what
    the breaker exists to stop, which means it must already be tripped once N
    have happened.
    """
    if now is None:
        now = now_utc()
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware (limits.window anchors on UTC)")

    if limits.max_calls is None and limits.max_tokens is None:
        return LimitsDecision(tripped=False)

    start = now - parse_duration(limits.window)
    usage = backend.audit_window_usage(start, now)

    if limits.max_calls is not None and usage.calls >= limits.max_calls:
        return LimitsDecision(
            tripped=True,
            reason=(
                f"max_calls reached: {usage.calls} calls >= cap {limits.max_calls} "
                f"in the trailing {limits.window} window"
            ),
            cap=LimitsCap.max_calls,
        )
    if limits.max_tokens is not None and usage.tokens >= limits.max_tokens:
        return LimitsDecision(
            tripped=True,
            reason=(
                f"max_tokens reached: {usage.tokens} tokens >= cap {limits.max_tokens} "
                f"in the trailing {limits.window} window"
            ),
            cap=LimitsCap.max_tokens,
        )
    return LimitsDecision(tripped=False)

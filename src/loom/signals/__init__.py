"""Signals — agent-to-agent messages riding the observation seam.

`signal.py` owns the whole concern: the closed type vocabulary
(`SignalKind`), the authored shape (`Signal`), the Envelope projection in
both directions (`to_envelope`/`from_envelope`), and the derived-not-stored
ack fold (`fold_acks`/`AckFold`) — mirroring `src/loom/audit/ledger.py`,
where one module owns its own shape so no second source of truth appears
when a consumer (the wave-2 `GET /signals` route) lands on top. No new
table, no DDL, no `StorageBackend` method — see `signal.py`'s docstring.
"""

from .signal import (
    SIGNAL_SOURCE,
    AckFold,
    Signal,
    SignalError,
    SignalKind,
    fold_acks,
    from_envelope,
    to_envelope,
)

__all__ = [
    "SIGNAL_SOURCE",
    "AckFold",
    "Signal",
    "SignalError",
    "SignalKind",
    "fold_acks",
    "from_envelope",
    "to_envelope",
]

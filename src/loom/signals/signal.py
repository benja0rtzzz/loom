"""Signal shape — the declared agent-to-agent message riding the observation
seam (ADR 0001).

Signals are Envelopes, not a new store: the existing observations table and
its `fields.<path>` query surface (`storage/sqlite_backend.py`) already
persist and query structured records, so this module owns only the *shape* —
`SignalKind` (the closed v1 type vocabulary), `Signal` (what an agent
authors), and the Envelope projection in both directions. Delivery state is
never stored — `fold_acks` derives acked/unacked as a fold over `signal.ack`
envelopes (ADR 0007 §2: operations only move in the safe direction).

The keystone (`id`/`timestamp`/`type`) is deterministic and never
model-sourced (ADR 0001): `type` carries the signal's `kind` directly, never
duplicated into `fields`. See `to_envelope`/`_deterministic_id` for how `id`
is derived.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from ..contracts.envelope import Envelope
from ..util.time import now_utc, require_utc, to_utc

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


class SignalKind(str, Enum):
    """The closed v1 signal type vocabulary — ADR 0007 §1:
    an undeclared kind has no spelling. Doubles as `Envelope.type`; a
    signal's kind is never duplicated into `fields`."""

    note = "signal.note"
    ask = "signal.ask"
    ack = "signal.ack"


_SIGNAL_TYPES = frozenset(k.value for k in SignalKind)

SIGNAL_SOURCE = "signals"
"""`Envelope.source` for every signal. Identity is `(source, id)` same as any
adapter (ADR 0001) — signals are not adapter output, so they get one fixed
pseudo-source name instead of borrowing an adapter's."""


class SignalError(ValueError):
    """A signal this module refuses — names what was wrong. Raised by
    `from_envelope` for a stored record that does not decode as a `Signal`."""


class Signal(BaseModel):
    """What an agent authors: a `signal.note`/`signal.ask`/`signal.ack` bound
    for one addressee. `id` is deliberately not a field here — ADR 0001
    forbids the keystone from being author-supplied; `to_envelope` derives
    it. `correlation_id` is required on every kind (including `note`/`ask`):
    it is the handle a later `signal.ack` must carry to mark this one acked
    (`fold_acks`) — a signal with no correlation_id could never be
    acknowledged."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    kind: SignalKind
    from_: str = Field(alias="from", min_length=1)
    to: str = Field(min_length=1)
    correlation_id: str = Field(min_length=1)
    body: dict[str, Any] = Field(default_factory=dict)
    timestamp: datetime

    @field_validator("timestamp")
    @classmethod
    def _require_utc(cls, dt: datetime) -> datetime:
        return require_utc(dt)  # type: ignore[return-value]  # field is required, never None


def to_envelope(signal: Signal, *, ingested_at: datetime | None = None) -> Envelope:
    """`Signal` -> `Envelope`. `ingested_at` mirrors
    `adapters.gate.NormalizeGate.normalize`'s own parameter (engine-stamped,
    defaults to now); the keystone is derived only from `signal`'s own
    declared fields, never from `ingested_at`."""
    payload = {
        "from": signal.from_,
        "to": signal.to,
        "correlation_id": signal.correlation_id,
        "kind": signal.kind.value,
        "timestamp": signal.timestamp.isoformat(),
        "body": signal.body,
    }
    return Envelope(
        id=_deterministic_id(payload),
        source=SIGNAL_SOURCE,
        type=signal.kind.value,
        timestamp=signal.timestamp,
        ingested_at=to_utc(ingested_at) if ingested_at is not None else now_utc(),
        timestamp_imputed=False,
        fields={
            "from": signal.from_,
            "to": signal.to,
            "correlation_id": signal.correlation_id,
            "body": signal.body,
        },
    )


def from_envelope(envelope: Envelope) -> Signal:
    """`Envelope` -> `Signal`, rejecting anything that does not decode as one
    of this module's shape — `SignalError` names what was wrong (Watch:
    `Envelope.fields` is `dict[str, Any]`; the gate does not validate a
    signal's shape, this function does)."""
    if envelope.type not in _SIGNAL_TYPES:
        raise SignalError(
            f"envelope type {envelope.type!r} is not a signal kind; expected one of "
            f"{sorted(_SIGNAL_TYPES)}"
        )
    fields = envelope.fields
    try:
        return Signal.model_validate(
            {
                "kind": envelope.type,
                "from": fields.get("from"),
                "to": fields.get("to"),
                "correlation_id": fields.get("correlation_id"),
                "body": fields.get("body", {}),
                "timestamp": envelope.timestamp,
            }
        )
    except ValidationError as exc:
        raise SignalError(f"malformed signal envelope {envelope.id!r}: {exc}") from exc


@dataclass(frozen=True)
class AckFold:
    """The derived delivery state over a list of signal envelopes — never
    stored; recomputed from the append-only log every time."""

    acked: list[Envelope]
    unacked: list[Envelope]


def fold_acks(envelopes: list[Envelope]) -> AckFold:
    """Fold `signal.ack` envelopes into acked/unacked over the rest (ADR 0007
    level 2: acked-ness only ever moves in the safe direction — a `note`/`ask`
    is acked once any `signal.ack` in the list shares its `correlation_id`,
    and nothing in this function can move a signal back to unacked). Acks
    themselves are excluded from both output lists — an ack is not a thing
    that itself gets acked."""
    acked_correlation_ids = {
        e.fields.get("correlation_id") for e in envelopes if e.type == SignalKind.ack.value
    }
    acked: list[Envelope] = []
    unacked: list[Envelope] = []
    for e in envelopes:
        if e.type == SignalKind.ack.value:
            continue
        if e.fields.get("correlation_id") in acked_correlation_ids:
            acked.append(e)
        else:
            unacked.append(e)
    return AckFold(acked=acked, unacked=unacked)


def _deterministic_id(payload: dict[str, Any]) -> str:
    """A natural-key-style hash of the signal's own declared fields (ADR
    0001: `identity.strategy: natural_key`) — the same "sorted-key canonical
    JSON -> sha256" shape `adapters/gate.py`'s `_canonical_hash` uses, kept as
    a small self-contained copy here rather than importing that module's
    private helper: `AdapterConfig`/`NormalizeGate` require a mandatory
    `trigger`/`transport`/`auth` built for polled/pushed adapter sources, a
    poor fit for an in-core, hand-authored signal — this package does not
    depend on `adapters/*`."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

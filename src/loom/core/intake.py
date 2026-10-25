"""Add observations: an app hands Loom records at one shared write (DESIGN.md §12).

`Commands.add_observations` is the call and `POST /observations` its thin caller, so the
two transports can only agree. Only an adapter declaring `trigger: push` takes records,
and each is the source's raw record: its own recipe and gate normalize it, and then
`loop.ingest_envelope` does what it does for a fetched one (extraction checked against
its text, the store's write).

It is not a cycle: no cycle lock, no evaluation, no proposals. The rows and extraction
calls it writes name no cycle (`cycle_id` is `None`, ADR 0013 §6: no cycle made them).
A record is acknowledged once its row is committed, and a call is not one transaction:
records are independent, a refused one must not undo its neighbours, and extraction
awaits a model between writes. Adds to one store take turns (`StorageBackend.hold_add`),
and a resend changes nothing the store holds, so a call that fails midway is sent again.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from ..adapters.gate import GateRejection, NormalizeGate, RefusalReason
from ..contracts.adapter import Adapter
from ..contracts.bundle import Bundle
from ..contracts.envelope import SetAsideReason
from ..errors import LoomError
from ..inference.transport import ChatTransport
from ..storage.backend import StorageBackend
from ..util.time import now_utc
from .loop import _validate_host_wiring, ingest_envelope, record_limit_trip

__all__ = ["MAX_RECORDS", "AddRefused", "ObservationsResult", "RecordOutcome", "add_observations"]

MAX_RECORDS = 1000


class AddRefused(LoomError, ValueError):
    """The call cannot be taken and nothing was written: it names an adapter that is unknown or
    fetches its own, the host's wiring contradicts the bundle, or it holds too few or too many
    records. `str()` is the reason."""


@dataclass(frozen=True)
class RecordOutcome:
    """What became of one record, by its position in the call. `stored` names the
    `(source, id)` it is stored under (a resend names the same), `unextracted` the fields
    held with their reasons (ADR 0001 §8) and `unextracted_reason` the closed `SetAsideReason`
    beside each, so a count by reason never reads the text; `refused` carries the gate's reason
    as text and as the closed `refusal_reason`, and a stored record carries no refusal."""

    index: int
    status: Literal["stored", "refused"]
    source: str | None
    id: str | None
    reason: str | None
    unextracted: dict[str, str]
    unextracted_reason: dict[str, SetAsideReason] = field(default_factory=dict)
    refusal_reason: RefusalReason | None = None

    def __post_init__(self) -> None:
        if (self.status == "refused") != (self.refusal_reason is not None):
            raise ValueError("a record is refused with a closed refusal_reason, and stored without one")


@dataclass(frozen=True)
class ObservationsResult:
    adapter: str
    records: list[RecordOutcome]


async def add_observations(
    bundle: Bundle,
    storage: StorageBackend,
    gates: Mapping[str, NormalizeGate],
    adapter: str,
    records: Sequence[Any],
    *,
    transport: ChatTransport | None,
    adapters: Sequence[Adapter],
) -> ObservationsResult:
    """Store each record of `records` for the push adapter `adapter`, in order, and name
    every outcome. Raises `AddRefused` before anything is written when the host's wiring
    contradicts the bundle's `host` declarations, as `run_cycle` does (`_validate_host_wiring`,
    ADR 0012 §4), when `adapter` is not a push adapter of the bundle, or on a call out of bounds."""
    try:
        _validate_host_wiring(bundle, transport, adapters)
    except ValueError as exc:
        raise AddRefused(str(exc)) from exc
    gate = gates.get(adapter)
    if gate is None:
        declared = {a.name: a.trigger.mode.value for a in bundle.adapters}
        raise AddRefused(
            f"adapter {adapter!r} is a {declared[adapter]} adapter, and only a `trigger: push` "
            "adapter takes handed-in records"
            if adapter in declared
            else f"no adapter named {adapter!r}: the bundle's push adapters are {sorted(gates)}"
        )
    if not 1 <= len(records) <= MAX_RECORDS:
        raise AddRefused(f"an add takes 1 to {MAX_RECORDS} records, got {len(records)}")
    now = now_utc()
    outcomes: list[RecordOutcome] = []
    trip = None
    async with storage.hold_add():
        for index, record in enumerate(records):
            try:
                envelope = gate.normalize(record)
            except GateRejection as exc:
                outcomes.append(
                    RecordOutcome(index, "refused", None, None, str(exc), {}, {}, exc.kind)
                )
                continue
            ingested = await ingest_envelope(
                envelope, gate.config, storage, bundle=bundle, transport=transport, now=None,
                extraction_now=now, cycle_id=None, extraction_cycle_id=None, skip_identical=True,
            )
            assert ingested is not None  # a push adapter declares no streams: its one recipe always applies
            resolved, tripped = ingested
            trip = trip or tripped
            # The reply is the row the store holds, not this send's reading of it: a kept row
            # (`on_conflict: ignore`) or a field held since an earlier send differs. A key the
            # store dropped as rolled up has no row, so the reading stands.
            stored = storage.get_envelope(resolved.source, resolved.id) or resolved
            outcomes.append(
                RecordOutcome(
                    index, "stored", stored.source, stored.id, None, dict(stored.unextracted),
                    dict(stored.unextracted_reason),
                )
            )
        if trip is not None:
            record_limit_trip(storage, bundle, trip, now, None)
    return ObservationsResult(adapter=adapter, records=outcomes)

"""A tombstoned key its source yields again spends no extraction call.

A row that rolled up leaves its key behind (`rollup._tombstone`) so a re-poll cannot
store the record twice. Extraction runs after the gate (ADR 0001 §8), so without a look
at the tombstone `_consume` would pay a model call for a record `write_envelope` then
drops. These use the real `run_cycle` over a real store and count the model's calls.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from loom.contracts import Envelope, OnConflict, RetentionSpec, StorageConfig
from loom.core.loop import run_cycle

from .support import wire
from .test_core_loop import (
    _ACTOR,
    _AMOUNT_AND_MERCHANT,
    _NOW,
    _PURCHASE_TEXT,
    _ScriptedTransport,
    _fs_extraction_adapter,
    _on_target_bundle,
)

from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_MEASURES = {"purchases": {"aggregation": "count", "filter": "type == 'purchase'"}}
_SECOND_TEXT = "Paid $20.00 to Globex Corp on Friday."
_SECOND_REPLY = '{"amount": 20.0, "merchant": "Globex Corp"}'


async def _cycle(world, adapter, transport, now=_NOW):
    bundle, storage, registry, executor = world
    return await run_cycle(
        bundle, storage, registry, executor, actor=_ACTOR, transport=transport, adapters=[adapter], now=now
    )


async def _p1_rolled_up(tmp_path, **bundle_fields):
    """Cycle one stores `p1` (one model call), then its row rolls up and its key is tombstoned."""
    bundle = _on_target_bundle(measures=_MEASURES, **bundle_fields)
    world = (bundle, *wire(tmp_path / "db", bundle))
    adapter = _fs_extraction_adapter(tmp_path / "in", {"p1": _PURCHASE_TEXT})
    transport = _ScriptedTransport([_AMOUNT_AND_MERCHANT, *[_SECOND_REPLY] * 4])
    await _cycle(world, adapter, transport)
    [p1] = [e async for e in adapter.fetch()]
    assert len(transport.calls) == 1 and world[1].get_envelope("bank", p1.id) is not None
    world[1].compact(bundle.measures, datetime.now(timezone.utc) + timedelta(days=1))
    assert world[1].get_envelope("bank", p1.id) is None
    return world, adapter, transport, p1.id


async def test_tombstoned_key_spends_no_call(tmp_path):
    # Fails without the tombstone look in `_resolve_extraction`: the re-yielded
    # `p1` costs a second model call. It still reaches `write_envelope`, which
    # drops it, so `consumed` counts it as before and no skip is tallied.
    world, adapter, transport, p1_id = await _p1_rolled_up(tmp_path)

    result = await _cycle(world, adapter, transport)

    assert len(transport.calls) == 1
    assert world[1].get_envelope("bank", p1_id) is None
    assert result.consumed == 1 and result.skips == []


async def test_fresh_record_still_extracted(tmp_path):
    # Beside the tombstoned `p1`, a record never seen before pays its one call:
    # the look is per record, not a cycle-wide switch.
    world, adapter, transport, p1_id = await _p1_rolled_up(tmp_path)
    (tmp_path / "in" / "p2.txt").write_text(_SECOND_TEXT)

    result = await _cycle(world, adapter, transport)

    assert len(transport.calls) == 2 and _SECOND_TEXT in transport.calls[1][1].content
    assert world[1].get_envelope("bank", p1_id) is None and result.consumed == 2


async def test_stored_untombstoned_still_reused(tmp_path):
    # A record stored and never rolled up keeps the re-poll reuse: no call and
    # its values kept, while its tombstoned sibling stays unextracted and dropped.
    world, adapter, transport, p1_id = await _p1_rolled_up(tmp_path)
    storage = world[1]
    (tmp_path / "in" / "p2.txt").write_text(_SECOND_TEXT)
    await _cycle(world, adapter, transport)
    [p2] = [e async for e in adapter.fetch() if e.id != p1_id]
    first = storage.get_envelope("bank", p2.id)
    assert first is not None and len(transport.calls) == 2

    result = await _cycle(world, adapter, transport)

    assert len(transport.calls) == 2
    assert storage.get_envelope("bank", p2.id).fields == first.fields == {"amount": 20.0, "merchant": "Globex Corp"}
    assert result.consumed == 2 and storage.get_envelope("bank", p1_id) is None


async def test_only_tombstoned_still_sweeps(tmp_path):
    # A cycle that yields nothing but a tombstoned key must still reach
    # `write_envelope`, whose retention sweep rolls up rows past `raw_window`:
    # fails if that record is dropped before the write (a 102-day-old row stays hot).
    retention = StorageConfig(retention=RetentionSpec(raw_window="1d"))
    world, adapter, transport, _ = await _p1_rolled_up(tmp_path, storage=retention)
    storage = world[1]
    old = _NOW - timedelta(days=102)
    storage.write_envelope(
        Envelope(id="old", source="legacy", type="purchase", timestamp=old, ingested_at=old),
        OnConflict.update,
        now=_NOW,
    )
    assert storage.get_envelope("legacy", "old") is not None  # the sweep is damped for hours

    result = await _cycle(world, adapter, transport, now=_NOW + timedelta(days=1))

    assert storage.get_envelope("legacy", "old") is None
    assert len(transport.calls) == 1 and result.consumed == 1

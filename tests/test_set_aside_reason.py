"""The closed reason beside the text of a held field (`Envelope.unextracted_reason`, ADR 0001 §8):
every place `_resolve_extraction` holds a field gives the text and a `SetAsideReason` together,
the store keeps both, and a cycle's tally counts the reasons without reading the text. Over
the real loop and a real SQLite store; only the model seam is a fake."""

from __future__ import annotations

import sqlite3

import pytest
from pydantic import ValidationError

from loom.contracts import Limits
from loom.contracts.adapter import IngestSpec, OnConflict
from loom.contracts.envelope import Envelope, PendingExtraction, SetAsideReason
from loom.core.loop import _consume, ingest_envelope
from loom.inference import ChatTransport, TransportError
from loom.storage import SqliteStorageBackend

from .support import make_bundle, wire
from .test_core_loop import (
    _NOW, _bundle, _extraction_adapter_config, _pending_envelope, _PendingExtractionAdapter, _ScriptedTransport,
)

TEXT = "Paid $45.00 to Acme Corp on Monday."
R = SetAsideReason


class _Down(ChatTransport):
    async def complete(self, messages, *, temperature=None, max_tokens=None):
        raise TransportError("endpoint unreachable")


async def _held(tmp_path, reply, *, fields=("amount", "merchant", "category"), text=TEXT, bundle=None, **types):
    """The reasons one extraction leaves on its record, for a scripted model `reply`."""
    types = types or {"amount": "number", "merchant": "string", "category": "string"}
    bundle = bundle or _bundle()
    storage, _, _ = wire(tmp_path, bundle)
    adapter = _PendingExtractionAdapter(_extraction_adapter_config(**types), [_pending_envelope("o1", text, *fields)])
    transport = reply if isinstance(reply, ChatTransport) else _ScriptedTransport([reply])
    await _consume([adapter], storage, bundle=bundle, transport=transport, now=_NOW, cycle_id="c1")
    return storage.get_envelope("bank", "o1")


async def test_reply_failures_each_get_a_reason(tmp_path):
    reply = '{"amount": "45.00", "merchant": "Globex Corp", "category": null}'

    env = await _held(tmp_path, reply)

    assert env.unextracted_reason == {"amount": R.reply_malformed, "merchant": R.not_in_text, "category": R.no_value}
    assert set(env.unextracted_reason) == set(env.unextracted)


async def test_unparseable_reply_is_malformed(tmp_path):
    env = await _held(tmp_path, "I could not read that.", fields=("amount",), amount="number")

    assert env.unextracted_reason == {"amount": R.reply_malformed}


async def test_model_failure_is_model_failed(tmp_path):
    env = await _held(tmp_path, _Down(), fields=("amount",), amount="number")

    assert env.unextracted_reason == {"amount": R.model_failed} and "unreachable" in env.unextracted["amount"]


async def test_no_transport_is_no_model(tmp_path):
    storage, _, _ = wire(tmp_path, _bundle())
    adapter = _PendingExtractionAdapter(_extraction_adapter_config(amount="number"), [_pending_envelope("o1", TEXT, "amount")])

    await _consume([adapter], storage, now=_NOW, cycle_id="c1")

    assert storage.get_envelope("bank", "o1").unextracted_reason == {"amount": R.no_model}


async def test_tripped_breaker_is_limits_tripped(tmp_path):
    bundle = _bundle(limits=Limits(max_calls=1, window="1d"))
    storage, _, _ = wire(tmp_path, bundle)
    envelopes = [_pending_envelope("o1", TEXT, "amount"), _pending_envelope("o2", TEXT, "amount")]
    adapter = _PendingExtractionAdapter(_extraction_adapter_config(amount="number"), envelopes)

    await _consume([adapter], storage, bundle=bundle, transport=_ScriptedTransport(['{"amount": 45}']), now=_NOW, cycle_id="c1")

    assert storage.get_envelope("bank", "o1").unextracted_reason == {}
    assert storage.get_envelope("bank", "o2").unextracted_reason == {"amount": R.limits_tripped}


async def _ingest(storage, config, envelope, transport=None):
    return await ingest_envelope(
        envelope, config, storage, bundle=_bundle(), transport=transport, now=_NOW,
        extraction_now=_NOW, cycle_id="c1", extraction_cycle_id="c1",
    )


async def test_holds_that_ask_no_model(tmp_path, monkeypatch):
    storage, _, _ = wire(tmp_path, _bundle())
    config = _extraction_adapter_config(["amount", "merchant"], amount="number", phantom={"refund": {"merchant": "string"}})

    no_text, _ = await _ingest(storage, config, Envelope(
        id="a", source="bank", type="purchase", timestamp=_NOW, ingested_at=_NOW,
        pending_extraction=PendingExtraction(fields=["amount"], text=None)))
    no_type, _ = await _ingest(storage, config, _pending_envelope("b", TEXT, "merchant"))
    no_recipe, _ = await _ingest(storage, config, _pending_envelope("c", TEXT, "unlisted"))
    monkeypatch.setattr(storage, "is_rolled_up", lambda source, id: True)
    rolled, _ = await _ingest(storage, config, _pending_envelope("d", TEXT, "amount"))

    assert no_text.unextracted_reason == {"amount": R.no_text}
    assert no_type.unextracted_reason == {"merchant": R.no_catalog_type}
    assert no_recipe.unextracted_reason == {"unlisted": R.no_instruction}
    assert rolled.unextracted_reason == {"amount": R.rolled_up}


async def test_kept_first_record_asks_no_model(tmp_path):
    storage, _, _ = wire(tmp_path, _bundle())
    config = _extraction_adapter_config(amount="number").model_copy(update={"ingest": IngestSpec(on_conflict=OnConflict.ignore)})
    await _ingest(storage, config, _pending_envelope("a", TEXT, "amount"))  # stored first, with no model

    again, _ = await _ingest(storage, config, _pending_envelope("a", TEXT, "amount"))

    assert again.unextracted_reason == {"amount": R.kept_first}


async def test_a_final_failure_keeps_its_reason(tmp_path):
    bundle = _bundle()
    storage, _, _ = wire(tmp_path, bundle)
    adapter = _PendingExtractionAdapter(_extraction_adapter_config(merchant="string"), [_pending_envelope("o1", TEXT, "merchant")])
    first = _ScriptedTransport(['{"merchant": "Globex Corp"}'])
    await _consume([adapter], storage, bundle=bundle, transport=first, now=_NOW, cycle_id="c1")
    second = _ScriptedTransport([])  # asked again, it would fail the test

    await _consume([adapter], storage, bundle=bundle, transport=second, now=_NOW, cycle_id="c2")

    assert second.calls == []
    assert storage.get_envelope("bank", "o1").unextracted_reason == {"merchant": R.not_in_text}


def test_held_without_reason_unrecorded():
    held = dict(id="a", source="s", type="t", timestamp=_NOW, ingested_at=_NOW, unextracted={"x": "why"})

    assert Envelope(**held).unextracted_reason == {"x": R.unrecorded}
    with pytest.raises(ValidationError, match="not held"):
        Envelope(**held, unextracted_reason={"y": R.no_model})


def test_reasons_survive_store_and_tally(tmp_path):
    storage = SqliteStorageBackend(make_bundle("reasons"), base_dir=tmp_path)
    for i, (reason, source) in enumerate([(R.no_model, "bank"), (R.no_model, "bank"), (R.not_in_text, "mail.a")]):
        storage.write_envelope(
            Envelope(id=f"o{i}", source=source, type="t", timestamp=_NOW, ingested_at=_NOW,
                     unextracted={"x": "text"}, unextracted_reason={"x": reason}),
            cycle_id="c1",
        )
    storage.write_envelope(Envelope(id="other", source="bank", type="t", timestamp=_NOW, ingested_at=_NOW), cycle_id="c2")

    tally = storage.tally_cycle_observations("c1")
    rows = storage.query_observations(select=["unextracted_reason"], limit=10, cycle_id="c1").rows

    assert tally.by_source == {"bank": 2, "mail.a": 1}
    assert tally.set_aside == {"no_model": 2, "not_in_text": 1}
    assert storage.get_envelope("mail.a", "o2").unextracted_reason == {"x": R.not_in_text}
    assert sorted(r["unextracted_reason"]["x"] for r in rows) == ["no_model", "no_model", "not_in_text"]
    assert storage.tally_cycle_observations("nope").by_source == {}


def test_v11_store_holds_read_unrecorded(tmp_path):
    bundle = make_bundle("reasons")
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    storage.write_envelope(
        Envelope(id="old", source="bank", type="t", timestamp=_NOW, ingested_at=_NOW, unextracted={"x": "no model"}),
        cycle_id="c0",
    )
    storage.close()
    conn = sqlite3.connect(storage.path)
    conn.execute("ALTER TABLE observations DROP COLUMN unextracted_reason")
    conn.execute("PRAGMA user_version = 11")
    conn.commit()
    conn.close()

    migrated = SqliteStorageBackend(bundle, base_dir=tmp_path)

    assert migrated.get_envelope("bank", "old").unextracted_reason == {"x": R.unrecorded}
    assert migrated.tally_cycle_observations("c0").set_aside == {}  # nothing recorded, so nothing counted by reason
    assert migrated._conn.execute("PRAGMA user_version").fetchone()[0] >= 12
    migrated.close()


async def test_an_absurd_amount_is_held(tmp_path):
    env = await _held(tmp_path, '{"amount": 1' + "0" * 399 + "}", fields=("amount",), amount="number")

    assert env.fields == {} and env.unextracted_reason == {"amount": R.not_in_text}  # the cycle went on


def test_tally_counts_only_its_own_cycle(tmp_path):
    storage = SqliteStorageBackend(make_bundle("reasons"), base_dir=tmp_path)
    rows = [("c1", "bank", R.no_model), ("c2", "mail", R.not_in_text), ("c2", "mail", R.no_model), ("c2", "bank", R.model_failed)]
    for i, (cycle, source, reason) in enumerate(rows):
        storage.write_envelope(
            Envelope(id=f"o{i}", source=source, type="t", timestamp=_NOW, ingested_at=_NOW,
                     unextracted={"x": "text"}, unextracted_reason={"x": reason}),
            cycle_id=cycle,
        )

    first, second = storage.tally_cycle_observations("c1"), storage.tally_cycle_observations("c2")

    assert (first.by_source, first.set_aside) == ({"bank": 1}, {"no_model": 1})
    assert second.by_source == {"mail": 2, "bank": 1}
    assert second.set_aside == {"not_in_text": 1, "no_model": 1, "model_failed": 1}
    storage.close()

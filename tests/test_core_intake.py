"""`Commands.add_observations` — the in-process write an app hands its records to, over the
real gate, loop step, SQLite store and `tests/bundles/bundle.finance.yaml` with two push
adapters added in memory; only the model seam is a fake. `tests/test_api_intake.py` drives
the same call over HTTP, importing this file's rig.

Every test reads the store back through a second connection: an acknowledgement is only as
good as what another process can read.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from loom.audit import CheckpointStage
from loom.contracts import (
    AdapterConfig, Bundle, Envelope, ExtractorCascade, FieldSource, IdentitySpec, IdentityStrategy,
    IngestSpec, Limits, Locality, NormalizeMode, NormalizeSpec, OnConflict, SetAsideReason, TriggerMode,
    TriggerSpec,
)
from loom.core import AddRefused, Commands, ObservationsResult, RecordOutcome, RefusalReason
from loom.core.__main__ import build_wiring
from loom.core.intake import MAX_RECORDS
from loom.core.loop import ingest_envelope
from loom.inference import ChatTransport, Completion
from loom.storage import SqliteStorageBackend, StorageFull, add_lock
from loom.util.time import now_utc

from .support import wire
from .test_core_commands import ACTOR, _Down, _Gated, commands_over, finance_bundle
from .test_core_loop import _PURCHASE_TEXT, _ScriptedTransport, _FakeEmbedder
from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_AMOUNT_AND_MERCHANT = '{"amount": 45.0, "merchant": "Acme Corp"}'
_CATALOG = {"transaction": {"id": "string", "amount": "number", "merchant": "string"}}


def _stamp(minutes_ago: int = 1) -> str:
    return (now_utc() - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _push(name: str, fields: dict[str, FieldSource], **normalize) -> AdapterConfig:
    return AdapterConfig(
        name=name,
        trigger=TriggerSpec(mode=TriggerMode.push),
        normalize=NormalizeSpec(
            mode=NormalizeMode.declarative, type="transaction", timestamp_from="$.at",
            identity=IdentitySpec(strategy=IdentityStrategy.natural_key, key=["$.id"]),
            fields=fields, **normalize,
        ),
        catalog=_CATALOG,
    )


def push_bundle(inbox: Path, *, amount: float = 100, **overrides) -> Bundle:
    """The finance bundle (its poll adapter first, holding one transaction of `amount`) with `hook`,
    an app's structured records, and `receipts`, whose amount and merchant the model reads from a text."""
    bundle = finance_bundle(inbox, amount=amount)
    hook = _push("hook", {
        "id": FieldSource(path="$.id"), "amount": FieldSource(path="$.amount"),
        "merchant": FieldSource(path="$.merchant"),
    })
    receipts = _push(
        "receipts",
        {"id": FieldSource(path="$.id"), "amount": FieldSource(extract="the amount paid"),
         "merchant": FieldSource(extract="the merchant paid")},
        extractor=ExtractorCascade(slm="inference", from_="$.body"),
    )
    return bundle.model_copy(update={"adapters": [*bundle.adapters, hook, receipts], **overrides})


def sale(id: str, amount: float = 30, **more) -> dict:
    return {"id": id, "amount": amount, "merchant": "cafe", "at": _stamp(), **more}


def _rig(tmp_path, transport=None, **overrides):
    bundle = push_bundle(tmp_path / "inbox", **overrides)
    commands, storage = commands_over(bundle, tmp_path / "store", transport)
    return commands, storage, bundle


def _second_connection(bundle: Bundle, tmp_path) -> SqliteStorageBackend:
    return SqliteStorageBackend(bundle, base_dir=tmp_path / "store", read_only=True)


async def test_ack_comes_after_the_row_is_stored(tmp_path):
    # Fails if the reply is built before the row is committed: a second connection, as
    # another process holds, reads every record the reply calls stored.
    commands, storage, bundle = _rig(tmp_path)

    result = await commands.add_observations("hook", [sale("s1"), sale("s2", 40)])

    assert [(o.index, o.status, o.source) for o in result.records] == [(0, "stored", "hook"), (1, "stored", "hook")]
    other = _second_connection(bundle, tmp_path)
    stored = [other.get_envelope(o.source, o.id) for o in result.records]
    assert [e.fields["amount"] for e in stored] == [30, 40]
    assert [e.type for e in stored] == ["transaction"] * 2
    rows = other.query_observations(select=["id", "cycle_id"], filter="source == 'hook'", limit=10).rows
    assert len(rows) == 2 and {r["cycle_id"] for r in rows} == {None}  # no cycle made them
    other.close()


async def test_resend_is_a_noop(tmp_path):
    # Fails if a resend goes through `write_envelope`, which upserts `ingested_at`: the row,
    # the imputed-time record's included, must come back exactly as first stored.
    commands, storage, bundle = _rig(tmp_path)
    records = [sale("s1"), {"id": "s2", "amount": 5, "merchant": "kiosk"}]  # s2 has no event time
    first = await commands.add_observations("hook", records)
    before = [storage.get_envelope(o.source, o.id) for o in first.records]
    assert before[1].timestamp_imputed

    again = await commands.add_observations("hook", records)

    assert again == first
    assert [storage.get_envelope(o.source, o.id) for o in again.records] == before
    assert len(storage.query_observations(select=["id"], filter="source == 'hook'", limit=10).rows) == 2


async def test_changed_resend_is_applied(tmp_path):
    # A record that says something new under the same key is an update, not a duplicate.
    commands, storage, _ = _rig(tmp_path)
    [first] = (await commands.add_observations("hook", [sale("s1", 30)])).records

    [second] = (await commands.add_observations("hook", [sale("s1", 55)])).records

    assert (second.source, second.id) == (first.source, first.id)
    assert storage.get_envelope(first.source, first.id).fields["amount"] == 55


def test_a_store_upserts_ingested_at(tmp_path):
    # The premise of `skip_identical`: left to `write_envelope`, an identical record rewrites
    # its row, so a resend would move `ingested_at`.
    storage, _, _ = wire(tmp_path, push_bundle(tmp_path / "inbox"))
    first = Envelope(id="a", source="hook", type="transaction", timestamp=now_utc(), ingested_at=now_utc())
    storage.write_envelope(first)
    later = first.model_copy(update={"ingested_at": first.ingested_at + timedelta(hours=1)})

    storage.write_envelope(later)

    assert storage.get_envelope("hook", "a").ingested_at == later.ingested_at


async def test_refused_record_spares_neighbours(tmp_path):
    commands, storage, bundle = _rig(tmp_path)
    no_key = {"amount": 1, "merchant": "x", "at": _stamp()}

    result = await commands.add_observations("hook", [sale("s1"), "not an object", no_key, sale("s2", 40)])

    statuses = [(o.index, o.status) for o in result.records]
    assert statuses == [(0, "stored"), (1, "refused"), (2, "refused"), (3, "stored")]
    assert result.records[1].reason == "records must be JSON objects"
    assert "'$.id' resolved to nothing" in result.records[2].reason
    assert result.records[1].source is None and result.records[2].id is None  # nothing was stored for them
    other = _second_connection(bundle, tmp_path)
    assert sorted(r["fields.id"] for r in other.query_observations(
        select=["fields.id"], filter="source == 'hook'", limit=10).rows) == ["s1", "s2"]
    other.close()


async def test_extract_field_filled_and_checked(tmp_path):
    transport = _ScriptedTransport([_AMOUNT_AND_MERCHANT, '{"amount": 99.0, "merchant": "Acme Corp"}'])
    commands, storage, _ = _rig(tmp_path, transport)
    ok = {"id": "r1", "at": _stamp(), "body": _PURCHASE_TEXT}
    unsupported = {"id": "r2", "at": _stamp(), "body": "Paid to Acme Corp on Monday."}  # no amount in it

    first, second = (await commands.add_observations("receipts", [ok, unsupported])).records

    stored = storage.get_envelope(first.source, first.id)
    assert stored.fields["amount"] == 45.0 and stored.fields["merchant"] == "Acme Corp"
    assert set(stored.extracted) == {"amount", "merchant"} and first.unextracted == {}
    held = storage.get_envelope(second.source, second.id)
    assert "amount" not in held.fields and held.fields["merchant"] == "Acme Corp"  # the record stands
    assert set(second.unextracted) == {"amount"} == set(held.unextracted)  # held with a reason, not guessed
    calls = [e for e in storage.query_audit() if e.checkpoint_stage is CheckpointStage.inferred]
    assert len(calls) == 2 == len(transport.calls) and {e.cycle_id for e in calls} == {None}


async def test_no_model_holds_the_field(tmp_path):
    commands, storage, _ = _rig(tmp_path, transport=None)

    [only] = (await commands.add_observations("receipts", [{"id": "r1", "at": _stamp(), "body": _PURCHASE_TEXT}])).records

    assert only.status == "stored" and set(only.unextracted) == {"amount", "merchant"}
    assert set(storage.get_envelope(only.source, only.id).unextracted) == {"amount", "merchant"}
    assert storage.get_envelope(only.source, only.id).fields.get("amount") is None
    assert [e for e in storage.query_audit() if e.checkpoint_stage is CheckpointStage.inferred] == []


async def test_tombstoned_key_spends_no_call(tmp_path):
    transport = _ScriptedTransport([_AMOUNT_AND_MERCHANT] * 3)
    commands, storage, bundle = _rig(tmp_path, transport)
    record = {"id": "r1", "at": _stamp(), "body": _PURCHASE_TEXT}
    [first] = (await commands.add_observations("receipts", [record])).records
    storage.compact(bundle.measures, datetime.now(timezone.utc) + timedelta(days=2))  # its row rolls up
    assert storage.get_envelope(first.source, first.id) is None and storage.is_rolled_up(first.source, first.id)

    [again] = (await commands.add_observations("receipts", [record])).records

    assert len(transport.calls) == 1  # the same step as a fetch: a rolled-up key is not extracted again
    assert (again.status, again.source, again.id) == ("stored", first.source, first.id)
    assert storage.get_envelope(first.source, first.id) is None  # and the store still drops it


async def test_the_limits_breaker_holds_extraction(tmp_path):
    transport = _ScriptedTransport([_AMOUNT_AND_MERCHANT] * 3)
    commands, storage, _ = _rig(tmp_path, transport, limits=Limits(max_calls=1, window="1d"))
    texts = [{"id": f"r{i}", "at": _stamp(), "body": _PURCHASE_TEXT + f" Ref {i}."} for i in (1, 2)]

    first, second = (await commands.add_observations("receipts", texts)).records

    assert first.unextracted == {} and set(second.unextracted) == {"amount", "merchant"}
    assert all("breaker" in reason for reason in second.unextracted.values())
    assert len(transport.calls) == 1
    [trip] = storage.query_limit_trips()
    assert trip.cycle_id is None  # a trip outside any cycle, written like a cycle's


@pytest.mark.parametrize(
    ("adapter", "reason"),
    [("transaction-inbox", "poll adapter"), ("nope", "no adapter named 'nope'")],
    ids=["poll_adapter", "unknown_adapter"],
)
async def test_non_push_adapter_is_refused(tmp_path, adapter, reason):
    commands, storage, _ = _rig(tmp_path)
    before = storage.query_observations(select=["id"], limit=10).rows

    with pytest.raises(AddRefused, match=reason):
        await commands.add_observations(adapter, [sale("s1")])

    assert storage.query_observations(select=["id"], limit=10).rows == before


@pytest.mark.parametrize("records", [[], [sale("s")] * (MAX_RECORDS + 1)], ids=["none", "too_many"])
async def test_a_call_is_bounded(tmp_path, records):
    commands, storage, _ = _rig(tmp_path)

    with pytest.raises(ValueError, match="takes 1 to"):
        await commands.add_observations("hook", records)

    assert storage.query_observations(select=["id"], filter="source == 'hook'", limit=10).rows == []


async def test_the_bound_is_inclusive(tmp_path):
    # The largest call the bound allows is taken whole; one more is refused, with nothing written.
    commands, storage, _ = _rig(tmp_path)

    whole = await commands.add_observations("hook", ["not an object"] * MAX_RECORDS)

    assert len(whole.records) == MAX_RECORDS and {o.status for o in whole.records} == {"refused"}
    with pytest.raises(AddRefused, match=f"takes 1 to {MAX_RECORDS} records, got {MAX_RECORDS + 1}"):
        await commands.add_observations("hook", ["not an object"] * (MAX_RECORDS + 1))


def _held_sale(**change) -> Envelope:
    at = datetime(2026, 7, 1, 9, 0, tzinfo=timezone.utc)
    return Envelope(**{
        "id": "s1", "source": "hook", "type": "transaction", "timestamp": at, "ingested_at": at,
        "fields": {"amount": 30}, "extracted": {"merchant": "cafe"}, "tags": ["a"], "raw_ref": "r/1",
        "unextracted": {"amount": "no model available this cycle"}, **change,
    })


@pytest.mark.parametrize(
    "change",
    [
        {"type": "refund"}, {"tags": ["b"]}, {"extracted": {"merchant": "kiosk"}},
        {"unextracted": {"amount": "transport error: down"}}, {"fields": {"amount": 31}}, {"raw_ref": "r/2"},
        {"timestamp": datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc)},
    ],
    ids=["type", "tags", "extracted", "unextracted", "fields", "raw_ref", "timestamp"],
)
async def test_a_changed_record_is_applied(tmp_path, change):
    # A resend that differs in any one thing it stores is an update. Fails if `_same_record` stops comparing
    # that thing: the record would be swallowed as a repeat and the store would keep the older one.
    bundle = push_bundle(tmp_path / "inbox")
    storage, _, _ = wire(tmp_path / "store", bundle)
    hook = next(a for a in bundle.adapters if a.name == "hook")
    storage.write_envelope(_held_sale())
    resend = _held_sale(**change).model_copy(update={"ingested_at": datetime(2026, 7, 2, tzinfo=timezone.utc)})

    await ingest_envelope(
        resend, hook, storage, bundle=bundle, transport=None, now=None, extraction_now=now_utc(),
        cycle_id=None, extraction_cycle_id=None, skip_identical=True,
    )

    stored = storage.get_envelope("hook", "s1")
    assert {k: getattr(stored, k) for k in change} == change


async def test_a_call_that_fails_midway_is_resent(tmp_path, monkeypatch):
    # The second write finds the store full: the call raises and is not acknowledged. Sent again whole,
    # it stores the rest and leaves what the first attempt stored as it was.
    commands, storage, _ = _rig(tmp_path)
    records, real, writes = [sale("s1"), sale("s2", 40), sale("s3", 50)], storage.write_envelope, []

    def full_once(envelope, *args, **kwargs):
        writes.append(envelope.id)
        if len(writes) == 2:
            raise StorageFull("storage is at its retention.max_bytes cap")
        return real(envelope, *args, **kwargs)

    monkeypatch.setattr(storage, "write_envelope", full_once)
    with pytest.raises(StorageFull):
        await commands.add_observations("hook", records)
    [first] = storage.query_observations(select=["id", "ingested_at"], filter="source == 'hook'", limit=10).rows

    resent = await commands.add_observations("hook", records)

    assert [o.status for o in resent.records] == ["stored"] * 3
    rows = storage.query_observations(select=["id", "ingested_at", "fields.amount"], filter="source == 'hook'", limit=10).rows
    assert sorted(r["fields.amount"] for r in rows) == [30, 40, 50]  # none twice
    assert [r for r in rows if r["id"] == first["id"]] == [{**first, "fields.amount": 30}]  # and the first left alone


async def test_add_during_a_running_cycle_lands(tmp_path):
    # Fails if an add takes the store's cycle lock: the cycle is held inside its model call,
    # and the add is neither refused (`CycleRunning`) nor queued behind it.
    transport = _Gated()
    commands, storage, bundle = _rig(tmp_path, transport, amount=1500)  # off target: the cycle reasons
    running = asyncio.create_task(commands.run_now("k1", actor=ACTOR))
    await transport.entered.wait()

    result = await commands.add_observations("hook", [sale("s1")])

    assert result.records[0].status == "stored" and not running.done()
    other = _second_connection(bundle, tmp_path)
    assert other.get_envelope("hook", result.records[0].id) is not None
    other.close()
    transport.release.set()
    assert (await running).error is None
    assert storage.query_cycle_records()[0].error is None


async def test_next_cycle_measures_added_records(tmp_path):
    # Fails if `build_wiring` builds the push adapters (a native one with no path cannot be
    # built), and if what was added never reaches the cycle's measures.
    bundle = push_bundle(tmp_path / "inbox")
    storage, registry, executor = wire(tmp_path / "store", bundle, shared=True)
    wiring = build_wiring(bundle, storage)
    assert [a.config.name for a in wiring.adapters] == ["transaction-inbox"]
    commands = Commands(
        bundle, storage, registry, executor, transport=_Down(), adapters=wiring.adapters, embedder=_FakeEmbedder()
    )
    await commands.add_observations("hook", [sale("s1", 30), sale("s2", 40)])

    result = await commands.run_now("k1", actor=ACTOR)

    assert result.error is None
    [record] = storage.query_cycle_records()
    assert record.measures["total_spending"].value == 170  # the inbox's 100 and the two added
    rows = storage.query_observations(select=["source", "cycle_id"], limit=10).rows
    assert {(r["source"], r["cycle_id"] is None) for r in rows} == {("transaction-inbox", False), ("hook", True)}


class _HeldFirst(ChatTransport):
    """Answers every call with the amount and the merchant, after holding the first inside the model."""

    def __init__(self) -> None:
        self.entered, self.release, self.calls = asyncio.Event(), asyncio.Event(), 0

    async def complete(self, messages, *, temperature=None, max_tokens=None) -> Completion:
        self.calls += 1
        if self.calls == 1:
            self.entered.set()
            await self.release.wait()
        return Completion(text=_AMOUNT_AND_MERCHANT)


async def test_resend_waits_for_its_first_call(tmp_path, monkeypatch):
    # Fails without the add lock: the resend, from another process on the same store, reads the
    # row before the first call has written it, spends a second model call and writes it again.
    transport = _HeldFirst()
    bundle = push_bundle(tmp_path / "inbox")
    first_commands, storage = commands_over(bundle, tmp_path / "store", transport)
    resend_commands, _ = commands_over(bundle, tmp_path / "store", transport)
    waiting, real = asyncio.Event(), add_lock._wait

    async def found_it_held():
        waiting.set()
        await real()

    monkeypatch.setattr("loom.storage.add_lock._wait", found_it_held)
    record = {"id": "r1", "at": _stamp(), "body": _PURCHASE_TEXT}
    first = asyncio.create_task(first_commands.add_observations("receipts", [record]))
    await transport.entered.wait()

    resend = asyncio.create_task(resend_commands.add_observations("receipts", [record]))
    await asyncio.wait({resend, asyncio.create_task(waiting.wait())}, return_when=asyncio.FIRST_COMPLETED)

    assert not resend.done()  # held off while the first call is inside the model
    transport.release.set()
    sent, resent = await first, await resend
    assert resent == sent and sent.records[0].unextracted == {}
    assert transport.calls == 1  # the resend replayed what the first call stored
    assert storage.get_envelope("receipts", sent.records[0].id).fields["amount"] == 45.0


async def test_resend_reports_the_stored_row(tmp_path):
    # Under `on_conflict: ignore` the first send's row is kept as stored. Fails if the reply is the
    # resend's own reading, which holds both fields as "already stored" beside a row that has them.
    bundle = push_bundle(tmp_path / "inbox")
    kept = [a.model_copy(update={"ingest": IngestSpec(on_conflict=OnConflict.ignore)}) if a.name == "receipts" else a
            for a in bundle.adapters]
    transport = _ScriptedTransport([_AMOUNT_AND_MERCHANT])
    commands, storage = commands_over(bundle.model_copy(update={"adapters": kept}), tmp_path / "store", transport)
    record = {"id": "r1", "at": _stamp(), "body": _PURCHASE_TEXT}
    first = await commands.add_observations("receipts", [record])
    assert first.records[0].unextracted == {}

    again = await commands.add_observations("receipts", [record])

    assert again == first and len(transport.calls) == 1


@pytest.mark.parametrize("held_by", ["no_model", "transport_error"])
async def test_resend_heals_a_temporary_hold(tmp_path, held_by):
    # A field held for want of a model, or a failed call, is not final: the resend asks again.
    bundle = push_bundle(tmp_path / "inbox")
    model = _Down(failures=int(held_by == "transport_error"), reply=_AMOUNT_AND_MERCHANT)
    commands, storage = commands_over(bundle, tmp_path / "store", model if held_by == "transport_error" else None)
    record = {"id": "r1", "at": _stamp(), "body": _PURCHASE_TEXT}
    [held] = (await commands.add_observations("receipts", [record])).records
    assert set(held.unextracted) == {"amount", "merchant"}
    if held_by == "no_model":
        commands, _ = commands_over(bundle, tmp_path / "store", model)  # restarted, now with a model
    spent = model.calls

    [healed] = (await commands.add_observations("receipts", [record])).records

    assert healed.unextracted == {} and model.calls == spent + 1
    stored = storage.get_envelope(healed.source, healed.id)
    assert stored.fields == {"id": "r1", "amount": 45.0, "merchant": "Acme Corp"} and stored.unextracted == {}
    [again] = (await commands.add_observations("receipts", [record])).records
    assert again == healed and model.calls == spent + 1  # and now a resend changes nothing


async def test_resend_keeps_a_final_hold(tmp_path):
    # The model answered a merchant the text does not hold: that is final for this text. Fails if the
    # resend asks again (its second reply would fill the field) or rewrites the row it leaves alone.
    transport = _ScriptedTransport(['{"amount": 45.0, "merchant": "Globex Corp"}', _AMOUNT_AND_MERCHANT])
    commands, storage, _ = _rig(tmp_path, transport)
    record = {"id": "r1", "at": _stamp(), "body": _PURCHASE_TEXT}
    [first] = (await commands.add_observations("receipts", [record])).records
    assert set(first.unextracted) == {"merchant"}
    before = storage.get_envelope(first.source, first.id)

    [again] = (await commands.add_observations("receipts", [record])).records

    assert again == first and len(transport.calls) == 1
    assert storage.get_envelope(first.source, first.id) == before


async def test_changed_text_asks_again(tmp_path):
    # The same record with new text is not the one the model failed on: only the held field is asked.
    transport = _ScriptedTransport(['{"amount": 45.0, "merchant": "Globex Corp"}', '{"merchant": "Acme Corp"}'])
    commands, storage, _ = _rig(tmp_path, transport)
    await commands.add_observations("receipts", [{"id": "r1", "at": _stamp(), "body": _PURCHASE_TEXT}])

    [second] = (await commands.add_observations(
        "receipts", [{"id": "r1", "at": _stamp(), "body": "Paid $45.00 to Acme Corp on Tuesday."}])).records

    assert second.unextracted == {} and len(transport.calls) == 2
    assert "the merchant paid" in transport.calls[1][0].content and "the amount paid" not in transport.calls[1][0].content
    assert storage.get_envelope(second.source, second.id).fields["merchant"] == "Acme Corp"


def test_result_shape_is_plain_data():
    from dataclasses import asdict

    refused = RecordOutcome(0, "refused", None, None, "why", {}, {}, RefusalReason.not_an_object)
    result = ObservationsResult("hook", [refused])
    assert asdict(result) == {"adapter": "hook", "records": [
        {"index": 0, "status": "refused", "source": None, "id": None, "reason": "why", "unextracted": {},
         "unextracted_reason": {}, "refusal_reason": "not_an_object"}]}


class _Hosted(_ScriptedTransport):
    """A transport that declares `locality`, as a host's own does (`HostTransport`)."""

    locality = Locality.local


@pytest.mark.parametrize(
    ("provider", "transport", "reason"),
    [
        ("host", _ScriptedTransport([_AMOUNT_AND_MERCHANT]), "inference.provider 'host' but no host-supplied transport"),
        ("local", _Hosted([_AMOUNT_AND_MERCHANT]), "a host-supplied transport .* was given, but inference.provider is 'local'"),
    ],
    ids=["host_declared_not_supplied", "host_supplied_not_declared"],
)
async def test_host_mismatch_is_refused_first(tmp_path, provider, transport, reason):
    # ADR 0012 §4, as `run_cycle` holds it: refused before any work, so no model call is spent.
    bundle = push_bundle(tmp_path / "inbox")
    bundle = bundle.model_copy(update={"inference": bundle.inference.model_copy(update={"provider": provider})})
    commands, storage = commands_over(bundle, tmp_path / "store", transport)

    with pytest.raises(ValueError, match=reason):
        await commands.add_observations("receipts", [{"id": "r1", "at": _stamp(), "body": _PURCHASE_TEXT}])

    assert transport.calls == [] and storage.query_observations(select=["id"], limit=10).rows == []


async def test_a_hold_names_its_closed_reason(tmp_path):
    no_model, _, _ = _rig(tmp_path / "a", transport=None)
    transport = _ScriptedTransport([_AMOUNT_AND_MERCHANT] * 3)
    breaker, _, _ = _rig(tmp_path / "b", transport, limits=Limits(max_calls=1, window="1d"))
    texts = [{"id": f"r{i}", "at": _stamp(), "body": _PURCHASE_TEXT + f" Ref {i}."} for i in (1, 2)]

    [bare] = (await no_model.add_observations("receipts", texts[:1])).records
    first, second = (await breaker.add_observations("receipts", texts)).records

    assert bare.unextracted_reason == {"amount": SetAsideReason.no_model, "merchant": SetAsideReason.no_model}
    assert first.unextracted_reason == {}
    assert set(second.unextracted_reason) == set(second.unextracted) == {"amount", "merchant"}
    assert set(second.unextracted_reason.values()) == {SetAsideReason.limits_tripped}


async def test_a_refusal_names_its_closed_reason(tmp_path):
    commands, _, _ = _rig(tmp_path)

    stored, bare, no_id = (await commands.add_observations("hook", [sale("s1"), "not an object", {"amount": 3}])).records

    assert (stored.status, stored.refusal_reason) == ("stored", None)
    assert (bare.status, bare.refusal_reason) == ("refused", RefusalReason.not_an_object) and bare.reason
    assert no_id.refusal_reason is RefusalReason.id_missing and "natural key" in no_id.reason


def test_refused_and_stored_are_told_apart():
    with pytest.raises(ValueError, match="refusal_reason"):
        RecordOutcome(0, "refused", None, None, "why", {})
    with pytest.raises(ValueError, match="refusal_reason"):
        RecordOutcome(0, "stored", "hook", "s1", None, {}, {}, RefusalReason.shape_invalid)

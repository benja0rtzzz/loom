"""A held field reaches the user: a measure filter reads the row's `unextracted` (ADR 0001 §8).

The finance example bundle with `merchant` and a `category` turned to `extract` provenance,
a count measure `size(unextracted) > 0` and a notification on it. The real `run_cycle`, the
real filesystem adapter and a real SQLite store; only the model seam is a fake
(`_ScriptedTransport`), and not at all where a cycle runs with no model. The row a filter
reads is `storage.rollup.row_matches`'s, so the live measure, the rollup and
`query_observations` are each proved against the same held records.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from loom.adapters import FilesystemPollAdapter
from loom.config import load_config
from loom.contracts import Aggregation, Bundle, Envelope, MeasureSpec, OnConflict, Principal, PrincipalKind, Severity
from loom.core.loop import run_cycle
from loom.safety import narrow
from loom.storage import SqliteStorageBackend

from .support import make_bundle, wire
from .test_core_loop import _FakeEmbedder, _ScriptedTransport
from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .one_certificate import one_certificate  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

FINANCE = Path(__file__).resolve().parent / "bundles" / "bundle.finance.yaml"
_NOW = datetime(2026, 8, 13, 20, 0, tzinfo=timezone.utc)
_ACTOR = Principal(id="host", kind=PrincipalKind.service)

_MEMO = "Paid $45.00 to Acme Corp for office supplies"
# What a model may answer for one record: a value absent from the memo is held, never stored.
_BOTH = '{"merchant": "Acme Corp", "category": "office supplies"}'
_NO_CATEGORY = '{"merchant": "Acme Corp", "category": "travel"}'
_NO_MERCHANT = '{"merchant": "Globex", "category": "office supplies"}'
_NEITHER = '{"merchant": "Globex", "category": "travel"}'
# txn-1 holds category, txn-2 nothing, txn-3 both, txn-4 merchant: three of four held.
_MIXED = [_NO_CATEGORY, _BOTH, _NEITHER, _NO_MERCHANT]

_HELD = "size(unextracted) > 0"
_FIELD_SPECS = {
    "held_merchant": MeasureSpec(aggregation=Aggregation.count, filter="'merchant' in unextracted"),
    "held_category": MeasureSpec(aggregation=Aggregation.count, filter="'category' in unextracted"),
    "held_both": MeasureSpec(
        aggregation=Aggregation.count, filter="'merchant' in unextracted && 'category' in unextracted"
    ),
    "clean": MeasureSpec(aggregation=Aggregation.count, filter="size(unextracted) == 0"),
    "held_share": MeasureSpec(aggregation=Aggregation.ratio, filter=_HELD, of="type == 'transaction'"),
}
_MIXED_COUNTS = {
    "held_records": 3, "held_merchant": 2, "held_category": 2, "held_both": 1, "clean": 1, "held_share": 0.75,
}


def _held_bundle(inbox: Path, on_conflict: str) -> Bundle:
    data = load_config(FINANCE)
    adapter = data["adapters"][0]
    adapter["options"]["path"] = str(inbox)
    adapter["ingest"]["on_conflict"] = on_conflict
    adapter["normalize"]["fields"]["merchant"] = {"extract": "the merchant name"}
    adapter["normalize"]["fields"]["category"] = {"extract": "the spending category"}
    adapter["normalize"]["extractor"] = {"slm": "inference", "from": "$.data.memo"}
    adapter["catalog"]["transaction"]["category"] = "string"
    data["measures"]["held_records"] = {"aggregation": "count", "filter": _HELD, "default": 0}
    data["notifications"] = {
        "held_field": {"when": "m.held_records > 0", "severity": "warning", "message": "a field is held"}
    }
    return Bundle.model_validate(data)


class _Rig:
    def __init__(self, tmp_path: Path, on_conflict: str = "update") -> None:
        inbox = tmp_path / "inbox"
        inbox.mkdir()
        for n in range(1, 5):
            stamp = f"2026-08-13T{7 + n:02d}:00:00Z"
            (inbox / f"txn-{n}.json").write_text(json.dumps({
                "id": f"txn-{n}", "type": "transaction", "amount": 45, "timestamp": stamp, "memo": _MEMO,
            }))
        self.bundle = _held_bundle(inbox, on_conflict)
        self.storage, self.registry, self.executor = wire(tmp_path / "store", self.bundle)
        self.adapter = FilesystemPollAdapter(self.bundle.adapters[0])
        self.specs = {"held_records": self.bundle.measures["held_records"], **_FIELD_SPECS}

    async def cycle(self, transport=None, now=_NOW):
        return await run_cycle(
            self.bundle, self.storage, self.registry, self.executor, actor=_ACTOR,
            transport=transport, adapters=[self.adapter], embedder=_FakeEmbedder(), now=now,
        )

    def measures(self) -> dict:
        return self.storage.compute_measures(self.specs, now=_NOW)


@pytest.fixture
def rig(tmp_path):
    return _Rig(tmp_path)


async def test_no_model_holds_notify(rig, capsys):
    result = await rig.cycle()

    stored_held = [r["unextracted"] for r in rig.storage.query_observations(select=["unextracted"], limit=10).rows]
    assert stored_held == [{"merchant": "no model available this cycle", "category": "no model available this cycle"}] * 4
    assert result.measures["held_records"] == 4 and not result.reasoned
    assert [n.rule for n in result.notifications] == ["held_field"]
    [stored] = rig.storage.query_notifications()
    assert (stored.rule, stored.severity) == ("held_field", Severity.warning)
    [delivery] = rig.storage.query_deliveries()
    assert (delivery.channel, delivery.ok) == ("stdout", True)
    assert "[warning] held_field: a field is held" in capsys.readouterr().out


async def test_extracted_record_stops_counting(rig):
    first = await rig.cycle()
    second = await rig.cycle(_ScriptedTransport([_BOTH, _BOTH, _BOTH, _NEITHER]))
    memo = Path(rig.bundle.adapters[0].options["path"]) / "txn-4.json"  # its text changes: the model failed on the old
    memo.write_text(json.dumps({**json.loads(memo.read_text()), "memo": _MEMO + ", receipt attached"}))
    third = await rig.cycle(_ScriptedTransport([_BOTH]))

    assert [r.measures["held_records"] for r in (first, second, third)] == [4, 1, 0]
    assert [len(r.notifications) for r in (first, second, third)] == [1, 1, 0]
    assert len(rig.storage.query_notifications()) == 2


async def test_named_field_counts_only_it(rig):
    result = await rig.cycle(_ScriptedTransport(_MIXED))

    assert result.measures["held_records"] == 3
    assert rig.measures() == _MIXED_COUNTS


@pytest.mark.parametrize("cutoff, left", [("10:30", 1), ("12:00", 0)])  # txn-1..4 are stamped 08:00..11:00
async def test_rollup_agrees_with_live(rig, cutoff, left):
    await rig.cycle(_ScriptedTransport(_MIXED))
    live = rig.measures()

    rig.storage.compact(rig.specs, datetime.fromisoformat(f"2026-08-13T{cutoff}:00+00:00"))

    assert len(rig.storage.query_observations(select=["fields.id"], limit=10).rows) == left
    assert live == _MIXED_COUNTS and rig.measures() == live


async def test_observation_filter_reads_held(rig):
    await rig.cycle(_ScriptedTransport(_MIXED))

    def ids(flt):  # the row id is a hash of the natural key: `fields.id` is the file's own
        page = rig.storage.query_observations(select=["fields.id"], filter=flt, limit=10)
        return sorted(r["fields.id"] for r in page.rows)

    assert ids(_HELD) == ["txn-1", "txn-3", "txn-4"]
    assert ids("'merchant' in unextracted") == ["txn-3", "txn-4"]
    assert ids("size(unextracted) == 0") == ["txn-2"]
    # a caller that selects `unextracted` itself is not handed it twice
    shown = rig.storage.query_observations(select=["unextracted"], filter=_HELD, limit=10).rows
    assert len(shown) == 3 and all(r["unextracted"] for r in shown)


# --- what a rollup keeps, a later poll cannot undo (ADR 0004 §12, ADR 0001 §6) ----------------------

_NOON = _NOW.replace(hour=12, minute=30)  # txn-3 and txn-4 are inside a 3h window of this, txn-1 and txn-2 are not
_RECENT = MeasureSpec(aggregation=Aggregation.count, filter=_HELD, window="3h", default=0)


async def test_compacted_hold_cannot_clear(rig):
    specs = {"held_records": rig.bundle.measures["held_records"], "held_recent": _RECENT}
    await rig.cycle(now=_NOON)
    assert rig.storage.compute_measures(specs, now=_NOON) == {"held_records": 4, "held_recent": 2}
    rig.storage.compact(specs, datetime(2026, 8, 13, 9, 30, tzinfo=timezone.utc))  # txn-1 and txn-2 leave the raw log

    result = await rig.cycle(_ScriptedTransport([_BOTH] * 4), now=_NOON)

    # The rollup kept txn-1 and txn-2 as held and tombstoned them, so no poll can extract them: the all-time count,
    # and the rule on it, stay. The windowed count reads the raw rows, and a later poll extracted those.
    assert rig.storage.compute_measures(specs, now=_NOON) == {"held_records": 2, "held_recent": 0}
    assert result.measures["held_records"] == 2 and [n.rule for n in result.notifications] == ["held_field"]


async def test_ignored_repoll_keeps_the_hold(tmp_path):
    rig = _Rig(tmp_path, on_conflict="ignore")
    await rig.cycle()
    model = _ScriptedTransport([_BOTH] * 4)

    result = await rig.cycle(model)

    assert model.calls == []  # `on_conflict: ignore` keeps the first-stored row, held fields and all
    assert result.measures["held_records"] == 4 and [n.rule for n in result.notifications] == ["held_field"]


# --- pushdown stays honest: SQL narrows what it can prove, celpy decides the rest ---------------


@pytest.mark.parametrize(
    "expr, where",
    [
        (_HELD, None),
        ("'merchant' in unextracted", None),
        ("type == 'a' && size(unextracted) > 0", '"type" = ?'),
        ("type == 'a' || size(unextracted) > 0", None),
        # the shapes `_column_ref` could resolve: `merchant` has a generated column below, `unextracted.merchant` has none
        ("unextracted.merchant == 'no model'", None),
        ("'no model' == unextracted.merchant", None),
        ("unextracted.merchant != 'no model'", None),
        ("unextracted == 'no model'", None),
        ("type == 'a' && unextracted.merchant == 'no model'", '"type" = ?'),
    ],
)
def test_narrow_never_reads_held(expr, where):
    narrowing = narrow(expr, {"merchant": "gc_merchant"})
    assert (narrowing.where if narrowing else None) == where


def test_narrowed_scan_counts_held_exactly(tmp_path):
    measures = {
        "a_held": MeasureSpec(aggregation=Aggregation.count, filter=f"type == 'a' && {_HELD}"),
        "a_or_held": MeasureSpec(aggregation=Aggregation.count, filter=f"type == 'a' || {_HELD}"),
        "not_clean": MeasureSpec(aggregation=Aggregation.count, filter="!(size(unextracted) == 0)"),
    }
    storage = SqliteStorageBackend(make_bundle("held-pushdown", measures=measures), base_dir=tmp_path)
    for id_, type_, held in (("a1", "a", True), ("a2", "a", False), ("b1", "b", True), ("b2", "b", False)):
        storage.write_envelope(
            Envelope(
                id=id_, source="src", type=type_, timestamp=_NOW, ingested_at=_NOW,
                unextracted={"field": "no model available this cycle"} if held else {},
            ),
            OnConflict.update,
        )

    assert storage.compute_measures(measures, now=_NOW) == {"a_held": 1, "a_or_held": 3, "not_clean": 2}

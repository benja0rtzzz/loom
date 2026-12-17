"""Chunk 3 — measures engine + CEL objective evaluator (`loom.safety`, eval half).

Three layers under test, mirroring the DECIDED execution model (ADR 0004):

1. `safety.pushdown.narrow` — the partial CEL→SQL compiler that may only emit a
   provable *superset* of the CEL verdict (property-tested with Hypothesis as the
   differential net; the superset rule itself is the guard).
2. `safety.measures` — `MeasureSpec` -> `m.*` scalars/maps over real envelopes,
   including the all-time merge with compacted `_rollup_state`.
3. `safety.evaluator` — CEL objectives -> `pass | fail | no_data`, incl. the
   macro-shadow cases carried from `contracts/cel.py` into the runtime binding.

No model anywhere — this is the standalone-demoable DoD.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from loom.contracts import (
    Aggregation,
    Bundle,
    Envelope,
    MeasureSpec,
    ObjectiveSpec,
    OnConflict,
    parse_duration,
)
from loom.safety import (
    NO_DATA,
    MeasureCardinalityError,
    MeasureComputationError,
    ObjectiveEvaluationError,
    evaluate_condition,
    evaluate_objectives,
    narrow,
)
from loom.storage import ObjectiveStatus, RollupStateCorruption, SqliteStorageBackend
from loom.storage.rollup import compile_row_predicate, row_matches

from .support import make_bundle
from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

NOW = datetime(2026, 7, 18, 12, 0, 0, tzinfo=timezone.utc)


def _bundle(measures: dict[str, MeasureSpec], **overrides) -> Bundle:
    return make_bundle("measures-test", measures=measures, **overrides)


def _backend(tmp_path, measures: dict[str, MeasureSpec]) -> SqliteStorageBackend:
    return SqliteStorageBackend(_bundle(measures), base_dir=tmp_path)


def _env(id: str, *, type="obs", source="src", hours_ago=0.0, ts_delta=None, fields=None) -> Envelope:
    ts = NOW - (ts_delta if ts_delta is not None else timedelta(hours=hours_ago))
    return Envelope(id=id, source=source, type=type, timestamp=ts, ingested_at=ts, fields=fields or {})


def _fill(backend: SqliteStorageBackend, envelopes: list[Envelope]) -> None:
    for e in envelopes:
        backend.write_envelope(e, OnConflict.update)


# --- pushdown: the partial compiler ------------------------------------------------


def test_narrow_indexed_column_equality():
    n = narrow("type == 'hold_request'", {})
    assert n is not None
    assert n.where == '"type" = ?' and n.params == ("hold_request",)


def test_narrow_generated_column_reversed():
    gcs = {"state": "gc_state"}
    assert narrow("fields.state == 'open'", gcs).params == ("open",)
    assert narrow("'open' == fields.state", gcs).where == '"gc_state" = ?'


def test_narrow_no_generated_column():
    assert narrow("fields.state == 'open'", {}) is None


def test_narrow_and_drops_unpushable():
    # fields.n > 2 can't push; dropping it only WIDENS -> the type conjunct survives.
    n = narrow("fields.n > 2 && type == 'a'", {})
    assert n is not None and n.where == '"type" = ?'


def test_narrow_or_is_all_or_nothing():
    assert narrow("type == 'a' || source == 'b'", {}) is not None
    # dropping an OR branch would NARROW -- forbidden, whole disjunction falls through
    assert narrow("type == 'a' || fields.state == 'x'", {}) is None


@pytest.mark.parametrize(
    "expr",
    [
        "!(type == 'a')",  # negation of a superset is not a superset
        "fields.n > 2",  # ordering comparisons not pushed in v0
        "type == 'a\\n'",  # string escape: bail rather than risk mis-decoding
        "m == 'x'",  # not a row column
        "type == 'a' ? true : false",  # ternary
        "type in ['a', 'b']",  # membership not pushed in v0
    ],
)
def test_narrow_unprovable_shapes(expr):
    assert narrow(expr, {"n": "gc_n"}) is None


def test_narrow_literal_forms():
    gcs = {"n": "gc_n", "flag": "gc_flag"}
    assert narrow("fields.n == 3", gcs).params == (3,)
    assert narrow("fields.n == 1.5", gcs).params == (1.5,)
    assert narrow("fields.flag == true", gcs).params == (True,)
    assert narrow("type != 'a'", {}).where == '"type" != ?'


# --- pushdown: the Hypothesis differential net -------------------------------------
# The primary guard is the superset RULE (only provable shapes compile); this is the
# net the TODO block welcomes: random rows x expressions, asserting every
# celpy-accepted row is inside the SQL-narrowed candidate set.

_GCS = {"state": "gc_state", "n": "gc_n", "flag": "gc_flag"}

_atom = st.sampled_from(
    [
        "type == 'a'",
        "type == 'b'",
        "type != 'a'",
        "'a' == type",  # reversed operands (run-1 gotcha: the op-node holds only the LEFT side)
        "source == 's1'",
        "fields.state == 'open'",
        "'open' == fields.state",
        "fields.state != 'open'",
        "fields.n == 1",
        "fields.n == 1.5",  # float literal against int/str/bool-typed stored values
        "fields.n != 1",
        "fields.n > 1",
        "fields.flag == true",
        "fields.flag != false",
        "fields.missing == 'x'",
        "size(unextracted) > 0",  # a held field: no column to push, the verdict is celpy's alone
        "'n' in unextracted",
        "unextracted.n == 'no model'",  # the shapes `_column_ref` could mistake for `fields.n`'s generated column
        "'no model' == unextracted.n",
        "unextracted.n != 'no model'",
    ]
)
_expr = st.recursive(
    _atom,
    lambda inner: st.one_of(
        st.tuples(inner, inner).map(lambda t: f"({t[0]}) && ({t[1]})"),
        st.tuples(inner, inner).map(lambda t: f"({t[0]}) || ({t[1]})"),
        inner.map(lambda e: f"!({e})"),
    ),
    max_leaves=4,
)
_row = st.fixed_dictionaries(
    {
        "type": st.sampled_from(["a", "b", "c"]),
        "source": st.sampled_from(["s1", "s2"]),
        "unextracted": st.sampled_from([{}, {"n": "no model"}, {"state": "no model", "n": "failed the check"}]),
        # Deliberately type-heterogeneous (and nullable) values: the superset claim
        # leans on SQLite affinity only ever WIDENING a match — a string "1" in a
        # numeric comparison, a 1.0 float against an int literal, an int 1 where a
        # bool is expected must never let SQL exclude a celpy-accepted row.
        "fields": st.fixed_dictionaries(
            {},
            optional={
                "state": st.sampled_from(["open", "closed", 1, None]),
                "n": st.sampled_from([-2, 0, 1, 3, 1.0, 1.5, "1", True, None]),
                "flag": st.sampled_from([True, False, 0, 1, "true", None]),
            },
        ),
    }
)


@settings(max_examples=80, deadline=None)
@given(rows=st.lists(_row, max_size=8), expr=_expr)
def test_narrowed_superset_of_celpy(rows, expr):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE observations (source TEXT, id TEXT, type TEXT, timestamp TEXT, fields TEXT, unextracted TEXT)"
    )
    for path, col in _GCS.items():
        conn.execute(
            f"ALTER TABLE observations ADD COLUMN {col} "
            f"GENERATED ALWAYS AS (json_extract(fields, '$.{path}')) VIRTUAL"
        )
    for i, r in enumerate(rows):
        conn.execute(
            "INSERT INTO observations VALUES (?, ?, ?, ?, ?, ?)",
            (
                r["source"], str(i), r["type"], "2026-01-01T00:00:00+00:00",
                json.dumps(r["fields"]), json.dumps(r["unextracted"]),
            ),
        )
    program = compile_row_predicate(expr)
    accepted = {
        row["rowid"]
        for row in conn.execute("SELECT rowid, * FROM observations")
        if row_matches(program, row, json.loads(row["fields"]))
    }
    narrowing = narrow(expr, _GCS)
    if narrowing is None:
        return  # no narrowing: candidate set is everything -- trivially a superset
    narrowed = {
        row["rowid"]
        for row in conn.execute(f"SELECT rowid FROM observations WHERE {narrowing.where}", narrowing.params)
    }
    assert accepted <= narrowed, (
        f"SQL narrowing excluded rows celpy accepts for {expr!r}: {accepted - narrowed}"
    )


# --- measures engine: scalars ------------------------------------------------------


def test_count_with_filter_and_default(tmp_path):
    measures = {
        "open_holds": MeasureSpec(
            aggregation=Aggregation.count,
            filter="type == 'hold_request' && fields.state == 'open'",
            default=0,
        )
    }
    b = _backend(tmp_path, measures)
    _fill(b, [
        _env("c1", type="hold_request", fields={"state": "open"}),
        _env("c2", type="hold_request", fields={"state": "resolved"}),
        _env("o1", type="obs"),
    ])
    assert b.compute_measures(measures, now=NOW) == {"open_holds": 1}


def test_empty_scalar_no_default(tmp_path):
    measures = {"n": MeasureSpec(aggregation=Aggregation.count, filter="type == 'never'")}
    b = _backend(tmp_path, measures)
    _fill(b, [_env("o1")])
    assert b.compute_measures(measures, now=NOW)["n"] is NO_DATA


def test_empty_scalar_takes_default_when_set(tmp_path):
    measures = {"n": MeasureSpec(aggregation=Aggregation.count, filter="type == 'never'", default=0)}
    b = _backend(tmp_path, measures)
    assert b.compute_measures(measures, now=NOW)["n"] == 0


def test_empty_count_default_is_int(tmp_path):
    # A count's default read as 0.0 made `m.tasks <= m.ran + m.dropped` fail in CEL until something ran.
    from loom.safety.evaluator import ObjectiveStatus, evaluate_condition

    spec = MeasureSpec(aggregation=Aggregation.count, filter="type == 'never'", default=0)
    measures = {"ran": spec, "dropped": spec, "tasks": MeasureSpec(aggregation=Aggregation.count, default=0)}
    b = _backend(tmp_path, measures)
    _fill(b, [_env("o1")])
    values = b.compute_measures(measures, now=NOW)
    assert type(values["ran"]) is int
    assert evaluate_condition("m.tasks <= m.ran + m.dropped", values) is ObjectiveStatus.failed


def test_unfiltered_empty_count_no_data(tmp_path):
    # ADR 0004: an empty window is "nothing happened", not "the count is 0".
    measures = {"n": MeasureSpec(aggregation=Aggregation.count)}
    b = _backend(tmp_path, measures)
    assert b.compute_measures(measures, now=NOW)["n"] is NO_DATA


def test_no_data_sentinel_truth_test():
    with pytest.raises(TypeError):
        bool(NO_DATA)


def test_sum_avg_min_max_skip_absent(tmp_path):
    measures = {
        "total": MeasureSpec(aggregation=Aggregation.sum, field="fields.amount", filter="type == 'tx'"),
        "mean": MeasureSpec(aggregation=Aggregation.avg, field="fields.amount", filter="type == 'tx'"),
        "low": MeasureSpec(aggregation=Aggregation.min, field="fields.amount", filter="type == 'tx'"),
        "high": MeasureSpec(aggregation=Aggregation.max, field="fields.amount", filter="type == 'tx'"),
    }
    b = _backend(tmp_path, measures)
    _fill(b, [
        _env("t1", type="tx", fields={"amount": 10}),
        _env("t2", type="tx", fields={"amount": 4}),
        _env("t3", type="tx", fields={}),  # matches the filter; contributes no value
    ])
    values = b.compute_measures(measures, now=NOW)
    assert values["total"] == 14
    assert values["mean"] == pytest.approx(7.0)  # /2, not /3 -- null row not a zero
    assert values["low"] == 4 and values["high"] == 10


def test_unfiltered_sql_matches_fold(tmp_path):
    measures = {"total": MeasureSpec(aggregation=Aggregation.sum, field="fields.amount")}
    b = _backend(tmp_path, measures)
    _fill(b, [
        _env("t1", fields={"amount": 1.5}),
        _env("t2", fields={"amount": 2}),
        _env("t3", fields={}),
    ])
    assert b.compute_measures(measures, now=NOW)["total"] == pytest.approx(3.5)


def test_ratio_with_of_denominator(tmp_path):
    measures = {
        "green_rate": MeasureSpec(
            aggregation=Aggregation.ratio,
            filter="type == 'build' && fields.status == 'green'",
            of="type == 'build'",
        )
    }
    b = _backend(tmp_path, measures)
    _fill(b, [
        _env("b1", type="build", fields={"status": "green"}),
        _env("b2", type="build", fields={"status": "red"}),
        _env("b3", type="build", fields={"status": "green"}),
        _env("x1", type="obs"),  # in neither numerator nor denominator
    ])
    assert b.compute_measures(measures, now=NOW)["green_rate"] == pytest.approx(2 / 3)


def test_ratio_zero_denominator_is_no_data(tmp_path):
    measures = {
        "rate": MeasureSpec(aggregation=Aggregation.ratio, filter="fields.ok == true", of="type == 'build'")
    }
    b = _backend(tmp_path, measures)
    _fill(b, [_env("o1", type="obs")])
    assert b.compute_measures(measures, now=NOW)["rate"] is NO_DATA


def test_filter_beyond_pushdown_decides(tmp_path):
    # `fields.n > 2` can't compile to SQL -- the scan falls through and celpy decides.
    measures = {"big": MeasureSpec(aggregation=Aggregation.count, filter="fields.n > 2")}
    b = _backend(tmp_path, measures)
    _fill(b, [_env("a", fields={"n": 1}), _env("b", fields={"n": 3}), _env("c", fields={"n": 5})])
    assert b.compute_measures(measures, now=NOW)["big"] == 2


def test_unknown_bare_column_raises(tmp_path):
    # The load refuses it (tests/test_bindings.py); a spec built around the schema still meets the guard.
    b = _backend(tmp_path, {"x": MeasureSpec(aggregation=Aggregation.count)})
    _fill(b, [_env("a")])
    bad = {"x": MeasureSpec.model_construct(aggregation=Aggregation.sum, field="not_a_column")}
    with pytest.raises(MeasureComputationError):
        b.compute_measures(bad, now=NOW)


def test_naive_now_is_rejected(tmp_path):
    measures = {"n": MeasureSpec(aggregation=Aggregation.count)}
    b = _backend(tmp_path, measures)
    with pytest.raises(ValueError):
        b.compute_measures(measures, now=datetime(2026, 7, 18, 12, 0, 0))


# --- measures engine: window + offset ----------------------------------------------


def test_window_bounds_the_scan(tmp_path):
    measures = {"recent": MeasureSpec(aggregation=Aggregation.count, filter="type == 'obs'", window="24h")}
    b = _backend(tmp_path, measures)
    _fill(b, [_env("in1", hours_ago=1), _env("in2", hours_ago=23), _env("out", hours_ago=25)])
    assert b.compute_measures(measures, now=NOW)["recent"] == 2


def test_offset_binds_the_prior_period(tmp_path):
    measures = {
        "current": MeasureSpec(aggregation=Aggregation.count, filter="type == 'obs'", window="24h"),
        "prior": MeasureSpec(
            aggregation=Aggregation.count, filter="type == 'obs'", window="24h", offset="24h", default=0
        ),
    }
    b = _backend(tmp_path, measures)
    _fill(b, [_env("now1", hours_ago=2), _env("prev1", hours_ago=30), _env("prev2", hours_ago=40)])
    values = b.compute_measures(measures, now=NOW)
    assert values["current"] == 1
    assert values["prior"] == 2


def test_offset_adjacent_no_double_count(tmp_path):
    measures = {
        "current": MeasureSpec(aggregation=Aggregation.count, window="24h", default=0),
        "prior": MeasureSpec(aggregation=Aggregation.count, window="24h", offset="24h", default=0),
    }
    b = _backend(tmp_path, measures)
    _fill(b, [_env("edge", hours_ago=24)])  # exactly on the shared boundary instant
    values = b.compute_measures(measures, now=NOW)
    assert values["current"] + values["prior"] == 1


# --- measures engine: group_by -----------------------------------------------------


def test_grouped_count_binds_a_map(tmp_path):
    measures = {
        "by_branch": MeasureSpec(
            aggregation=Aggregation.count,
            filter="type == 'hold_request' && fields.state == 'open'",
            group_by="fields.branch_id",
        )
    }
    b = _backend(tmp_path, measures)
    _fill(b, [
        _env("c1", type="hold_request", fields={"branch_id": "branch-1", "state": "open"}),
        _env("c2", type="hold_request", fields={"branch_id": "branch-1", "state": "open"}),
        _env("c3", type="hold_request", fields={"branch_id": "branch-2", "state": "open"}),
        _env("c4", type="hold_request", fields={"branch_id": "branch-2", "state": "resolved"}),
    ])
    assert b.compute_measures(measures, now=NOW)["by_branch"] == {"branch-1": 2, "branch-2": 1}


def test_grouped_empty_map_not_no_data(tmp_path):
    # Cold start: {} makes an objective's .all() vacuously true (the reference
    # bundle's own documented expectation) -- NOT a no_data park.
    measures = {
        "by_branch": MeasureSpec(aggregation=Aggregation.count, filter="type == 'x'", group_by="fields.branch_id")
    }
    b = _backend(tmp_path, measures)
    assert b.compute_measures(measures, now=NOW)["by_branch"] == {}


def test_grouped_latest_per_group(tmp_path):
    # The shape that motivates order-dependent selection: current state per entity.
    measures = {
        "overdue_loans": MeasureSpec(
            aggregation=Aggregation.latest,
            field="fields.overdue_loans",
            filter="type == 'loan_record'",
            group_by="fields.branch_id",
        )
    }
    b = _backend(tmp_path, measures)
    _fill(b, [
        _env("s1", type="loan_record", hours_ago=10, fields={"branch_id": "branch-1", "overdue_loans": 2}),
        _env("s2", type="loan_record", hours_ago=1, fields={"branch_id": "branch-1", "overdue_loans": 0}),
        _env("s3", type="loan_record", hours_ago=5, fields={"branch_id": "branch-2", "overdue_loans": 1}),
    ])
    assert b.compute_measures(measures, now=NOW)["overdue_loans"] == {"branch-1": 0, "branch-2": 1}


def test_unfiltered_grouped_latest_window(tmp_path):
    measures = {
        "state": MeasureSpec(aggregation=Aggregation.latest, field="fields.v", group_by="fields.k")
    }
    b = _backend(tmp_path, measures)
    _fill(b, [
        _env("a1", hours_ago=3, fields={"k": "a", "v": "old"}),
        _env("a2", hours_ago=1, fields={"k": "a", "v": "new"}),
        _env("b1", hours_ago=2, fields={"k": "b", "v": "only"}),
    ])
    assert b.compute_measures(measures, now=NOW)["state"] == {"a": "new", "b": "only"}


def test_earliest_selects_min_ts_row(tmp_path):
    measures = {"first": MeasureSpec(aggregation=Aggregation.earliest, field="fields.v")}
    b = _backend(tmp_path, measures)
    _fill(b, [_env("e1", hours_ago=9, fields={"v": "first"}), _env("e2", hours_ago=1, fields={"v": "last"})])
    assert b.compute_measures(measures, now=NOW)["first"] == "first"


def test_latest_tie_insertion_order(tmp_path):
    measures = {"last": MeasureSpec(aggregation=Aggregation.latest, field="fields.v")}
    b = _backend(tmp_path, measures)
    _fill(b, [_env("t1", hours_ago=1, fields={"v": "inserted-first"}),
              _env("t2", hours_ago=1, fields={"v": "inserted-second"})])
    assert b.compute_measures(measures, now=NOW)["last"] == "inserted-second"


def test_max_groups_overflow_raises(tmp_path):
    measures = {
        "by_k": MeasureSpec(
            aggregation=Aggregation.count, filter="type == 'obs'", group_by="fields.k", max_groups=2
        )
    }
    b = _backend(tmp_path, measures)
    _fill(b, [_env(f"e{i}", fields={"k": f"k{i}"}) for i in range(3)])
    with pytest.raises(MeasureCardinalityError):
        b.compute_measures(measures, now=NOW)


def test_non_string_group_keys_json(tmp_path):
    measures = {
        "by_n": MeasureSpec(aggregation=Aggregation.count, filter="type == 'obs'", group_by="fields.n")
    }
    b = _backend(tmp_path, measures)
    _fill(b, [_env("a", fields={"n": 1}), _env("b", fields={"n": 1}), _env("c", fields={"n": 2})])
    assert b.compute_measures(measures, now=NOW)["by_n"] == {"[1]": 2, "[2]": 1}


# --- measures engine: all-time merge with compacted state --------------------------


def test_all_time_count_survives_compaction(tmp_path):
    measures = {"total": MeasureSpec(aggregation=Aggregation.count, filter="type == 'obs'")}
    b = _backend(tmp_path, measures)
    _fill(b, [_env("old1", hours_ago=100), _env("old2", hours_ago=90), _env("new1", hours_ago=1)])
    before = b.compute_measures(measures, now=NOW)["total"]
    b.compact(measures, cutoff=NOW - timedelta(hours=48))
    assert b.compute_measures(measures, now=NOW)["total"] == before == 3


def test_all_time_latest_stale_entity(tmp_path):
    # The reference-bundle shape: a stale, untouched entity must keep its last
    # known value after its raw rows roll up -- or it would silently read as resolved.
    measures = {
        "overdue_loans": MeasureSpec(
            aggregation=Aggregation.latest,
            field="fields.overdue_loans",
            filter="type == 'loan_record'",
            group_by="fields.branch_id",
        )
    }
    b = _backend(tmp_path, measures)
    _fill(b, [
        _env("stale", type="loan_record", hours_ago=100, fields={"branch_id": "stale-branch", "overdue_loans": 3}),
        _env("live", type="loan_record", hours_ago=1, fields={"branch_id": "live-branch", "overdue_loans": 0}),
    ])
    b.compact(measures, cutoff=NOW - timedelta(hours=48))
    assert b.get_envelope("src", "stale") is None  # raw row really is gone
    assert b.compute_measures(measures, now=NOW)["overdue_loans"] == {"stale-branch": 3, "live-branch": 0}


def test_all_time_earliest_survives_compact(tmp_path):
    # Regression for the Chunk-1 executor bug: earliest must preserve the MIN-ts
    # retired row (the earliest-ever rows are the first ones compaction retires).
    measures = {"first_seen": MeasureSpec(aggregation=Aggregation.earliest, field="fields.v")}
    b = _backend(tmp_path, measures)
    _fill(b, [
        _env("first", hours_ago=200, fields={"v": "genesis"}),
        _env("mid", hours_ago=100, fields={"v": "middle"}),
        _env("new", hours_ago=1, fields={"v": "recent"}),
    ])
    b.compact(measures, cutoff=NOW - timedelta(hours=48))
    assert b.compute_measures(measures, now=NOW)["first_seen"] == "genesis"
    # ...and a second compaction must not let a later row overwrite the state.
    b.compact(measures, cutoff=NOW - timedelta(hours=12))
    assert b.compute_measures(measures, now=NOW)["first_seen"] == "genesis"


def test_all_time_avg_after_compaction(tmp_path):
    # Regression for the Chunk-1 running_avg fix: a matched row with an absent
    # field must not count in the folded denominator.
    measures = {"mean": MeasureSpec(aggregation=Aggregation.avg, field="fields.amount", filter="type == 'tx'")}
    b = _backend(tmp_path, measures)
    _fill(b, [
        _env("t1", type="tx", hours_ago=100, fields={"amount": 10}),
        _env("t2", type="tx", hours_ago=90, fields={}),  # matched, no value
        _env("t3", type="tx", hours_ago=1, fields={"amount": 2}),
    ])
    b.compact(measures, cutoff=NOW - timedelta(hours=48))
    assert b.compute_measures(measures, now=NOW)["mean"] == pytest.approx(6.0)  # (10+2)/2


def test_all_time_ratio_survives_compaction(tmp_path):
    measures = {
        "rate": MeasureSpec(
            aggregation=Aggregation.ratio, filter="fields.ok == true", of="type == 'build'"
        )
    }
    b = _backend(tmp_path, measures)
    _fill(b, [
        _env("b1", type="build", hours_ago=100, fields={"ok": True}),
        _env("b2", type="build", hours_ago=90, fields={"ok": False}),
        _env("b3", type="build", hours_ago=1, fields={"ok": True}),
    ])
    b.compact(measures, cutoff=NOW - timedelta(hours=48))
    assert b.compute_measures(measures, now=NOW)["rate"] == pytest.approx(2 / 3)


def test_windowed_ignores_rollup_state(tmp_path):
    # A windowed measure's scan is already bounded; folded all-time state from a
    # sibling measure must never leak into it.
    measures = {
        "all_time": MeasureSpec(aggregation=Aggregation.count, filter="type == 'obs'"),
        "recent": MeasureSpec(aggregation=Aggregation.count, filter="type == 'obs'", window="24h", default=0),
    }
    b = _backend(tmp_path, measures)
    _fill(b, [_env("old", hours_ago=100), _env("new", hours_ago=1)])
    b.compact(measures, cutoff=NOW - timedelta(hours=48))
    values = b.compute_measures(measures, now=NOW)
    assert values["all_time"] == 2
    assert values["recent"] == 1


# --- objective evaluator -----------------------------------------------------------


def test_objective_pass_fail_no_data():
    assert evaluate_condition("m.n == 0", {"n": 0}) is ObjectiveStatus.passed
    assert evaluate_condition("m.n == 0", {"n": 3}) is ObjectiveStatus.failed
    assert evaluate_condition("m.n == 0", {"n": NO_DATA}) is ObjectiveStatus.no_data


def test_objective_quantifies_grouped_map():
    # The brief's specific case: the evaluator binding m.* INSIDE a CEL macro.
    values = {"d": {"ws1": 0, "ws2": 0}}
    assert evaluate_condition("m.d.all(k, m.d[k] == 0)", values) is ObjectiveStatus.passed
    values = {"d": {"ws1": 0, "ws2": 2}}
    assert evaluate_condition("m.d.all(k, m.d[k] == 0)", values) is ObjectiveStatus.failed
    assert evaluate_condition("m.d.exists(k, m.d[k] > 0)", values) is ObjectiveStatus.passed


def test_objective_empty_map_vacuous():
    assert evaluate_condition("m.d.all(k, m.d[k] == 0)", {"d": {}}) is ObjectiveStatus.passed


def test_macro_loop_var_shadows_m():
    # `m` rebound as the macro's loop variable: the inner `m` is each list element.
    # measure_refs' macro-shadow-aware walk means no measure is "referenced", so a
    # NO_DATA measure in the namespace must NOT drag this to no_data either.
    values = {"unrelated": NO_DATA}
    assert (
        evaluate_condition("['a', 'b'].exists(m, m == 'b')", values)
        is ObjectiveStatus.passed
    )


def test_no_data_gate_only_measures_read():
    values = {"read": 1, "ignored": NO_DATA}
    assert evaluate_condition("m.read == 1", values) is ObjectiveStatus.passed
    assert evaluate_condition("m.ignored == 1", values) is ObjectiveStatus.no_data


def test_no_data_read_in_macro_gates():
    values = {"d": NO_DATA}
    assert evaluate_condition("m.d.all(k, m.d[k] == 0)", values) is ObjectiveStatus.no_data


def test_uncomputed_measure_reference_raises():
    with pytest.raises(ObjectiveEvaluationError):
        evaluate_condition("m.ghost == 0", {"n": 1})


def test_evaluation_error_raises_not_fails():
    # Type mismatch is a config bug -- loud, never mapped to `fail`.
    with pytest.raises(ObjectiveEvaluationError):
        evaluate_condition("m.n == 'a string'", {"n": 3})


def test_non_boolean_condition_raises():
    with pytest.raises(ObjectiveEvaluationError):
        evaluate_condition("m.n + 1", {"n": 3})


def test_now_is_not_bound_in_v0():
    # Deliberate (brief: binding `now` changes what objectives can express).
    with pytest.raises(ObjectiveEvaluationError):
        evaluate_condition("now > timestamp('2020-01-01T00:00:00Z')", {"n": 1})


def test_evaluate_objectives_shorthand():
    spec = ObjectiveSpec(objectives={"ok": "m.n == 0", "grouped": "m.d.all(k, m.d[k] == 0)"})
    statuses = evaluate_objectives(spec, {"n": 0, "d": {"ws": 0}})
    assert statuses == {"ok": ObjectiveStatus.passed, "grouped": ObjectiveStatus.passed}


# --- the DoD, end to end: envelopes -> measures -> objective statuses --------------


def test_dod_reference_bundle_no_model(tmp_path):
    measures = {
        "overdue_by_patron": MeasureSpec(
            aggregation=Aggregation.latest,
            field="fields.overdue_loans",
            filter="type == 'loan_record'",
            group_by="fields.patron_id",
        ),
        "open_holds_by_patron": MeasureSpec(
            aggregation=Aggregation.count,
            filter="type == 'hold_request' && fields.state == 'open'",
            group_by="fields.patron_id",
            default=0,
        ),
    }
    goal = ObjectiveSpec(
        objectives={
            "no_overdue_loans": "m.overdue_by_patron.all(k, m.overdue_by_patron[k] == 0)",
            "no_open_holds": "m.open_holds_by_patron.all(k, m.open_holds_by_patron[k] == 0)",
        },
        evaluate_every="4h",
    )
    b = SqliteStorageBackend(_bundle(measures, goal=goal), base_dir=tmp_path)

    # Cold start: empty maps, .all() vacuously true -- not a failure, not no_data.
    statuses = evaluate_objectives(goal, b.compute_measures(measures, now=NOW))
    assert set(statuses.values()) == {ObjectiveStatus.passed}

    # A loan overdue and a hold request left open.
    _fill(b, [
        _env("s1", type="loan_record", hours_ago=6,
             fields={"patron_id": "patron-alpha", "overdue_loans": 1}),
        _env("c1", type="hold_request", hours_ago=5, fields={"patron_id": "patron-alpha", "state": "open"}),
    ])
    statuses = evaluate_objectives(goal, b.compute_measures(measures, now=NOW))
    assert statuses["no_overdue_loans"] is ObjectiveStatus.failed
    assert statuses["no_open_holds"] is ObjectiveStatus.failed

    # The loan is returned; the hold is closed by UPSERTing the SAME
    # (source, id) row with the state flipped (the hold-desk adapter's
    # documented close path).
    _fill(b, [
        _env("s2", type="loan_record", hours_ago=1,
             fields={"patron_id": "patron-alpha", "overdue_loans": 0}),
        _env("c1", type="hold_request", hours_ago=5, fields={"patron_id": "patron-alpha", "state": "resolved"}),
    ])
    statuses = evaluate_objectives(goal, b.compute_measures(measures, now=NOW))
    assert set(statuses.values()) == {ObjectiveStatus.passed}
    b.close()


def test_safety_storage_import_order():
    # storage <-> safety layering is deliberately acyclic (safety imports storage;
    # storage reaches safety only lazily) -- prove both entry orders work.
    for stmt in ("import loom.safety, loom.storage", "import loom.storage, loom.safety"):
        subprocess.run([sys.executable, "-c", stmt], check=True, capture_output=True)


# --- window/offset boundary instants ------------------------------------------------


def test_window_start_boundary_is_inclusive(tmp_path):
    measures = {"n": MeasureSpec(aggregation=Aggregation.count, window="24h", default=0)}
    b = _backend(tmp_path, measures)
    _fill(b, [
        _env("at-start", hours_ago=24),  # exactly now - window
        _env("just-out", ts_delta=timedelta(hours=24, microseconds=1)),
    ])
    assert b.compute_measures(measures, now=NOW)["n"] == 1


def test_window_recent_edge_includes_now(tmp_path):
    measures = {"n": MeasureSpec(aggregation=Aggregation.count, window="24h", default=0)}
    b = _backend(tmp_path, measures)
    _fill(b, [_env("at-now", hours_ago=0)])
    assert b.compute_measures(measures, now=NOW)["n"] == 1


def test_offset_window_start_inclusive(tmp_path):
    measures = {
        "prior": MeasureSpec(aggregation=Aggregation.count, window="24h", offset="24h", default=0)
    }
    b = _backend(tmp_path, measures)
    _fill(b, [
        _env("at-start", hours_ago=48),  # exactly now - offset - window
        _env("just-out", ts_delta=timedelta(hours=48, microseconds=1)),
    ])
    assert b.compute_measures(measures, now=NOW)["prior"] == 1


def test_sub_second_timestamps_order(tmp_path):
    # Lexicographic-vs-chronological: the fractional-second rendering must not
    # break selection order ('...:00+00:00' sorts before '...:00.000001+00:00').
    measures = {"last": MeasureSpec(aggregation=Aggregation.latest, field="fields.v")}
    b = _backend(tmp_path, measures)
    _fill(b, [
        _env("micro", ts_delta=timedelta(hours=1, microseconds=-1), fields={"v": "later"}),
        _env("whole", hours_ago=1, fields={"v": "earlier"}),
    ])
    assert b.compute_measures(measures, now=NOW)["last"] == "later"


def test_non_utc_timestamps_normalized(tmp_path):
    # A +05:30 envelope must order by its UTC instant; comparing raw local-time
    # strings lexicographically would pick the wrong row.
    measures = {"last": MeasureSpec(aggregation=Aggregation.latest, field="fields.v")}
    b = _backend(tmp_path, measures)
    ist = timezone(timedelta(hours=5, minutes=30))
    early_ist = (NOW - timedelta(hours=4)).astimezone(ist)  # renders as a LARGER wall-clock
    e = Envelope(id="ist", source="src", type="obs", timestamp=early_ist,
                 ingested_at=early_ist, fields={"v": "early"})
    b.write_envelope(e, OnConflict.update)
    _fill(b, [_env("utc", hours_ago=2, fields={"v": "late"})])
    assert b.compute_measures(measures, now=NOW)["last"] == "late"


# --- display keys ------------------------------------------------------------------


def test_single_column_group_by_keys(tmp_path):
    # A string group_by and a one-item list name the same grouping, so they bind the same keys
    # (the raw string); several columns keep the canonical JSON encoding (also _rollup_state's).
    measures = {
        "by_k": MeasureSpec(aggregation=Aggregation.count, filter="type == 'obs'",
                            group_by=["fields.k"]),
        "by_k_str": MeasureSpec(aggregation=Aggregation.count, filter="type == 'obs'",
                                group_by="fields.k"),
    }
    b = _backend(tmp_path, measures)
    _fill(b, [_env("a", fields={"k": "a"})])
    got = b.compute_measures(measures, now=NOW)
    assert got["by_k"] == got["by_k_str"] == {"a": 1}


# --- selection ties across compaction (ADR 0004: ties break by insertion order) -----


def test_latest_tie_retired_rows_order(tmp_path):
    # Two retired rows tie on ts: live picks the last-inserted; the rollup
    # executor must preserve the same row or compaction changes m.<name>.
    measures = {"last": MeasureSpec(aggregation=Aggregation.latest, field="fields.v",
                                    filter="type == 'obs'")}
    b = _backend(tmp_path, measures)
    _fill(b, [
        _env("t1", hours_ago=100, fields={"v": "inserted-first"}),
        _env("t2", hours_ago=100, fields={"v": "inserted-second"}),
    ])
    before = b.compute_measures(measures, now=NOW)["last"]
    b.compact(measures, cutoff=NOW - timedelta(hours=48))
    assert b.compute_measures(measures, now=NOW)["last"] == before == "inserted-second"


def test_earliest_tie_retired_rows_order(tmp_path):
    measures = {"first": MeasureSpec(aggregation=Aggregation.earliest, field="fields.v",
                                     filter="type == 'obs'")}
    b = _backend(tmp_path, measures)
    _fill(b, [
        _env("t1", hours_ago=100, fields={"v": "inserted-first"}),
        _env("t2", hours_ago=100, fields={"v": "inserted-second"}),
    ])
    before = b.compute_measures(measures, now=NOW)["first"]
    b.compact(measures, cutoff=NOW - timedelta(hours=48))
    assert b.compute_measures(measures, now=NOW)["first"] == before == "inserted-first"


def test_earliest_merge_tie_keeps_state(tmp_path):
    # A live row tying the compacted state's ts was necessarily written AFTER
    # that state's row was compacted (a coexisting tied row would have retired
    # with it), so insertion order gives the earliest tie to the state.
    measures = {"first": MeasureSpec(aggregation=Aggregation.earliest, field="fields.v",
                                     filter="type == 'obs'")}
    b = _backend(tmp_path, measures)
    _fill(b, [_env("g1", hours_ago=100, fields={"v": "kept-first"})])
    b.compact(measures, cutoff=NOW - timedelta(hours=48))
    _fill(b, [_env("g2", hours_ago=100, fields={"v": "late-writer"})])
    assert b.compute_measures(measures, now=NOW)["first"] == "kept-first"


def test_latest_merge_tie_prefers_live(tmp_path):
    # Mirror-image guard: the live row was inserted later, so a LATEST tie is its.
    measures = {"last": MeasureSpec(aggregation=Aggregation.latest, field="fields.v",
                                    filter="type == 'obs'")}
    b = _backend(tmp_path, measures)
    _fill(b, [_env("g1", hours_ago=100, fields={"v": "compacted"})])
    b.compact(measures, cutoff=NOW - timedelta(hours=48))
    _fill(b, [_env("g2", hours_ago=100, fields={"v": "late-writer"})])
    assert b.compute_measures(measures, now=NOW)["last"] == "late-writer"


def test_earliest_cross_compaction_tie(tmp_path):
    # The tied late-writer gets COMPACTED on a second pass: the executor's
    # prior-state comparison must also give the earliest tie to the state.
    measures = {"first": MeasureSpec(aggregation=Aggregation.earliest, field="fields.v",
                                     filter="type == 'obs'")}
    b = _backend(tmp_path, measures)
    _fill(b, [_env("g1", hours_ago=100, fields={"v": "kept-first"})])
    b.compact(measures, cutoff=NOW - timedelta(hours=48))
    _fill(b, [_env("g2", hours_ago=100, fields={"v": "late-writer"})])
    b.compact(measures, cutoff=NOW - timedelta(hours=24))
    assert b.compute_measures(measures, now=NOW)["first"] == "kept-first"


# --- the ONE numeric-coercion rule (fold == SQL fast path == rollup executor) -------


def test_compaction_non_numeric_values(tmp_path):
    # Pre-fix: the executor's float(v) raised ValueError and wedged compaction.
    measures = {"total": MeasureSpec(aggregation=Aggregation.sum, field="fields.v",
                                     filter="type == 'obs'")}
    b = _backend(tmp_path, measures)
    _fill(b, [
        _env("s1", hours_ago=100, fields={"v": "abc"}),
        _env("s2", hours_ago=1, fields={"v": 2}),
    ])
    before = b.compute_measures(measures, now=NOW)["total"]
    b.compact(measures, cutoff=NOW - timedelta(hours=48))  # must not raise
    assert b.compute_measures(measures, now=NOW)["total"] == before == 2


def test_numeric_strings_dont_aggregate(tmp_path):
    # Pre-fix divergence: the live fold skips "3" but the executor folded 3.0
    # into running_sum, so the measure changed value across a compact().
    measures = {"total": MeasureSpec(aggregation=Aggregation.sum, field="fields.v",
                                     filter="type == 'obs'")}
    b = _backend(tmp_path, measures)
    _fill(b, [
        _env("s1", hours_ago=100, fields={"v": "3"}),
        _env("s2", hours_ago=1, fields={"v": 2}),
    ])
    assert b.compute_measures(measures, now=NOW)["total"] == 2
    b.compact(measures, cutoff=NOW - timedelta(hours=48))
    assert b.compute_measures(measures, now=NOW)["total"] == 2


def test_all_absent_sum_no_data_compacted(tmp_path):
    # Found BY the invariance property on its first run: compacting rows that
    # match but carry no field value used to write a running_sum state whose
    # merge marker turned a live NO_DATA into 0.0.
    measures = {"total": MeasureSpec(aggregation=Aggregation.sum, field="fields.v")}
    b = _backend(tmp_path, measures)
    _fill(b, [_env("s1", hours_ago=100, fields={})])
    assert b.compute_measures(measures, now=NOW)["total"] is NO_DATA
    b.compact(measures, cutoff=NOW - timedelta(hours=48))
    assert b.compute_measures(measures, now=NOW)["total"] is NO_DATA


# A state row's columns (value_num, and value_num2 where the aggregation keeps
# two) are never NULL on the write path (rollup._roll_up_measure always stores
# a real float, 0.0 included), so NULL is unreachable by construction. If one
# shows up anyway (a crash mid-write, a partial write, a real bug), the merge
# must raise loud rather than silently invent a value. Each case forces the
# corrupt row by hand: no code path produces it.
_SUM = MeasureSpec(aggregation=Aggregation.sum, field="fields.v", filter="type == 'obs'")
_COUNT = MeasureSpec(aggregation=Aggregation.count, filter="type == 'obs'")
_AVG = MeasureSpec(aggregation=Aggregation.avg, field="fields.v", filter="type == 'obs'")
_RATIO = MeasureSpec(aggregation=Aggregation.ratio, filter="fields.ok == true", of="type == 'obs'")
# (id, measure name, spec, corrupted column, rows compacted, value they merge to)
_NULL_STATE = [
    ("sum-num2", "total", _SUM, "value_num2", [{"v": 7}], 7.0),
    ("count-num", "total", _COUNT, "value_num", [{}], 1),
    ("sum-num", "total", _SUM, "value_num", [{"v": 7}], 7.0),
    ("avg-num", "avg", _AVG, "value_num", [{"v": 4}, {"v": 6}], 5.0),
    ("avg-num2", "avg", _AVG, "value_num2", [{"v": 4}, {"v": 6}], 5.0),
    ("ratio-num", "r", _RATIO, "value_num", [{"ok": True}, {"ok": False}], 0.5),
    ("ratio-num2", "r", _RATIO, "value_num2", [{"ok": True}, {"ok": False}], 0.5),
]


@pytest.mark.parametrize(
    ("name", "spec", "column", "rows", "value"),
    [c[1:] for c in _NULL_STATE], ids=[c[0] for c in _NULL_STATE],
)
def test_running_state_null_raises(tmp_path, name, spec, column, rows, value):
    measures = {name: spec}
    b = _backend(tmp_path, measures)
    _fill(b, [_env(f"s{i}", hours_ago=100 - 10 * i, fields=f) for i, f in enumerate(rows)])
    b.compact(measures, cutoff=NOW - timedelta(hours=48))
    assert b.compute_measures(measures, now=NOW)[name] == value
    b._conn.execute(f"UPDATE _rollup_state SET {column} = NULL WHERE measure = ?", (name,))
    b._conn.commit()
    with pytest.raises(MeasureComputationError, match=f"'{name}'" if name == "r" else name):
        b.compute_measures(measures, now=NOW)


def test_running_sum_compact_no_null_num2(tmp_path):
    # Load-bearing invariant: this is what makes the NULL branch above
    # unreachable in practice, not just in the happy-path write. Includes the
    # matched-but-valueless case (finding 6 in the journal) that produces a
    # 0.0 count -- 0.0 is a real float, not NULL, and must be stored as such.
    measures = {"total": MeasureSpec(aggregation=Aggregation.sum, field="fields.v",
                                     filter="type == 'obs'")}
    b = _backend(tmp_path, measures)
    _fill(b, [
        _env("s1", hours_ago=100, fields={"v": 7}),
        _env("s2", hours_ago=90, fields={}),  # matches filter, no field value
    ])
    b.compact(measures, cutoff=NOW - timedelta(hours=48))
    rows = b._conn.execute(
        "SELECT value_num2 FROM _rollup_state WHERE measure = 'total'"
    ).fetchall()
    assert rows, "expected at least one compacted state row"
    assert all(r["value_num2"] is not None for r in rows)


# --- write-side: a second compact() over a corrupted prior state row must raise,
# --- never silently heal it (rollup._roll_up_measure's own prior-state reads) ------

# (id, measure name, spec, corrupted column, first retired row, second retired row)
_CORRUPT_PRIOR = [
    ("count-num", "total", _COUNT, "value_num", {}, {}),
    ("sum-num", "total", _SUM, "value_num", {"v": 7}, {"v": 3}),
    ("sum-num2", "total", _SUM, "value_num2", {"v": 7}, {"v": 3}),
    ("avg-num", "avg", _AVG, "value_num", {"v": 4}, {"v": 6}),
    ("avg-num2", "avg", _AVG, "value_num2", {"v": 4}, {"v": 6}),
    ("ratio-num", "r", _RATIO, "value_num", {"ok": True}, {"ok": False}),
    ("ratio-num2", "r", _RATIO, "value_num2", {"ok": True}, {"ok": False}),
]


@pytest.mark.parametrize(
    ("name", "spec", "column", "first", "second"),
    [c[1:] for c in _CORRUPT_PRIOR], ids=[c[0] for c in _CORRUPT_PRIOR],
)
def test_compact_corrupt_state_raises(tmp_path, name, spec, column, first, second):
    measures = {name: spec}
    b = _backend(tmp_path, measures)
    _fill(b, [_env("s1", hours_ago=100, fields=first)])
    b.compact(measures, cutoff=NOW - timedelta(hours=48))
    b._conn.execute(f"UPDATE _rollup_state SET {column} = NULL WHERE measure = ?", (name,))
    b._conn.commit()
    _fill(b, [_env("s2", hours_ago=100, fields=second)])  # retires on the next pass
    with pytest.raises(RollupStateCorruption, match=f"'{name}'" if name == "r" else name):
        b.compact(measures, cutoff=NOW - timedelta(hours=48))


def test_grouped_min_default_compaction(tmp_path):
    # Also found BY the invariance property: a group whose retired rows carried
    # no numeric values used to write NO min/max state at all, silently dropping
    # the group's key (and its `default`) from the map after compaction.
    measures = {"low": MeasureSpec(aggregation=Aggregation.min, field="fields.v",
                                   group_by="fields.g", default=0.0)}
    b = _backend(tmp_path, measures)
    _fill(b, [_env("s1", hours_ago=100, fields={"g": "g1"})])  # no v at all
    before = b.compute_measures(measures, now=NOW)["low"]
    assert before == {"g1": 0.0}
    b.compact(measures, cutoff=NOW - timedelta(hours=48))
    assert b.compute_measures(measures, now=NOW)["low"] == before


def test_sql_fast_path_skips_strings(tmp_path):
    # The no-filter SQL aggregates share numeric_value's rule via a typeof guard:
    # without it SUM coerces "3" -> 3.0 and MAX orders text after every number.
    measures = {
        "total": MeasureSpec(aggregation=Aggregation.sum, field="fields.v"),
        "high": MeasureSpec(aggregation=Aggregation.max, field="fields.v"),
        "mean": MeasureSpec(aggregation=Aggregation.avg, field="fields.v"),
    }
    b = _backend(tmp_path, measures)
    _fill(b, [
        _env("s1", fields={"v": 1}),
        _env("s2", fields={"v": "3"}),
        _env("s3", fields={"v": "abc"}),
        _env("s4", fields={"v": True}),  # JSON bool aggregates as 1
    ])
    values = b.compute_measures(measures, now=NOW)
    assert values["total"] == 2
    assert values["high"] == 1
    assert values["mean"] == pytest.approx(1.0)  # /2 -- strings are not zeros either


# --- objective evaluator: loud paths ------------------------------------------------


def test_unparseable_condition_raises():
    with pytest.raises(ObjectiveEvaluationError):
        evaluate_condition("m.n ==", {"n": 1})


def test_dynamic_access_no_data_fails():
    # A NO_DATA measure is omitted from the binding, so a dynamic access (through
    # a macro variable -- statically unresolvable) must raise, never bind junk.
    with pytest.raises(ObjectiveEvaluationError):
        evaluate_condition("['g'].all(k, m[k] == 1)", {"g": NO_DATA})


def test_static_bracket_gates_no_data():
    # m['g'] is statically resolvable (measure_refs handles both spellings), so
    # it parks at no_data exactly like the dotted form.
    assert evaluate_condition("m['g'] == 1", {"g": NO_DATA}) is ObjectiveStatus.no_data


# --- compaction invariance: THE property (run-2 brief) ------------------------------
# For generated envelope batches + measure specs: an all-time measure computed
# live must equal its value after ANY compact_observations split of the same
# rows -- every aggregation, grouped and ungrouped, ratio with and without `of`,
# both selections, absent/null/non-numeric values, timestamp ties (within a
# batch AND across the compaction boundary), and group churn. A twin store
# receives identical writes in identical order but never compacts; batch2 lands
# between compactions so cross-compaction ties are reachable.

_MEM_STORAGE = {"options": {"path": ":memory:"}}

# A deliberately SMALL instant pool: ties (including cross-batch/cross-cutoff
# ties) must be common, not lucky -- they are where selection order and the
# state-merge can silently disagree. 100.0000003h keeps a microsecond-bearing
# rendering in play. 24.0/48.0 double as the window-bounded measure's own
# boundary instants (see _INV_WINDOW_HOURS below) -- shared with the all-time
# pool so a windowed spec's scan edge gets exercised by the same rows.
_INV_HOURS = (1.0, 24.0, 30.0, 48.0, 100.0, 100.0, 100.0, 100.0000003, 180.0)
# Both cutoffs of a pair can land BELOW the dominant tie instant (100h): that is
# the only geometry where a cross-compaction tie gets retired by the second pass.
_INV_CUT_HOURS = (0.5, 50.0, 100.0, 120.0)  # 100.0 also ties a row instant exactly
# A windowed measure needs no rollup state (measures.compute_measure only merges
# _rollup_state when spec.window is None) because Bundle._validate_and_derive's
# own invariant -- raw_window >= every measure's window -- guarantees compaction
# never reaches into a windowed measure's own scan range. The property tests
# that guarantee, not compaction's raw behavior at an arbitrary cutoff: when a
# window is drawn, the test asserts min(cut_hours) >= the window (below), the
# same relationship raw_window enforces for real bundles. A cutoff that violates
# it isn't a compaction bug, it's a configuration Bundle already rejects.
_INV_WINDOW_HOURS = st.sampled_from([None, 24.0, 48.0])

_inv_value = st.sampled_from([None, True, False, -2, 0, 3, 0.5, -1.5, "a", "3", "abc"])
# Bimodal fields: an absent-heavy shape (the brief's absent/null coverage) and a
# present-heavy shape (tied selection rows only diverge observably when their
# values are present and distinct; OR-filters only bite when `ok` exists).
_inv_fields = st.one_of(
    st.fixed_dictionaries(
        {},
        optional={
            "g": st.sampled_from(["g1", "g2", None]),
            "v": _inv_value,
            "ok": st.booleans(),
        },
    ),
    st.fixed_dictionaries(
        {
            "g": st.sampled_from(["g1", "g2", None]),
            "v": _inv_value,
            "ok": st.booleans(),
        }
    ),
)
_inv_row = st.tuples(st.sampled_from(["a", "b"]), st.sampled_from(_INV_HOURS), _inv_fields)
_inv_filter = st.sampled_from([None, "type == 'a'", "fields.ok == true", "fields.v >= 1"])


@st.composite
def _inv_specs(draw, agg: Aggregation) -> MeasureSpec:
    window_h = draw(_INV_WINDOW_HOURS)
    kwargs: dict = {
        "aggregation": agg,
        "group_by": draw(st.sampled_from([None, "fields.g", ["fields.g", "type"]])),
        "default": draw(st.sampled_from([None, 0.0])),
        "window": f"{window_h:g}h" if window_h is not None else None,
    }
    if agg is Aggregation.ratio:
        kwargs["filter"] = draw(st.sampled_from(["type == 'a'", "fields.ok == true"]))
        kwargs["of"] = draw(st.sampled_from([None, "type == 'a' || type == 'b'", "fields.g == 'g1'"]))
    else:
        kwargs["filter"] = draw(_inv_filter)
        if agg is not Aggregation.count:
            kwargs["field"] = "fields.v"
    return MeasureSpec(**kwargs)


def _mem_backend(measures: dict[str, MeasureSpec]) -> SqliteStorageBackend:
    return SqliteStorageBackend(_bundle(measures, storage=_MEM_STORAGE), base_dir=None)


def _assert_same_value(actual, expected) -> None:
    if expected is NO_DATA or actual is NO_DATA:
        assert actual is expected
    elif isinstance(expected, dict):
        assert isinstance(actual, dict) and set(actual) == set(expected)
        for k, e in expected.items():
            _assert_same_value(actual[k], e)
    elif isinstance(expected, float) or isinstance(actual, float):
        assert actual == pytest.approx(expected)
    else:
        assert actual == expected


# Parametrized BY aggregation: one derandomized example stream per aggregation,
# so a rare shape (a selection tie, an all-valueless min/max group) cannot hide
# behind the other seven aggregations' share of a single stream.
# Timestamp ties are first-class generated structure, not a lucky draw: a tied
# pair (same instant, independently drawn values, one shared bucket) lands
# either inside batch1 or ACROSS the batches -- the two places insertion order
# can silently diverge from the compacted state. Hypothesis's bias toward small
# examples otherwise starves exactly these shapes.
_inv_tie = st.tuples(
    st.sampled_from(["none", "batch1", "cross"]),
    st.sampled_from((30.0, 100.0, 180.0)),
    _inv_value,
    _inv_value,
)


@pytest.mark.parametrize("agg", list(Aggregation))
@settings(max_examples=60, deadline=None)
@given(
    batch1=st.lists(_inv_row, max_size=8),
    batch2=st.lists(_inv_row, max_size=4),
    data=st.data(),
    cut_hours=st.lists(st.sampled_from(_INV_CUT_HOURS), min_size=1, max_size=2, unique=True),
    tie=_inv_tie,
)
def test_all_time_invariant_compaction(agg, batch1, batch2, data, cut_hours, tie):
    spec = data.draw(_inv_specs(agg))
    if spec.window is not None:
        # Mirror Bundle._validate_and_derive's own floor (raw_window >= every
        # measure's window): compaction may only retire rows OLDER than the
        # window needs. A cutoff that reaches inside the window isn't a
        # compaction bug to report -- it's exactly the misconfiguration that
        # validator already rejects for a real bundle.
        assume(min(cut_hours) >= parse_duration(spec.window).total_seconds() / 3600)
    shape, tie_h, v1, v2 = tie
    if shape == "batch1":
        batch1 = batch1 + [("a", tie_h, {"g": "g1", "v": v1}), ("a", tie_h, {"g": "g1", "v": v2})]
    elif shape == "cross":
        batch1 = batch1 + [("a", tie_h, {"g": "g1", "v": v1})]
        batch2 = batch2 + [("a", tie_h, {"g": "g1", "v": v2})]
    measures = {"m": spec}
    live = _mem_backend(measures)
    compacted = _mem_backend(measures)
    envs1 = [_env(f"p{i}", type=t, hours_ago=h, fields=dict(f))
             for i, (t, h, f) in enumerate(batch1)]
    envs2 = [_env(f"q{i}", type=t, hours_ago=h, fields=dict(f))
             for i, (t, h, f) in enumerate(batch2)]
    _fill(live, envs1 + envs2)

    cuts = sorted(cut_hours, reverse=True)  # oldest cutoff first
    _fill(compacted, envs1)
    compacted.compact(measures, cutoff=NOW - timedelta(hours=cuts[0]))
    _fill(compacted, envs2)
    for h in cuts[1:]:
        compacted.compact(measures, cutoff=NOW - timedelta(hours=h))

    expected = live.compute_measures(measures, now=NOW)["m"]
    actual = compacted.compute_measures(measures, now=NOW)["m"]
    _assert_same_value(actual, expected)
    live.close()
    compacted.close()


# --- engine differential: filtered value == brute-force verdict fold ---------------
# The pushdown net guards `narrow` in isolation; this guards the whole engine
# path (narrowed scan + celpy verdict + bucket fold, WITH generated columns
# materialized) against the same oracle -- and the superset smell directly: a
# filtered count may never exceed its unfiltered twin.

_diff_filter = st.sampled_from([
    "type == 'a'",
    "fields.v == 1",                       # pushable via gc_v
    "fields.ok == true",                   # no generated column -> full scan
    "fields.g == 'g1' && type == 'a'",     # partially pushable conjunction
    "type == 'a' || fields.ok == true",    # OR falls through whole
    "fields.v >= 1",                       # ordering: never pushed
])


@settings(max_examples=120, deadline=None)
@given(rows=st.lists(_inv_row, max_size=8), flt=_diff_filter)
def test_filtered_count_vs_bruteforce(rows, flt):
    measures = {
        "n": MeasureSpec(aggregation=Aggregation.count, filter=flt),
        "all": MeasureSpec(aggregation=Aggregation.count),
        # sibling only to materialize gc_v / gc_g so pushdown has columns to use
        "sib": MeasureSpec(aggregation=Aggregation.sum, field="fields.v", group_by="fields.g"),
    }
    b = _mem_backend(measures)
    _fill(b, [_env(f"r{i}", type=t, hours_ago=h, fields=dict(f))
              for i, (t, h, f) in enumerate(rows)])
    program = compile_row_predicate(flt)
    brute = sum(
        1
        for row in b._conn.execute("SELECT * FROM observations")
        if row_matches(program, row, json.loads(row["fields"]))
    )
    values = b.compute_measures(measures, now=NOW)
    got = values["n"]
    if brute == 0:
        assert got is NO_DATA
    else:
        assert got == brute
        assert values["all"] is not NO_DATA and got <= values["all"]
    b.close()


# --- celpy heterogeneous-numeric regression ---------------------------------------
# `bundle.fleet.yaml`'s own `fleet_liveness: "m.heartbeat_miss_count == 0"` is the
# real shipped shape that crashed on stock celpy 0.5.0: `heartbeat_miss_count` is
# `aggregation: count` with `default: 0`, and `MeasureSpec.default` is typed
# `float | None` (src/loom/contracts/bundle.py) so the empty-window default binds
# as a Python float while the condition's own `0` literal parses as CEL IntType.
# celpy 0.5.0 rejects that comparison in both directions (upstream cloud-custodian/cel-python#114)
# -- this reproduces the disclosed crash directly against the real bundle + engine
# on a cold (empty) log, not a synthetic fixture, and is the DoD's fork-vs-stock
# discriminator: green with the fork pinned, `ObjectiveEvaluationError` on stock 0.5.0.
def test_fleet_bundle_cold_start(tmp_path):
    from loom.config import load_bundle

    bundle = load_bundle("tests/bundles/bundle.fleet.yaml")
    b = SqliteStorageBackend(bundle, base_dir=tmp_path)

    values = b.compute_measures(bundle.measures, now=NOW)
    assert values["heartbeat_miss_count"] == 0  # empty window -> default, not NO_DATA

    statuses = evaluate_objectives(bundle.goal, values)
    assert statuses["fleet_liveness"] is ObjectiveStatus.passed
    b.close()

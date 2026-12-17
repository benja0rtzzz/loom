"""The measures engine — `MeasureSpec` -> the `m.<name>` scalar/map (ADR 0004).

Recomputes each declared measure over the observation log per cycle and binds
the result for the objective evaluator (`.evaluator`) and capability
conditions. Execution model (SQL narrows, CEL decides; ADR 0004,
decided): no `filter` -> a plain SQL aggregate; a `filter`/`ratio.of` -> SQL
only narrows (`.pushdown.narrow`), celpy renders the verdict via the one
decider (`loom.storage.rollup.row_matches`). All-time measures additionally
merge `_rollup_state`, the sufficient statistics `compact_observations`
preserved (ADR 0004) — without it a compacted entity would silently drop out.
A calendar `period` is just another lower bound on the same SQL (ADR 0004).

Empty-result semantics: see `NO_DATA` and `compute_measure` below.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from ..contracts.bindings import MEASURE_COLUMNS
from ..contracts.bundle import Aggregation, MeasureSpec, Period
from ..contracts.duration import parse_duration
from ..errors import LoomError
from ..storage.rollup import (
    compile_row_predicate,
    field_value,
    group_key,
    numeric_value,
    row_matches,
)
from ..util.time import now_utc, to_utc, to_utc_iso
from .pushdown import SqlNarrowing, narrow


class NoData:
    """Sentinel for "this measure has no data" (ADR 0004). Deliberately not None —
    None is a legitimate `latest`/`earliest` value (a selected row whose field is
    absent). Truth-testing it raises so it can never silently act like False."""

    _instance: NoData | None = None

    def __new__(cls) -> NoData:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "NO_DATA"

    def __bool__(self) -> bool:
        raise TypeError(
            "NO_DATA has no truth value; check `value is NO_DATA` explicitly "
            "(an objective reading it must report no_data, never pass/fail)"
        )


NO_DATA = NoData()

# What a computed measure binds at m.<name>: a scalar, a {group -> scalar} map, or NO_DATA.
MeasureValue = int | float | str | bool | None | dict[str, Any] | NoData


class MeasureComputationError(LoomError):
    """A measure could not be computed (bad column reference, malformed store)."""


class MeasureCardinalityError(MeasureComputationError):
    """`group_by` produced more distinct groups than `max_groups`. Deliberately loud:
    silently truncating the map would silently change the objective's verdict."""


_FIELDS_PREFIX = "fields."

_SELECTIONS = (Aggregation.latest, Aggregation.earliest)

_UNSET = object()  # selection sentinel: a selected value may legitimately be None


class _Partial:
    """Running partial aggregate for one bucket ('' = the scalar bucket)."""

    __slots__ = ("n", "s", "c", "mn", "mx", "num", "den", "sel", "sel_ts")

    def __init__(self) -> None:
        self.n = 0  # count
        self.s: float = 0  # sum (sum/avg)
        self.c = 0  # non-null value count (sum/avg emptiness + avg denominator)
        self.mn: float | None = None
        self.mx: float | None = None
        self.num: float = 0  # ratio numerator count
        self.den: float = 0  # ratio denominator count
        self.sel: Any = _UNSET  # latest/earliest selected value
        self.sel_ts: str | None = None  # its envelope ts (ISO, for rollup-state merge)


def compute_measures(
    conn: sqlite3.Connection,
    measures: Mapping[str, MeasureSpec],
    *,
    generated_columns: Mapping[str, str] | None = None,
    now: datetime | None = None,
) -> dict[str, MeasureValue]:
    """Compute every declared measure against a bootstrapped per-bundle store.

    `generated_columns` is the backend's `{fields-path: column}` map (pushdown uses
    it to emit indexed fragments); `now` anchors `window`/`offset` and defaults to
    the current UTC instant — pass it explicitly for deterministic tests. A `period`
    measure also reads its zone off `now`, which must then carry a `ZoneInfo`
    (`_period_start`): the instant and its zone travel as one value and no zone is
    ever assumed. The caller picks which instant that is: a live cycle
    (`core/loop.py::run_cycle` with no pinned `now`) passes the moment its own
    ingestion just finished, not the cycle's start, so a record stamped at emit
    time is still inside the window its own cycle populated (ADR 0004 §10); a
    pinned replay/test `now` is this function's only anchor either way.
    """
    if now is None:
        now = now_utc()
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware (measure windows anchor on UTC)")
    gcs = dict(generated_columns or {})
    return {
        name: compute_measure(conn, name, spec, generated_columns=gcs, now=now)
        for name, spec in measures.items()
    }


def compute_measure(
    conn: sqlite3.Connection,
    name: str,
    spec: MeasureSpec,
    *,
    generated_columns: Mapping[str, str] | None = None,
    now: datetime | None = None,
) -> MeasureValue:
    """One measure -> its `m.<name>` value. See `compute_measures`."""
    if now is None:
        now = now_utc()
    gcs = dict(generated_columns or {})
    time_where, time_params = _time_predicates(spec, now)
    if spec.filter is None and spec.aggregation is not Aggregation.ratio:
        buckets = _sql_partials(conn, spec, gcs, time_where, time_params)
    else:
        buckets = _fold_partials(conn, spec, gcs, time_where, time_params)
    if spec.reach() is None:  # all-time only: a bounded measure's rows are never rolled up
        _merge_rollup_state(conn, name, spec, buckets)

    if spec.group_by is not None:
        if len(buckets) > spec.max_groups:
            raise MeasureCardinalityError(
                f"measure '{name}': {len(buckets)} distinct groups exceeds "
                f"max_groups={spec.max_groups}"
            )
        out: dict[str, Any] = {}
        for key, partial in buckets.items():
            value = _finalize(spec, partial)
            if value is _UNSET:  # empty per-group aggregate (e.g. 0-denominator ratio)
                if spec.default is None:
                    continue
                value = _default(spec)
            out[_display_key(spec, key)] = value
        return out

    partial = buckets.get("")
    value = _finalize(spec, partial) if partial is not None else _UNSET
    if value is _UNSET:
        return empty_value(spec)
    return value


def empty_value(spec: MeasureSpec) -> MeasureValue:
    """A scalar measure's value over an empty window, the one rule every reader shares (`api.lazy_storage` answers an
    unopened store with it): its declared default typed as its aggregate, else `NO_DATA`."""
    return _default(spec) if spec.default is not None else NO_DATA


def _default(spec: MeasureSpec) -> Any:
    """The measure's default, typed as its aggregate: a count's is an int, so `m.a + m.b` holds whether or not the window is empty."""
    if spec.aggregation is Aggregation.count and spec.default is not None and spec.default.is_integer():
        return int(spec.default)
    return spec.default


# --- window -----------------------------------------------------------------


def _time_predicates(spec: MeasureSpec, now: datetime) -> tuple[list[str], list[str]]:
    """`window`/`offset`/`period` -> SQL predicates on the envelope `timestamp` (stored
    as UTC ISO-8601 text; lexicographic comparison is chronological — same convention
    compaction relies on). No `window`/`period` -> all-time, no time bound. With
    `offset` the recent edge is exclusive so adjacent periods (offset == window) share
    no boundary instant; without it the edge is `now` itself, inclusive. A `period` is
    the same two predicates with its zone-local start as the lower bound (ADR 0004)."""
    if spec.period is not None:
        return (
            ["timestamp >= ?", "timestamp <= ?"],
            [to_utc_iso(_period_start(spec.period, now)), to_utc_iso(now)],
        )
    if spec.window is None:
        return [], []
    # A `now` in a named zone is the same instant, but timedelta arithmetic on an aware
    # datetime is wall-clock: across a DST change "now - 24h" would be 23 or 25 elapsed
    # hours. Rolling windows are elapsed time (`Duration`), so do the arithmetic in UTC.
    now = to_utc(now)
    end = now - parse_duration(spec.offset) if spec.offset else now
    start = end - parse_duration(spec.window)
    end_op = "<" if spec.offset else "<="
    return (
        ["timestamp >= ?", f"timestamp {end_op} ?"],
        [to_utc_iso(start), to_utc_iso(end)],
    )


def _period_start(period: Period, now: datetime) -> datetime:
    """The first instant of the calendar `period` containing `now`, in `now`'s own
    zone: local midnight, Monday 00:00 (ISO week), or the 1st at 00:00 (UTC out).

    `now.tzinfo` must be a `ZoneInfo`: a period is read in a person's zone and no
    zone is assumed, so a UTC (or fixed-offset) `now` is refused, never quietly read
    as a UTC day (ADR 0004). Callers anchor `now` in the right zone: `run_cycle` for a
    host-supplied one, the store for a bundle-declared one (`sqlite_backend`).

    The boundary is that zone's own offset *at the boundary*, not `now`'s -- a month
    that spans a DST change starts at the old offset. `combine` leaves `fold` at 0, so
    a midnight that is skipped (clocks jump at 00:00) lands on the transition instant,
    the day's first real moment, and one that happens twice on its first occurrence."""
    zone = now.tzinfo
    if not isinstance(zone, ZoneInfo):
        raise MeasureComputationError(
            f"measure period {period.value!r} needs `now` in a named zone (a ZoneInfo "
            f"tzinfo), got {zone!r}: no zone is assumed. A host passes "
            "`timezone=` to run_cycle; a bundle declares `timezone:`"
        )
    day: date = now.date()  # `now` is in `zone`, so this is the local calendar date
    if period is Period.week:
        day -= timedelta(days=day.weekday())  # Monday == 0 (ISO)
    elif period is Period.month:
        day = day.replace(day=1)
    return to_utc(datetime.combine(day, time.min, tzinfo=zone))


# --- SQL fast path (no filter: nothing for CEL to decide) ----------------------


def _value_sql(ref: str, gcs: Mapping[str, str]) -> str:
    """A `field`/`group_by` reference as a SQL expression — the generated (indexed)
    column when Chunk 1 materialized one, else an inline `json_extract`."""
    if ref.startswith(_FIELDS_PREFIX):
        path = ref[len(_FIELDS_PREFIX) :]
        col = gcs.get(path)
        if col:
            return f'"{col}"'
        return "json_extract(fields, '$.{}')".format(path.replace("'", "''"))
    if ref in MEASURE_COLUMNS:
        return f'"{ref}"'
    raise MeasureComputationError(
        f"unknown column reference {ref!r}; use 'fields.<path>' or one of "
        f"{sorted(MEASURE_COLUMNS)}"
    )


_SQL_AGG = {
    Aggregation.sum: "SUM",
    Aggregation.avg: "AVG",
    Aggregation.min: "MIN",
    Aggregation.max: "MAX",
}


def _sql_partials(
    conn: sqlite3.Connection,
    spec: MeasureSpec,
    gcs: Mapping[str, str],
    time_where: list[str],
    time_params: list[str],
) -> dict[str, _Partial]:
    where = f" WHERE {' AND '.join(time_where)}" if time_where else ""
    agg = spec.aggregation
    buckets: dict[str, _Partial] = {}

    if agg in _SELECTIONS:
        # Contracted execution shape (MeasureSpec docstring): a window function
        # ordered by the envelope ts; ties break by insertion order (rowid).
        # Value + group key are extracted from the row in Python via the same
        # field_value/group_key the fold path and compaction use — never from
        # json_extract — so nested values and key encodings cannot diverge.
        direction = "DESC" if agg is Aggregation.latest else "ASC"
        order = f"timestamp {direction}, rowid {direction}"
        if spec.group_by is None:
            sql = f"SELECT * FROM observations{where} ORDER BY {order} LIMIT 1"
        else:
            partition = ", ".join(_value_sql(r, gcs) for r in spec.group_refs())
            sql = (
                f"SELECT * FROM (SELECT *, ROW_NUMBER() OVER "
                f"(PARTITION BY {partition} ORDER BY {order}) AS _loom_rn "
                f"FROM observations{where}) WHERE _loom_rn = 1"
            )
        for row in conn.execute(sql, time_params):
            fields = json.loads(row["fields"] or "{}")
            key = group_key(spec, fields, row) if spec.group_by is not None else ""
            p = buckets.setdefault(key, _Partial())
            p.sel = field_value(fields, spec.field, row)
            p.sel_ts = row["timestamp"]
        return buckets

    gsel = ", ".join(_value_sql(r, gcs) for r in spec.group_refs())
    group_sql = f" GROUP BY {gsel}" if gsel else ""
    if agg is Aggregation.count:
        select = "COUNT(*)"
    else:
        vcol = _value_sql(spec.field, gcs)  # type: ignore[arg-type]  # field enforced by schema
        # typeof guard = `numeric_value` (rollup.py), the ONE coercion rule, in SQL:
        # only real numerics aggregate (json_extract already surfaces JSON booleans
        # as SQL integers). Without it SUM would coerce numeric strings and MIN/MAX
        # would order text after numbers — values the fold path and the rollup
        # executor skip, so this fast path would disagree with both.
        vnum = f"CASE WHEN typeof({vcol}) IN ('integer','real') THEN {vcol} END"
        select = f"{_SQL_AGG[agg]}({vnum}), COUNT({vnum})"
    prefix = f"{gsel}, " if gsel else ""
    sql = f"SELECT {prefix}{select} FROM observations{where}{group_sql}"
    n_group_cols = len(spec.group_refs())
    for row in conn.execute(sql, time_params):
        parts = [row[i] for i in range(n_group_cols)]
        key = json.dumps(parts, sort_keys=True) if n_group_cols else ""
        p = buckets.setdefault(key, _Partial())
        if agg is Aggregation.count:
            p.n += row[n_group_cols]
        else:
            value, non_null = row[n_group_cols], row[n_group_cols + 1]
            if non_null:
                p.c += non_null
                if agg is Aggregation.sum:
                    p.s += value
                elif agg is Aggregation.avg:
                    p.s += value * non_null  # AVG -> back to the additive sufficient stat
                elif agg is Aggregation.min:
                    p.mn = value if p.mn is None else min(p.mn, value)
                elif agg is Aggregation.max:
                    p.mx = value if p.mx is None else max(p.mx, value)
    if spec.group_by is None and agg is Aggregation.count and buckets[""].n == 0:
        return {}  # zero rows -> empty window, not "the count is 0" (ADR 0004)
    return buckets


# --- narrowed-scan + celpy-verdict fold path -----------------------------------


def _narrowing_for(spec: MeasureSpec, gcs: Mapping[str, str]) -> SqlNarrowing | None:
    """The candidate set must be a superset of every row the verdict may accept.
    `ratio` needs numerator ∪ denominator rows, so both predicates must compile
    (an absent `of` means "all rows in the window" — no narrowing at all)."""
    if spec.aggregation is not Aggregation.ratio:
        return narrow(spec.filter, gcs)
    if spec.of is None:
        return None
    num = narrow(spec.filter, gcs)
    den = narrow(spec.of, gcs)
    if num is None or den is None:
        return None
    return SqlNarrowing(f"({num.where} OR {den.where})", num.params + den.params)


def _fold_partials(
    conn: sqlite3.Connection,
    spec: MeasureSpec,
    gcs: Mapping[str, str],
    time_where: list[str],
    time_params: list[str],
) -> dict[str, _Partial]:
    filter_prog = compile_row_predicate(spec.filter)
    of_prog = compile_row_predicate(spec.of) if spec.aggregation is Aggregation.ratio else None
    clauses = list(time_where)
    params: list[object] = list(time_params)
    narrowing = _narrowing_for(spec, gcs)
    if narrowing is not None:
        clauses.append(narrowing.where)
        params.extend(narrowing.params)
    sql = "SELECT * FROM observations"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    if spec.aggregation in _SELECTIONS:
        direction = "DESC" if spec.aggregation is Aggregation.latest else "ASC"
        sql += f" ORDER BY timestamp {direction}, rowid {direction}"

    buckets: dict[str, _Partial] = {}
    for row in conn.execute(sql, params):
        fields = json.loads(row["fields"] or "{}")
        if spec.aggregation is Aggregation.ratio:
            in_num = row_matches(filter_prog, row, fields)
            in_den = row_matches(of_prog, row, fields) if of_prog is not None else True
            if not (in_num or in_den):
                continue
        else:
            in_num = in_den = True
            if not row_matches(filter_prog, row, fields):
                continue
        key = group_key(spec, fields, row) if spec.group_by is not None else ""
        p = buckets.setdefault(key, _Partial())
        _fold_row(spec, p, row, fields, in_num, in_den)
    return buckets


def _fold_row(
    spec: MeasureSpec, p: _Partial, row: sqlite3.Row, fields: dict, in_num: bool, in_den: bool
) -> None:
    agg = spec.aggregation
    if agg is Aggregation.count:
        p.n += 1
        return
    if agg is Aggregation.ratio:
        p.num += in_num
        p.den += in_den
        return
    if agg in _SELECTIONS:
        if p.sel is _UNSET:  # rows arrive selection-ordered; first accepted wins
            p.sel = field_value(fields, spec.field, row)
            p.sel_ts = row["timestamp"]
        return
    value = numeric_value(fields, spec.field, row)  # the ONE coercion rule (rollup.py)
    if value is None:
        return  # absent / null / non-numeric: contributes nothing (SQL NULL semantics)
    p.c += 1
    if agg in (Aggregation.sum, Aggregation.avg):
        p.s += value
    elif agg is Aggregation.min:
        p.mn = value if p.mn is None else min(p.mn, value)
    elif agg is Aggregation.max:
        p.mx = value if p.mx is None else max(p.mx, value)


# --- all-time merge with compacted sufficient statistics -----------------------


def _state_value(st: sqlite3.Row, column: str, name: str) -> float:
    """`st[column]` for one of the four additive preserve kinds
    (running_count/sum/avg/ratio). The write path (`rollup._roll_up_measure` via
    `_save_state`) always stores a real float here for these kinds, 0.0 included,
    never NULL -- so NULL is unreachable by construction (running_min/max is the
    one preserve kind that legitimately stores NULL, and it's read below with an
    explicit `is not None` check, not this helper). If one shows up anyway the row
    is corrupt (crash mid-write, partial write, a real bug), not legacy: folding it
    in as 0 would silently fabricate data (ADR 0004 -- an all-zero-contribution
    running_sum/avg must keep reading as no_data, not a fabricated 0). Raise loud
    instead."""
    value = st[column]
    if value is None:
        raise MeasureComputationError(
            f"measure {name!r}: corrupt _rollup_state row (group_key={st['group_key']!r}) "
            f"-- {column} is NULL for preserve={st['preserve']!r}, which the write path "
            "never produces for this preserve kind"
        )
    return value


def _merge_rollup_state(
    conn: sqlite3.Connection, name: str, spec: MeasureSpec, buckets: dict[str, _Partial]
) -> None:
    try:
        rows = conn.execute(
            "SELECT group_key, preserve, value_num, value_num2, value_text, value_ts "
            "FROM _rollup_state WHERE measure = ?",
            (name,),
        ).fetchall()
    except sqlite3.OperationalError:
        return  # store was never bootstrapped by the backend -> nothing ever compacted
    keep_earliest = spec.aggregation is Aggregation.earliest
    for st in rows:
        p = buckets.setdefault(st["group_key"], _Partial())
        base = st["preserve"].removesuffix("_per_group")
        if base == "running_count":
            p.n += int(_state_value(st, "value_num", name))
        elif base == "running_sum":
            p.s += _state_value(st, "value_num", name)
            # value_num2 counts the values that actually contributed; a state folded
            # from matched-but-valueless rows must keep the sum reading as empty
            # (ADR 0004 -- empty stays no_data).
            p.c += int(_state_value(st, "value_num2", name))
        elif base == "running_avg":
            p.s += _state_value(st, "value_num", name)
            p.c += int(_state_value(st, "value_num2", name))
        elif base == "running_min":
            v = st["value_num"]
            if v is not None:
                p.mn = v if p.mn is None else min(p.mn, v)
        elif base == "running_max":
            v = st["value_num"]
            if v is not None:
                p.mx = v if p.mx is None else max(p.mx, v)
        elif base == "running_ratio":
            p.num += _state_value(st, "value_num", name)
            p.den += _state_value(st, "value_num2", name)
        elif base == "last_value":
            st_ts = st["value_ts"]
            live_ts = p.sel_ts
            # Tie rule mirrors the rollup executor's prior-state comparison: a live
            # row tying the state's ts was necessarily written after that state's
            # row was compacted, so insertion order (ADR 0004) gives an `earliest`
            # tie to the state and a `latest` tie to the live row.
            state_wins = (
                p.sel is _UNSET
                or (st_ts is not None and live_ts is not None
                    and ((st_ts <= live_ts) if keep_earliest else (st_ts > live_ts)))
            )
            if state_wins:
                p.sel = json.loads(st["value_text"]) if st["value_text"] is not None else None
                p.sel_ts = st_ts


# --- finalize -------------------------------------------------------------------


def _finalize(spec: MeasureSpec, p: _Partial) -> Any:
    """One bucket's partial -> its value, or `_UNSET` when the aggregate is empty."""
    agg = spec.aggregation
    if agg is Aggregation.count:
        return p.n if p.n > 0 else _UNSET
    if agg is Aggregation.sum:
        return p.s if p.c > 0 else _UNSET
    if agg is Aggregation.avg:
        return p.s / p.c if p.c > 0 else _UNSET
    if agg is Aggregation.min:
        return p.mn if p.mn is not None else _UNSET
    if agg is Aggregation.max:
        return p.mx if p.mx is not None else _UNSET
    if agg is Aggregation.ratio:
        return p.num / p.den if p.den > 0 else _UNSET
    return p.sel if p.sel is not _UNSET else _UNSET  # latest / earliest


def _display_key(spec: MeasureSpec, canonical: str) -> str:
    """The m.<name> map key. The common single-column string group (the reference
    bundle's shape) binds the raw string so a notification can name the group
    verbatim, whether `group_by` was written as a string or a one-item list;
    anything else keeps the canonical JSON encoding (also `_rollup_state`'s)."""
    parts = json.loads(canonical)
    if len(spec.group_refs()) == 1 and isinstance(parts[0], str):
        return parts[0]
    return canonical

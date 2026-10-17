"""Retention / rollup for the observation log only (DESIGN.md §7, ADR 0004) —
audit and stats are append-only and never rolled up.

``describe_rollup`` derives what a rollup must preserve (a printable/
inspectable :class:`RollupPlan`) from each ``MeasureSpec`` alone, no DB access;
``compact_observations`` is the (deliberately simple, v0) executor. See ADR
0004 for the windowed-vs-all-time distinction and the running-statistic choice
per aggregation.

``compile_row_predicate``/``row_matches``/``field_value``/``group_key`` are
the one row-verdict decider, public on purpose: ``loom.safety.measures``
imports and calls *exactly these* so compaction and live measure computation
can never disagree about whether a row matches a measure's ``filter``/``of``.
Do not fork or re-implement them.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

import celpy

from ..contracts.bundle import Aggregation, MeasureSpec
from ..contracts.cel import refuse_matches_if_unavailable
from ..errors import LoomError
from ..util.cel_lock import CEL_COMPILE_LOCK
from ..util.time import to_utc_iso

_CEL_ENV = celpy.Environment()

_FIELDS_PREFIX = "fields."


class RollupStateCorruption(LoomError):
    """A `_rollup_state` row held a value its only writer (`_roll_up_measure` via
    `_save_state`) never produces. Loom's own table, not external input (CLAUDE.md
    "tolerate at the boundary, assert in the interior") -- raise loud rather than
    silently heal it on the next compaction."""


@dataclass(frozen=True)
class MeasureRollupPlan:
    """What a rollup must preserve for ONE measure, and why."""

    measure: str
    scope: str  # "windowed" | "all_time"
    grouped: bool
    preserve: str  # "none" | "running_<agg>[_per_group]" | "last_value[_per_group]"
    reason: str


@dataclass(frozen=True)
class RollupPlan:
    """The whole bundle's rollup plan — data, so a caller (a future ``loom validate``)
    can render it or assert on it, rather than parsing prose."""

    measures: tuple[MeasureRollupPlan, ...]

    def render(self) -> str:
        lines = [f"rollup plan ({len(self.measures)} measure(s)):"]
        for mp in self.measures:
            shape = mp.scope + (", grouped" if mp.grouped else "")
            lines.append(f"  - {mp.measure}  [{shape}]  preserve={mp.preserve}")
            lines.append(f"      {mp.reason}")
        return "\n".join(lines)


@dataclass(frozen=True)
class RollupState:
    """One ``_rollup_state`` row verbatim: the sufficient statistic a rollup
    preserved for one measure (and group). Column meaning per ``preserve`` kind
    is `_roll_up_measure`'s; folding it into ``m.<name>`` is `safety.measures`'."""

    measure: str
    group_key: str
    preserve: str
    value_num: float | None
    value_num2: float | None
    value_text: str | None
    value_ts: str | None


def _group_by_list(m: MeasureSpec) -> list[str]:
    if m.group_by is None:
        return []
    return m.group_by if isinstance(m.group_by, list) else [m.group_by]


# Order-independent reductions fold additively (or associatively for min/max); the
# sufficient statistic each needs to survive a rollup, in one place.
_ADDITIVE_PRESERVE = {
    Aggregation.count: "running_count",
    Aggregation.sum: "running_sum",
    Aggregation.avg: "running_avg",
    Aggregation.min: "running_min",
    Aggregation.max: "running_max",
    Aggregation.ratio: "running_ratio",
}

_ADDITIVE_REASON = {
    Aggregation.count: "count is additive -- a running total survives rollup exactly",
    Aggregation.sum: "sum is additive -- a running total survives rollup exactly",
    Aggregation.avg: "avg = running_sum / running_count -- both are additive sufficient statistics",
    Aggregation.min: "min is associative -- the running extreme survives rollup",
    Aggregation.max: "max is associative -- the running extreme survives rollup",
    Aggregation.ratio: "ratio = numerator_count / denominator_count -- both are additive counts",
}


def describe_rollup(measures: dict[str, MeasureSpec]) -> RollupPlan:
    """The validate-time transparency plan: for each declared measure, what a rollup
    of the observation log must preserve once raw rows age out of ``raw_window``.
    """
    plans: list[MeasureRollupPlan] = []
    for name, m in measures.items():
        grouped = m.group_by is not None
        if m.reach() is not None:
            # A calendar `period` is bounded the same way: raw_window is forced >= its
            # longest span (`MeasureSpec.reach`), so aged-out rows are outside it too.
            bound = f"window={m.window}" if m.period is None else f"period={m.period.value}"
            plans.append(
                MeasureRollupPlan(
                    measure=name,
                    scope="windowed",
                    grouped=grouped,
                    preserve="none",
                    reason=(
                        f"{bound} is bounded by raw_window; rows aging out of "
                        "raw_window are already outside this measure's own live window, "
                        "so rollup may drop them entirely"
                    ),
                )
            )
            continue
        suffix = "_per_group" if grouped else ""
        if m.aggregation in (Aggregation.latest, Aggregation.earliest):
            preserve = "last_value" + suffix
            reason = (
                f"{m.aggregation.value} is an order-dependent selection over all time -- rollup "
                "must retain the selected row's own (value, ts)"
                + (" per group" if grouped else "")
                + ", or a rolled-up entity would silently drop out / read as resolved"
            )
        else:
            preserve = _ADDITIVE_PRESERVE[m.aggregation] + suffix
            reason = _ADDITIVE_REASON[m.aggregation]
        plans.append(
            MeasureRollupPlan(measure=name, scope="all_time", grouped=grouped, preserve=preserve, reason=reason)
        )
    return RollupPlan(measures=tuple(plans))


# --- the ONE row-verdict decider (shared with loom.safety.measures) ------------


def field_value(fields: dict, ref: str, row: sqlite3.Row):
    """Resolve a `MeasureSpec.field`/`group_by` reference — `'fields.<path>'` (walk
    the parsed JSON) or a bare envelope column — against one observation row."""
    if ref.startswith(_FIELDS_PREFIX):
        node = fields
        for part in ref[len(_FIELDS_PREFIX) :].split("."):
            if not isinstance(node, dict) or part not in node:
                return None
            node = node[part]
        return node
    return row[ref] if ref in row.keys() else None


def numeric_value(fields: dict, ref: str, row: sqlite3.Row) -> int | float | None:
    """The ONE numeric-coercion rule for the value aggregations (sum/avg/min/max),
    shared by the live fold (``loom.safety.measures``) and the rollup executor so
    a compacted sufficient statistic can never fold a value the live engine would
    skip (or vice versa): JSON booleans aggregate as 1/0 (matching ``json_extract``,
    which surfaces them as SQL integers), ints/floats pass through, and everything
    else — absent, null, strings, containers — contributes nothing (SQL NULL
    semantics). Do not fork or re-implement, same as `row_matches`."""
    v = field_value(fields, ref, row)
    if v is True or v is False:
        return int(v)
    if isinstance(v, (int, float)):
        return v
    return None


def group_key(m: MeasureSpec, fields: dict, row: sqlite3.Row) -> str:
    """Canonical bucket key for a `group_by` measure — the exact encoding
    `_rollup_state.group_key` stores, so live computation can merge with it."""
    parts = [field_value(fields, ref, row) for ref in _group_by_list(m)]
    return json.dumps(parts, sort_keys=True)


def compile_row_predicate(expr: str | None):
    """Compile a measure's `filter`/`of` CEL once for row-by-row evaluation.
    None (no predicate) compiles to None — `row_matches` treats it as match-all.
    `.compile()` alone is serialized process-wide (`CEL_COMPILE_LOCK`)
    — the class-level Lark parser it shares with every other celpy `Environment`
    is not safe under concurrent compiles; `.program()` builds a Runner from the
    already-parsed AST and touches no shared state, so it stays unlocked.
    This compile bypasses `contracts/cel.py::compile_cel` (its own `Environment`,
    not the schema-side one), so it calls the shared `matches()`-availability
    check directly (ADR 0012 §2) rather than skip it."""
    if expr is None:
        return None
    with CEL_COMPILE_LOCK:
        ast = _CEL_ENV.compile(expr)
    refuse_matches_if_unavailable(ast, expr)
    return _CEL_ENV.program(ast)


def row_matches(program, row: sqlite3.Row, fields: dict) -> bool:
    """THE row verdict. A CEL evaluation error (missing field, type mismatch) is
    a non-match, never an exception — a malformed row must not wedge compaction
    or a measure refresh. The row must carry ``unextracted`` (the field -> reason
    map of a held field, ADR 0001 §8): a filter reads the stored row, so a record
    whose held field a later poll extracted stops matching while its row is in the
    raw log. A rollup keeps what it counted (ADR 0004 §12), so an all-time count of
    held records never clears for a compacted row, nor for a row first stored
    under ``on_conflict: ignore``."""
    if program is None:
        return True
    activation = celpy.json_to_cel(
        {
            "type": row["type"], "source": row["source"], "id": row["id"],
            "fields": fields, "unextracted": json.loads(row["unextracted"]),
        }
    )
    try:
        return bool(program.evaluate(activation))
    except celpy.CELEvalError:
        return False


def _load_state(conn: sqlite3.Connection, measure: str, group_key: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM _rollup_state WHERE measure = ? AND group_key = ?", (measure, group_key)
    ).fetchone()


def _prior_value(prior: sqlite3.Row | None, column: str, measure: str, key: str) -> float:
    """`prior[column]` for one of the four additive preserve kinds
    (running_count/sum/avg/ratio), or `0.0` when there is no prior state yet.
    `_save_state` is the only writer of `_rollup_state` and, for these four kinds,
    always stores a real float in `value_num`/`value_num2` -- 0.0 included, never
    NULL (running_min/max is the one preserve kind that legitimately stores NULL
    there, and it reads its own prior with an explicit `is not None` check, not
    this helper). A NULL here is corruption (hand-edited row, a crash mid-write, a
    bug), not a legitimate empty state -- folding it in as 0.0 would silently heal
    the corruption on this compaction and erase the evidence. Raise instead."""
    if prior is None:
        return 0.0
    value = prior[column]
    if value is None:
        raise RollupStateCorruption(
            f"measure {measure!r}: corrupt _rollup_state row (group_key={key!r}) -- "
            f"{column} is NULL for preserve={prior['preserve']!r}, which _save_state "
            "never produces for this preserve kind"
        )
    return value


def _save_state(
    conn: sqlite3.Connection,
    measure: str,
    group_key: str,
    preserve: str,
    value_num: float | None,
    value_num2: float | None,
    value_text: str | None,
    value_ts: str | None,
) -> None:
    conn.execute(
        """
        INSERT INTO _rollup_state (measure, group_key, preserve, value_num, value_num2, value_text, value_ts)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(measure, group_key) DO UPDATE SET
            preserve=excluded.preserve, value_num=excluded.value_num, value_num2=excluded.value_num2,
            value_text=excluded.value_text, value_ts=excluded.value_ts
        """,
        (measure, group_key, preserve, value_num, value_num2, value_text, value_ts),
    )


def _roll_up_measure(conn: sqlite3.Connection, mp: MeasureRollupPlan, m: MeasureSpec, rows: list[sqlite3.Row]) -> None:
    filter_program = compile_row_predicate(m.filter)
    of_program = compile_row_predicate(m.of) if m.aggregation is Aggregation.ratio else None

    # Bucket the retiring rows: (row, parsed fields, numerator-match, denominator-match).
    buckets: dict[str, list[tuple[sqlite3.Row, dict, bool, bool]]] = {}
    for row in rows:
        fields = json.loads(row["fields"] or "{}")
        key = group_key(m, fields, row) if mp.grouped else ""
        if m.aggregation is Aggregation.ratio:
            numerator = row_matches(filter_program, row, fields)
            denominator = row_matches(of_program, row, fields) if of_program else True
            if numerator or denominator:
                buckets.setdefault(key, []).append((row, fields, numerator, denominator))
        elif row_matches(filter_program, row, fields):
            buckets.setdefault(key, []).append((row, fields, True, True))

    base = mp.preserve.removesuffix("_per_group")
    for key, entries in buckets.items():
        prior = _load_state(conn, mp.measure, key)
        if base == "last_value":
            # ADR 0004: preserve "the selected row's own (value, ts)". The selected
            # row is the max-ts one for `latest` but the MIN-ts one for `earliest` —
            # treating both as max would preserve the wrong row for earliest (the
            # earliest-ever rows are exactly the first to be retired). Ties break by
            # insertion order (ADR 0004): rows arrive (timestamp, rowid)-ascending
            # from `compact_observations`, so `latest` takes >= (last tied row =
            # last inserted wins) while `earliest` stays strict (first tied row =
            # first inserted wins) — exactly the live engine's rowid tie-break.
            keep_earliest = m.aggregation is Aggregation.earliest
            best_row, best_fields = None, None
            for row, fields, _n, _d in entries:
                if best_row is None or (
                    (row["timestamp"] < best_row["timestamp"])
                    if keep_earliest
                    else (row["timestamp"] >= best_row["timestamp"])
                ):
                    best_row, best_fields = row, fields
            ts = best_row["timestamp"]
            # Prior-state tie: a retiring row can only tie the state's ts if it was
            # written AFTER that state's row was compacted (rows coexisting at the
            # earlier compaction with ts < that cutoff were retired together), so
            # insertion order says the new row loses an `earliest` tie (state keeps
            # <=) and wins a `latest` tie (state keeps strict > only).
            if prior is not None and prior["value_ts"] and (
                (prior["value_ts"] <= ts) if keep_earliest else (prior["value_ts"] > ts)
            ):
                continue  # the previously-compacted selection still wins
            value = field_value(best_fields, m.field, best_row) if m.field else None
            _save_state(conn, mp.measure, key, mp.preserve, None, None, json.dumps(value), ts)
        elif base == "running_count":
            delta = sum(1 for _r, _f, n, _d in entries if n)
            prev = _prior_value(prior, "value_num", mp.measure, key)
            _save_state(conn, mp.measure, key, mp.preserve, prev + delta, None, None, None)
        elif base == "running_sum":
            # A row whose field is absent/null/non-numeric contributes no value —
            # `numeric_value` is the ONE coercion rule the live fold also applies
            # (folding float("3") here while the live engine skips the string
            # would change m.<name> across a compact()).
            values = [
                float(v)
                for r, f, n, _d in entries
                if n and (v := numeric_value(f, m.field, r)) is not None
            ]
            prev_sum = _prior_value(prior, "value_num", mp.measure, key)
            prev_n = _prior_value(prior, "value_num2", mp.measure, key)
            # value_num2 = contributing-value count: rows can match the filter while
            # their field is absent/null, and a state row folded from ONLY such rows
            # must not turn a live NO_DATA into 0.0 (ADR 0004 — empty stays no_data).
            _save_state(
                conn, mp.measure, key, mp.preserve,
                prev_sum + sum(values), prev_n + len(values), None, None,
            )
        elif base == "running_avg":
            # SQL AVG semantics: both the sum AND the count only see rows with a
            # numeric value — counting a null row as a zero would drag the mean.
            values = [
                float(v)
                for r, f, n, _d in entries
                if n and (v := numeric_value(f, m.field, r)) is not None
            ]
            prev_sum = _prior_value(prior, "value_num", mp.measure, key)
            prev_count = _prior_value(prior, "value_num2", mp.measure, key)
            _save_state(
                conn, mp.measure, key, mp.preserve,
                prev_sum + sum(values), prev_count + len(values), None, None,
            )
        elif base in ("running_min", "running_max"):
            values = [
                float(v)
                for r, f, n, _d in entries
                if n and (v := numeric_value(f, m.field, r)) is not None
            ]
            cand = (min(values) if base == "running_min" else max(values)) if values else None
            prev = prior["value_num"] if prior else None
            if cand is None:
                # Still save (with a NULL extreme when there was no prior): matched
                # rows with absent/non-numeric values must preserve the GROUP's
                # existence, or a grouped measure with `default` would silently
                # drop the group's key from m.<name> after compaction.
                merged = prev
            elif prev is None:
                merged = cand
            else:
                merged = min(prev, cand) if base == "running_min" else max(prev, cand)
            _save_state(conn, mp.measure, key, mp.preserve, merged, None, None, None)
        elif base == "running_ratio":
            delta_num = sum(1 for _r, _f, n, _d in entries if n)
            delta_den = sum(1 for _r, _f, _n, d in entries if d)
            prev_num = _prior_value(prior, "value_num", mp.measure, key)
            prev_den = _prior_value(prior, "value_num2", mp.measure, key)
            _save_state(
                conn, mp.measure, key, mp.preserve,
                prev_num + delta_num, prev_den + delta_den, None, None,
            )


def compact_observations(
    conn: sqlite3.Connection,
    measures: dict[str, MeasureSpec],
    cutoff: datetime,
    *,
    now: datetime,
    tombstone_floor: timedelta,
) -> RollupPlan:
    """Roll observation-log rows older than ``cutoff`` up into ``_rollup_state``
    (per the plan `describe_rollup` derives), then delete them. Not performance-tuned
    — see module docstring for why that's an acceptable v0 trade.

    Every deleted row's ``(source, id)`` is tombstoned in ``_rolled_up_keys`` in the
    same transaction; ``write_envelope`` drops a re-emit of a tombstoned key, so a
    source that re-reads its whole history (the filesystem poll) cannot re-insert a
    row already folded into the statistics and count it twice. ``now``
    and ``tombstone_floor`` set the tombstones' wall-clock prune horizon (`_tombstone`)."""
    plan = describe_rollup(measures)
    cutoff_iso = to_utc_iso(cutoff)
    # The write lock is taken before the read: a sweep in another process, an
    # add's write outside the cycle lock, would otherwise read the same rows, fold them into the
    # state a second time and delete one written after this read. It waits here, then finds none.
    begun = not conn.in_transaction
    if begun:
        conn.execute("BEGIN IMMEDIATE")
    try:
        rows = conn.execute(
            # (timestamp, rowid)-ascending: the executor's last_value tie-break relies
            # on this order to reproduce the live engine's insertion-order tie rule.
            "SELECT source, id, type, timestamp, fields, unextracted FROM observations "
            "WHERE timestamp < ? ORDER BY timestamp, rowid",
            (cutoff_iso,),
        ).fetchall()
        for mp in plan.measures:
            if mp.preserve != "none":
                _roll_up_measure(conn, mp, measures[mp.measure], rows)
        if rows:
            _tombstone(conn, rows, now, tombstone_floor)
        conn.execute("DELETE FROM observations WHERE timestamp < ?", (cutoff_iso,))
        conn.commit()
    except BaseException:
        if begun:
            conn.rollback()  # a sweep that fails midway leaves no half-folded state to be committed later
        raise
    return plan


def _tombstone(conn: sqlite3.Connection, rows: list[sqlite3.Row], now: datetime, floor: timedelta) -> None:
    """Advance the tombstone generation, prune, and tombstone ``rows``' keys.

    Growth bound: one generation per sweep that rolls something up; a re-emit of
    a tombstoned key refreshes it to the current generation (`write_envelope`).
    A key last seen in generation ``g`` is dropped only once BOTH hold: two later
    sweeps have run (``g`` is below the previous generation), and generation
    ``g + 1`` began more than ``floor`` ago -- the key has then been silent for a
    whole inter-sweep interval and at least ``floor`` of wall clock (per-cycle sweeps
    must not forget a key over one skipped poll). The cost: a key
    silent for longer than that is forgotten, and a later re-emit of it would be
    ingested again."""
    prev_gen = conn.execute("SELECT MAX(seen_gen) FROM _rolled_up_keys").fetchone()[0]
    gen = 1 if prev_gen is None else prev_gen + 1
    conn.execute("INSERT INTO _rolled_up_gens (gen, swept_at) VALUES (?, ?)", (gen, to_utc_iso(now)))
    # The oldest generation begun within `floor`; its predecessor is the oldest one
    # still kept. The current sweep's own row guarantees a value, and a stale store
    # (no older generations recorded) degrades to the two-generation rule.
    recent = conn.execute(
        "SELECT MIN(gen) FROM _rolled_up_gens WHERE swept_at >= ?", (to_utc_iso(now - floor),)
    ).fetchone()[0]
    conn.execute("DELETE FROM _rolled_up_keys WHERE seen_gen < ?", (recent - 1,))
    conn.execute("DELETE FROM _rolled_up_gens WHERE gen < ?", (recent - 1,))
    conn.executemany(
        "INSERT INTO _rolled_up_keys (source, id, seen_gen) VALUES (?, ?, ?) "
        "ON CONFLICT(source, id) DO UPDATE SET seen_gen = excluded.seen_gen",
        [(r["source"], r["id"], gen) for r in rows],
    )

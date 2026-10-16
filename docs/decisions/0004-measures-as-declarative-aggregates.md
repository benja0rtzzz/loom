# 0004 — Measures: declarative aggregates over the observation log

**Decision.** A bundle declares `measures`, named aggregates over its observation log that SQL
computes each cycle and CEL reads as `m.<name>`.

1. **Data, not core code.** `field` and `filter` carry the domain for one generic runner; as queries
   over retained sufficient statistics, a measure added later is never a migration.
2. **Two aggregation classes.** Reductions (`count`, `sum`, `avg`, `min`, `max`, `ratio`) fold a
   multiset; selections (`latest`, `earliest`) return `field` from the row with the newest or oldest
   envelope timestamp. The order key is always the canonical envelope `ts`, never a knob, and ties
   break by insertion order. Both classes compose alike with `window`, `offset`, `group_by` and
   `default`.
3. **Observations only, in SQLite.** A measure reads the bundle's own observation log, never the
   audit ledger (cost belongs to `limits`, safety to the registry, datasets to export), so it cannot
   rate-limit the agent's own actions: the global `limits` is the only rate limit. The adapter is
   the filterable `source` column, and `json_extract` over `fields` gives schemaless content with
   SQL aggregation, never NoSQL or GraphQL.
4. **The filter is CEL, and celpy always decides.** SQL only narrows: pushdown compiles only shapes
   provably a superset of the CEL verdict and says "I don't know" to the rest, so a compiler bug
   costs speed, never correctness. Compaction deletes rows by that verdict, so a wrong one would be
   permanent.
5. **Measures are flat.** A filter may not read `m.*`; compose in the objective. `ratio` (`filter`
   over `of`) keeps a rate's window in one place and covers percentile alerting (p95 ≤ X as a ratio
   of counts); displaying a raw percentile is out of scope.
6. **`no_data`, not `failed`.** An empty window or zero denominator is the `no_data` sentinel unless
   `default` is set: nothing happened is not nothing succeeded.
7. **References compile before run.** Every `m.<name>` an objective or condition reads must name a
   declared measure, or the bundle is refused; a measure nothing reads only warns.
8. **Trend via `offset`,** which shifts a `window` back so an objective compares current with prior;
   it requires `window`.
9. **Calendar windows need a declared zone.** `period` (`day`, `week`, `month`; exclusive with
   `window`, `offset` refused with it) is the current calendar unit from its start in the zone up to
   `now`; a rolling `1d` is the last 24 hours. The top-level `timezone` (an IANA name, or `host`:
   passed to `run_cycle` and `approve()`, refused if missing or unasked-for, ADR 0012) is required
   with any `period` and never defaults: a UTC day is not the person's day. The zone rides on `now`,
   which is refused without one. Its start is a UTC lower bound on the same SQL: no new storage.
   `MeasureSpec.reach` is the one reading of how far back a measure looks.
10. **A live cycle's window edge is taken after ingestion,** so a cycle counts what it consumed;
    every other timestamp it writes stays cycle-start. A pinned `now` is used as given.
11. **Per-entity via `group_by`.** It binds `m.<name>` to a map that CEL macros quantify over, so a
    notification or action can name the offending group; `max_groups` caps cardinality. With
    `latest` it is the current state per entity.
12. **A rollup keeps what each measure needs, derived, not declared.** A windowed measure needs
    nothing, since `raw_window` covers the longest reach. An all-time measure keeps a running
    sufficient statistic: an additive fold for a reduction, the selected `(value, ts)` for a
    selection, per group with `group_by`, else a stale entity reads as resolved. The plan is data
    (`RollupPlan`).

**Verify.** `tests/test_measures.py::test_latest_tie_insertion_order`,
`tests/test_measures.py::test_narrowed_superset_of_celpy`,
`tests/test_measures.py::test_ratio_zero_denominator_is_no_data`,
`tests/test_contracts.py::test_dangling_measure_ref_rejected`,
`tests/test_calendar_periods.py::test_period_needs_timezone`,
`tests/test_release_host_zone.py::test_approve_reads_host_zone`,
`tests/test_core_loop.py::test_windowed_measure_sees_own_ingest`,
`tests/test_measures.py::test_all_time_latest_stale_entity`.

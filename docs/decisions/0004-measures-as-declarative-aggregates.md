# 0004 — Measures: declarative aggregates over the observation log

**Decision.** A bundle declares `measures`, named aggregates over its observation log that SQL
computes each cycle and CEL reads as `m.<name>`.

1. **Data, not core code.** `field` and `filter` carry the domain for one generic runner; a measure added later is never a migration.
2. **Selections order by envelope `ts`, and ties break by insertion order** (the schema owns the aggregate classes).
3. **Measures never read the ledger.** Cost belongs to `limits`, so the global `limits` is the only rate limit.
4. **CEL decides; SQL only narrows.** A compiler bug costs speed, never correctness. Compaction deletes rows by that verdict, so a wrong one would be permanent.
5. **Measures are flat.** A filter may not read `m.*`; compose in the objective.
6. **`no_data` is not `failed`.** An empty window or zero denominator is `no_data` unless `default` is set: nothing happening is not nothing succeeding.
7. **References compile before run.** An objective or condition naming an undeclared `m.<name>` refuses the bundle.
8. **Trend compares a window with its prior** via `offset`, which requires `window`.
9. **A calendar day needs a declared zone.** A UTC day is not the person's day: `timezone` is required with any `period` and never defaults (ADR 0012 for `host`).
10. **A live cycle's window edge is taken after ingestion,** so a cycle counts what it consumed.
11. **`group_by` binds `m.<name>` to a per-entity map,** so a rule can name the offending group.
12. **An all-time measure keeps a running sufficient statistic per group,** so a stale entity never reads as resolved. The plan is data (`RollupPlan`).

**Verify.** `tests/test_measures.py::test_latest_tie_insertion_order`,
`tests/test_measures.py::test_narrowed_superset_of_celpy`,
`tests/test_measures.py::test_ratio_zero_denominator_is_no_data`,
`tests/test_contracts.py::test_dangling_measure_ref_rejected`,
`tests/test_calendar_periods.py::test_period_needs_timezone`,
`tests/test_release_host_zone.py::test_approve_reads_host_zone`,
`tests/test_core_loop.py::test_windowed_measure_sees_own_ingest`,
`tests/test_measures.py::test_all_time_latest_stale_entity`.

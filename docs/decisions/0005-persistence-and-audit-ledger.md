# 0005 — Persistence: the per-bundle store

**Decision.** Each bundle persists to one store file of its own behind a swappable
`StorageBackend` (SQLite is the reference backend), in two retention classes: the observation log rolls up, and nothing else ever
does.

1. **One file per bundle,** confined to Loom's own namespace: the tenant boundary stays trivial
   (delete the file, delete the tenant), which is "Loom is a tenant, not an admin" literally. The
   `StorageBackend` interface lets another backend implement the same surface without touching
   callers; the stdlib `sqlite3` backend is the reference.
2. **Two retention classes.** Only the observation log rolls up; every other table is append-only,
   or a current-state projection, and never rolls up. A command key is deleted after 30 days; a
   later resend runs a new cycle. The split lets a standing goal run indefinitely under a fixed disk
   cap without discarding the evaluation record or the research substrate, the two things nothing
   may silently lose. What a rollup preserves per measure is ADR 0004's; how ledger rows leave the
   store is ADR 0013's.
3. **The observation log is the one table that is not append-only:** `ingest.on_conflict` (ADR 0001)
   decides upsert or keep-first on an identity collision. `fields` stays the JSON source of truth. A
   generated, indexed column per `fields.<path>` a measure's `field` or `group_by` names (literal
   paths only) is reconciled at bootstrap and whenever the measures change; dropping one loses no
   data.
4. **A latest-value projection keeps its history.** `status` is the one stored source the Agent API
   reads verbatim, never recomputing a cycle. It is upserted every cycle and appended to
   `status_history` by the same write, so the two can never drift, and "what did this read three
   cycles ago" stays answerable.
5. **A cycle record and its skips are written in one transaction,** as are a ledger row and its
   transcript (ADR 0013): a reader in another process takes them together. A cycle that raised after
   measuring, cancellation included, still writes its record, carrying the error. Every read by
   `cycle_id` is an index search, never a table scan, so per-cycle reads stay cheap as cycles
   accumulate.
6. **Skipped records are kept as sufficient statistics:** a count and the first-seen id per cycle,
   adapter and stream, never a row per record.
7. **Fired notifications are stored,** append-only, apart from the observations they reference
   (which roll up). They hold `cooldown`'s last-fired state, read back at cycle start, so a cooldown
   holds across processes (ADR 0010).
8. **A bundle revision is stored as the redacted definition view,** never a wholesale bundle dump,
   so no `secret_ref` reaches the store (ADR 0008).
9. **The store carries its own version** (ADR 0002's storage axis). A store
   behind the code migrates once, at bootstrap, in one transaction. A table whose `CHECK` must widen
   is rebuilt keeping every row and its AUTOINCREMENT mark; a new column is an
   `ALTER TABLE ADD COLUMN` where old rows read NULL, or a `NOT NULL` default where NULL would
   misread; a new table needs only the version bump. The DDL is in
   `src/loom/storage/sqlite_backend.py` and `src/loom/audit/ledger.py`.
10. **The Agent API reads the store read-only, writes only through commands and approvals, and
    never creates or migrates it:** a missing store, or one behind the version, reads as not ready
    until a cycle does.

**Verify.** `tests/test_storage.py::test_generated_column_indexed_paths`,
`tests/test_storage.py::test_bootstrap_reconciles_columns`,
`tests/test_storage.py::test_status_history_latest_undisturbed`,
`tests/test_api.py::test_status_reflects_last_write`,
`tests/test_storage.py::test_cycle_record_skips_one_txn`,
`tests/test_core_loop.py::test_run_cycle_record_on_error`,
`tests/test_core_loop.py::test_run_cycle_cancelled_is_failed`,
`tests/test_storage_query_plan.py::test_query_audit_cycle_uses_index`,
`tests/test_core_loop.py::test_consume_skips_per_adapter_stream`,
`tests/test_notify_persistence_e2e.py::test_cooldown_across_two_processes`,
`tests/test_storage.py::test_write_cycle_record_no_secret_ref`,
`tests/test_storage.py::test_retention_breaker_compact_rolls_up`,
`tests/test_storage_migration.py::test_old_store_rebuilt_once`,
`tests/test_storage_migration.py::test_v5_gains_extracted_keeps_rows`,
`tests/test_api_lazy_storage.py::test_store_behind_version_reads_empty`,
`tests/test_api_intake.py::test_server_adds_only_to_a_ready_store`.

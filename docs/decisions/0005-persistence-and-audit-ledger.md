# 0005 — Persistence: the per-bundle store

**Decision.** Each bundle persists to one store file of its own behind a swappable
`StorageBackend` (SQLite is the reference backend), in two retention classes: the observation log rolls up, and nothing else ever
does.

1. **One file per bundle,** so deleting the file deletes the tenant. The `StorageBackend` seam is swappable; the stdlib `sqlite3` backend is the reference.
2. **Two retention classes.** Only the observation log rolls up. Other tables are append-only or current-state and never roll up, except a command key, deleted after 30 days. A standing goal runs under a fixed disk cap without losing its evaluation record.
3. **The observation log is the one table that is not append-only.** `ingest.on_conflict` (ADR 0001) decides an identity collision; `fields` stays the JSON source of truth.
4. **A latest-value projection keeps its history.** `status` is the one stored source the API reads verbatim. `status_history` is appended by the same write, so the two cannot drift.
5. **A cycle record and its skips commit in one transaction,** as do a ledger row and its transcript (ADR 0013), so a reader in another process sees them together. A cycle that raised still writes its record, carrying the error.
6. **Skips are sufficient statistics** (CLAUDE.md, Conventions): a count and first-seen id per cycle, never a row per record.
7. **Fired notifications are stored** (ADR 0010 §1).
8. **No secret in the store:** a bundle revision is stored as the redacted definition view (ADR 0008).
9. **Store migrations** live in `src/loom/storage/sqlite_backend.py`; the store migrates once, at bootstrap.
10. **The Agent API reads the store read-only,** writes only through commands and approvals, and never creates or migrates it. A missing or behind-version store reads as not ready.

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

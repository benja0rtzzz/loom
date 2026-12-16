# 0013 — The audit ledger

**Decision.** Every stage of every action and every model call is a row in one append-only ledger
per bundle, with OpenTelemetry-named usage columns and a closed outcome vocabulary.

1. **Append-only, recovered by latest stage.** A stage transition is a new row, never an UPDATE. `proposal_id` correlates the stages of one action, so crash recovery resumes from the latest stage (the DDL is in `src/loom/audit/ledger.py`).
2. **A closed outcome vocabulary, with distinct strings.** A policy denial (`rejected`) and failed validation (`invalid`) never look alike, so a consumer need not re-derive which. A `human` decision parks as a `pending` row, so the latest stage stays non-terminal and recoverable.
3. **Usage uses OpenTelemetry `gen_ai.*` column names** (the DDL owns them). The raw provider usage payload stays the sufficient statistic; an external usage record maps onto these one to one.
4. **Dollar cost is never stored, and Loom never ships a price table.** A USD ceiling is honest only where a provider reports cost inline; `max_tokens` is the proxy elsewhere.
5. **One `inferred` row per model-call attempt** counts toward `limits`, including usage-less, rejected and failed calls. A cap that skips calls stops no runaway loop.
6. **`cycle_id` is passed explicitly** to every write, never held as ambient instance state, so a reused backend cannot leak one cycle's id onto another's row.
7. **Payload policy gates content, never the record** (ADR 0007 §5).
8. **Transcripts are opt-in and atomic.** A failed transcript insert rolls its ledger row back, because a streaming reader never revisits a row it read.
9. **Archived, never deleted.** Rows leave the store only by over-cap archival, to a gzip file beside it, written and fsynced before the DELETE, so a crash leaves a row in both places, never in neither.

**Verify.** `tests/test_storage.py::test_audit_ledger_append_only_stage`,
`tests/test_storage.py::test_ledger_outcome_vocab_call_sites`,
`tests/test_executor.py::test_deny_lands_rejected_no_handler`,
`tests/test_executor.py::test_unknown_method_skips_decision`,
`tests/test_executor.py::test_human_decision_parks`,
`tests/test_storage.py::test_audit_row_stage_gen_ai_columns`,
`tests/test_host_declarations.py::test_run_cycle_records_provider_name`,
`tests/test_core_loop_limits.py::test_max_calls_stops_after_n`,
`tests/test_core_loop.py::test_two_run_cycles_no_cycle_id_leak`,
`tests/test_safety_release.py::test_approve_cycle_id_payloads_drop`,
`tests/test_executor.py::test_non_knobs_same_across_policies`,
`tests/test_contracts.py::test_transcripts_true_lean_illegal`,
`tests/test_core_loop.py::test_transcript_write_failure_no_row`,
`tests/test_core_loop.py::test_transcripts_off_no_text_in_store`,
`tests/test_storage.py::test_compact_breaker_archives_audit`.

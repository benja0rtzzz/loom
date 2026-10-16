# 0013 — The audit ledger

**Decision.** Every stage of every action and every model call is a row in one append-only ledger
per bundle, with OpenTelemetry-named usage columns and a closed outcome vocabulary.

1. **Append-only, recovered by latest stage.** A stage transition is a new row, never an UPDATE.
   Each row carries `checkpoint_stage` (`CheckpointStage`, `src/loom/audit/ledger.py`) and a
   `proposal_id` correlating every stage of one action, so crash recovery reads the latest stage per
   proposal and resumes from there. The stages loosely track `ApprovalStatus`
   (`src/loom/contracts/action.py`), whose `rejected` is `failed` with outcome `rejected`. The base
   columns are the DDL in `src/loom/audit/ledger.py`.
2. **A closed outcome vocabulary.** `rejected` is a policy denial and `invalid` failed validation,
   never reaching policy: distinct strings, so a consumer need not re-derive which, and equally
   terminal. `handler_error` is a handler exception, contained, never a Loom crash; `invalid_result`
   violates `Capability.returns`. A `human` decision parks: no `approved` row, but a second
   `validated` row with outcome `pending` carries the gate's reason, so the latest stage stays
   non-terminal and recoverable.
3. **OpenTelemetry `gen_ai.*` columns,** as literal quoted column names (the DDL in
   `src/loom/audit/ledger.py`): `gen_ai.provider.name` is every provider's own name, host included,
   never a model-field sentinel, and `gen_ai.client.operation.duration` is seconds around the
   provider attempt alone, not local validation. They are the queryable extraction of
   `token_usage`, which keeps the raw provider usage payload as the sufficient statistic; an
   external usage record maps onto them one to one.
4. **Dollar cost is never stored, and Loom never ships a price table.** A USD ceiling is honest only
   where a provider reports per-request cost inline; elsewhere `max_tokens` is the proxy.
   Enforcement and reporting stay split: a cost cap enforces on that inline number, while
   spend reporting is always derived afterwards from the captured usage.
5. **One `inferred` row per model-call attempt feeds the `limits` breaker.** It is written as the
   call returns, on the cycle clock, under its own `call-` id, terminal alone, with outcome
   `success`, `invalid` or `transport_error` and no `model_output` or `context_ref`. `max_calls`
   counts every one (usage-less, rejected and failed calls included: a cap that skips calls stops no
   runaway loop), and `max_tokens` sums their `gen_ai.usage.*`.
6. **`cycle_id` is passed explicitly** to every write a cycle makes, and on through a later approve
   or reject: an opaque correlator, not a payload, so `audit.payloads` never gates it; never ambient
   instance state, so a reused backend cannot leak one cycle's id onto another's row.
7. **Payload policy gates content, never the record.** `audit.payloads` gates only the
   proposal-stage `model_output` and `context_ref` columns; the stage trail and token-usage capture
   are never knobs (ADR 0007).
8. **Transcripts are opt-in and atomic.** `audit.transcripts` (default off, refused unless
   `payloads` keeps model text) stores each `inferred` row's exact prompt and answer in a companion
   table keyed by its ledger id, in the same transaction: a failed transcript insert rolls the
   ledger row back, because a streaming reader never revisits a row it read. Off, no prompt or
   answer text exists anywhere in the store.
9. **Archived, never deleted.** Ledger rows leave the store only by over-cap archival: under
   `on_full: compact`, when the observation sweep leaves the store at or over `max_bytes`, every row
   of each settled proposal or call (latest stage terminal, none inside `limits.window`) moves to a
   gzip JSONL file beside the store, fsynced and renamed into place before the DELETE, so a crash
   leaves a row in both places, never in neither.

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

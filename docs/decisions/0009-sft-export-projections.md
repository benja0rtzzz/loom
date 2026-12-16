# 0009 — SFT export: named projections over the audit ledger

**Decision.** Capture stays maximal (`payloads: full` by default), and an SFT dataset is an
export-time projection over the audit ledger, never a record-time filter, whose training unit is one
reasoning cycle: context, proposal, disposition and outcome, correlated by `proposal_id`.

1. **Projections are declared in the bundle** under `export:`, as measures are to the observation log (ADR 0004). Defining them at the export tool is refused (ADR 0008 §4). Capture is forward-only, so filtering belongs at read time.
2. **A closed mapping, not a language** (ADR 0007): `where`, a verbatim `row` mapping, and a closed `format` enum. No templating: a closed mapping loses nothing, and cosmetic reshaping is a consumer's job.
3. **Unexportable data is unreferenceable.** A `row` naming payload columns on a `lean` surface fails bundle validation; under `custom`, only `keep:` columns are referenceable.
4. **Every export row carries a core-owned provenance stamp.** It is a non-knob and cannot be configured off. Merge, dedup and owner identity belong to the consumer.

**Verify.** `tests/test_contracts.py::test_export_lean_forbids_payload_ref`,
`tests/test_contracts.py::test_export_custom_forbids_non_kept`,
`tests/test_contracts.py::test_export_format_typo_is_unspellable`,
`tests/test_export.py::test_rows_carry_six_stamp_keys`,
`tests/test_export.py::test_stamp_null_cycle_id`,
`tests/test_export.py::test_unknown_projection_before_open`,
`tests/test_export.py::test_null_payload_json_null`.

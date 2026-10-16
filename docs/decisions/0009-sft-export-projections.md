# 0009 — SFT export: named projections over the audit ledger

**Decision.** Capture stays maximal (`payloads: full` by default), and an SFT dataset is an
export-time projection over the audit ledger, never a record-time filter, whose training unit is one
reasoning cycle: context (`context_ref`), structured proposal (`model_output`), disposition
(`checkpoint_stage`, `validation_result`) and outcome.

1. **Projections are to the audit ledger what measures are to the observation log** (ADR 0004):
   named, declarative, declared in the bundle under `export:`, evaluated by core. The export tool
   takes a projection name. Defining projections at the export tool instead is refused: it would be
   an egress path invisible to the YAML security review (ADR 0008 §4). Forward-only data decides the
   capture side: what isn't recorded is lost for good, so filtering belongs at read time.
2. **Closed mapping, not a language** (ADR 0007). A projection is `where` (filters over the closed
   disposition vocabularies: `checkpoint_stage`, `outcome`, objective status), `row` (a verbatim
   column mapping) and `format` (a closed enum: `prompt_completion` JSONL first, grown additively
   when a real consumer defines the next). No templating:
   while every sufficient field exports verbatim, a closed mapping loses nothing, any shape a
   template could produce is derivable downstream, and cosmetic reshaping is a consumer's job
   (consumers are not Loom). A template language is an open surface no static review can bound; a
   composition need the enum cannot express is escalated, and the vocabulary grows additively, never
   opens.
3. **Unexportable data is unreferenceable.** A projection whose `row` references payload columns on
   a `payloads: lean` surface fails bundle validation; under `payloads: custom` (ADR 0007) the check
   refines to column level, and only columns in the surface's `keep:` list are referenceable.
   Crypto-shredded rows (ADR 0008) export as metadata with absent payloads: a runtime fact, not a
   config error.
4. **Every export row carries a core-owned provenance stamp:** bundle name and revision, cycle id
   and `proposal_id`, projection name, export timestamp: six keys. It is a non-knob and cannot be
   configured off. This is the whole cross-agent obligation: merge, dedup and owner identity belong
   to the consumer (the tenant boundary means no Loom instance sees two ledgers), and Loom stamps
   what only it knows at export time, because provenance is forward-only.

**Verify.** `tests/test_contracts.py::test_export_lean_forbids_payload_ref`,
`tests/test_contracts.py::test_export_custom_forbids_non_kept`,
`tests/test_contracts.py::test_export_format_typo_is_unspellable`,
`tests/test_export.py::test_rows_carry_six_stamp_keys`,
`tests/test_export.py::test_stamp_null_cycle_id`,
`tests/test_export.py::test_unknown_projection_before_open`,
`tests/test_export.py::test_null_payload_json_null`.

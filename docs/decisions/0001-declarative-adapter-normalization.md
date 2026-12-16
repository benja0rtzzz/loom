# 0001 — Declarative adapter normalization & the Envelope keystone

**Decision.** An adapter declares a `normalize` spec that one generic gate turns into Envelopes,
whose keystone (`id`, `timestamp`, `type`) deterministic code sets, never a model.

1. **An integration is a spec, never contributor Python in the pipeline.** The modes are in the schema.
2. **Capture generously, project at query time.** Ingest never filters lossily, and there is no `summary` field: a frozen summary drifts from `fields`.
3. **Each `fields` entry has one provenance:** `literal`, `path` or `extract`. The schema owns the detail.
4. **The keystone is never model-sourced.** Only `fields` may carry `extract`: a model-authored keystone silently corrupts dedup and every windowed measure. The gate owns identity, timestamp and type.
5. **Envelope mode is out of process.** The tap builds the keystone; the gate still owns `source` and `ingested_at`, and refuses any build-side spec field: a spec must not describe work that never runs.
6. **Persistence is apart from identity.** `ingest` says how a duplicate is stored, not how its key is computed.
7. **Streams.** An adapter has one `normalize`/`ingest` pair or named `streams`, never both or neither. A record naming an undeclared stream is skipped, never silently: the cycle result carries it (ADR 0005 keeps the count).
8. **Extraction is checked against its source text.** A failed check, or no model, holds the field, never the record: it is named in `Envelope.unextracted`.
9. **External taps are verified before adoption.** Registry gradings only shortlist; adoption takes our own conformance run and a health probe.

**Verify.** `tests/test_gate.py::test_natural_key_identity`,
`tests/test_gate.py::test_unresolvable_timestamp_imputed`,
`tests/test_gate.py::test_envelope_mode_overwrites_owned`,
`tests/test_contracts.py::test_envelope_mode_requires_a_catalog`,
`tests/test_contracts.py::test_normalize_mode_requirements`,
`tests/test_storage.py::test_on_conflict_ignore_keeps_first_seen`,
`tests/test_refusals.py::test_streams_and_normalize_refused`,
`tests/test_core_loop.py::test_consume_skips_undeclared_stream`,
`tests/test_core_loop.py::test_consume_extract_checks_source`.

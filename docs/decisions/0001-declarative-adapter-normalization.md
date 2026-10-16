# 0001 — Declarative adapter normalization & the Envelope keystone

**Decision.** An adapter declares a `normalize` spec that one generic gate turns into Envelopes,
whose keystone (`id`, `timestamp`, `type`) deterministic code sets, never a model.

1. **Modes.** `passthrough` dumps the record into `fields`; `declarative` gives each field its
   provenance; `custom` is a `handler` escape hatch; `envelope` validates an Envelope a tap built.
   An integration is a spec, never a contributor's Python running in the pipeline.
2. **Capture generously, project at query time.** Ingest never filters lossily: what matters for a
   goal is projected at the measure or context layer. There is no `summary` field: a frozen summary
   drifts from `fields`, so a transient source persists raw (whole, or a user-budgeted window)
   instead.
3. **Per-field provenance.** Each `fields` entry is exactly one of `literal`, `path` or `extract`.
   `fallback_extract` is a modifier of `path` alone (extract only when the path resolves to
   nothing), never a fourth provenance.
4. **The keystone is never model-sourced.** Only `fields` may carry `extract`: a model-authored
   keystone silently corrupts dedup and every windowed measure.
   - `id`: identity is `(source, id)`; `type` is not part of it. A declared natural key, else a
     content hash of the whole canonical payload, else, opt-in only, an `ephemeral` UUID. Random by
     default is refused: it double-counts under retry, replay and overlap.
   - `timestamp`: the source's event time, resolved to UTC at the gate, apart from the
     engine-stamped `ingested_at`. A declared source zone is a parse hint for naive times only.
     Unresolved, it takes `ingested_at` and sets `timestamp_imputed`.
   - `type`: the semantic kind (`bank_transaction`, not `email`), a declared-vocabulary label that
     measures compile against.
5. **Envelope-native sources.** A source-specific fold runs out of process in its own tap
   (`mode: envelope`), a subprocess-only package `src/loom` never imports. The tap builds the
   keystone under rule 4's identity rules. The gate still overwrites `source` and `ingested_at`
   (engine-owned), requires `id` and `timestamp`, passes the tap's `timestamp_imputed` through, and
   rejects a `type` outside the adapter's declared `catalog`, so this mode requires a non-empty
   catalog. Every build-side `NormalizeSpec` field is refused in this mode: a spec must not describe
   work that never runs.
6. **`ingest` is the persistence half.** `durability` and `on_conflict` sit apart from `identity`
   (how the key is computed). `update` (default) upserts; `ignore` keeps the first-seen row, for
   immutable records where a duplicate is noise.
7. **Streams.** An adapter declares one `normalize`/`ingest` pair or several named `streams`, never
   both and never neither. One fetch per cycle routes each record by stream name to its own recipe
   and stores it under source `<adapter>.<stream>`, its own identity space; `.` is refused in both
   names. A record naming an undeclared stream is skipped, never stored and never silent: the cycle
   result carries it, and the store keeps a count and the first-seen id per cycle (ADR 0005).
8. **Extraction is checked against its source text.** Extracted fields are filled after the gate by
   the bundle's own model from the text at `extractor.from`. A string must appear there verbatim
   (ignoring case and whitespace runs); a number must match after normalizing grouping, decimal mark
   and currency (`45,00` is 45, never 4500). A failed check, or no model, holds the field, never the
   record: it is stored without it and named in `Envelope.unextracted`.
9. **External taps are verified before adoption.** Registry gradings only shortlist; adoption takes
   our own conformance run, a health probe, and a reproduction of the tap's load-bearing claims. MCP
   has no resumable bookmark, so it fits a subscribe or small-poll source, never a large backfill.

**Verify.** `tests/test_gate.py::test_natural_key_identity`,
`tests/test_gate.py::test_unresolvable_timestamp_imputed`,
`tests/test_gate.py::test_envelope_mode_overwrites_owned`,
`tests/test_contracts.py::test_envelope_mode_requires_a_catalog`,
`tests/test_contracts.py::test_normalize_mode_requirements`,
`tests/test_storage.py::test_on_conflict_ignore_keeps_first_seen`,
`tests/test_refusals.py::test_streams_and_normalize_refused`,
`tests/test_core_loop.py::test_consume_skips_undeclared_stream`,
`tests/test_core_loop.py::test_consume_extract_checks_source`.

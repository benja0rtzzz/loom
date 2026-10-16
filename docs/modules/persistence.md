# Lane: persistence

**Goal:** every declared storage, audit, and memory knob is honored at
runtime — nothing in `storage`/`audit`/`memory` validates and does nothing
(the persistence half of ADR 0007 §7). Structured data stays queried, never dumped.

**Scope:** `src/loom/storage/`, `src/loom/audit/`, `src/loom/memory/`,
`src/loom/export/`, their tests.
**Restriction:** `storage/`, `audit/` and `memory/` are reviewed; `export/` is open.
**Done when:** each memory policy and retention knob the schema admits has a
runtime test proving it changes behavior.

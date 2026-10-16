# Lane: io — the input seam

**Goal:** every adapter transport and trigger the schema admits is
constructable — `mcp` and `stream`-triggered adapters stop being skipped with
a warning (DESIGN.md §3, adapter contract Singer-compatible).

**Scope:** `src/loom/adapters/`, `src/loom/signals/`, `src/loom/triggers/`,
their tests.
**Restriction:** open.
**Done when:** a bundle declaring each admitted transport runs one cycle, or
is refused at load with a reason — never skipped at runtime.

# Loom

A general-purpose, goal-directed reasoning framework. Deterministic tools and
connectors sense and act; a language model reasons over normalized data toward
a declared goal. **The model proposes; deterministic code disposes.** The core
is domain-neutral: behavior comes from configuration ("bundles"), never from
domain logic in the core.

`DESIGN.md` is the architecture reference (four seams: adapter contract, core
harness, bundles, agent API; the `Bundle` model is `src/loom/contracts/bundle.py`).
Decisions and why live in `docs/decisions/`: living ADRs, one per topic, updated
in place (see its README). This file stays lean and points; it never restates
what code, hooks or docs already own.

## Conventions
- Python + uv; asyncio + FastAPI; Pydantic for config; SQLite (+ sqlite-vec).
- Every action: validate → approve → execute against the bundle's capability
  registry (DESIGN.md §6). Nothing un-validated executes.
- Open protocols at every seam; no vendor lock-in.
- Reuse over rebuild: new machinery must say why nothing existing suffices.
- No second sources of truth: point at where truth lives, never restate it.
- Cite the ADR at the non-obvious constraint ("ADR 0004: ties break by
  insertion order"): one clause of why, then the pointer. Not on trivial code.
- Structured data is queried, not loaded wholesale: the audit log is a SQLite
  table, never a context dump.
- Persist sufficient statistics; don't foreclose future metrics.
- Loom is a tenant, not an admin: it touches only what it created.
- Process-isolated components and JSON messaging, so distribution is additive
  later, not a rewrite.

## Review & commit gate
- Work runs by `docs/protocols/module-routine.md` and ADR 0015: lane workers, one commit
  per unit on a goal branch, one PR per goal, rebase-merged at demo acceptance. A unit
  lands on its tests alone; code decides which earns one blind review or a plain question
  for the maintainer (the routine's Landing section).
- Agents never run `git commit`, `git push`, `gh pr create` or `gh pr merge` raw
  (hooks enforce it) and never write the tracker raw: only the governor writes
  GitHub, through the doors the routine names. Outside the routine: stage, draft,
  hand to the maintainer.
- `.githooks/commit-msg` enforces the message shape; read it.
- Bug-hunt norm: code contradicting ADR/contract text is a bug: fix it, add a
  regression test that fails without the fix, disclose it in the PR body. If the
  text's *meaning* is unclear, stop and ask.
- Tests land in the same commit as the code they cover; never bundle a refactor
  with a feature.

## Discriminators — questions that decide
- Meaning or mechanism? Meaning → stop and ask. Mechanism → decide and go.
- Pattern-covered or genuinely open? A ratified pattern decides it → decide
  inline and cite the pattern. Novel trade-off or cross-cutting → ask.
- Boundary or interior? Tolerate at trust boundaries; fail loudly inside.
- Second call site yet? No → no helper.
- Core or bundle? Another domain would need it different → bundle.
- Verified or asserted? "Safe/covered/unaffected" is not a finding until probed.
- Mechanism or instruction? Same instruction written twice → hook, test or type.
- ADR or issue? A trade-off argued once that future code must respect → ADR.
  Everything else → a checklist line on the goal issue.

## Commands
- Sync deps: `uv sync`. Wire hooks once per clone: `bash scripts/setup-hooks.sh`.
- Tests: `uv run --offline pytest -q <files>`, the files that cover your change; the landing
  runs the suite once (`module-routine.md`, The unit flow). `--offline` always: plain `uv run` stalls
  ~5 min on network resolution and looks exactly like a hang. Two groups, each
  under its own CPU budget (`tests/budget.py`), split by the `tooling` marker: a
  landing runs `-m "not tooling and not real_inference"`, and of `-m "tooling and not
  real_inference"` the files `scripts/tooling_map.py` maps to what changed; goal end runs it whole.
- Describe an example bundle: `uv run --offline python -m loom.config
  tests/bundles/bundle.fleet.yaml` (examples in `tests/bundles/*.yaml`).
- Turn one cycle, on demand (DESIGN.md §5): `uv run --offline python -m loom.core
  <bundle.yaml>`; see `src/loom/core/loop.py` (`run_cycle`).
- Serve the agent API (DESIGN.md §12): `uv run --offline python -m loom.api
  <bundle.yaml>`, plus `--viewer clients/viewer` for the live page; see
  `src/loom/api/app.py` (`create_app`).
- Work items: `gh issue list`.

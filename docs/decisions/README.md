# Architecture Decision Records (ADRs)

One small file **per topic**, updated in place. **Pointers, not snapshots. Guidance,
not a logbook.**

An ADR is a *living guide* to a decision area, not a dated entry. When a decision on
a topic an existing ADR already covers evolves, **update that ADR to reflect the
current truth** — do not add a new file that refines or supersedes it. Accumulating
"0005 refines 0001" entries recreates the single-growing-log we're avoiding and
splits the truth across files. Only create a new ADR for a genuinely new topic.

Each ADR records the *decision* and the *why*, and **points to where the truth
lives** (code, schema, a `DESIGN.md` section). It must not duplicate ground truth
that will drift — restating a schema or code here just creates a second source
that goes stale. A good ADR prompts the reader (human or model) to *go verify
against the source*, rather than trusting a copy frozen in prose.

Each ADR stays within the word budget of kind `adr` in `kinds.toml` (ADR 0014), in three parts:

- **Decision** — one sentence: what we chose.
- **Numbered rules** — what future code must respect, each with its why in a
  clause; numbered so a citation can name one. No history, no issue numbers, no backlog.
- **Verify** — the tests that enforce the rules, as pytest node ids.

An ADR changes only for a stated reason: a commit that stages this directory
carries an `ADR:` line naming the ADRs and rules it changes and why
(`.githooks/commit-msg` holds the grammar).

# Architecture Decision Records (ADRs)

One small file **per topic**, updated in place. **Pointers, not snapshots. Guidance,
not a logbook.**

An ADR is a *living guide* to a decision area, not a dated entry. When a decision
evolves, **update the ADR that covers it** — never add a file that refines or
supersedes another, which splits the truth across files. A new ADR needs a new topic.
A topic is a principle or an action, never a product: an ADR names no tool or vendor as
its subject; the code that applies it cites the ADR, and that is how the two meet.

Each ADR records the *decision* and the *why*, and **points to where the truth
lives** (code, schema, a `DESIGN.md` section). It never restates a schema or code,
which would be a second source that goes stale: a good ADR sends the reader to
*verify against the source*.

Each ADR stays within the word budget of kind `adr` in `kinds.toml` (ADR 0014), in three parts:

- **Decision** — one sentence: what we chose.
- **Numbered rules** — what future code must respect, each with its why in a
  clause; numbered so a citation can name one. No history, no issue numbers, no backlog.
- **Verify** — the tests that enforce the rules, as pytest node ids.

An ADR changes only for a stated reason: a commit that stages this directory
carries an `ADR:` line naming the ADRs and rules it changes and why
(`.githooks/commit-msg` holds the grammar).

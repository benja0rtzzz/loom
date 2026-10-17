# Module lanes

One goal file per lane; the routine running them is
`docs/protocols/module-routine.md`. A lane file holds what the lane is FOR
(goal, scope, restriction). Work state lives on the tracker (a goal issue's
checklist, PRs), never here.

## Milestones

A milestone is a theme with as many goals as it needs; its description on GitHub holds the
theme's text, and this is only the index, open and done. One line each: its name,
its state, its goal issues as `#N (open)` or `#N (done)`. The open caps are the routine's (Goals and units).

- **Loom builds Loom** — open — none filed yet
- **Release, Loom for a few people** — open — none filed yet

## Lanes

| Lane | Scope |
|---|---|
| [schema](schema.md) | `src/loom/contracts/`, `src/loom/config/` |
| [safety](safety.md) | `src/loom/safety/`, `src/loom/secrets/` |
| [persistence](persistence.md) | `src/loom/storage/`, `audit/`, `memory/`, `export/` |
| [harness](harness.md) | `src/loom/core/`, `harness/`, `inference/`, `tools/`, `util/` |
| [io](io.md) | `src/loom/adapters/`, `signals/`, `triggers/` |
| [api](api.md) | `src/loom/api/` |
| [connectors](connectors.md) | `connectors/` |

A lane file states its restriction, from the class of each path in `scripts/danger.py`'s `CLASSES`;
what a unit needs, a review or a question for the maintainer, is the routine's Landing section.

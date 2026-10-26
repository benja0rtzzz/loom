# Module lanes

One goal file per lane, run by `docs/protocols/module-routine.md`: what the lane is FOR
(goal, scope, restriction). Work state lives on the tracker, never here.

## Milestones

A milestone's description on GitHub holds its theme; this is only the index. One line each:
name, state, goal issues as `#N (open)` or `#N (done)`. The open caps are the routine's (Goals and units).

- **Loom builds Loom** — open — #2 (done), #4 (done), #6 (done)
- **Release, Loom for a few people** — open — #1 (done), #9 (done)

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
| [gates](gates.md) | how we work: `scripts/danger.py`'s class table |

What a unit needs, review or question, is step 4 of "The unit flow" in the routine.

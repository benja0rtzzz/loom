# Loom

A general-purpose, goal-directed reasoning framework. Deterministic tools and
connectors sense and act; a language model reasons over normalized data toward
a declared goal. **The model proposes; deterministic code disposes.**

To run it, start with the [instructions](docs/instructions/README.md): the
security model, and deploying your own bundle. A walkthrough where you watch
a real agent run is the current goal ([milestones](docs/modules/README.md): themes live in descriptions).

## The idea

Most of the work an agent does does not need a model: fetching data,
normalizing it, computing whether a goal is met, checking whether an action
is allowed, recording what happened. Loom does all of that in plain code and
calls the model only for the judgment in the middle, and only when a goal is
off target.

- **The model never executes anything.** Its output is a proposal:
  a method, its parameters, and a rationale. Deterministic code validates the
  proposal against the capabilities the configuration declares, applies an
  approval policy, and only then runs it. A proposal that needs a human is
  parked until someone approves it.
- **The core is domain-neutral.** Everything that makes an agent about spending,
  a server fleet, or an inbox lives in a *bundle*: a YAML file that names the
  goal, the data sources, the measures, and the capabilities. The same engine
  runs every bundle; there is no domain logic in the core.
- **It is headless.** An agent is exposed through a JSON API over HTTP and
  WebSocket. Dashboards and apps are clients of that API, not part of Loom.
  An app can also embed Loom and call it directly, which is how Loom runs on
  an iPhone ([below](#loom-and-loom-on-iphone)).
- **Everything is recorded.** Observations, objective status, and every
  proposal with its outcome are stored in SQLite, and the audit ledger is
  append-only.

## How it works

Loom has four seams, each with an open protocol behind it
([DESIGN.md §2](DESIGN.md#2-core-architecture--four-standardized-seams)):

| Seam | Role | Today |
|---|---|---|
| Adapters | input | Built-in adapters and Singer-compatible taps (newline-delimited JSON over stdio) feed an observation log; normalization is declared in the bundle, not coded per source ([ADR 0001](docs/decisions/0001-declarative-adapter-normalization.md)). |
| Core harness | reasoning | One cycle per heartbeat: consume, refresh measures (SQL aggregates, [ADR 0004](docs/decisions/0004-measures-as-declarative-aggregates.md)), evaluate the goal, and only when it is off target ask the model for a structured proposal, which is always validated against a schema. |
| Bundles | configuration | A Pydantic model, [`src/loom/contracts/bundle.py`](src/loom/contracts/bundle.py), is the whole configuration surface, validated at load. Unknown fields are rejected, and parts the schema can describe but Loom does not run yet, such as MCP adapters, are refused with a reason. Field reference: [docs/schema.md](docs/schema.md). |
| Agent API | output | HTTP reads (health, status, observations, signals, reports), a WebSocket tail of stored changes, and the approve/reject endpoints for parked proposals. |

Between the harness and execution sits the safety pipeline
([DESIGN.md §6](DESIGN.md#6-safety-pipeline--propose--validate--approve--execute)):
structural validation, then semantic validation against the bundle's
capability registry, then a policy gate that resolves each capability to
`auto`, `parent`, `human`, or `deny`. Conditional rules are written in CEL
([ADR 0003](docs/decisions/0003-cel-policy-conditions.md)).

Loom does not schedule itself or install anything. A cycle runs when
something calls it; on macOS that is `launchd`, from a plist Loom renders
from the bundle's heartbeat interval and you install by hand.

## Loom and Loom on iPhone

Loom is one Python package that runs in two places: on a Mac or a server, and
embedded in an iPhone app, which is not a fork but the same package with fewer
parts available. On the phone there is no agent API server, no MLX, no `codex`
or `claude` CLI and no Singer tap (iOS allows no such process), CEL `matches()`
is refused until the app includes an iOS build of RE2, and representation stats
need an embedder the app supplies.

One rule holds the two together
([ADR 0012](docs/decisions/0012-embedding-hosts.md)): a bundle gives the same
answer on both, or the phone refuses it at load with a reason. Nothing behaves
differently in silence, and nothing added for the phone changes Loom on a Mac.

The apps that embed Loom live in their own repositories and are clients, not
part of Loom. The first is Oka, a finance app whose agent runs on Apple
Foundation Models. What comes next is in the [milestones](docs/modules/README.md).

## Technologies

- **Python** 3.11+, managed with **uv**; **Pydantic** for the bundle schema and
  the contracts at each seam; **asyncio** and **FastAPI** (served by uvicorn)
  for the agent API.
- **SQLite** for the observation log, objective status, and the audit ledger
  ([ADR 0005](docs/decisions/0005-persistence-and-audit-ledger.md),
  [ADR 0013](docs/decisions/0013-audit-ledger.md)).
- **OpenAI-compatible inference** over HTTP, **MLX** in process on Apple
  Silicon, and the `codex` and `claude` CLIs as subprocess transports.
- **CEL** for policy conditions, **Singer**-compatible adapters run as
  subprocesses, optional **sentence-transformers** for the embedding statistics
  ([ADR 0006](docs/decisions/0006-stats-substrate.md)), and **launchd** for the
  heartbeat and the API.

## Where to read next

- [DESIGN.md](DESIGN.md): the architecture reference.
- [docs/decisions/](docs/decisions/README.md): the ADRs, one per topic, with
  the reasoning behind each decision.

## License

Apache-2.0 — see [LICENSE](LICENSE).

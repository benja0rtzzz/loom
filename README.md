# Loom

A general-purpose, goal-directed reasoning framework. Deterministic tools and
connectors sense and act; a language model reasons over normalized data toward
a declared goal. **The model proposes; deterministic code disposes.**

Start with the [instructions](docs/instructions/README.md): the security model,
and deploying a bundle. A bundle with no goal can also serve
[chat agents](#chat-agents). Themes: the [milestones](docs/modules/README.md).

## The idea

Most agent work needs no model: fetching, normalizing, checking goals and
permissions, recording. Loom does that in plain code and asks the model only
for judgment, when a goal is off target.

- **The model never executes anything.** Its output is a proposal. Deterministic
  code validates it against the declared capabilities, applies an approval
  policy, and only then runs it. One that needs a human waits for approval.
- **The core is domain-neutral.** A *bundle*, a YAML file, names the goal, the
  data sources, the measures, and the capabilities. The same engine runs every
  bundle; the core has no domain logic.
- **It is headless.** An agent is a JSON API; apps are its clients, and one can
  embed Loom ([below](#loom-and-loom-on-iphone)).
- **Everything is recorded** in SQLite, and the audit ledger is append-only.

## How it works

Loom has four seams, each with an open protocol behind it
([DESIGN.md §2](DESIGN.md#2-core-architecture--four-standardized-seams)):

| Seam | Role | Today |
|---|---|---|
| Adapters | input | Built-in and Singer-compatible taps feed an observation log; normalization is declared in the bundle ([ADR 0001](docs/decisions/0001-declarative-adapter-normalization.md)). |
| Core harness | reasoning | One cycle per heartbeat: refresh measures ([ADR 0004](docs/decisions/0004-measures-as-declarative-aggregates.md)), evaluate the goal, and when it is off target ask the model for a schema-validated proposal. |
| Bundles | configuration | A Pydantic model, [`src/loom/contracts/bundle.py`](src/loom/contracts/bundle.py), validated at load; unknown fields are rejected. Reference: [docs/schema.md](docs/schema.md). |
| Agent API | output | HTTP reads, a WebSocket tail, approve/reject, and [chat](#chat-agents). All but health and the viewer need a bearer token. |

Between the harness and execution sits the safety pipeline
([DESIGN.md §6](DESIGN.md#6-safety-pipeline--propose--validate--approve--execute)):
validation, then a policy gate that resolves each capability to `auto`,
`parent`, `human`, or `deny`, then execution.

Loom schedules nothing itself. A cycle runs when something calls it; on macOS,
`launchd` does, from a plist Loom renders from the heartbeat interval.

## Chat agents

A bundle with no `goal` has no heartbeat to reason on. Conversations drive
its agent ([`core/chat.py`](src/loom/core/chat.py),
[`api/chat.py`](src/loom/api/chat.py)): `POST /conversations` opens one,
`POST /conversations/{id}/turns` answers a customer message, and
`GET /conversations/{id}/turns` reads the turns back.

One agent serves many conversations over shared data. Each keeps its own
history; the store, measures and capabilities are shared. Turns on different
conversations run at once, and a second turn on a busy conversation gets a
`409`. A first turn runs a cycle for fresh data; a turn can ask for another,
a refresh, which fetches fresh data too.

Every action a turn proposes passes the cycle's pipeline: validate, gate,
execute. The reply is written after the actions run, from their recorded
outcomes, and the turn returns each outcome too. Those outcomes are the record
an app must trust; the reply is still model-written text. An action that needs
a person is held, and its later release lands in the conversation as an event
the agent reads.

Each caller holds its own bearer token, so each messaging app or web page is
its own actor at the gate. The security model says how tokens are
issued and what they guard.

A dentist's, a barbershop's, or a parking lot's bot is a different bundle on
the same core. No code in Loom changes.

Future work: a token names the calling app, not the customer, so the gate
cannot yet tell customers apart. Identifying the customer per turn is next.

## Loom and Loom on iPhone

Loom runs on a Mac or a server, and inside an iPhone app: the same package with
fewer parts. The phone has no agent API server, MLX, `codex` or `claude` CLI, or
Singer tap, since iOS allows no such process. CEL `matches()` waits for an iOS
build of RE2, and representation stats need an embedder the app supplies.

One rule holds the two together
([ADR 0012](docs/decisions/0012-embedding-hosts.md)): a bundle gives the same
answer on both, or the phone refuses it at load with a reason. Nothing behaves
differently in silence, and phone changes leave Loom on a Mac unchanged.

Embedding apps live in their own repositories, as clients. The first is an iOS
finance app whose agent runs on Apple Foundation Models.

## Technologies

- **Python** 3.11+ and **uv**; **Pydantic** for the schema and seam contracts;
  **asyncio** and **FastAPI** (uvicorn).
- **SQLite** for observations, objective status, and the audit ledger
  ([ADR 0005](docs/decisions/0005-persistence-and-audit-ledger.md),
  [ADR 0013](docs/decisions/0013-audit-ledger.md)).
- **OpenAI-compatible** HTTP inference, **MLX** in process on Apple Silicon,
  and the `codex` and `claude` CLIs as subprocesses.
- **CEL** for policy conditions ([ADR 0003](docs/decisions/0003-cel-policy-conditions.md)),
  **Singer** adapters as subprocesses, optional **sentence-transformers**
  ([ADR 0006](docs/decisions/0006-stats-substrate.md)), and **launchd**.

## Where to read next

- [DESIGN.md](DESIGN.md): the architecture reference.
- [docs/decisions/](docs/decisions/README.md): the ADRs, one per topic, with
  their reasoning.

## License

Apache-2.0 — see [LICENSE](LICENSE).

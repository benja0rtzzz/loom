# Loom — Design & Decision Record

This is the on-demand architecture reference. It is read when needed, not loaded
every session. Keep `CLAUDE.md` lean and pointing here.

Loom is described as a **general-purpose machine**. Domain references in this doc
(if any) are illustrative instances only — never the definition of what Loom is.
Behavior is defined entirely by configuration ("bundles"), not by domain logic in
the core.

---

## 1. What Loom is

A goal-directed reasoning framework.

- Deterministic tools and connectors **sense and act**.
- A language model (small or large) **reasons** over normalized data toward a
  declared goal.
- **The model proposes; deterministic code disposes.** The model never has a wire
  to execution.

The orchestration is deliberately thin: it moves bytes; the model does the
correlation, prioritization, and judgment. Code may assist where it earns its
place, but the reasoning is the model's job.

Loom is domain-neutral. A "bundle" (configuration) turns the same engine into a
domain-specialized agent.

Security posture: ADR 0008 §5.

---

## 2. Core architecture — four standardized seams

1. **Adapter contract** — input seam (get data in, normalized).
2. **Core harness** — goal + reasoning seam.
3. **Bundles** — configuration seam (what makes an agent an agent).
4. **Agent API contract** — output seam (headless service; UIs are clients).

Standardize these four and everything else is pluggable. Stay
implementation-independent at every seam: open protocols, not vendor codebases.

---

## 3. Adapters (input seam)

- **Protocol, not codebase.** Singer-compatible spec (newline-delimited JSON over
  stdio). Language-agnostic; adapters may be written in any language. A spec
  cannot be relicensed out from under the project.
- **Transport vs. semantic-parser split.** Transport = *how* data is fetched
  (IMAP, webhook, API poll, log tail). Parser = *what* it means (raw → envelope).
  Composable: one transport, many parsers.
- **Extractor cascade — for unstructured *text* sources only.** Structured sources
  map straight to the envelope and skip this entirely.
  - Default to a **small trained extractor (NER/token classifier)**; regex is
    omitted by choice (avoids per-source rule maintenance; latency is irrelevant
    at low event volume).
  - **SLM fallback** (grammar-constrained) for unrecognized formats.
  - **Cold start:** run SLM-only first (`ExtractorConfig`, `src/loom/contracts/adapter.py`).
- **Each adapter declares** (part of the contract): config schema, auth type,
  trigger mode, and the output envelope it emits.
- **Lifecycle methods:** `discover()`, `healthcheck()`, `fetch()`/`stream()`.

### Normalization (declarative, not code-per-adapter)
Adapters normalize raw records into Envelopes via a declarative spec, not
per-adapter Python. Modes, field provenance, and the keystone-determinism rule
are ADR 0001's — see
`docs/decisions/0001-declarative-adapter-normalization.md` for the full contract.

### Triggers (per adapter, declared in config; orchestrator just follows)
- **poll** — pull on a schedule.
- **push** — an app hands records to one shared write naming the source.
- **stream** — long-lived listener / tail (live output).

A bundle inherits the union of its adapters' triggers.

### Authentication
- Auth **method is declared per adapter**; the framework provides handlers for the
  common types: OAuth2 (with interactive consent + token refresh), API token,
  basic (user/pass).
- **Secrets storage is separate from auth method.** Resolved credentials live
  behind the `secret_ref` resolver seam, never inlined; v0 backend, permission
  posture, and why "encrypted at rest" isn't v0's real story are ADR 0008's
  (`src/loom/secrets/`).

---

## 4. The envelope (normalized observation)

Standardize the **structure, not the content**. An adapter turns anything into:

```
id, source, type, timestamp, ingested_at, fields, tags, raw_ref
```

- The **keystone** (`id`/`timestamp`/`type`) construction, determinism, and
  dedup-key rules are ADR 0001's.
- No `summary` field — decision and why owned by ADR 0001.
- `fields` is domain-specific; the shape is uniform across all sources.
- **Raw payloads stay at the source** (`raw_ref` is a pointer) for durable
  sources; transient sources persist raw locally. Loom persists only the
  distilled layer plus what would otherwise be lost.

---

## 5. Core harness (reasoning seam)

- **Inference-provider abstraction.** Target an **OpenAI-compatible interface** as
  the lingua franca. Local (Ollama / vLLM / llama.cpp) and cloud
  (Anthropic / OpenAI / …) are swappable by config — no vendor lock-in on models.
- **Structured-output capability, mapped per provider:**
  - Local → grammar-constrained decoding (XGrammar / GBNF).
  - Cloud → that provider's native structured-output / tool-calling. The real
    axis here is **who controls the grammar**, not "grammar vs. not" — e.g.
    OpenAI's `native` mode is grammar-based under the hood too; only the
    controlling party differs.
  - **Universal fallback** (provider supports neither) → prompt → parse →
    validate against schema → retry with the validation error.
  - **Validation is mandatory regardless of generation method.** Constrained
    decoding only *reduces retries*; it never replaces validation.

### The agent loop (run model)
"When does an agent run?": on its **heartbeat**, `goal.evaluate_every`. A goal-less agent has no heartbeat unless it declares `schedule`, whose timer runs a cycle that pulls and notifies, never the model; otherwise it runs only when driven: by a chat turn or on demand.
Adapters *sense* in the background (their own triggers feed the observation log);
the heartbeat is when the agent *thinks*. One iteration is **consume → evaluate →
(maybe) propose**:

1. Refresh measures (SQL aggregates over the observation log → the `m.<name>` scalars).
2. Evaluate the goal (CEL objectives) → an `ObjectiveStatus` (`pass | fail | no_data`).
3. **On-target** → record status, sleep. **Off-target** → the model reasons and
   proposes action(s) through the safety pipeline (§6).

Structured, never free text. Each cycle the model emits **one object**,
`{ proposals, output }`: `proposals` are capability invocations that travel the safety
pipeline (§6); `output` conforms to the bundle's **`output_schema`** — the analytical
result the agent *concludes* (what it *says*, never what it *does*). `output_schema` is
mandatorily validated: a built-in `recommendation`/`rationale` (present in every bundle,
so the agent's reasoning is always a first-class field) plus optional user-declared typed
fields over a closed type vocabulary (so emissions validate and `out.<field>` projections
typo-check). An invalid emission is re-asked up to `max_retries`, then the cycle is parked
`errored` (last-good state untouched) — never coerced. Declared fields are also the domain
surface the observability stats sample over. A **status** record is written every cycle;
all of it — status, proposals, output — is appended to the ledger and read via the API
(§12). The overlay on the heartbeat is
**on-demand** (a consumer invokes "run now"). An agent's
behavior is fully bounded by run model + goal + capability registry; it cannot
spontaneously become something else (e.g. a chat) — that would be a *consumer*
driving it on-demand.

**Goal lifecycle — invariant vs. achievement (parking).** An objective's *intent* is
declared, never inferred (`spend <= 2000` and `debt <= 0` are identical in form; only the
author knows which is "maintain" vs "reach"). Default is **invariant** — maintained
forever, drives the agent perpetually, never suggested for pruning; the common case is the
bare-string shorthand, so this costs the author nothing. A `terminal` objective is a
reach-once achievement; once **stably met** (held over a short window, not a single cycle,
so a blip can't park it) it resolves to `met` and is **retired from the active reasoning
context** — kept in config and still reported, but no longer fed to the model, so a done
goal cannot confuse it. A `terminal` objective may carry a `deadline` (a `Duration`
*relative to activation*): the engine pins a stable absolute UTC deadline the first time it
sees the objective — keyed by its `condition`, so an unrelated re-revision cannot reset the
clock — and past it unmet the objective resolves to `expired` (a *reported failure*, not a
silent retire). An agent enters the terminal **`served`** state (parked, zero-cost, still
visible on the API) only when nothing `active` remains — every objective terminal-and-
resolved; any invariant keeps it running. Parking is reversible: a new/edited goal is a
config-revision that re-arms it. Retirement and prune-suggestions are *reads* (advisory
status), never off-ledger mutation — acting on them is a revision or a gated capability.

---

## 6. Safety pipeline — propose → validate → approve → execute

The model emits `{ method, params, rationale }` (schema-constrained). Then,
deterministically:

1. **Structural validation** — schema-valid?
2. **Semantic validation** — is `method` in this bundle's capability registry? are
   `params` typed / within bounds / referentially sound (does the target exist)?
3. **Policy gate** — the capability's declared `approval` floor plus its
   optional `condition` → `auto | parent | human | deny`. `risk` has no runtime
   reader: it is a load-time classification whose one effect is that
   `dangerous` refuses `auto`/`parent` approval (`contracts/bundle.py`). Plus
   sensitivity guardrails (e.g. `location`/`Locality`, enforced on inference +
   storage). Conditional, cross-field rules (a capability's `condition`) are
   CEL — grammar choice, activation context, and actor sourcing are ADR 0003's.

The **executor runs only validated + approved actions.** The capability registry
is a set of **typed functions with risk tiers, declared per bundle** — the model
can only *propose* registered methods; it never reaches a function directly.

A handler is called with the proposal's `params`, and a capability that declares
`workspace: true` also with `workspace=<Path>`, a Loom-made folder. The
decision and its why are ADR 0008 §1; the truth is `src/loom/contracts/bundle.py`
(`Capability.workspace`, the name check), `src/loom/storage/workspace.py` (the folder) and
`src/loom/safety/executor.py` (delivery), pinned by `tests/test_workspace.py`.

On any failure: structured error back to the model (bounded retries) or escalate
to a human. A proposal whose `params` fail the method's `params_schema` is
re-asked inside the emission loop (§5), within `output_schema.max_retries`, each
retry a ledgered call; the gate re-runs the same check
(`src/loom/inference/params.py`), so the two cannot disagree. **Nothing
un-validated executes.** Consequence: a model that is bad at
tool-calling produces *cost* (retries), not *risk* (wrong execution).

Out of scope for the pipeline itself: rate-limiting (`src/loom/safety/limits.py`
sits beside it, §9), notification delivery, the model-retry loop (the core
loop's), and resuming a parked `human` proposal (the Agent API's).

---

## 7. State & memory

- **Store:** SQLite (stdlib `sqlite3`), one file per bundle, behind a swappable
  `StorageBackend` interface (`src/loom/storage/backend.py`, ADR 0005 §1).
  `sqlite-vec` is added only where a vector index is actually needed; it's still
  pre-1.0 (breaking-change risk).
  The tables, their retention classes and the store's migration are ADR 0005's, the
  audit ledger's is ADR 0013's (`src/loom/storage/sqlite_backend.py`,
  `src/loom/audit/ledger.py`).
- **What to save:** the distilled, decision-relevant, **non-reconstructable**
  layer — normalized observations (tiered), derived baselines/state, decisions +
  outcomes (audit), dedup markers. Not raw bulk (reconstructable via `raw_ref`).
- **Retention = fixed-size, downsample-old-data** (the RRDtool / TSDB tiered pattern,
  `StorageConfig.retention`), so a **standing/invariant goal runs indefinitely under a
  fixed cap**. What a rollup must preserve per measure (the sufficient-statistic shape)
  is ADR 0004's; the generated/indexed observation columns and which tables are
  compactable vs. append-only are ADR 0005's, the `max_bytes`/`on_full` archival of
  ledger rows ADR 0013's.
  Field sets live in `src/loom/contracts/bundle.py`, not restated here.
- **Memory is a pluggable policy, selected per bundle.** Two halves: *write* (what
  to persist) and *read* (how to assemble context each run). The config is a
  **discriminated union** keyed on `policy` — each policy is its own model carrying
  *only* its valid knobs (`extra="forbid"`), so an invalid option is unrepresentable
  rather than a runtime check; there is no loose `options` bag. The policies and their
  field sets are `MemoryPolicyConfig` (`src/loom/contracts/bundle.py`); `tiered` (default) is a
  hot window of recent observations plus a cold tier of rolled-up statistics, with no warm
  tier. A policy Loom does not run is refused at load (ADR 0007 §7).
  Whether a vector index is required is *read off the policy* (retrieval, or tiered
  with an embedded cold tier), not a separate `rag` flag.
- **Context assembly per run** (the *read* half): the assembler is a single swappable
  component, bounded by `token_budget` (shared across policies — the context read
  lever, distinct from the storage byte cap).

---

## 8. Audit log & evaluation (the scoreboard)

Built from day one so changes can be judged, not guessed.

- **Audit log = a structured, append-only SQLite table**, not a document —
  reached **on-demand via query** (SQL / a small CLI), aggregates or filtered
  rows, never dumped wholesale into a context window. The column set (base
  columns, the crash-recoverable `checkpoint_stage`, and the OpenTelemetry
  `gen_ai.*` telemetry columns) is ADR 0013's.
- **SFT export = an export-time projection over this table** — named,
  closed-vocabulary projections declared in the bundle; capture stays maximal;
  every export row carries a core-owned provenance stamp. ADR 0009.
- **Eval = golden cases as fixtures**, run programmatically to produce a score.
  Not prose.
- **Three knowledge mechanisms — do not conflate them** (this is what prevents the
  "giant markdown decision log" anti-pattern):
  - structured runtime data → **query** (SQL);
  - semantic observation recall → **vector store**;
  - human / architecture decisions → **ADR files** in `docs/decisions/`, read
    selectively.

---

## 9. Cost safety (`Limits`)

- A configurable **circuit breaker** only — `max_tokens` / `max_calls` per rolling
  `window`, per bundle — to stop runaway loops (retry storms, misconfigured polls).
  Counts reset each window, so a tripped agent resumes rather than halting forever.
- **No `max_cost`** — decision, why (no Loom-shipped price table) and the
  enforcement-vs-reporting split are ADR 0013's.

---

## 10. Concurrency & scaling

- **Foundation:** `asyncio` for IO-bound orchestration; **FastAPI** for the agent
  JSON / WebSocket API; **AnyIO** optional for structured-concurrency ergonomics.
- **Subprocesses** for adapters (Singer stdio) and ML/SLM workers (behind the
  OpenAI-compatible interface).
- **Distribution without a rewrite:** components are process-isolated with
  JSON-serializable messaging, so scaling is additive, not a reimplementation.

---

## 11. Configuration

- Bundles are config. A dedicated **config module loads + validates** them
  (**Pydantic** / `pydantic-settings`); schema **versioning** and migration
  policy are ADR 0002's.
- A **bundle** ties together goal, measures, behavior, adapters, memory,
  storage, capabilities, inference, limits, output schema, notifications, and
  observability — the authoritative field set is the `Bundle` model itself
  (`src/loom/contracts/bundle.py`), not restated here. There is no `outputs`/
  `OutputChannel` field — reads are a query (§12).

The core prompt references the goal spec; swapping bundles swaps behavior without
touching the engine.

---

## 12. Agent API (output seam)

- Each agent is a **headless service** exposing a uniform JSON API (HTTP +
  WebSocket for streaming). The surface is `uniform + agent-specific`:
  - **Uniform, by construction** (identical on every agent): health/liveness,
    goal **status** (the `ObjectiveStatus` half of the spec/status split),
    activity (recent cycles/actions from the ledger), lifecycle. This is not a
    bundle field — you don't configure it, it exists. It's the contract a **hub**
    consumes across all agents.
  - **Agent-specific, from the bundle** (no core changes): the declared
    **capabilities** become invocable methods (on-demand invocation still goes
    through validate→approve→execute — a consumer never bypasses the gate), and
    **measures** + log queries are the agent-specific reads. A capability's
    result-payload shape (typed on top of the uniform outcome-event envelope)
    is its own `Capability.returns` JSON Schema (`src/loom/contracts/bundle.py`).
- **Status is stored, single-source.** `/status` (lifecycle + per-objective status +
  liveness: `last_signal_at`/`last_cycle_at`/`idle`) and `/info` (agent meta: name,
  revision, uptime, adapters) read the *same* runtime state the loop last wrote — the
  agent and the API can never disagree about whether a goal is met. A "live" recompute is
  the guarded exception: an opt-in refresh re-runs **one cycle with no new inputs**
  (idempotent), never an independent second evaluation.
- **Reads are queries, not fixed shapes.** Observations and reports (measure values) are
  reached through a **query** — the consumer asks for exactly the fields it wants and gets
  only those (a GraphQL-shaped read layer). Which fields an app shows is the *app's* choice,
  so there is no declared output-view config; the projection lives with the consumer.
- **Writes are one generic POST, not GraphQL mutations.** A single endpoint dispatches on
  a discriminator in the body: ingest is `POST /observations`, whose records name their
  source and pass that source's recipe (ADR 0001); actions are `method` + `params` keyed
  on the per-bundle capability registry (the registry is its schema). This is JSON-RPC's
  shape, and MCP is JSON-RPC 2.0 — the same shape Loom already speaks on the *input* seam
  (`AdapterConfig.transport: mcp`) — so the write surface is already right if Loom is ever
  an MCP server. GraphQL mutations were rejected for a structural reason, not taste: a
  GraphQL schema is static and introspected, while the capability registry is per-bundle
  config that changes with every revision — generating a mutation schema per bundle (or
  collapsing to one generic `propose(method, params)`) is a plain POST in a costume. Field
  selection, GraphQL's actual value, buys nothing on a write: you send params, you don't
  select them.
- **Notifications are persisted, then delivered by the engine — core ships protocols,
  never vendors** (ADR 0010). A `notifications` rule fires on a deterministic CEL `when`
  the *engine* evaluates — the model never decides to send, and influences it only via
  *validated* output fields the condition reads (e.g. `out.severity`). A fired rule appends a
  **delivery-agnostic** `notification` object — `{rule, severity, text, ts, context}` — to the
  durable log (ADR 0005 §7), and the engine then delivers it to the channels the rule names.
- **Observability stats are opt-in and forward-only.** `observability.stats` is off by
  default; enabling starts recording per-cycle representation statistics from that point on
  (no backfill) and gates the stats read. This is the surface the LeJEPA research question
  samples over.
- **Two depths of consumption, one API.** A hub reads the shallow uniform status
  across many agents; a bespoke app (e.g. a finance app) subscribes to one agent's
  rich stream (observations, results, specific fields). The framework knows nothing
  about the domain — the depth is the consumer's choice.
- **UIs are clients** (CLI, web, chat, dashboards), mixable per agent. A steering
  chat is legitimate *as a consumer*, but there is **no off-ledger side channel**:
  every human adjustment resolves to either a **config revision** (new
  `Bundle.revision`, auditable) or a **gated capability invocation**. Nothing
  changes agent behavior without a ledger record — this is what preserves
  auditability (and the complete audit trail research depends on).
- The **hub** (aggregating many agents) and any bespoke consumer are **not Loom** —
  Loom provides the schema, the engine, and this per-agent API; consumers are built
  on top.

This mirrors the input seam: an **adapter contract** in, an **agent API contract**
out.

---

## 13. Tech stack

- Python + **uv**.
- **asyncio** + **FastAPI** (+ optional AnyIO).
- **Pydantic** / `pydantic-settings`.
- **SQLite** + `sqlite-vec`.
- Subprocess + **OpenAI-compatible interface** for models and adapters.

---

## 14. Explicit non-goals

- **Not** a workflow-automation GUI / drag-drop builder. The
  reasoning-toward-a-goal step is the spine; pipelines are config-defined, not a
  visual product.
- **No** billing / cost management.
- **No** vendor lock-in: open protocols at every seam (Singer-compatible ingest,
  OpenAI-compatible inference).
- **No** domain logic in the core. Domains are bundles.
- **No declarative cross-type correlation.** A `MeasureSpec` is a flat SQL
  aggregate over one row shape; expressing "X then Y within N minutes" across
  two observation types is reached via a custom normalize handler that
  pre-joins/derives a synthetic observation.

<!-- AUTO-GENERATED FILE: DO NOT EDIT -->
<!-- Generated from: src/loom/contracts/ -->
<!-- Generation script: scripts/render-schema.py -->
<!-- To update, modify the models and run: python scripts/render-schema.py -->

# Loom Bundle Schema

The complete schema for Loom configuration bundles: the `Bundle` Pydantic model in
`src/loom/contracts/bundle.py` and every model and enum it reaches, the adapter side
(`src/loom/contracts/adapter.py`) included.

## Refused at load

A field validates only if the runtime honors it (ADR 0007 §7). A bundle that sets a reserved field, or a
reserved value of a live field, is refused when it loads, naming it; what is not listed here is live.
`<name>` stands for the value or name the bundle gave.

**Bundle**

- memory.policy <policy> has no runtime reader yet
- memory.policy 'retrieval' has no runtime reader yet
- memory.embed_cold: true has no runtime reader yet
- audit.archive_after has no runtime reader yet
- audit.erasure <erasure> has no runtime reader yet
- capability <method> <unread> has no runtime reader yet
- storage.secret_ref has no runtime reader yet
- storage.options <unread_opts> has no runtime reader yet
- inference.structured_output <structured_output> has no runtime reader yet
- adapter <name> trigger.interval <interval> differs from goal.evaluate_every <evaluate_every> -- one heartbeat job polls each adapter exactly once per evaluate_every (DESIGN.md §5), so a shorter interval would be coarsened and a longer one ignored -- set interval equal to evaluate_every

**AdapterConfig** (each adapter)

- transport 'mcp' has no runtime reader yet
- trigger.mode 'stream' has no runtime reader yet
- trigger.options has no runtime reader yet
- auth.type <type>: type-specific auth (encoding/refresh) is not built -- declare api_token to pass the secret through
- ingest.durability 'transient' has no runtime reader yet
- normalize.mode 'custom' has no runtime reader yet
- normalize.handler has no runtime reader yet
- normalize.extractor.ner has no runtime reader yet
- normalize.extractor.slm <slm> has no runtime reader yet -- only 'inference' (reuse the bundle's own inference model) is honored in v1
- options <unread> are not read by transport '<transport>' (it reads <honored>) -- remove them

**Live and reserved values**

| Where | Live | Reserved (refused) |
|---|---|---|
| `memory.policy` | `tiered`, `rolling_window` | `entity`, `summary_buffer`, `retrieval` |
| `audit.erasure` | `none` | `surface` |
| `capabilities[].reference` | none | the field itself |
| `capabilities[].secret_ref` | none | the field itself |
| `storage.options` | `path` | any other key |
| `inference.structured_output` | `prompt_fallback` | `grammar`, `native` |
| `adapters[].transport` | `native`, `singer`, `host` | `mcp` |
| `adapters[].trigger.mode` | `poll`, `push` | `stream` |
| `adapters[].auth.type` | `none`, `api_token` | `basic`, `oauth2` |
| `adapters[].ingest.durability` | `durable` | `transient` |
| `adapters[].normalize.mode` | `passthrough`, `declarative`, `envelope` | `custom` |
| `adapters[].normalize.extractor.slm` | `inference` | any other value |
| `adapters[].options` (keys, by transport) | host: none; native: `format`, `path`, `pattern`, `recursive`, `stream_from`; singer: `command`, `state_path`, `stream` | any other key |
| `adapters[].options.format` (native) | `json`, `text` | any other value |

**Combinations not built yet** (each is refused naming what to remove)

- `MeasureSpec`: 'offset' is not valid with 'period' yet: comparing against the previous day/week/month is not built (a rolling 'window' with an 'offset' shifts back by a fixed length instead) -- remove offset

## AdapterConfig

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `auth` | `AuthSpec` | all defaults |  |
| `catalog` | `dict[str, dict[str, Any]]` | `{}` | Declared field schema per type: each value is a field map ({field name: type}). The keys are the type vocabulary the gate enforces, so a literal `normalize.type` must be one of them. The top-level field names across every adapter's entries are the field vocabulary a measure's `field`/`group_by` `fields.<name>` must name, refused at load otherwise (checked when every adapter declares one). |
| `ingest` | `IngestSpec \| None` | `null` | Persistence policy for this adapter's records: durability + on_conflict. Set only when `streams` is empty (today's single-recipe path; `None` there means today's defaults); refused alongside a non-empty `streams`, which carries its own ingest per stream instead. |
| `name` | `str` | required |  |
| `normalize` | `NormalizeSpec \| None` | `null` | Today's single-recipe path; set this or `streams` (never neither, never both). `None` only when `streams` is non-empty, which carries its own normalize per stream instead. |
| `options` | `dict` | `{}` | Adapter-specific settings; keys the transport's adapter does not read are refused at load (`HONORED_OPTIONS`), and so is a missing required one: 'native' needs `path`, 'singer' a non-empty `command` argv list. A native `format` must be one it reads (`NATIVE_FORMATS`). A `trigger: push` adapter takes none. |
| `streams` | `dict[str, StreamSpec]` | `{}` | stream name -> its own normalize/ingest recipe, declared instead of the top-level `normalize`/`ingest`, never alongside them. One fetch per adapter per cycle; each record is routed to its stream's recipe by name (Singer's own `RECORD.stream`, native's `options.stream_from` JSONPath, a host adapter's own code) and stored with source '<adapter>.<stream>' -- its own (source, id) space. A record naming an undeclared stream is skipped, never stored: counted per cycle and kept durably with it (ADR 0005 §6), never silently lost. '.' is refused in both adapter and stream names (it is how a stored source is split back apart). Empty (default) keeps today's single-normalize adapter unchanged; a `trigger: push` adapter declares none. |
| `transport` | `Transport` | `"native"` | How records are fetched; orthogonal to normalization. A `trigger: push` adapter fetches nothing (an app hands it records), so it declares none: leave this out. |
| `trigger` | `TriggerSpec` | required |  |

## AgentsSpec

The `agents:` entry — parent-side child policy only. Depth
and width are the tree-shape caps: `max_depth` bounds subtree generations
below this bundle (the engine min-composes it down the lineage: `remaining =
min(parent_remaining - 1, own_max_depth)` — runtime work); `max_children`
bounds concurrent live children. `children` is alias -> `ChildRef`; the alias
is a bare identifier (so it can be referenced elsewhere, e.g. instance
namespacing/tags) and is collision-safe by dict construction — no separate
duplicate check needed, unlike the list-shaped `adapters`/`capabilities`.

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `children` | `dict[str, ChildRef]` | `{}` | alias -> ChildRef. Alias is a bare identifier, collision-safe by dict construction. |
| `max_children` | `int` | `1` | Max concurrent live children this bundle may spawn. |
| `max_depth` | `int` | `1` | Subtree generations below this bundle. Engine min-composes down the lineage: remaining = min(parent_remaining - 1, own_max_depth). |

## Aggregation

**Enum:** How rows in the window collapse to the scalar bound at ``m.<name>``.

Two classes, distinguished by whether row *order* matters:

- **Order-independent reductions** (``count``/``sum``/``avg``/``min``/``max``/
  ``ratio``) — fold a multiset of values; which row contributed the value is
  irrelevant. ``min``/``max`` are the extreme of ``field``'s own *values*.
- **Order-dependent selections** (``latest``/``earliest``) — pick the *row* with
  the max/min **observation timestamp** (the envelope's canonical ``ts``) and
  return that row's ``field``. Not the same as ``max``/``min``: those compare
  ``field``'s values, this compares *when the row arrived*. The order key is
  fixed (always the envelope ts, never a config knob); ties break by insertion
  order (rowid). With ``group_by`` this is last-value-per-group — "current
  state per entity" — the shape that motivates having it at all.

**Values:**

- `avg` = `avg`
- `count` = `count`
- `earliest` = `earliest` — field of the row with min envelope ts; order-dependent
- `latest` = `latest` — field of the row with max envelope ts; order-dependent
- `max` = `max`
- `min` = `min`
- `ratio` = `ratio` — count(filter) / count(of); the "success rate" shape
- `sum` = `sum`

## ApprovalMode

**Enum:** What a capability requires before the executor may run its action.

The floor is declared per capability (`Capability.approval`); `risk` has
no runtime reader beyond load, where `dangerous` bars `auto`/`parent`.

Ordered `auto < parent < human < deny` (declaration order = rank; decided
2026-07-25). `parent` sits between `auto` and `human`: the
supervising agent signs off — itself a validated action through the
parent's own registry, so it is never a rubber stamp — and on a root
bundle (no parent to ask) it escalates to the human owner. `human` stays
never satisfiable by an agent. Engine-side routing of `parent` (lineage,
escalation) is runtime work, not yet built.

**Values:**

- `auto` = `auto`
- `deny` = `deny`
- `human` = `human`
- `parent` = `parent`

## AuditColumn

**Enum:** Closed vocabulary for the payload columns `AuditConfig.keep` may name --
exactly the columns `full` gates today (see `AuditPayloads`). Pinned to these
spelled members rather than derived from `AuditPayloads`, so `keep` does not
silently widen if the payload vocabulary grows later; naming every current
column in `keep` is legal, it just doesn't float the way `full` does.

**Values:**

- `context_ref` = `context_ref`
- `model_output` = `model_output`

## AuditConfig

What the audit ledger keeps, not what it records. The checkpoint-stage trail
and token-usage capture are never knobs here (ADR 0013 §7) -- a config that could
silently drop the safety record must be unrepresentable. Erasure is content-level
only (never row-level), per-surface, and v1 records intent only (ADR 0008 §3).

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `archive_after` | `Duration \| None` | `null` | Horizon after which ledger rows move to the cold archive. None (default) keeps rows hot indefinitely. Archived, never deleted -- the same rule OnFull.compact already follows for the audit log. Refused at load until honored. |
| `erasure` | `ErasureScope` | `"none"` | Scope of content erasure in the audit ledger. `none` (default) disables erasure; `surface` enables per-surface erasure (requires payloads `full` or `custom`). `surface` is refused at load until per-surface keys ship. |
| `keep` | `list[AuditColumn] \| None` | `null` | Which AuditColumn(s) to keep -- valid, and required, only when `payloads` is `custom` (either alone is a load error). Duplicate members are rejected. Naming every current AuditColumn here is legal, but `keep` is pinned to its spelled columns while `full` floats with the payload vocabulary -- they diverge if that vocabulary grows. |
| `payloads` | `AuditPayloads` | `"full"` | `full` keeps model_output/context_ref blobs (the SFT corpus / Owner-Profile feedstock); `lean` keeps metadata + gen_ai.* columns only, for surfaces where storing model text is unwanted; `custom` keeps exactly the columns named in `keep`, no more, no less. |
| `transcripts` | `bool` | `false` | Keep each model-call attempt's exact prompt and answer text, queryable and keyed to its own `inferred` ledger row -- never loaded wholesale. Off by default: prompts are large and can hold personal data. `true` requires `payloads` to keep model text (`full`, or `custom` with `model_output` in `keep`) -- a load error otherwise, same cross-field pattern as `erasure: surface` requiring payloads that keep content. |

## AuditPayloads

**Enum:** How much of each audit-ledger row's LLM payload is kept (ADR 0013 §7 names the
row shape this narrows). The `gen_ai.*` telemetry columns and checkpoint trail
are unaffected either way -- only `model_output`/`context_ref` are gated. Each
member is a curated middle, never "keep nothing": `lean` still keeps metadata +
`gen_ai.*`, and `custom` still requires at least one column via `keep`.

**Values:**

- `custom` = `custom` — attribute selection over AuditColumn, named in AuditConfig.keep
- `full` = `full` — model_output/context_ref kept -- the SFT corpus / Owner-Profile feedstock
- `lean` = `lean` — metadata + gen_ai.* columns only -- no stored model text

## AuthSpec

Auth *method* is declared here; resolved credentials live in the vault.

Secrets storage is separate from auth method: `secret_ref` is a pointer into
the encrypted secrets store — credentials are never inlined in a bundle.
See DESIGN.md §3.

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `secret_ref` | `str \| None` | `null` | Vault pointer; required for any non-'none' auth. |
| `type` | `AuthType` | `"none"` | 'none': no credential. 'api_token': the secret_ref's material is passed through unchanged to the adapter (a Singer tap gets it as its --config file). 'basic'/'oauth2' are refused at load until type-specific auth is built. |

## AuthType

**Values:**

- `api_token` = `api_token`
- `basic` = `basic` — **reserved**, refused at load
- `none` = `none`
- `oauth2` = `oauth2` — **reserved**, refused at load

## BehaviorSpec

How the agent carries itself — *soft steering only*.

Hard rules are NOT prose: they live in `capabilities` (risk / approval /
params_schema / condition). The length caps here are a deliberate forcing
function against dumping unenforceable rules into prose, which also wrecks a
small on-device model's context budget. See DESIGN.md §11.

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `directive` | `str` | required | One-line 'who you are / what you do'. Capped on purpose. |
| `personality` | `str \| None` | `null` | Optional tone / voice. |
| `principles` | `list[str]` | `[]` | Bounded soft values/heuristics the agent holds (not hard rules). Imperative task steps are the engine's job and live in the core prompt, not here. |

## Bundle

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `adapters` | `list[AdapterConfig]` | `[]` |  |
| `agents` | `AgentsSpec` | all defaults | Parent-side policy for child agents this bundle may spawn (depth/width caps + alias -> ChildRef). The child's own bundle stays the base truth for its goal/measures/capabilities; this is restriction only. |
| `audit` | `AuditConfig` | all defaults |  |
| `behavior` | `BehaviorSpec` | required |  |
| `capabilities` | `list[Capability]` | `[]` |  |
| `export` | `dict[str, ExportProjection]` | `{}` | name -> ExportProjection over the audit ledger (ADR 0009); dict-keyed so a duplicate projection name is unspellable (same idiom as child aliases). Declaring one here runs nothing -- the exporter engine (`src/loom/export/engine.py`) reads it by name. |
| `goal` | `ObjectiveSpec` | required |  |
| `inference` | `InferenceConfig` | required |  |
| `limits` | `Limits` | all defaults |  |
| `measures` | `dict[str, MeasureSpec]` | `{}` | name -> aggregate over Loom's own logs; the name keys m.<name>. Every m.* referenced by an objective or capability condition must resolve here. |
| `memory` | `TieredMemory \| RollingWindowMemory \| SummaryBufferMemory \| RetrievalMemory \| EntityMemory` | all defaults |  |
| `name` | `str` | required | Stable agent identity; keys memory, audit, the hub. A plain name (letters, digits, '_', '-', '.', not starting with '.'), never a path: it names the store file and the workspace folder. |
| `notification_channels` | `dict[str, NotificationChannel]` | `{"stdout": "transport=<NotificationTransport.stdout: 'stdout'> target=None secret_ref=None"}` | label -> delivery channel. Dict-keyed so a duplicate label is unspellable (same idiom as export projections/child aliases). Defaults to one 'stdout' channel so a notification rule can never fire into the void (ADR 0010). |
| `notifications` | `dict[str, NotificationRule]` | `{}` | label -> code-disposed alert rule; the label is the routable semantic identity. A fired rule emits a delivery-agnostic notification object {rule, severity, text, ts, context}; the engine persists then delivers it to the rule's channels (ADR 0010) — see notification_channels. |
| `observability` | `ObservabilityConfig` | all defaults |  |
| `output_schema` | `OutputSchema` | all defaults | Shape the model must emit each cycle (validated; 'code disposes'). Built-in recommendation/rationale plus optional typed domain fields. |
| `revision` | `str` | `""` | System-derived content hash; never set by the user. A value other than the derived hash is refused at load. |
| `schema_version` | `str` | required | Which Bundle contract this file targets (ADR 0002). Required on every bundle (apiVersion-style): the runtime dispatches compatibility/migration on it, and rejects a file newer than itself rather than silently misreading. |
| `storage` | `StorageConfig` | all defaults |  |
| `timezone` | `str \| None` | `null` | The IANA zone name ('America/Mexico_City', spelled as the tz database spells it, so the same bundle loads on every OS) a measure's calendar `period` is read in, or 'host': the host embedding Loom passes the zone to `run_cycle` every cycle, and a cycle with none (or one for a bundle that does not declare 'host') is refused before it runs (ADR 0012). Required when any measure uses `period`; there is no silent UTC default, since a UTC day is not the person's day. |

## Capability

A registered action — the agent-specific method surface. The model may
*propose* it and a consumer may *invoke* it on-demand; either way it goes
through validate -> approve -> execute (see DESIGN.md §6). Capabilities are
*coded*, not one-size-fits-all built-ins (a 'notify' differs per device) —
`handler` binds the declared method to its implementation.

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `approval` | `ApprovalMode` | required |  |
| `condition` | `str \| None` | `null` | Optional CEL expression; the policy gate denies when it is false. See docs/decisions/0003-cel-policy-conditions.md. |
| `handler` | `str \| None` | `null` | 'pkg.module:func' binding to the coded implementation. Absent -> resolved by the engine's built-in registry (none universal in v1; capabilities are coded). |
| `method` | `str` | required |  |
| `params_schema` | `dict[str, Any]` | `{}` | JSON Schema for params; the typed contract for semantic validation. |
| `reference` | `str \| None` | `null` | Pointer to deep usage docs for this method (a path/URL, not the docs themselves) — loaded into context only when the capability is actively being considered. Progressive disclosure, the same move BehaviorSpec's length caps make for prose: keep the always-loaded bundle lean by keeping the bulk out of it. Refused at load until the core loop reads it. |
| `returns` | `dict[str, Any] \| None` | `null` | Optional JSON Schema for the result payload — types the agent-specific slice of the outcome event a bespoke consumer reads. The event envelope around it (type/timestamp/status) is uniform, part of the Agent API contract (DESIGN.md §12). |
| `risk` | `RiskTier` | required |  |
| `secret_ref` | `str \| None` | `null` | Vault pointer for the handler's OWN outbound credential; never inline. Refused at load until handlers receive it. |
| `workspace` | `bool` | `false` | True: Loom calls the handler with `workspace=<Path>`, a folder it creates for this method inside the store's own data folder (`<store folder>/workspaces/<bundle name>/<method>/`). The bundle names no path and the model never sees it, so it is not a param: a `workspace` key in `params_schema` is refused, and so is a method name that is not a plain name (the bundle's own name must always be one). The handler must accept `workspace=`, checked when the registry is built (ADR 0008 §1). |

## CheckpointStage

**Enum:** Where one proposal sits in propose -> validate -> approve -> execute.
``failed`` covers both a validation/policy rejection and an execution error —
``outcome`` carries which. ``inferred`` is not a proposal stage: it is the
one row a model-call attempt writes (`core/loop.py`), terminal on its own,
with ``outcome`` carrying the reply's verdict — the rows the ``limits``
breaker counts (ADR 0013 §5).

**Values:**

- `approved` = `approved`
- `executed` = `executed`
- `failed` = `failed`
- `inferred` = `inferred`
- `proposed` = `proposed`
- `validated` = `validated`

## ChildApproval

**Enum:** A per-method approval floor a parent may impose on a child's own capability
(`ChildRef.approval`). `auto` is deliberately unrepresentable here — a
parent-imposed override is a restriction, and the widest one may grant is
`parent` (its own sign-off), never a bypass of approval entirely. Excluding
`auto` from the *type* (rather than validating it away from `ApprovalMode`)
makes the worst-case widening structurally impossible to express.

**Values:**

- `deny` = `deny`
- `human` = `human`
- `parent` = `parent`

## ChildPersistence

**Enum:** Whether a child's own state survives a reap. `ephemeral` (default) — the
child's instance state (memory, storage) does not outlive it. `persistent` —
it does, keyed by instance namespace (child name + alias + tag-or-spawn-id) so
a later spawn under the same identity resumes it. Either way the audit ledger
is archived on reap, never deleted (ADR 0013 §9) — persistence here is about the
child's *working* state, not its audit trail.

**Values:**

- `ephemeral` = `ephemeral`
- `persistent` = `persistent`

## ChildRef

One child a parent bundle may spawn — parent-side policy only. The child's
own bundle (referenced by `bundle`) stays the base truth for its goal,
measures, capabilities, etc.; this model only carries the *restriction* the
parent additionally imposes, never a second copy of the child's own config.

`kind` is a discriminator, defaulted to (and today the only variant) `bundle`
— TieredMemory-style: present from day one so a future non-bundle child kind
slots in behind `Field(discriminator="kind")` without a breaking change, but
not yet wired as a `Union` since there is only the one variant.

Validation split: what's checked here, at the *parent's*
load time, is shape only — identifiers, durations, CEL syntax, bounds, caps.
Everything that needs the child's own bundle (the `revision` pin matching,
`deny`/`approval` keys existing in the child's registry) is spawn/dry-spawn-time
work — this model does not and cannot check it without loading the
child. Monotonicity — a delta may tighten, never widen — is the invariant
throughout: `deny` only adds restrictions, `approval` cannot express `auto`,
and `extra_condition` is AND-composed with the child capability's own
condition (AND can only tighten), all by construction, not by a runtime check.

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `approval` | `dict[str, ChildApproval]` | `{}` | method -> tightened approval floor the parent imposes, overriding the child's own declared floor for that method. `auto` is unrepresentable by the value type (see ChildApproval). |
| `bundle` | `str` | required | Ref to the child's own bundle declaration — the one grant the parent makes. Resolved at spawn time; opaque here. |
| `deny` | `list[str]` | `[]` | Capability methods the parent additionally denies the child, beyond the child's own registry. Restriction-only: existence in the child's registry is checked at spawn time. |
| `extra_condition` | `str \| None` | `null` | CEL, AND-composed with the child capability's own condition at spawn time (AND can only tighten). Syntax-checked here; its measure references live in the child's own namespace, so they resolve at spawn time, not against this parent bundle's measures. |
| `instructions` | `list[str]` | `[]` | Bounded strings appended to the child's own BehaviorSpec.principles at spawn — steering only, never a hard rule. Caps mirror BehaviorSpec. |
| `kind` | `Literal` | `"bundle"` |  |
| `on_parent_exit` | `OnParentExit` | `"reap"` | What happens to this child when the parent's own cycle ends. |
| `persistence` | `ChildPersistence` | `"ephemeral"` | Whether the child's own working state survives a reap. The audit ledger is archived on reap either way, never deleted. |
| `revision` | `str \| None` | `null` | Optional content-hash pin against the child Bundle.revision; checked for a match at spawn time, not here (needs the child bundle loaded). |
| `ttl` | `Duration \| None` | `null` | Time-to-live before the child is automatically reaped. None = unbounded (governed only by on_parent_exit/max_children). |

## Duration

**Scalar:** a string of one or more `<int><unit>` segments, such as `24h`, `1d`, `1h30m` or `3mo`. Units: `s`, `m`, `h`, `d`, `w`, `mo`, `y` (`m` is minutes; `mo` is 30 days and `y` is 365 days). It must be greater than zero.

## EntityMemory

Per-entity running state — refused at load.

Running state per tracked entity (episodic). Context = current state of the
entities the cycle touches.

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `entity_key` | `str` | required | Field/expression identifying the entity to key state by (a reference into the envelope; resolved at dry-spawn). |
| `max_entities` | `int` | `1000` | Cap on distinct tracked entities. |
| `policy` | `Literal` | required |  |
| `token_budget` | `int` | `8000` | Max tokens the per-cycle assembled context may occupy. Local-first conservative default, deliberately not model-maxed. |

## ErasureScope

**Enum:** Scope of erasure in the audit ledger. Content-level only, never row-level.
Per-surface keys (ADR 0008 §3) determine which surfaces are erasable; the bundle
author sets the scope via this field. v1 records intent only — no key exists yet
(forward compatibility, ADR 0008).

**Values:**

- `none` = `none` — erasure disabled; content preserved indefinitely
- `surface` = `surface` — **reserved**, refused at load; content erasable per surface; requires payloads full|custom

## ExportColumn

**Enum:** The audit row's queryable columns, derived 1:1 from `AuditEntry`
(`src/loom/audit/ledger.py`) -- excluding `id` (internal SQLite rowid, not a
queryable column) and the ledger's internal reservation column, which
is not yet queryable and confined to the audit module. The four `gen_ai.*`
members reuse the ledger's own column-name constants rather than
re-spelling the OTel dotted strings -- no second source of truth for that
vocabulary. `gen_ai_provider_name` (ADR 0013 §3) is not yet among
them: wiring a fifth member through `export/engine.py`'s exhaustive
per-column getters is outside this unit's authorized paths.

**Values:**

- `checkpoint_stage` = `checkpoint_stage`
- `context_ref` = `context_ref`
- `gen_ai_request_model` = `gen_ai.request.model`
- `gen_ai_response_model` = `gen_ai.response.model`
- `gen_ai_usage_input_tokens` = `gen_ai.usage.input_tokens`
- `gen_ai_usage_output_tokens` = `gen_ai.usage.output_tokens`
- `model_output` = `model_output`
- `outcome` = `outcome`
- `proposal_id` = `proposal_id`
- `timestamp` = `timestamp`
- `token_usage` = `token_usage`
- `validation_result` = `validation_result`

## ExportFormat

**Enum:** Closed vocabulary for an export projection's on-disk shape (ADR 0009 §2).
A composition need this can't express grows the enum additively (the same
deferred-work trigger used throughout this codebase), never opens it into
a template language.

**Values:**

- `prompt_completion` = `prompt_completion` — JSONL {prompt, completion, meta}

## ExportProjection

One named SFT projection over the audit ledger (ADR 0009) -- to the audit
ledger what a `MeasureSpec` is to the observation log: named, declarative,
declared in the bundle, evaluated by core. The exporter engine (JSONL
emission, provenance stamping) that turns this into a dataset is a separate
unit (`src/loom/export/engine.py`); this only declares the projection.

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `format` | `ExportFormat` | `"prompt_completion"` | On-disk shape; closed vocabulary, grows additively (ADR 0009 §2). |
| `row` | `ExportRow` | required |  |
| `where` | `ExportWhere` | all defaults | Row filter; default = no filter (every row). |

## ExportRow

Verbatim column mapping for one export projection (ADR 0009 §2) -- no
templating, only a `ExportColumn` per output position. `prompt`/`completion`
are the SFT pair; `meta` carries any additional columns alongside them
(duplicates rejected).

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `completion` | `ExportColumn` | required |  |
| `meta` | `list[ExportColumn]` | `[]` |  |
| `prompt` | `ExportColumn` | required |  |

## ExportWhere

Row filter for one export projection (ADR 0009 §2). Each set field is an
IN-filter; multiple set fields AND-compose. `min_length=1` makes an empty
filter list unspellable -- it would be ambiguous between match-all and
match-none, so "no filter on this field" is expressed by leaving it unset
(`None`), never `[]`. Default (both unset) = no filter at all, i.e. every row.

`objective` is deliberately absent: the ledger has no objective column yet;
it joins additively once that capture exists.

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `checkpoint_stage` | `list[CheckpointStage] \| None` | `null` |  |
| `outcome` | `list[LedgerOutcome] \| None` | `null` |  |

## ExtractorCascade

NER-first, SLM-fallback (grammar-constrained), output constrained to the
target field schema. SLM also carries the cold-start path. See DESIGN.md §3.

v1 wires exactly one shape: ``slm: inference`` reuses the bundle's own
``inference`` model (on a host bundle, the host's transport) to fill
``extract``/``fallback_extract`` fields, checked verbatim against ``from``
before anything is stored (ADR 0001). Any other `slm` value, and `ner` (no
trained NER path exists yet), are refused at load with a reason
(``AdapterConfig._refuse_unhonored``) — the gate itself refuses them too,
as defence in depth (`NormalizeGate.__init__`).

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `from` | `str` | required | Raw-record path (e.g. '$.body_text') holding the free text the model reads; the check (ADR 0001 §8) verifies each extracted value against this same text. Required whenever `extractor` is set. |
| `ner` | `str \| None` | `null` | Trained NER/token-classifier ref; omitted at cold start. |
| `slm` | `str` | required | Grammar-constrained SLM ref; the fallback / cold-start path. |

## FieldSource

Per-field provenance: exactly one PRIMARY of `literal` | `path` | `extract`.

`literal` — a constant. `path` — projected deterministically from the raw record.
`extract` — an instruction the extractor cascade fills from unstructured text
(model-sourced, re-runnable). Only `fields` may use `extract`; the keystone is
never extraction-sourced (ADR 0001).

`fallback_extract` is an OPTIONAL model-based fallback that modifies `path`: it
fires only when the path resolves to nothing (path-else-extract, the live Gmail
case — prefer the native `IMPORTANT` label, else infer from text). It is not a
fourth primary provenance, so it is only valid alongside `path`.

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `extract` | `str \| None` | `null` |  |
| `fallback_extract` | `str \| None` | `null` |  |
| `literal` | `Any \| None` | `null` |  |
| `path` | `str \| None` | `null` |  |

## IdentitySpec

Deterministic identity derivation (ADR 0001).

`content` (default) hashes the whole canonical payload: never merges distinct
records, correct for append-only events. `natural_key` hashes a declared
combination that uniquely identifies a record — a native source id is just a
one-expression natural key. `ephemeral` opts out of idempotency for true
exactly-once streams with no natural key.

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `key` | `list[str]` | `[]` | natural_key only: expressions whose combination uniquely identifies a record. Must be genuinely unique — under-specifying silently drops distinct data. |
| `strategy` | `IdentityStrategy` | `"content"` |  |

## IdentityStrategy

**Enum:** How the gate derives the deterministic Envelope.id — never model-sourced.

**Values:**

- `content` = `content` — hash of the whole canonical payload (collision-safe default)
- `ephemeral` = `ephemeral` — random uuid; opt-in, breaks idempotency
- `natural_key` = `natural_key` — hash of declared key expressions (incl. a native id)

## InferenceConfig

Provider abstraction over an OpenAI-compatible interface.

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `endpoint` | `str \| None` | `null` | OpenAI-compatible base URL. With provider 'local' its host must be loopback (localhost, 127.0.0.0/8, ::1). Refused for providers with no server ('codex-cli', 'claude-cli', 'mlx', 'host'). |
| `location` | `Locality` | `"remote"` | Enforced guardrail; 'local' admits only known-local providers ('local', 'mlx'). Under 'host' the host's own transport states this instead (`HostTransport.locality`) -- a disagreement is refused before any cycle, never trusted blind (ADR 0012). |
| `model` | `str \| None` | `null` | Required for every provider except 'host', where the host supplies the model; when given there anyway, it is only a ledger label (the request-model name `run_cycle` records), never resolved locally. |
| `provider` | `str` | required | 'local', 'anthropic', 'openai', 'host' (the host embedding Loom supplies the model and transport, ADR 0012), ... |
| `session` | `SessionMode` | `"fresh"` | 'fresh' makes every cycle a stateless call. 'keep' resumes the agent's own last session each cycle and sends it only what arrived since; only the coding-agent providers ('claude-cli', 'codex-cli') keep one, any other is refused at load, and so is one whose `audit.payloads` keeps no model text. |
| `structured_output` | `StructuredOutputMode` | `"prompt_fallback"` | Generation method; mapped per provider. Only `prompt_fallback` has a runtime reader; the others are refused at load. |

## IngestSpec

Persistence-facing ingest policy for this adapter's records — a different seam
from `normalize` (raw record -> Envelope, a *parse* concern) and `auth`/`trigger`
(how records are fetched). `identity` stays under `normalize` because it decides
*how the key is computed*; `ingest` decides *what the store does* once records
with that key arrive — `durability` (is raw retrievable at the source, or must
Loom persist it) and `on_conflict` (UPSERT vs IGNORE on a key collision). See
`docs/decisions/0001-declarative-adapter-normalization.md` and DESIGN.md §7.

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `durability` | `SourceDurability` | `"durable"` | Whether raw must be persisted locally (transient) or a raw_ref suffices. |
| `on_conflict` | `OnConflict` | `"update"` | Observation-log write policy on an (source, id) collision: 'update' UPSERTs (latest payload wins), 'ignore' keeps the first-seen row. |

## LedgerOutcome

**Enum:** The closed `outcome` vocabulary a ledger row carries at the `failed`/
parked/`executed`/`inferred` stages (ADR 0013 §2). ``invalid``/``rejected``/
``handler_error``/``invalid_result``/``pending`` are the five
failure/park dispositions ADR 0013 §2 names for
stage-4 (`safety/executor.py`); ``success`` is the executed path's own
terminal outcome, the sixth member the same text implies but does not
spell. An ``inferred`` row reuses ``success``/``invalid`` for an
accepted/rejected reply and adds ``transport_error`` for a call that
produced no reply. Graduated from scattered string literals
per ADR 0007 §3 — a rule stated at every call site becomes a type.

**Values:**

- `handler_error` = `handler_error`
- `invalid` = `invalid`
- `invalid_result` = `invalid_result`
- `pending` = `pending`
- `rejected` = `rejected`
- `success` = `success`
- `transport_error` = `transport_error`

## Limits

Safety circuit breaker only — not cost/billing management.

Caps count per rolling ``window`` (not lifetime), so a tripped agent resumes next
window rather than halting forever. v1 caps are ``max_calls`` and ``max_tokens``
only — no ``max_cost``. A USD ceiling is honest only where the provider reports
per-request cost as a captured statistic (e.g. OpenRouter's inline
``usage.cost``); there cost joins tokens as a sufficient statistic needing no
price table. Where the provider doesn't report cost (raw OpenAI/Anthropic) or the
runtime isn't billed per token (local MLX), there is no cost signal and
``max_tokens`` is the proxy. Loom will not maintain a price table, so ``max_cost``
stays out of the schema until cost is captured as a provider-reported statistic.

This cap is GLOBAL to the bundle, not per-method — e.g. a self-action rate-limit like
"don't invoke the same capability more than 3x/day" is not expressible today. See
docs/decisions/0004-measures-as-declarative-aggregates.md for the possible future
per-method Limits this would need.

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `max_calls` | `int \| None` | `null` |  |
| `max_tokens` | `int \| None` | `null` |  |
| `window` | `str` | `"1d"` |  |

## Locality

**Enum:** Where a resource runs/lives. `local` is an *enforced* guardrail (refuse
remote) — shared vocabulary across inference and storage.

**Values:**

- `local` = `local`
- `remote` = `remote`

## MeasureSpec

A named aggregate over the agent's **observation log**, recomputed each cycle and
bound into the CEL namespace ``m.<name>`` that objectives and capability conditions
read. Always scoped to this agent's own namespace (Loom is a tenant); the adapter
that produced a row is a filterable ``source`` column, so a multi-adapter agent
narrows with ``filter: "source == '...'"``.

The human declares the counting rule; the engine runs it as SQL — an optional
``window`` (a rolling horizon) or ``period`` (the current calendar day/week/month in
the bundle's ``timezone``) bounds the scan (omit both for an all-time aggregate over
the whole log) and ``filter`` pushes down (``json_extract`` over the envelope's ``fields``).
SQL aggregates the set; CEL then reasons over the resulting scalar.
Measures are flat: a ``filter`` may not reference ``m.*`` (no composition — combine
measures in the objective CEL instead).

``aggregation`` splits into order-independent reductions (fold a multiset; see
:class:`Aggregation`) and order-dependent selections (``latest``/``earliest`` — pick
the row by envelope ts and return its ``field``). Both classes compose the same way
with ``window``/``offset``/``group_by``/``default`` — no aggregation-specific
exception beyond needing ``field``. The runtime (measures engine, Chunk 3) computes
``latest``/``earliest`` with a window function ordered by the envelope's canonical
``ts`` column; that ordering is not expressible here because it isn't configurable.

(Measures read only the observation log — the world the agent senses. Operational
records live elsewhere: cost/rate caps in ``Limits``, the SFT/training dataset in the audit
subsystem — not in goal-defining measures.)

Adding a measure is a *query* over already-retained sufficient statistics, not a
migration (CLAUDE.md "persist sufficient statistics"). See DESIGN.md §8.

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `aggregation` | `Aggregation` | required |  |
| `default` | `float \| None` | `null` | Value when the window is empty / denominator is 0. Unset -> the measure is `no_data`, and an objective referencing it reports `no_data`, never `failed`. |
| `field` | `str \| None` | `null` | Column or 'fields.<path>' to aggregate/select; required for sum/avg/min/max/latest/earliest, unused for count/ratio. |
| `filter` | `str \| None` | `null` | Optional CEL over one observation row (envelope columns + fields.*). For `ratio` this is the numerator predicate. |
| `group_by` | `str \| list[str] \| None` | `null` | Column(s)/'fields.<path>' to bucket the aggregate by. When set, m.<name> binds to a MAP {group_key -> scalar} instead of a bare scalar; objectives/conditions quantify over it with a CEL macro (`m.x.all(k, m.x[k] <= 0.9)` / `.exists(...)`) — the key lets a notification or action name the offending group. Paired with 'latest'/'earliest' this is last-value-per-group — current state per tracked entity. |
| `max_groups` | `int` | `1000` | Cardinality cap on distinct group_by keys per window. Only meaningful with 'group_by'. |
| `of` | `str \| None` | `null` | `ratio` only: denominator CEL predicate; defaults to all rows in the window. |
| `offset` | `Duration \| None` | `null` | Shift the window back by this much before aggregating, so m.<name> binds a *prior* period's value (an objective then compares current vs prior — trend). Requires 'window'; shifting an all-time aggregate back is meaningless. |
| `period` | `Period \| None` | `null` | Calendar-aligned window: the current `day`, ISO `week` (Monday start) or `month`, from its start in the bundle's `timezone` up to now (e.g. `day` = since local midnight; a rolling `1d` window is the last 24 hours). Exclusive with 'window'; needs a top-level `timezone`; 'offset' is not valid with it. |
| `window` | `Duration \| None` | `null` | Lookback over which the aggregate is computed — a property of the measure, not the objective. Omit (null) for an all-time aggregate over the agent's entire log (no time bound). |

## NormalizeMode

**Values:**

- `custom` = `custom` — **reserved**, refused at load; in-process Python escape hatch
- `declarative` = `declarative` — per-field provenance (literal | path | extract)
- `envelope` = `envelope` — source already emits Envelopes; the gate validates, never builds
- `passthrough` = `passthrough` — dump the whole record into fields (discovery/bootstrap)

## NormalizeSpec

Declarative record -> Envelope mapping read by one generic gate; no
code-per-adapter. The keystone (`identity`/`timestamp`/`type`) is deterministic
and path- or literal-sourced — never extraction-sourced. Expression language
(JMESPath/jq/JSONPath) is the engine's concern, not the schema's.
See ADR 0001 and DESIGN.md §3.

`envelope` mode is the exception, and the exception is about *where the code runs*,
not about relaxing the keystone: the source is a separate process that already
emits Envelopes, so the gate validates instead of building. Loom still owns
`source` and `ingested_at`, and still rejects any `type` outside the declared
`catalog` — see ADR 0001 §5.

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `extractor` | `ExtractorCascade \| None` | `null` | Required when any field uses `extract` provenance. |
| `fields` | `dict[str, FieldSource]` | `{}` | Envelope.fields by per-field provenance. Read only under mode 'declarative' (passthrough keeps the whole raw record). |
| `handler` | `str \| None` | `null` | 'pkg.module:func' escape hatch. |
| `identity` | `IdentitySpec` | all defaults |  |
| `mode` | `NormalizeMode` | `"passthrough"` |  |
| `source_timezone` | `str \| None` | `null` | IANA tz used only to resolve *naive* source times to UTC; ignored when the source is offset-aware. Requires 'timestamp_from' (the event time it resolves) and a zone key spelled as the tz database spells it ('America/Mexico_City', not 'america/mexico_city': the same bundle must load on every OS). |
| `tags` | `list[str]` | `[]` |  |
| `timestamp_from` | `str \| None` | `null` | Expression -> event time. If unresolved the gate imputes ingested_at and flags it (Envelope.timestamp_imputed). |
| `type` | `str \| None` | `null` | Literal observation type (single-type source). |
| `type_from` | `str \| None` | `null` | Expression -> per-record type (one source, many types). Mutually exclusive with `type`. |

## NotificationChannel

One named delivery destination a ``NotificationRule`` may route to.

``target``/``secret_ref`` are shape-constrained by ``transport`` (one
cross-field validator, not three transport-specific models — a bundle author
reads one field set for every channel; the correct-by-construction
preference (ADR 0007 §1) is weighed against triplicating the shared fields,
and the validator wins here). ``stdout`` has no
destination or credential to carry; ``webhook`` requires ``target`` (the
endpoint URL) and may carry ``secret_ref`` (a vault pointer, ADR 0008 — never an
inline credential).

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `secret_ref` | `str \| None` | `null` | Vault pointer for a delivery credential; never inline. Forbidden for 'stdout' (nothing to authenticate). |
| `target` | `str \| None` | `null` | Destination the transport delivers to (e.g. a webhook URL). Required for 'webhook'; forbidden for 'stdout'. For 'webhook' must be an http(s) URL with a host, parsed the same way delivery parses it (httpx.URL) so a load-time pass guarantees delivery can parse it too. |
| `transport` | `NotificationTransport` | required |  |

## NotificationRule

A code-disposed alert.

The engine evaluates ``when`` (CEL over ``{m, status, out, state}``) each cycle; if true
it emits a normalized, delivery-agnostic notification object. **The model never decides
to send** — so it can neither hallucinate a false alert nor forget a real one; it
influences only through *validated* output fields the condition may read (e.g.
``out.severity``). ``cooldown`` debounces a standing condition so it can't spam.

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `channels` | `list[str] \| None` | `null` | Channel labels (keys into Bundle.notification_channels) this rule delivers to when it fires. None -> the default 'stdout' channel (DEFAULT_NOTIFICATION_CHANNEL). Every label named here, explicit or defaulted, must exist in notification_channels or the bundle fails to load (ADR 0010). |
| `cooldown` | `Duration \| None` | `null` | Suppress re-firing while the condition persists. None -> may fire each cycle it holds. |
| `message` | `str \| None` | `null` | Human-readable text template; may reference out.recommendation etc. None -> engine default from rule label + condition. |
| `severity` | `Severity` | `"warning"` |  |
| `when` | `str` | required | CEL over {m, status, out, state}; the deterministic trigger — code disposes, never the model. |

## NotificationTransport

**Enum:** Closed delivery-protocol vocabulary (ADR 0007: knobs are closed enums, grown
additively). Exactly two members ship in core (ADR 0010) — a protocol, never a
vendor: ``webhook`` is one POST that reaches any endpoint (WhatsApp, Slack,
Discord, ntfy, a personal server), the same no-lock-in move
``inference/http.py`` already makes. Anything with its own operational surface
(SMTP, SMS, push) is a vendor sink and waits for a separate sink contract.

**Values:**

- `stdout` = `stdout`
- `webhook` = `webhook`

## Objective

One named goal condition. Two intents share the same CEL shape but differ in
*lifecycle* — a distinction only the author knows, so it is declared, never inferred:

- **invariant** (default) — a state to *maintain* (``spend <= 2000``). Never
  terminates; drives the agent perpetually; never suggested for pruning.
- **terminal** (``terminal=True``) — an achievement to *reach once* (``debt <= 0``).
  Once stably met it resolves to ``met`` and is retired from the active reasoning
  context (kept in config + still reported) so a done goal cannot confuse the model.

``deadline`` (terminal only) is a horizon *relative to activation*; the engine pins a
stable absolute UTC deadline the first time it sees the objective (keyed by
``condition``) so an unrelated re-revision cannot reset the clock. Past the deadline
unmet, the objective resolves to ``expired`` (a reported failure, not a silent retire).
``deadline`` is a :class:`~loom.contracts.duration.Duration` on the wire — a relative
horizon, not a calendar-exact date (see that module's docstring for why a duration is
anchor-free); the engine is what turns it into the absolute UTC datetime above.
See DESIGN.md §5.

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `condition` | `str` | required | CEL over {m, state, now}; the single source of truth for any threshold. |
| `deadline` | `Duration \| None` | `null` | Terminal-only expiry horizon relative to activation; resolved to an absolute UTC deadline once by the engine, keyed by `condition`. Past it unmet -> `expired`. |
| `terminal` | `bool` | `false` | Reach-once achievement (retire on met) vs invariant maintain (default). |

## ObjectiveSpec

The declared goal: named, deterministic conditions the agent reasons toward.
Pairs with a runtime ``ObjectiveStatus`` (evaluated each cycle, pinned into context
exempt from the memory budget, exposed on the agent API) — *spec* is what a human
declares, *status* is what the engine computes.

Each value is either a bare **CEL string** (shorthand for an *invariant* objective —
the common case, zero extra ceremony) or a full :class:`Objective` (``condition`` +
``terminal`` + ``deadline``). CEL is over measures (``m``), ``state`` and ``now`` —
the same evaluator as ``Capability.condition`` (ADR 0003). The label keys it for
logs/rendering and is named after its measure when 1:1. The threshold lives *only* in
the CEL, never duplicated in prose, so it cannot drift. Qualitative intent is not a
goal; it lives in ``BehaviorSpec.principles``.

Lifecycle: an agent parks in a terminal ``served`` state only when nothing ``active``
remains — i.e. every objective is terminal-and-resolved (``met``/``expired``). Any
invariant objective keeps it running. See DESIGN.md §5.

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `evaluate_every` | `str` | `"1d"` | Cadence hint for the external scheduler (Loom never schedules itself, DESIGN.md §5): `python -m loom.config --launchd` renders it as the heartbeat plist's StartInterval. |
| `objectives` | `dict[str, str \| Objective]` | required | label -> CEL string (invariant shorthand) OR an Objective {condition, terminal, deadline}. The condition is the single source of truth. |

## ObservabilityConfig

Representation-statistics capture (the LeJEPA research surface).

OFF by default. Flipping ``stats`` on starts recording from that point *forward* — no
backfill, since cycles already run un-instrumented can't be observed — and gates the
stats read. Sampling/retention knobs land with the stats subsystem, not here.

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `stats` | `bool` | `false` | Record + expose per-cycle representation statistics. Off by default; enabling captures forward-only (no backfill). |

## OnConflict

**Enum:** What the observation-log *store* does when a new record's `(source, id)`
collides with an existing row. Distinct from `IdentitySpec.strategy`: identity is
*how the key is computed* (a parse concern, stays under `normalize`); `on_conflict`
is *what persistence does* when two records land on the same key (a storage
concern). See `docs/decisions/0001-declarative-adapter-normalization.md`.

**Values:**

- `ignore` = `ignore` — INSERT-OR-IGNORE: the first-seen row wins; later ones are dropped
- `update` = `update` — UPSERT: the new payload overwrites the existing row

## OnFull

**Enum:** What the storage circuit breaker does when the store reaches `max_bytes`.

Checked before each observation write. Only observations compact (roll up to
sufficient statistics); the append-only audit log is archived to a cold file,
never deleted (ADR 0013 §9). `grow`, and a `compact` that ends still over the cap,
then stay quiet until the store grows another 10% of `max_bytes`; `block` refuses
every write while over. See DESIGN.md §7.

**Values:**

- `block` = `block` — halt writes (raises StorageFull); no alert yet
- `compact` = `compact` — roll observations past raw_window (zero when it is neither set nor derivable) up to sufficient statistics; if still over, move settled audit rows (terminal proposals older than limits.window) to a gzip'd JSONL cold file beside the store + warn to export it; if still over, warn.
- `grow` = `grow` — ignore the cap, keep writing, warn once per 10% of cap growth

## OnParentExit

**Enum:** What happens to a live child when its parent's own cycle ends. `reap`
(default) tears the child down; `detach` lets it keep running unsupervised.
Runtime behavior lives in the engine; this only declares the policy.

**Values:**

- `detach` = `detach`
- `reap` = `reap`

## OutputField

One typed field the model must fill each cycle.

``description`` is dual-purpose: the instruction handed to the model for this field
*and* the field's API doc string.

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `description` | `str` | required | Instruction to the model for this field; also its API doc string. |
| `item_type` | `OutputFieldType \| None` | `null` | Element type; required when type is 'list', forbidden otherwise. |
| `required` | `bool` | `false` | A missing/invalid required field fails the emission (cycle errored, no state change). |
| `type` | `OutputFieldType` | required |  |
| `values` | `list[str] \| None` | `null` | Allowed values; required when type is 'enum', forbidden otherwise. |

## OutputFieldType

**Enum:** Closed type vocabulary for a declared output field.

Closed on purpose: every emission must be validatable and every ``out.<field>``
projection selector typo-checkable at dry-spawn. A JSON-Schema escape hatch would be
unbounded — unvalidatable in practice and impossible to typo-guard — so we don't open
one (same discipline as the memory-policy union).

**Values:**

- `array` = `list`
- `boolean` = `bool`
- `date` = `date`
- `enum` = `enum`
- `integer` = `int`
- `number` = `float`
- `string` = `str`

## OutputSchema

The structured object the model must emit each cycle — the "code disposes" gate.

This is only what the agent *concludes* (narrative + typed domain fields); it is **not**
what the agent *does* — capability invocations travel a separate ``proposals`` channel
governed by the registry (validate -> approve -> execute). Every emission is validated
against this shape; an invalid one is re-asked up to ``max_retries`` and then the cycle
is parked ``errored`` (logged, last-good state untouched) — never coerced or half-accepted.
Declared fields are also the domain surface the observability stats sample over.

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `fields` | `dict[str, OutputField]` | `{}` | Typed fields merged onto the built-in recommendation/rationale; the key is the field name, projected to consumers as out.<name>. |
| `max_retries` | `int` | `2` | Re-asks on an invalid emission before the cycle is parked as errored. |

## Period

**Enum:** A calendar-aligned measure window (ADR 0004): the *current* day, ISO week or
month, from its start in the bundle's `timezone` up to now. Not a rolling
horizon -- `window: 1d` is the last 24 hours, `period: day` is since local
midnight -- so the two never share a spelling. Closed on purpose (ADR 0007):
a fiscal calendar or a week-start setting waits for a consumer to define it.

**Values:**

- `day` = `day` — local midnight
- `month` = `month` — the 1st at 00:00
- `week` = `week` — Monday 00:00 (ISO 8601)

## Principal

Who/what triggered this cycle — engine-supplied, never model-sourced (unlike
`ActionProposal`, which the model itself proposes). Bound into the policy-gate CEL as
the reserved `actor.*` namespace, in the capability-`condition` context only (there is
no actor in objectives/notifications). Gating on `action.params.<identity>` instead is
an anti-pattern: that field is model-self-reported, not authenticated. See ADR 0003.

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `authenticated` | `bool` | `false` |  |
| `id` | `str` | required |  |
| `kind` | `PrincipalKind` | required |  |
| `roles` | `list[str]` | `[]` |  |

## PrincipalKind

**Enum:** Who/what is acting. A human is one kind — richer human identity (name/prefs/
workspace) is out of Loom's scope and lives in a consumer app above it (e.g. a HUB).

`agent` is a spawned child Loom instance acting as the triggering
principal — e.g. a child's own cycle, or the parent signing off an
`ApprovalMode.parent` decision as a validated action through its own
registry. `_ACTOR_FIELDS` (`contracts/bundle.py`) is read off `Principal`
itself, so this addition needs no extra CEL wiring.

**Values:**

- `adapter` = `adapter`
- `agent` = `agent`
- `human` = `human`
- `schedule` = `schedule`
- `service` = `service`
- `system` = `system`

## RetentionSpec

How the tenant's footprint stays bounded — a fixed-size, downsample-old-data
model (the RRDtool / TSDB tiered-retention pattern). Old full-resolution
observations roll up into aggregates (the *sufficient statistics* a measure needs),
so a standing/invariant goal runs indefinitely under a fixed cap. Distinct from
`memory.token_budget` (context tokens, not disk bytes). See DESIGN.md §7.

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `max_bytes` | `ByteSize` | `500000000` | Tenant-wide disk circuit breaker. Accepts human sizes ('500MB'). |
| `on_full` | `OnFull` | `"compact"` |  |
| `raw_window` | `Duration \| None` | `null` | Keep full-resolution observations this long; beyond it they roll up to sufficient statistics (kept, bounded). None = derive from the longest `MeasureSpec.reach()` (a rolling window plus its offset, or a calendar period's length plus a day), so data a live measure still needs never rolls up; with no bounded measure, rows roll up only when an over-cap `compact` trips. |

## RetrievalMemory

Semantic recall — refused at load.

Semantic recall over the whole observation log — the only policy that runs a
query, so the only one with search knobs. Always uses vectors (needs a
vector-capable backend). Recency decay matters because the log is temporal.

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `fetch_k` | `int` | `40` | Candidate pool retrieved before threshold/decay. |
| `hybrid` | `bool` | `false` | Fuse vector similarity with FTS5/BM25 keyword ranking (RRF). |
| `policy` | `Literal` | required |  |
| `recency_half_life` | `Duration \| None` | `null` | Exponential time-decay half-life on scores; None = pure similarity. The log is temporal, so stale-but-similar rows should sink. |
| `score_threshold` | `float \| None` | `null` | Drop candidates below this cosine similarity. |
| `token_budget` | `int` | `8000` | Max tokens the per-cycle assembled context may occupy. Local-first conservative default, deliberately not model-maxed. |
| `top_k` | `int` | `12` | Final matches assembled into context. |

## RiskTier

**Values:**

- `dangerous` = `dangerous`
- `mutating` = `mutating`
- `read_only` = `read_only`

## RollingWindowMemory

Last N observations verbatim, time-ordered. No summarization, no search.

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `policy` | `Literal` | required |  |
| `token_budget` | `int` | `8000` | Max tokens the per-cycle assembled context may occupy. Local-first conservative default, deliberately not model-maxed. |
| `window` | `int` | `50` | How many recent observations to keep. |

## SessionMode

**Enum:** Whether a coding-agent model keeps one conversation across a bundle's cycles.

**Values:**

- `fresh` = `fresh` — every cycle is a stateless call
- `keep` = `keep` — a cycle after the first resumes the agent's own last session

## Severity

**Enum:** Semantic urgency — deliberately NOT a delivery target.

Routing is per-rule (``NotificationRule.channels``), never severity-based: an
``info`` rule wanted on a phone would otherwise have to be relabelled ``critical``
purely to reach it, which corrupts what the field means, and severity routing has
no way to typo-check a destination at load. See ADR 0010.

**Values:**

- `critical` = `critical`
- `info` = `info`
- `warning` = `warning`

## SourceDurability

**Enum:** Whether the source keeps the raw payload retrievable.

**Values:**

- `durable` = `durable` — raw stays at the source; a raw_ref pointer suffices
- `transient` = `transient` — **reserved**, refused at load; raw disappears; persist it locally at ingest

## StorageBackend

**Enum:** Engine. Postgres (next) also covers Supabase + AWS RDS/Aurora — those are
deployment flavors of Postgres, not separate backends. See DESIGN.md §7.

**Values:**

- `sqlite` = `sqlite`

## StorageConfig

Pluggable persistence. Loom is a *tenant* (see CLAUDE.md conventions): it
confines all DDL/DML to its own namespace and never touches objects it did not
create. Storage owns its own version/migrations, separate from schema_version.
Context: DESIGN.md §7.

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `backend` | `StorageBackend` | `"sqlite"` |  |
| `location` | `Locality` | `"local"` | Enforced guardrail; 'local' refuses remote. |
| `options` | `dict` | `{}` | Engine-specific settings. Only `path` is read; other keys are refused at load. |
| `retention` | `RetentionSpec` | all defaults |  |
| `secret_ref` | `str \| None` | `null` | Vault pointer for remote creds; never inline. Refused at load. |

## StreamSpec

One named record kind inside a multi-stream adapter (ADR 0001 §7): its own
`normalize` recipe (today's `NormalizeSpec`, unchanged) and its own `ingest`
policy — persistence can differ per kind just as parsing does. Declared
under `AdapterConfig.streams` instead of the adapter's top-level
`normalize`/`ingest`, never alongside them (`AdapterConfig._streams_exclusive`).
See `docs/decisions/0001-declarative-adapter-normalization.md` "Streams".

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `ingest` | `IngestSpec` | all defaults |  |
| `normalize` | `NormalizeSpec` | required |  |

## StructuredOutputMode

**Enum:** How structured output is generated, mapped per provider. Validation is
mandatory regardless of method — this only reduces retries. See DESIGN.md §5.

**Values:**

- `grammar` = `grammar` — **reserved**, refused at load; local: constrained decoding (XGrammar/GBNF)
- `native` = `native` — **reserved**, refused at load; cloud: provider structured-output / tool-calling
- `prompt_fallback` = `prompt_fallback` — universal: prompt -> parse -> validate -> retry

## SummaryBufferMemory

Summary + recent verbatim — refused at load.

A rolling summary of everything older, plus the last N verbatim.

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `policy` | `Literal` | required |  |
| `recent` | `int` | `20` | Verbatim recent kept alongside the summary. |
| `token_budget` | `int` | `8000` | Max tokens the per-cycle assembled context may occupy. Local-first conservative default, deliberately not model-maxed. |

## TieredMemory

Default. Layered fidelity: hot (recent observations, full) -> cold (aggregates).

Hot is the last `hot` observations verbatim; cold is the rolled-up statistics of
compacted history (all-time measures), filling what hot left of `token_budget`.
No warm (summarized) tier: summarization is `summary_buffer`'s. Cold embeddings
(`embed_cold`) are refused at load.

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `embed_cold` | `bool` | `false` | Embed the cold tier for semantic recall (needs a vector-capable backend). `true` is refused at load. |
| `hot` | `int` | `20` | Most-recent observations kept at full fidelity. |
| `policy` | `Literal` | `"tiered"` |  |
| `token_budget` | `int` | `8000` | Max tokens the per-cycle assembled context may occupy. Local-first conservative default, deliberately not model-maxed. |

## Transport

**Enum:** How records are *fetched* — orthogonal to how they're normalized.

**Values:**

- `host` = `host` — the embedding host supplies the running Adapter (ADR 0012)
- `mcp` = `mcp` — **reserved**, refused at load; an MCP server subprocess
- `native` = `native` — built-in, in-process Adapter
- `singer` = `singer` — a Singer-compatible tap subprocess

## TriggerMode

**Values:**

- `poll` = `poll`
- `push` = `push` — an app hands records to POST /observations naming the adapter; Loom fetches nothing
- `stream` = `stream` — **reserved**, refused at load

## TriggerSpec

**Fields:** (named as a bundle spells them)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `interval` | `Duration \| None` | `null` | poll mode: cadence hint for the external scheduler (e.g. '5m', '1h'); one heartbeat cycle polls each adapter once, so an interval other than goal.evaluate_every (shorter or longer) is refused at load. |
| `mode` | `TriggerMode` | required |  |
| `options` | `dict` | `{}` | stream/other config. |

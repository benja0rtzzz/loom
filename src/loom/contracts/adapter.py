"""Adapter contract — the input seam.

Native (in-process) adapters implement `Adapter`. External adapters may be any
Singer-compatible tap or MCP server run as a subprocess; a thin shim maps their
records into Envelopes. We depend on the *protocol*, not any vendor codebase.

Normalization is declarative and read by one generic gate (ADR 0001). The gate
guarantees the Envelope **keystone** — `id`, `timestamp`, `type` — deterministically
and *never* from the model (ADR 0001): identity is path/hash-derived, timestamps are
resolved to UTC, type is a declared-vocabulary label. Only `fields` may be
model-sourced (`extract` provenance), which keeps extraction generous and re-runnable
without ever threatening dedup or windowing.

See DESIGN.md §3.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from enum import Enum
from typing import Any
from zoneinfo import available_timezones

from pydantic import BaseModel, ConfigDict, Field, SerializerFunctionWrapHandler, model_serializer, model_validator

from . import process_probe
from .duration import Duration
from .envelope import Envelope


class AuthType(str, Enum):
    none = "none"
    basic = "basic"
    api_token = "api_token"
    oauth2 = "oauth2"


class Transport(str, Enum):
    """How records are *fetched* — orthogonal to how they're normalized."""

    native = "native"  # built-in, in-process Adapter
    singer = "singer"  # a Singer-compatible tap subprocess
    mcp = "mcp"  # an MCP server subprocess
    host = "host"  # the embedding host supplies the running Adapter (ADR 0012)


class SourceDurability(str, Enum):
    """Whether the source keeps the raw payload retrievable."""

    durable = "durable"  # raw stays at the source; a raw_ref pointer suffices
    transient = "transient"  # raw disappears; persist it locally at ingest


class OnConflict(str, Enum):
    """What the observation-log *store* does when a new record's `(source, id)`
    collides with an existing row. Distinct from `IdentitySpec.strategy`: identity is
    *how the key is computed* (a parse concern, stays under `normalize`); `on_conflict`
    is *what persistence does* when two records land on the same key (a storage
    concern). See `docs/decisions/0001-declarative-adapter-normalization.md`.
    """

    update = "update"  # UPSERT: the new payload overwrites the existing row
    ignore = "ignore"  # INSERT-OR-IGNORE: the first-seen row wins; later ones are dropped


class TriggerMode(str, Enum):
    poll = "poll"
    push = "push"  # an app hands records to POST /observations naming the adapter; Loom fetches nothing
    stream = "stream"


class TriggerSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: TriggerMode
    interval: Duration | None = Field(
        default=None,
        description="poll mode: cadence hint for the external scheduler (e.g. '5m', '1h'); "
        "one heartbeat cycle polls each adapter once, so an interval other than "
        "goal.evaluate_every (shorter or longer) is refused at load.",
    )
    options: dict = Field(default_factory=dict, description="stream/other config.")

    @model_validator(mode="before")
    @classmethod
    def _route_is_gone(cls, data: Any) -> Any:
        # A removed field is refused with what replaced it, not left to `extra="forbid"`'s
        # bare "extra inputs are not permitted": a bundle written for a webhook path learns
        # where its records go now (ADR 0007 §7).
        if isinstance(data, dict) and "route" in data:
            raise ValueError(
                "trigger.route is removed: an app hands records to one shared write, "
                "POST /observations (Commands.add_observations in-process), naming the "
                "adapter -- set trigger mode 'push' and remove route"
            )
        return data

    @model_validator(mode="after")
    def _mode_requirements(self) -> TriggerSpec:
        if self.mode is TriggerMode.poll and self.interval is None:
            raise ValueError("trigger mode 'poll' requires an interval")
        if self.mode is TriggerMode.push and self.interval is not None:
            raise ValueError(
                "trigger mode 'push' has no cadence (records arrive when an app posts them): "
                "remove interval"
            )
        return self


class AuthSpec(BaseModel):
    """Auth *method* is declared here; resolved credentials live in the vault.

    Secrets storage is separate from auth method: `secret_ref` is a pointer into
    the encrypted secrets store — credentials are never inlined in a bundle.
    See DESIGN.md §3.
    """

    model_config = ConfigDict(extra="forbid")

    type: AuthType = Field(
        default=AuthType.none,
        description="'none': no credential. 'api_token': the secret_ref's material is passed "
        "through unchanged to the adapter (a Singer tap gets it as its --config file). "
        "'basic'/'oauth2' are refused at load until type-specific auth is built.",
    )
    secret_ref: str | None = Field(
        default=None, description="Vault pointer; required for any non-'none' auth."
    )

    @model_validator(mode="after")
    def _secret_required(self) -> AuthSpec:
        if self.type is not AuthType.none and not self.secret_ref:
            raise ValueError(f"auth type '{self.type.value}' requires a secret_ref")
        if self.type is AuthType.none and self.secret_ref:
            raise ValueError("auth type 'none' must not set a secret_ref (there is no credential)")
        return self


class IdentityStrategy(str, Enum):
    """How the gate derives the deterministic Envelope.id — never model-sourced."""

    content = "content"  # hash of the whole canonical payload (collision-safe default)
    natural_key = "natural_key"  # hash of declared key expressions (incl. a native id)
    ephemeral = "ephemeral"  # random uuid; opt-in, breaks idempotency


class IdentitySpec(BaseModel):
    """Deterministic identity derivation (ADR 0001).

    `content` (default) hashes the whole canonical payload: never merges distinct
    records, correct for append-only events. `natural_key` hashes a declared
    combination that uniquely identifies a record — a native source id is just a
    one-expression natural key. `ephemeral` opts out of idempotency for true
    exactly-once streams with no natural key.
    """

    model_config = ConfigDict(extra="forbid")

    strategy: IdentityStrategy = IdentityStrategy.content
    key: list[str] = Field(
        default_factory=list,
        description="natural_key only: expressions whose combination uniquely identifies a "
        "record. Must be genuinely unique — under-specifying silently drops distinct data.",
    )

    @model_validator(mode="after")
    def _key_matches_strategy(self) -> IdentitySpec:
        if self.strategy is IdentityStrategy.natural_key and not self.key:
            raise ValueError("identity strategy 'natural_key' requires a non-empty key")
        if self.strategy is not IdentityStrategy.natural_key and self.key:
            raise ValueError(
                f"identity 'key' is only valid for strategy 'natural_key', not "
                f"'{self.strategy.value}'"
            )
        return self


class FieldSource(BaseModel):
    """Per-field provenance: exactly one PRIMARY of `literal` | `path` | `extract`.

    `literal` — a constant. `path` — projected deterministically from the raw record.
    `extract` — an instruction the extractor cascade fills from unstructured text
    (model-sourced, re-runnable). Only `fields` may use `extract`; the keystone is
    never extraction-sourced (ADR 0001).

    `fallback_extract` is an OPTIONAL model-based fallback that modifies `path`: it
    fires only when the path resolves to nothing (path-else-extract, the live Gmail
    case — prefer the native `IMPORTANT` label, else infer from text). It is not a
    fourth primary provenance, so it is only valid alongside `path`.
    """

    model_config = ConfigDict(extra="forbid")

    literal: Any | None = None
    path: str | None = None
    extract: str | None = None
    fallback_extract: str | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> FieldSource:
        set_provenances = [
            k for k in ("literal", "path", "extract") if getattr(self, k) is not None
        ]
        if len(set_provenances) != 1:
            raise ValueError(
                "a field source must set exactly one of literal | path | extract"
            )
        if self.fallback_extract is not None and self.path is None:
            raise ValueError(
                "fallback_extract only modifies 'path' (path-else-extract); it requires "
                "'path' to be set"
            )
        return self


class NormalizeMode(str, Enum):
    passthrough = "passthrough"  # dump the whole record into fields (discovery/bootstrap)
    declarative = "declarative"  # per-field provenance (literal | path | extract)
    custom = "custom"  # in-process Python escape hatch
    envelope = "envelope"  # source already emits Envelopes; the gate validates, never builds


class ExtractorCascade(BaseModel):
    """NER-first, SLM-fallback (grammar-constrained), output constrained to the
    target field schema. SLM also carries the cold-start path. See DESIGN.md §3.

    v1 wires exactly one shape: ``slm: inference`` reuses the bundle's own
    ``inference`` model (on a host bundle, the host's transport) to fill
    ``extract``/``fallback_extract`` fields, checked verbatim against ``from``
    before anything is stored (ADR 0001). Any other `slm` value, and `ner` (no
    trained NER path exists yet), are refused at load with a reason
    (``AdapterConfig._refuse_unhonored``) — the gate itself refuses them too,
    as defence in depth (`NormalizeGate.__init__`).
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    ner: str | None = Field(
        default=None, description="Trained NER/token-classifier ref; omitted at cold start."
    )
    slm: str = Field(description="Grammar-constrained SLM ref; the fallback / cold-start path.")
    from_: str = Field(
        alias="from",
        description="Raw-record path (e.g. '$.body_text') holding the free text the model "
        "reads; the check (ADR 0001 §8) verifies each extracted value against this same "
        "text. Required whenever `extractor` is set.",
    )


_ZONE_UNKNOWN = "is not a zone in the IANA tz database"


def _zone_problem(key: str) -> str | None:
    """Why `key` is not a zone this tz database spells, or None when it is one.
    The one check behind `source_timezone`, `Bundle.timezone` and the host's per-cycle
    zone (`safety/zone.py`), so the three can never disagree about a spelling.

    A key passes only when it is in `available_timezones()`, the database's own
    spelling. `ZoneInfo(key)` is not that test: it reads the key as a file path, so on
    a case-insensitive file system (macOS) "europe/paris" resolves and on Linux it
    does not, and one bundle would load on one machine and be refused on the other
    (ADR 0012: same bundle, same answer, or an honest refusal). A wrong-case key is
    refused naming the canonical one. With no database at all nothing loads; that is
    an environment fact the preflight reports, not a bundle error, so a key is
    not refused then -- except a blank one, which is never a zone."""
    if not key:
        return _ZONE_UNKNOWN
    known = available_timezones()
    if not known or key in known:
        return None
    canonical = sorted(k for k in known if k.casefold() == key.casefold())
    if not canonical:
        return _ZONE_UNKNOWN
    return (
        "is spelled in the wrong case for the IANA tz database (its key is "
        f"{' or '.join(map(repr, canonical))}; macOS resolves any case and Linux does "
        "not, so a bundle names the canonical key)"
    )


class NormalizeSpec(BaseModel):
    """Declarative record -> Envelope mapping read by one generic gate; no
    code-per-adapter. The keystone (`identity`/`timestamp`/`type`) is deterministic
    and path- or literal-sourced — never extraction-sourced. Expression language
    (JMESPath/jq/JSONPath) is the engine's concern, not the schema's.
    See ADR 0001 and DESIGN.md §3.

    `envelope` mode is the exception, and the exception is about *where the code runs*,
    not about relaxing the keystone: the source is a separate process that already
    emits Envelopes, so the gate validates instead of building. Loom still owns
    `source` and `ingested_at`, and still rejects any `type` outside the declared
    `catalog` — see ADR 0001 §5.
    """

    model_config = ConfigDict(extra="forbid")

    mode: NormalizeMode = NormalizeMode.passthrough

    # --- keystone: deterministic, never model-sourced ---
    identity: IdentitySpec = Field(default_factory=IdentitySpec)
    timestamp_from: str | None = Field(
        default=None,
        description="Expression -> event time. If unresolved the gate imputes ingested_at "
        "and flags it (Envelope.timestamp_imputed).",
    )
    source_timezone: str | None = Field(
        default=None,
        description="IANA tz used only to resolve *naive* source times to UTC; ignored when "
        "the source is offset-aware. Requires 'timestamp_from' (the event time it resolves) "
        "and a zone key spelled as the tz database spells it ('America/Mexico_City', not "
        "'america/mexico_city': the same bundle must load on every OS).",
    )
    type: str | None = Field(
        default=None, description="Literal observation type (single-type source)."
    )
    type_from: str | None = Field(
        default=None,
        description="Expression -> per-record type (one source, many types). Mutually "
        "exclusive with `type`.",
    )

    # --- declarative payload ---
    fields: dict[str, FieldSource] = Field(
        default_factory=dict,
        description="Envelope.fields by per-field provenance. Read only under mode "
        "'declarative' (passthrough keeps the whole raw record).",
    )
    tags: list[str] = Field(default_factory=list)
    extractor: ExtractorCascade | None = Field(
        default=None, description="Required when any field uses `extract` provenance."
    )

    # --- custom only ---
    handler: str | None = Field(
        default=None, description="'pkg.module:func' escape hatch."
    )

    @model_validator(mode="after")
    def _requirements(self) -> NormalizeSpec:
        if self.mode is NormalizeMode.custom:
            if not self.handler:
                raise ValueError("normalize mode 'custom' requires a handler")
            return self  # the handler owns the whole Envelope, keystone included
        if self.mode is NormalizeMode.envelope:
            # The source is a separate process emitting Envelopes; there is no mapping
            # to declare. Every build-side field is inert here, so setting one is a
            # silent no-op — reject it rather than let a spec lie about what runs.
            inert = [
                name
                for name, unset in (
                    ("identity", self.identity == IdentitySpec()),
                    ("timestamp_from", self.timestamp_from is None),
                    ("source_timezone", self.source_timezone is None),
                    ("type", self.type is None),
                    ("type_from", self.type_from is None),
                    ("fields", not self.fields),
                    ("tags", not self.tags),
                    ("extractor", self.extractor is None),
                    ("handler", self.handler is None),
                )
                if not unset
            ]
            if inert:
                raise ValueError(
                    "normalize mode 'envelope' builds nothing — the source emits Envelopes "
                    f"and the gate only validates them; remove: {', '.join(inert)}"
                )
            return self
        # passthrough / declarative must resolve exactly one type source.
        if bool(self.type) == bool(self.type_from):
            raise ValueError(
                "set exactly one of 'type' (literal) or 'type_from' (per-record expression)"
            )
        if (
            any(
                fs.extract is not None or fs.fallback_extract is not None
                for fs in self.fields.values()
            )
            and self.extractor is None
        ):
            raise ValueError("fields with 'extract' provenance require an extractor cascade")
        # Contradictions, not unbuilt features.
        if self.mode is NormalizeMode.passthrough and self.fields:
            # The gate keeps the raw record whole under passthrough; `fields` is never read.
            raise ValueError(
                "normalize.fields is only read under mode: declarative: set it, or remove fields"
            )
        if self.source_timezone is not None and self.timestamp_from is None:
            raise ValueError(
                "'source_timezone' is only valid with 'timestamp_from' (no event time to "
                "resolve without it): set timestamp_from, or remove source_timezone"
            )
        if self.source_timezone == "":
            # `adapters/gate.py` builds `self._source_tz` with `if spec.source_timezone
            # else None` -- an empty string is falsy, so the gate silently treats it as
            # unset, never attempts `ZoneInfo("")`, and never fails to build. The prior
            # text here ("so the gate cannot be built") claimed a build failure that
            # cannot actually happen for this value; refused anyway (a silent no-op is
            # exactly the kind of inconsistency refused elsewhere, e.g. mode 'envelope'
            # above), but with an accurate reason.
            raise ValueError(
                "source_timezone '' is empty, which the gate treats as unset (falsy) -- "
                "set a zone key such as 'America/Mexico_City', or remove source_timezone"
            )
        problem = None if self.source_timezone is None else _zone_problem(self.source_timezone)
        if problem:
            raise ValueError(
                f"source_timezone {self.source_timezone!r} {problem}: set a zone key such "
                "as 'America/Mexico_City', or remove source_timezone"
            )
        return self


class IngestSpec(BaseModel):
    """Persistence-facing ingest policy for this adapter's records — a different seam
    from `normalize` (raw record -> Envelope, a *parse* concern) and `auth`/`trigger`
    (how records are fetched). `identity` stays under `normalize` because it decides
    *how the key is computed*; `ingest` decides *what the store does* once records
    with that key arrive — `durability` (is raw retrievable at the source, or must
    Loom persist it) and `on_conflict` (UPSERT vs IGNORE on a key collision). See
    `docs/decisions/0001-declarative-adapter-normalization.md` and DESIGN.md §7.
    """

    model_config = ConfigDict(extra="forbid")

    durability: SourceDurability = Field(
        default=SourceDurability.durable,
        description="Whether raw must be persisted locally (transient) or a raw_ref suffices.",
    )
    on_conflict: OnConflict = Field(
        default=OnConflict.update,
        description="Observation-log write policy on an (source, id) collision: "
        "'update' UPSERTs (latest payload wins), 'ignore' keeps the first-seen row.",
    )


class StreamSpec(BaseModel):
    """One named record kind inside a multi-stream adapter (ADR 0001 §7): its own
    `normalize` recipe (today's `NormalizeSpec`, unchanged) and its own `ingest`
    policy — persistence can differ per kind just as parsing does. Declared
    under `AdapterConfig.streams` instead of the adapter's top-level
    `normalize`/`ingest`, never alongside them (`AdapterConfig._streams_exclusive`).
    See `docs/decisions/0001-declarative-adapter-normalization.md` "Streams".
    """

    model_config = ConfigDict(extra="forbid")

    normalize: NormalizeSpec
    ingest: IngestSpec = Field(default_factory=IngestSpec)


# The `options` keys each constructable transport's adapter reads -- the one
# declaration of them (`FilesystemPollAdapter` for `native`, `SingerAdapter` for
# `singer`); any other key would validate and be dropped, so it is refused at
# load. The adapters live above this contract (they import it), so the set lives
# here and `tests/test_refusals.py` pins it against the keys each adapter reads.
# `mcp` has no entry: the transport itself is refused. `host` reads none either --
# the host supplies the running adapter, so Loom never constructs anything from
# `options` for it (ADR 0012); any key set there is as unhonored as a typo.
# `stream_from` (native only): a JSONPath selecting each record's stream
# name, read only when `streams` is declared -- Singer routes by its own
# `RECORD.stream` instead, and a `host` adapter names its stream in code, so
# neither transport needs a bundle option for it.
HONORED_OPTIONS: dict[Transport, frozenset[str]] = {
    Transport.native: frozenset({"path", "pattern", "recursive", "format", "stream_from"}),
    Transport.singer: frozenset({"command", "stream", "state_path"}),
    Transport.host: frozenset(),
}

# The `options.format` values `FilesystemPollAdapter` reads; any other fails its
# constructor, so it is refused at load. Declared here for the same reason as
# `HONORED_OPTIONS`, and pinned the same way (`tests/test_refusals.py`).
NATIVE_FORMATS: frozenset[str] = frozenset({"text", "json"})


class AdapterConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    transport: Transport = Field(
        default=Transport.native,
        description="How records are fetched; orthogonal to normalization. A `trigger: push` "
        "adapter fetches nothing (an app hands it records), so it declares none: leave this out.",
    )
    ingest: IngestSpec | None = Field(
        default=None,
        description="Persistence policy for this adapter's records: durability + on_conflict. "
        "Set only when `streams` is empty (today's single-recipe path; `None` there means "
        "today's defaults); refused alongside a non-empty `streams`, which carries its own "
        "ingest per stream instead.",
    )
    auth: AuthSpec = Field(default_factory=AuthSpec)
    trigger: TriggerSpec
    normalize: NormalizeSpec | None = Field(
        default=None,
        description="Today's single-recipe path; set this or `streams` (never neither, never "
        "both). `None` only when `streams` is non-empty, which carries its own normalize per "
        "stream instead.",
    )
    streams: dict[str, StreamSpec] = Field(
        default_factory=dict,
        description="stream name -> its own normalize/ingest recipe, declared instead "
        "of the top-level `normalize`/`ingest`, never alongside them. One fetch per adapter "
        "per cycle; each record is routed to its stream's recipe by name (Singer's own "
        "`RECORD.stream`, native's `options.stream_from` JSONPath, a host adapter's own code) "
        "and stored with source '<adapter>.<stream>' -- its own (source, id) space. A record "
        "naming an undeclared stream is skipped, never stored: counted per cycle and kept "
        "durably with it (ADR 0005 §6), never silently lost. '.' is "
        "refused in both adapter and stream names (it is how a stored source is split back "
        "apart). Empty (default) keeps today's single-normalize adapter unchanged; a "
        "`trigger: push` adapter declares none.",
    )
    catalog: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description="Declared field schema per type: each value is a field map ({field "
        "name: type}). The keys are the type vocabulary the gate enforces, so a literal "
        "`normalize.type` must be one of them. The top-level field names across every "
        "adapter's entries are the field vocabulary a measure's `field`/`group_by` "
        "`fields.<name>` must name, refused at load otherwise (checked when every "
        "adapter declares one).",
    )
    options: dict = Field(
        default_factory=dict,
        description="Adapter-specific settings; keys the transport's adapter does not "
        "read are refused at load (`HONORED_OPTIONS`), and so is a missing required one: "
        "'native' needs `path`, 'singer' a non-empty `command` argv list. A native "
        "`format` must be one it reads (`NATIVE_FORMATS`). A `trigger: push` adapter takes none.",
    )

    @model_serializer(mode="wrap")
    def _push_dumps_no_transport(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # A push adapter may set no transport, so its dump must not carry the default one:
        # what a bundle dumps loads again.
        data = handler(self)
        if self.trigger.mode is TriggerMode.push:
            data.pop("transport", None)
        return data

    def recipes(self) -> list[tuple[str, NormalizeSpec, IngestSpec]]:
        """(label, normalize, ingest) pairs: the single top-level pair (label
        '') when `streams` is empty -- today's path, byte-identical messages --
        or each declared stream's own pair (label = stream name) when it isn't,
        never both (`_streams_exclusive`). The per-recipe load-time checks below
        and `config.preflight` iterate it, so no reader of an adapter's recipe
        can forget that a streams-only adapter has no top-level `normalize`."""
        if self.streams:
            return [(name, s.normalize, s.ingest) for name, s in self.streams.items()]
        assert self.normalize is not None  # `_streams_exclusive` refuses the alternative
        return [("", self.normalize, self.ingest if self.ingest is not None else IngestSpec())]

    @model_validator(mode="after")
    def _streams_exclusive(self) -> AdapterConfig:
        # Value-based throughout (never `model_fields_set`): a full `model_dump`
        # always carries every field at its concrete value, including an unset
        # `streams: {}` or `ingest: null` -- a presence check would see those as
        # "declared" on the JSON round-trip every bundle is held to, condemning
        # an adapter that never touched streams at all. `None`/`{}` are the
        # unset values by construction, so comparing against them is round-trip
        # safe where `model_fields_set` is not.
        #
        # A stored source is `<adapter>.<stream>`, split back apart on the
        # first '.' (`core/loop.py`) -- '.' must never appear in either half,
        # or that split is ambiguous (illegal states unspellable, ADR 0007).
        if "." in self.name:
            raise ValueError(f"adapter name {self.name!r} must not contain '.'")
        if not self.streams:
            if self.normalize is None:
                raise ValueError(
                    f"adapter '{self.name}': declares neither normalize nor streams -- set "
                    "one (a single recipe, or named streams, each with its own)"
                )
            return self
        bad_names = sorted(n for n in self.streams if "." in n)
        if bad_names:
            raise ValueError(
                f"adapter '{self.name}': stream name(s) {bad_names} must not contain '.'"
            )
        both = [
            name
            for name, value in (("normalize", self.normalize), ("ingest", self.ingest))
            if value is not None
        ]
        if both:
            raise ValueError(
                f"adapter '{self.name}': declares streams and also sets top-level {both} -- "
                "an adapter declares one normalize/ingest recipe or several (streams), never "
                f"both: remove the top-level {' and '.join(both)}, or remove streams"
            )
        if "stream" in self.options:
            raise ValueError(
                f"adapter '{self.name}': declares streams and also options.stream -- one way "
                "to select a stream, not two: remove options.stream, or remove streams"
            )
        return self

    @model_validator(mode="after")
    def _envelope_needs_catalog(self) -> AdapterConfig:
        # An envelope-native source supplies its own `type`, so the declared catalog is
        # the only thing standing between it and an undeclared type silently entering
        # the log. Without a catalog there is nothing to check it against.
        for label, normalize, _ in self.recipes():
            if normalize.mode is NormalizeMode.envelope and not self.catalog:
                where = f"adapter '{self.name}'" + (f" stream '{label}'" if label else "")
                raise ValueError(
                    f"{where}: normalize mode 'envelope' requires a non-empty "
                    "catalog — it is the declared type vocabulary the gate validates against"
                )
        return self

    @model_validator(mode="after")
    def _refuse_unhonored(self) -> AdapterConfig:
        # A field validates only if the runtime honors it (ADR 0007 §7). Every
        # entry lists at once; when a mechanism ships, deleting its line is the
        # un-refusal.
        refused: list[str] = []
        if self.transport is Transport.mcp:
            refused.append("transport 'mcp' has no runtime reader yet")
        if self.trigger.mode is TriggerMode.stream:
            refused.append("trigger.mode 'stream' has no runtime reader yet")
        if self.trigger.options:
            refused.append("trigger.options has no runtime reader yet")
        # Native reads no credential at all, so its auth is a contradiction
        # (`_constructor_parity`), not this unbuilt feature.
        if self.auth.type in (AuthType.basic, AuthType.oauth2) and (
            self.transport is not Transport.native
        ):
            refused.append(
                f"auth.type {self.auth.type.value!r}: type-specific auth (encoding/refresh) is "
                "not built -- declare api_token to pass the secret through"
            )
        for label, normalize, ingest in self.recipes():
            where = f"stream '{label}': " if label else ""
            if ingest.durability is SourceDurability.transient:
                refused.append(
                    f"{where}ingest.durability 'transient' has no runtime reader yet"
                )
            if normalize.mode is NormalizeMode.custom:
                refused.append(f"{where}normalize.mode 'custom' has no runtime reader yet")
            if normalize.handler is not None:
                refused.append(f"{where}normalize.handler has no runtime reader yet")
            if normalize.extractor is not None:
                # v1 wires exactly one cascade shape: `slm: inference`, no `ner`
                # (no trained NER path exists). Anything else is refused -- `extract`/
                # `fallback_extract` fields themselves are honored once the cascade is;
                # see `_extract_fields_need_checkable_catalog_types` for the extraction check.
                if normalize.extractor.ner is not None:
                    refused.append(
                        f"{where}normalize.extractor.ner has no runtime reader yet"
                    )
                if normalize.extractor.slm != "inference":
                    refused.append(
                        f"{where}normalize.extractor.slm {normalize.extractor.slm!r} has no "
                        "runtime reader yet -- only 'inference' (reuse the bundle's own "
                        "inference model) is honored in v1"
                    )
        honored = HONORED_OPTIONS.get(self.transport)
        if honored is not None and (unread := sorted(set(self.options) - honored)):
            refused.append(
                f"options {unread} are not read by transport '{self.transport.value}' "
                f"(it reads {sorted(honored)}) -- remove them"
            )
        if refused:
            raise ValueError(
                f"refused at load -- adapter '{self.name}' declares what the runtime does "
                "not honor: " + "; ".join(refused)
            )
        return self

    @model_validator(mode="after")
    def _extractor_needs_an_extract_field(self) -> AdapterConfig:
        # The converse of `NormalizeSpec._requirements` (extract fields need an
        # extractor): an extractor no field uses never runs, so it is refused --
        # ADR 0001 §5, "a spec must not describe work that never runs". Defined after
        # `_refuse_unhonored` so a cascade shape the runtime does not honor is
        # refused for that reason first. A contradiction.
        for label, spec, _ in self.recipes():
            if spec.extractor is not None and not any(
                fs.extract is not None or fs.fallback_extract is not None
                for fs in spec.fields.values()
            ):
                where = f"adapter '{self.name}'" + (f" stream '{label}'" if label else "")
                raise ValueError(
                    f"{where}: normalize.extractor is declared but no field uses "
                    "`extract` or `fallback_extract`, so it would never run: remove the "
                    "extractor, or give a field an `extract` instruction"
                )
        return self

    @model_validator(mode="after")
    def _extract_fields_need_checkable_catalog_types(self) -> AdapterConfig:
        # ADR 0001 §8: the check only knows how to verify
        # a string (verbatim, case/whitespace-insensitive) or a number (grouping/
        # decimal/currency normalized) against the source text, so an extract-
        # provenance field needs a 'string'/'number' catalog type to be checkable
        # at all -- a field the catalog never declares (nothing to constrain or
        # check the model's answer against) is exactly as uncheckable as a wrong
        # type, so both are refused here, not merely held at runtime. A
        # contradiction, not an unbuilt feature (the reason says how to fix the
        # bundle). Runs after
        # `_refuse_unhonored` (definition order decides which `ValueError` a
        # chained `@model_validator` raises first, CLAUDE.md "verified, not
        # asserted" -- confirmed empirically, not assumed): an adapter whose
        # extractor cascade itself is unhonored (wrong `slm`, a declared `ner`)
        # is refused for that primary reason first, this check only reached once
        # the cascade itself is honored (`tests/test_refusals.py`'s
        # `extract`/`fallback_extract`/`extractor_alone`/`extractor_ner` cases
        # declare no catalog on purpose, to isolate that earlier refusal).
        # Declared across every catalog type entry (not just the one this
        # adapter's own `normalize.type` names): a multi-type adapter may check
        # the field under one type and leave it untyped for another, which the
        # runtime fallback (`core/loop.py::_resolve_extraction`'s own
        # `_catalog_type` lookup, scoped to one record's resolved type) still
        # holds per record rather than guessing.
        for label, spec, _ in self.recipes():
            extract_fields = sorted(
                name
                for name, fs in spec.fields.items()
                if fs.extract is not None or fs.fallback_extract is not None
            )
            if not extract_fields:
                continue
            no_type: list[str] = []
            wrong_type: list[str] = []
            for name in extract_fields:
                # A list, not a set: a catalog type value is `Any`, and an unhashable
                # one (a list, a mapping) must be refused below, not crash with a bare
                # `TypeError` -- `in` on a tuple compares by equality, never by hash.
                declared = [
                    field_map[name] for field_map in self.catalog.values() if name in field_map
                ]
                if not declared:
                    no_type.append(name)
                elif any(t not in ("string", "number") for t in declared):
                    wrong_type.append(name)
            if no_type or wrong_type:
                reasons = []
                if no_type:
                    reasons.append(f"fields {no_type} have no catalog type declared at all")
                if wrong_type:
                    reasons.append(
                        f"fields {wrong_type} declare a catalog type other than 'string'/'number'"
                    )
                where = f"adapter '{self.name}'" + (f" stream '{label}'" if label else "")
                raise ValueError(
                    f"{where}: extract provenance needs a 'string' or 'number' "
                    "catalog type to be checkable -- " + "; ".join(reasons) + ": declare one in "
                    "catalog, or stop extracting the field"
                )
        return self

    @model_validator(mode="after")
    def _constructor_parity(self) -> AdapterConfig:
        # What each adapter constructor refuses (`FilesystemPollAdapter`,
        # `SingerAdapter`), mirrored here: it is a bundle error, not an environment
        # fact, so it fails the load instead of skipping every cycle or
        # crashing the build. `tests/test_refusals.py` pins the parity.
        if self.trigger.mode is TriggerMode.push:
            # Records are handed in (`core/intake.py`) and nothing is fetched: a push adapter
            # reads no transport, option or stream, and no credential. Each spelling is refused
            # rather than left to do nothing (ADR 0007 §7).
            if "transport" in self.model_fields_set:
                raise ValueError(
                    f"adapter '{self.name}': trigger mode 'push' hands records in and Loom "
                    f"fetches nothing for it, so transport {self.transport.value!r} cannot be "
                    "honored: remove transport"
                )
            if self.options:
                raise ValueError(
                    f"adapter '{self.name}': trigger mode 'push' reads no options, so options "
                    f"{sorted(self.options)} cannot be honored: remove them"
                )
            if self.streams:
                raise ValueError(
                    f"adapter '{self.name}': trigger mode 'push' takes one recipe, so streams "
                    f"{sorted(self.streams)} cannot be honored: remove streams, or declare one "
                    "push adapter per source"
                )
            if self.auth.type is not AuthType.none:
                raise ValueError(
                    f"adapter '{self.name}': trigger mode 'push' reads no credential, so "
                    f"auth.type {self.auth.type.value!r} cannot be honored: remove auth"
                )
            return self
        if self.transport is Transport.native:
            if not self.options.get("path"):
                raise ValueError(
                    f"adapter '{self.name}': transport 'native' requires options.path, the "
                    "directory it polls: set it"
                )
            if self.auth.type is not AuthType.none:
                raise ValueError(
                    f"adapter '{self.name}': transport 'native' reads no credential, so "
                    f"auth.type {self.auth.type.value!r} cannot be honored: remove auth"
                )
            fmt = self.options.get("format")
            if "format" in self.options and not (isinstance(fmt, str) and fmt in NATIVE_FORMATS):
                raise ValueError(
                    f"adapter '{self.name}': options.format {fmt!r} is not a format "
                    f"transport 'native' reads: set one of {sorted(NATIVE_FORMATS)}, or "
                    "remove it (default 'text')"
                )
            if self.streams and not self.options.get("stream_from"):
                raise ValueError(
                    f"adapter '{self.name}': declares streams, and transport 'native' routes "
                    "by options.stream_from (a JSONPath selecting each record's stream): set it"
                )
            if not self.streams and "stream_from" in self.options:
                raise ValueError(
                    f"adapter '{self.name}': options.stream_from only applies when the "
                    "adapter declares streams: declare streams, or remove stream_from"
                )
        if self.transport is Transport.singer:
            command = self.options.get("command")
            if not (
                isinstance(command, list) and command and all(isinstance(c, str) for c in command)
            ):
                raise ValueError(
                    f"adapter '{self.name}': transport 'singer' requires options.command, a "
                    "non-empty list of argv strings launching the tap: set it"
                )
            # Validates and then crashes on this Python's first real `fetch()`
            # (iOS, PEP 730) unless refused here instead (process_probe.py
            # explains the probe).
            if not process_probe.can_start_processes():
                raise ValueError(
                    f"adapter '{self.name}': transport 'singer' launches a tap "
                    "subprocess, but this Python can't start one -- refused at "
                    "load instead of crashing on the first fetch"
                )
        if self.transport is Transport.host and self.auth.type is not AuthType.none:
            raise ValueError(
                f"adapter '{self.name}': transport 'host' reads no credential here "
                "-- the host supplies the running adapter and its own auth, so "
                f"auth.type {self.auth.type.value!r} cannot be honored: remove auth"
            )
        return self

    @model_validator(mode="after")
    def _refuse_inert(self) -> AdapterConfig:
        # Declarations that validate and then never act. Contradictions, not
        # unbuilt features, so the reason says how to fix the bundle.
        # `type_from` stays unchecked: its type is per-record data.
        for label, spec, ingest in self.recipes():
            where = f"'{self.name}'" + (f" stream '{label}'" if label else "")
            if (
                ingest.on_conflict is OnConflict.ignore
                and spec.identity.strategy is IdentityStrategy.ephemeral
            ):
                raise ValueError(
                    f"adapter {where}: ingest.on_conflict 'ignore' never acts under "
                    "normalize.identity.strategy 'ephemeral' (every record gets a fresh random "
                    "id, so no two collide): use identity strategy content or natural_key, or "
                    "remove on_conflict"
                )
            if self.trigger.mode is TriggerMode.push and spec.identity.strategy is IdentityStrategy.ephemeral:
                raise ValueError(
                    f"adapter {where}: trigger mode 'push' with identity strategy 'ephemeral' cannot "
                    "make a resend a no-op (every record gets a fresh random id, so a resent record "
                    "is stored again): use identity strategy natural_key or content"
                )
            if self.catalog and spec.type is not None and spec.type not in self.catalog:
                raise ValueError(
                    f"adapter {where}: normalize.type {spec.type!r} is not a type its "
                    f"catalog declares {sorted(self.catalog)}, so the gate rejects every "
                    "record: add it to catalog, or set type to one catalog declares"
                )
        return self


class SkippedRecord(BaseModel):
    """One record `Adapter.fetch()` declined to route into the observation log:
    its stream name is not among the adapter's declared `streams` (ADR 0001 §7). A
    stream-routed `fetch()` yields this instead of an `Envelope` so the skip
    reaches `core.loop._consume` through the normal return channel -- never
    adapter instance state (CLAUDE.md "no state outlives the call that set it:
    values pass explicitly") -- which tallies it per adapter and stream and
    stores the tally durably with the cycle (`cycle_skips`, ADR 0005 §6).

    `stream` is the name the record carried, `''` when it named none.
    `record_id` is what the record would have been given under the default
    `content` identity (`adapters.gate.content_id`): an undeclared stream has no
    identity recipe, so that hash is the one id every transport can name, and it
    is the id the record takes if its stream is declared later.
    """

    model_config = ConfigDict(extra="forbid")

    stream: str
    record_id: str


class Adapter(ABC):
    """Lifecycle: discover -> healthcheck -> fetch/stream."""

    config: AdapterConfig

    @abstractmethod
    async def discover(self) -> dict[str, Any]:
        """Return the field-schema catalog (type -> field schema) this adapter can produce."""

    @abstractmethod
    async def healthcheck(self) -> bool:
        """Return True if the source is reachable and configured correctly."""

    @abstractmethod
    def fetch(self) -> AsyncIterator[Envelope | SkippedRecord]:
        """Yield normalized observations (drives poll/stream triggers); a
        `SkippedRecord` marks one record whose stream was not declared."""

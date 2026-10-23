"""Adapter contract — the input seam.

Native (in-process) adapters implement `Adapter`. An external adapter is a
Singer-compatible tap run as a subprocess (an MCP server is reserved and refused at
load); a thin shim maps its records into Envelopes. We depend on the *protocol*, not any
vendor codebase.

Normalization is declarative and read by one generic gate (ADR 0001). The gate
guarantees the Envelope **keystone** — `id`, `timestamp`, `type` — deterministically
and *never* from the model (ADR 0001): identity is path/hash-derived, timestamps are
resolved to UTC, type is a declared-vocabulary label. Only `fields` may be
model-sourced (`extract` provenance), which keeps extraction generous and re-runnable
without ever threatening dedup or windowing.

See DESIGN.md §3.
"""

from __future__ import annotations

import functools
import re
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from enum import Enum
from pathlib import PurePath
from typing import Any, Literal, get_args
from zoneinfo import available_timezones

from jsonpath_ng import parse as _parse_jsonpath
from jsonpath_ng.exceptions import JSONPathError
from jsonpath_ng.jsonpath import JSONPath
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    ValidationError,
    field_validator,
    model_serializer,
    model_validator,
)

from . import process_probe
from .envelope import Envelope


@functools.lru_cache(maxsize=4096)
def compile_jsonpath(expression: str) -> JSONPath:
    """The compiled JSONPath for `expression`, or a `ValueError` saying it is not one.
    The one parse behind every path a recipe names: the contract checks each at load, so
    a spelling the gate could not compile is refused before any adapter is built, and the
    gate reads the same compiled object. Only a success is kept (a failure raises each
    time); a compiled path is read-only, so sharing it is safe."""
    try:
        return _parse_jsonpath(expression)
    except JSONPathError as exc:
        raise ValueError(f"{expression!r} is not a JSONPath ({exc})") from exc


class AuthType(str, Enum):
    none = "none"  # no credential: nothing is resolved or handed to the adapter
    basic = "basic"  # type-specific auth (encoding, refresh) is not built
    api_token = "api_token"  # the stored secret text is handed to a Singer tap unchanged, as its --config file
    oauth2 = "oauth2"  # type-specific auth (encoding, refresh) is not built


class Transport(str, Enum):
    """How records are *fetched* — orthogonal to how they're normalized."""

    native = "native"  # the built-in directory poller: one record per file under options.path
    singer = "singer"  # a Singer-compatible tap run as a subprocess, once per cycle
    mcp = "mcp"  # an MCP server subprocess is not built
    host = "host"  # the embedding host supplies the running Adapter (ADR 0012)


class SourceDurability(str, Enum):
    """Whether Loom keeps a raw copy of each record at ingest."""

    durable = "durable"  # the only value that loads: Loom stores what the recipe builds and keeps no separate raw copy
    transient = "transient"  # a local raw copy at ingest is not built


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
    poll = "poll"  # Loom fetches the adapter once per cycle, so goal.evaluate_every sets how often
    push = "push"  # an app hands records to POST /observations naming the adapter; Loom fetches nothing
    stream = "stream"  # a long-running source is not built


_REMOVED_TRIGGER_KEYS = {
    "route": "trigger.route is removed: an app hands records to one shared write, "
    "POST /observations (Commands.add_observations in-process), naming the "
    "adapter -- set trigger mode 'push' and remove route",
    "interval": "trigger.interval is removed: one heartbeat job runs every cycle and polls each "
    "adapter once, so goal.evaluate_every alone sets the cadence -- remove interval",
}


class TriggerSpec(BaseModel):
    """When an adapter runs. There is no per-adapter cadence: a heartbeat cycle fetches
    every `poll` adapter once, so `goal.evaluate_every` alone sets how often."""

    model_config = ConfigDict(extra="forbid")

    mode: TriggerMode = Field(
        description="'poll': Loom fetches this adapter once per cycle. 'push': an app hands "
        "records in (`POST /observations`, `Commands.add_observations`) and Loom fetches nothing, "
        "so the adapter sets no transport, options, streams or credential. 'stream' is "
        "refused at load until it is built."
    )
    options: dict = Field(
        default_factory=dict,
        description="Reserved, with no reader: a non-empty value is refused at load; `{}` is "
        "the only value that loads and does nothing.",
    )

    @model_validator(mode="before")
    @classmethod
    def _removed_keys(cls, data: Any) -> Any:
        # A removed field is refused with what replaced it, not left to `extra="forbid"`'s
        # bare "extra inputs are not permitted": a bundle written for a webhook path or a
        # per-adapter cadence learns what governs now (ADR 0007 §7).
        if isinstance(data, dict):
            gone = [reason for key, reason in _REMOVED_TRIGGER_KEYS.items() if key in data]
            if gone:
                raise ValueError("; ".join(gone))
        return data


# One secret reference: `vault://<namespace>/<name>`, each part letters, digits, '_' or '-'.
# No '.' in the charset, so '..' has no spelling. `secrets/file_backend.py` resolves the same
# spelling; `tests/test_adapter_load.py` pins that everything accepted here resolves there.
_VAULT_REF_RE = re.compile(r"vault://[A-Za-z0-9_-]+/[A-Za-z0-9_-]+")

# One path segment: starts with a letter, digit or '_' (so never '.' or '..'), no separators.
# Holds every name that becomes a folder or file name: a bundle's (its store file, and its
# workspace folder), the method of a `workspace: true` capability (ADR 0008 §1), and an
# adapter's (the stored `source`, and a Singer tap's bookmark file).
_PATH_SEGMENT_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")


class AuthSpec(BaseModel):
    """Auth *method* is declared here; resolved credentials live in the vault.

    Secrets storage is separate from auth method: `secret_ref` is a pointer into
    Loom's secret store (v0: files only the owner can read, ADR 0008) — credentials are
    never inlined in a bundle. See DESIGN.md §3.
    """

    model_config = ConfigDict(extra="forbid")

    type: AuthType = Field(
        default=AuthType.none,
        description="'none': no credential. 'api_token': at each fetch the secret_ref's stored "
        "text is written to a private temporary file and handed to the Singer tap as its "
        "`--config` file, unchanged (whatever the tap reads: a token, or a JSON document); it is "
        "honored for transport 'singer' only and refused on 'native', 'host' and 'push' "
        "adapters, which read no credential. 'basic' and 'oauth2' are refused at load until "
        "type-specific auth is built.",
    )
    secret_ref: str | None = Field(
        default=None,
        description="Pointer to the stored credential, spelled `vault://<namespace>/<name>` "
        "(letters, digits, '_' and '-' in each part) and checked at load. Required when `type` "
        "is not 'none' and refused when it is. Resolved at each fetch; a secret that is missing "
        "or unreadable makes that adapter yield nothing for the cycle, logged, never a "
        "cycle failure.",
    )

    @model_validator(mode="after")
    def _secret_required(self) -> AuthSpec:
        if self.type is not AuthType.none and not self.secret_ref:
            raise ValueError(f"auth type '{self.type.value}' requires a secret_ref")
        if self.type is AuthType.none and self.secret_ref:
            raise ValueError("auth type 'none' must not set a secret_ref (there is no credential)")
        if self.secret_ref is not None and not _VAULT_REF_RE.fullmatch(self.secret_ref):
            raise ValueError(
                f"secret_ref {self.secret_ref!r} must be spelled 'vault://<namespace>/<name>' "
                "(letters, digits, '_' and '-' in each part): the secret store resolves no other "
                "spelling, so every fetch would fail"
            )
        return self


class IdentityStrategy(str, Enum):
    """How the gate derives the deterministic Envelope.id — never model-sourced."""

    content = "content"  # hash of the whole canonical payload (collision-safe default)
    natural_key = "natural_key"  # hash of declared key expressions (incl. a native id)
    ephemeral = "ephemeral"  # random uuid per record: nothing dedups, so every poll stores every record again; opt-in


class IdentitySpec(BaseModel):
    """Deterministic identity derivation (ADR 0001).

    `content` (default) hashes the whole canonical payload: never merges distinct
    records, correct for append-only events. `natural_key` hashes a declared
    combination that uniquely identifies a record — a native source id is just a
    one-expression natural key. `ephemeral` opts out of idempotency for true
    exactly-once streams with no natural key.
    """

    model_config = ConfigDict(extra="forbid")

    strategy: IdentityStrategy = Field(
        default=IdentityStrategy.content,
        description="How `Envelope.id` is derived: 'content' hashes the whole record, "
        "'natural_key' hashes the `key` expressions' values, 'ephemeral' draws a random id so "
        "nothing dedups. 'ephemeral' is refused with `on_conflict: ignore` (no two ids collide) "
        "and on a push adapter (a resend would be stored again). Inert in envelope mode, where "
        "the tap supplies the id.",
    )
    key: list[str] = Field(
        default_factory=list,
        description="natural_key only (refused with any other strategy, and required for it): "
        "JSONPath expressions, each checked at load, whose values together identify a record. "
        "Must be genuinely unique — under-specifying silently drops distinct data. A record in "
        "which any expression resolves to nothing is rejected, never stored under a partial key.",
    )

    @field_validator("key")
    @classmethod
    def _key_paths_compile(cls, key: list[str]) -> list[str]:
        for expression in key:
            compile_jsonpath(expression)
        return key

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
    fires only when the path resolves to nothing (path-else-extract: take the source's own
    value, such as a mail connector's priority label, else infer it from the text). It is
    not a fourth primary provenance, so it is only valid alongside `path`.
    """

    model_config = ConfigDict(extra="forbid")

    literal: Any | None = Field(
        default=None,
        description="A constant stored as the field's value in every record. Any JSON value "
        "except null: null is how a field says it is unset, so `literal: null` sets no source "
        "and is refused like an empty field. Exactly one of `literal`, `path`, `extract`.",
    )
    path: str | None = Field(
        default=None,
        description="A JSONPath, compiled at load, resolved against each raw record; a record "
        "it resolves nothing in simply lacks the field (unless `fallback_extract` is set). "
        "Exactly one of `literal`, `path`, `extract`.",
    )
    extract: str | None = Field(
        default=None,
        description="An instruction (not blank) for the extractor cascade to fill this field from the "
        "text at `extractor.from`, checked against that text before anything is stored. "
        "Needs `normalize.extractor` and a 'string' or 'number' catalog type for the field. "
        "Exactly one of `literal`, `path`, `extract`.",
    )
    fallback_extract: str | None = Field(
        default=None,
        description="An instruction (not blank) used only when `path` resolves to nothing in a "
        "record: the cascade then fills the field as `extract` would. Requires `path`, "
        "`normalize.extractor` and a 'string' or 'number' catalog type.",
    )

    @field_validator("path")
    @classmethod
    def _path_compiles(cls, path: str | None) -> str | None:
        if path is not None:
            compile_jsonpath(path)
        return path

    @field_validator("extract", "fallback_extract")
    @classmethod
    def _instruction_not_blank(cls, instruction: str | None) -> str | None:
        if instruction is not None and not instruction.strip():
            raise ValueError(
                "the instruction is blank, so the model would be asked for nothing and every "
                "record would end unextracted: say what to extract, or remove the field"
            )
        return instruction

    @model_validator(mode="after")
    def _exactly_one(self) -> FieldSource:
        set_provenances = [
            k for k in ("literal", "path", "extract") if getattr(self, k) is not None
        ]
        if len(set_provenances) != 1:
            raise ValueError(
                "a field source must set exactly one of literal | path | extract "
                "(`literal: null` sets none: null is not a value)"
            )
        if self.fallback_extract is not None and self.path is None:
            raise ValueError(
                "fallback_extract only modifies 'path' (path-else-extract); it requires "
                "'path' to be set"
            )
        return self


class NormalizeMode(str, Enum):
    passthrough = "passthrough"  # the whole raw record becomes the fields; `fields` is refused
    declarative = "declarative"  # per-field provenance (literal | path | extract)
    custom = "custom"  # an in-process Python handler is not built
    envelope = "envelope"  # source already emits Envelopes; the gate validates, never builds


class ExtractorCascade(BaseModel):
    """The model-assisted fill for `extract` and `fallback_extract` fields. One shape is
    built: ``slm: inference`` sends one prompt per record to the bundle's own ``inference``
    model (whichever provider that names, of any size; on a host bundle, the host's
    transport), carrying a JSON Schema of the fields wanted, and stores a value only when the
    check finds it in the text at ``from`` (ADR 0001 §8). There is no NER stage and no
    grammar-constrained decoding: ``ner`` and any other `slm` are refused at load
    (``AdapterConfig._refuse_unhonored``), and the gate refuses them too, as defence in
    depth (`NormalizeGate.__init__`).
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    ner: str | None = Field(
        default=None,
        description="Reserved: no NER stage exists, so any value is refused at load.",
    )
    slm: str = Field(
        description="Must be 'inference': the extraction call goes to the bundle's own "
        "`inference` model, as a prompt carrying a JSON Schema (not grammar-constrained, and "
        "not necessarily a small model). Any other value is refused at load."
    )
    from_: str = Field(
        alias="from",
        description="A JSONPath, compiled at load, to the raw-record text the model reads; the "
        "check (ADR 0001 §8) verifies each extracted value against this same text. A record "
        "where it resolves to no text leaves its extract fields unextracted. Required "
        "whenever `extractor` is set.",
    )

    @field_validator("from_")
    @classmethod
    def _from_compiles(cls, expression: str) -> str:
        compile_jsonpath(expression)
        return expression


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

    mode: NormalizeMode = Field(
        default=NormalizeMode.passthrough,
        description="How the gate builds an Envelope: 'passthrough' keeps the whole raw record "
        "as the fields (and refuses `fields`); 'declarative' builds them from `fields`; "
        "'envelope' validates a source's own Envelopes and builds nothing (every build-side "
        "field is refused, and the adapter needs a non-empty `catalog`); 'custom' is refused "
        "at load until it is built.",
    )

    # --- keystone: deterministic, never model-sourced ---
    identity: IdentitySpec = Field(
        default_factory=IdentitySpec,
        description="How the Envelope id is derived (see IdentitySpec); it must stay at its "
        "default in envelope mode, where the tap supplies the id.",
    )
    timestamp_from: str | None = Field(
        default=None,
        description="A JSONPath, compiled at load, to the event time: an ISO-8601 string, or "
        "epoch seconds or milliseconds. When it resolves to nothing readable the gate imputes "
        "ingested_at and flags it (Envelope.timestamp_imputed); so it does for a time with no "
        "offset when `source_timezone` is unset.",
    )
    source_timezone: str | None = Field(
        default=None,
        description="IANA tz used only to resolve *naive* source times to UTC; ignored when "
        "the source is offset-aware. Requires 'timestamp_from' (the event time it resolves) "
        "and a zone key spelled as the tz database spells it ('America/Mexico_City', not "
        "'america/mexico_city': the same bundle must load on every OS).",
    )
    type: str | None = Field(
        default=None,
        description="The observation type every record of this recipe gets (a single-type "
        "source); not blank. Exactly one of `type` and `type_from` (outside envelope mode). "
        "When the adapter declares a `catalog`, it must be one of its types.",
    )
    type_from: str | None = Field(
        default=None,
        description="A JSONPath, compiled at load, to each record's type (one source, many "
        "types). A record where it resolves to no non-empty string, or to a type a declared "
        "`catalog` lacks, is rejected. Mutually exclusive with `type`.",
    )

    # --- declarative payload ---
    fields: dict[str, FieldSource] = Field(
        default_factory=dict,
        description="Envelope.fields by per-field provenance. Read only under mode "
        "'declarative': set under 'passthrough' or 'envelope' it is refused at load, not "
        "ignored.",
    )
    tags: list[str] = Field(
        default_factory=list,
        description="Labels copied onto every Envelope this recipe builds and stored with it "
        "(`Envelope.tags`). Refused in envelope mode, where the tap supplies its own.",
    )
    extractor: ExtractorCascade | None = Field(
        default=None,
        description="The cascade that fills `extract` and `fallback_extract` fields. Required "
        "when any field uses either, and refused when none does, since it would never run.",
    )

    # --- custom only ---
    handler: str | None = Field(
        default=None,
        description="Reserved: a 'pkg.module:func' escape hatch with no reader. Any value is "
        "refused at load.",
    )

    @field_validator("timestamp_from", "type_from")
    @classmethod
    def _paths_compile(cls, expression: str | None) -> str | None:
        if expression is not None:
            compile_jsonpath(expression)
        return expression

    @field_validator("type")
    @classmethod
    def _type_not_blank(cls, type_: str | None) -> str | None:
        if type_ == "":
            raise ValueError(
                "normalize.type is empty, which the gate treats as unset: set a type, or remove it"
            )
        return type_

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
    with that key arrive — `durability` (whether Loom keeps a raw copy; only "no copy"
    is built) and `on_conflict` (UPSERT vs IGNORE on a key collision). See
    `docs/decisions/0001-declarative-adapter-normalization.md` and DESIGN.md §7.
    """

    model_config = ConfigDict(extra="forbid")

    durability: SourceDurability = Field(
        default=SourceDurability.durable,
        description="Whether Loom keeps a raw copy of each record. The only value that loads "
        "is 'durable': Loom stores each record as its recipe built it (the whole raw record "
        "under passthrough, the declared fields under declarative; an envelope-mode tap's own "
        "`raw_ref` is kept as sent) and keeps no separate raw copy. 'transient' (a local raw "
        "copy at ingest) is refused at load until it is built.",
    )
    on_conflict: OnConflict = Field(
        default=OnConflict.update,
        description="Observation-log write policy on an (source, id) collision: "
        "'update' UPSERTs (latest payload wins), 'ignore' keeps the first-seen row, and a "
        "record already stored under 'ignore' is not extracted again. 'ignore' is refused "
        "under identity strategy 'ephemeral', where no two ids collide.",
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

    normalize: NormalizeSpec = Field(
        description="This stream's own recipe, read by its own gate; records of the stream "
        "are stored with source '<adapter>.<stream>'."
    )
    ingest: IngestSpec = Field(
        default_factory=IngestSpec,
        description="This stream's own persistence policy; omitted, the defaults.",
    )


# The `options` keys each constructable transport's adapter reads, as one typed model per
# transport (`FilesystemPollAdapter` for `native`, `SingerAdapter` for `singer`): the one
# declaration of them. Any other key would validate and be dropped, so it is refused at
# load, and so is a value of the wrong type (strict, because YAML reads a quoted "no" as a
# string, and `bool("no")` is true). The adapters live above this contract (they import
# it), so the declaration lives here and `tests/test_refusals.py` pins it against the keys
# each adapter reads. `mcp` has no model: the transport itself is refused. `host` reads
# none -- the host supplies the running adapter, so Loom never constructs anything from
# `options` for it (ADR 0012); any key set there is as unhonored as a typo. A model is
# not a field type: `AdapterConfig.options` stays a plain map in the bundle.
NativeFormat = Literal["text", "json"]


def _without_nul(text: str) -> str:
    # A NUL cannot be part of a file name or a program argument: the operating system call
    # raises `ValueError` (outside the errors a fetch tolerates) the first time it is made.
    if "\0" in text:
        raise ValueError(f"{text!r} holds a NUL byte, which no file name or program argument can carry")
    return text


class NativeOptions(BaseModel):
    """The `options` a `native` adapter (`FilesystemPollAdapter`) reads."""

    model_config = ConfigDict(extra="forbid", strict=True)

    path: str = Field(
        min_length=1, description="The directory to poll ('~' expands); no NUL byte. Required."
    )
    pattern: str = Field(
        default="*.md",
        min_length=1,
        description="A glob, relative to `path`, selecting the files to read; no NUL byte.",
    )
    recursive: bool = Field(
        default=False, description="Search sub-directories too. A real boolean, never a string."
    )
    format: NativeFormat = Field(
        default="text",
        description="'text' keeps `content` as the file's text; 'json' also parses it into `data`.",
    )
    stream_from: str | None = Field(
        default=None,
        description="A JSONPath, compiled at load, naming each record's stream; set exactly "
        "when the adapter declares `streams`.",
    )

    @field_validator("path", "pattern")
    @classmethod
    def _no_nul(cls, text: str) -> str:
        return _without_nul(text)

    @field_validator("pattern")
    @classmethod
    def _pattern_is_relative(cls, pattern: str) -> str:
        if PurePath(pattern).is_absolute():
            raise ValueError(f"{pattern!r} is absolute, and a glob is relative to options.path")
        return pattern

    @field_validator("stream_from")
    @classmethod
    def _stream_from_compiles(cls, expression: str | None) -> str | None:
        if expression is not None:
            compile_jsonpath(expression)
        return expression


class SingerOptions(BaseModel):
    """The `options` a `singer` adapter (`SingerAdapter`) reads."""

    model_config = ConfigDict(extra="forbid", strict=True)

    command: list[str] = Field(
        min_length=1,
        description="The tap's argv; its first item names the program. Required; no item may "
        "hold a NUL byte.",
    )
    stream: str | None = Field(
        default=None,
        min_length=1,
        description="Keep only this Singer stream's records. Refused beside `streams`.",
    )
    state_path: str | None = Field(
        default=None,
        min_length=1,
        description="The file holding the tap's bookmark, no NUL byte; omitted, one named for "
        "the adapter under `.loom/singer-state`.",
    )

    @field_validator("command")
    @classmethod
    def _program_is_named(cls, command: list[str]) -> list[str]:
        if not command[0]:
            raise ValueError("the first item, the program, is empty")
        for item in command:
            _without_nul(item)
        return command

    @field_validator("state_path")
    @classmethod
    def _state_path_no_nul(cls, state_path: str | None) -> str | None:
        return None if state_path is None else _without_nul(state_path)


HONORED_OPTIONS: dict[Transport, frozenset[str]] = {
    Transport.native: frozenset(NativeOptions.model_fields),
    Transport.singer: frozenset(SingerOptions.model_fields),
    Transport.host: frozenset(),
}

# The `options.format` values `FilesystemPollAdapter` reads; any other fails its
# constructor, so it is refused at load. Declared here for the same reason as
# `HONORED_OPTIONS`, and pinned the same way (`tests/test_refusals.py`).
NATIVE_FORMATS: frozenset[str] = frozenset(get_args(NativeFormat))

# What a catalog field's type may be: JSON Schema's type names, the vocabulary a capability's
# `params_schema` already speaks. Extraction reads two of them ('string' and 'number': the
# check can verify only those, `core/loop.py`); the rest are declared and unread, so a
# spelling like 'float' or 'int', which names nothing, is refused rather than ignored.
CATALOG_TYPES: tuple[str, ...] = ("string", "number", "integer", "boolean", "array")


class AdapterConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(
        description="The adapter's identity: stamped as the `source` of every record it "
        "stores, and the name of a Singer tap's bookmark file. A plain name (letters, digits, "
        "'_' and '-', starting with a letter, digit or '_'), never a path and never containing "
        "'.' (a stored source is '<adapter>.<stream>', split on the first '.'). Unique across "
        "the bundle, and no two names may differ only by case: on a case-insensitive volume "
        "they would share one bookmark file."
    )
    transport: Transport = Field(
        default=Transport.native,
        description="How records are fetched; orthogonal to normalization. 'native' is the "
        "built-in directory poller (needs options.path); 'singer' runs a Singer tap as a "
        "subprocess (needs options.command); 'host' is an adapter the embedding host supplies, "
        "which the command-line entry points refuse (they have no host to supply it); 'mcp' is "
        "refused at load. A `trigger: push` adapter fetches nothing (an app hands it records), "
        "so it declares none: leave this out.",
    )
    ingest: IngestSpec | None = Field(
        default=None,
        description="Persistence policy for this adapter's records: durability + on_conflict. "
        "Set only when `streams` is empty (today's single-recipe path; `None` there means "
        "today's defaults); refused alongside a non-empty `streams`, which carries its own "
        "ingest per stream instead.",
    )
    auth: AuthSpec = Field(
        default_factory=AuthSpec,
        description="The credential handed to the adapter's tap (see AuthSpec). Only a "
        "'singer' adapter reads one: 'native', 'host' and push adapters refuse any auth type "
        "but 'none'.",
    )
    trigger: TriggerSpec = Field(
        description="When the adapter runs: fetched every cycle ('poll'), or handed records by "
        "an app ('push'). See TriggerSpec."
    )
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
        description="Declared field schema per observation type: each value is a field map "
        "({field name: type}), the type one of 'string', 'number', 'integer', 'boolean' or "
        "'array' (any other spelling, 'float' or 'int' included, is refused at load). The "
        "keys are the type vocabulary the gate enforces on every record, so a literal "
        "`normalize.type` must be one of them, and envelope mode needs a non-empty catalog. The "
        "top-level field names across every adapter's entries are the field vocabulary a "
        "measure's `field`/`group_by` `fields.<name>` must name, refused at load otherwise "
        "(checked when every adapter declares one). A field's type is read only by extraction, "
        "which needs 'string' or 'number' for an `extract` field.",
    )
    options: dict = Field(
        default_factory=dict,
        description="Per-transport settings, each typed and checked at load; a key the "
        "transport's adapter does not read is refused (`HONORED_OPTIONS`). native: `path` "
        "(required, a directory), `pattern` (a relative glob, default '*.md'), `recursive` "
        "(a real boolean, default false: a quoted \"no\" is refused, never read as true), "
        "`format` ('text' or 'json', default 'text'), `stream_from` (a JSONPath, set exactly "
        "when `streams` is). singer: `command` (required, a non-empty argv list of strings), "
        "`stream` (one Singer stream to keep; refused beside `streams`), `state_path` (the "
        "tap's bookmark file). 'host' and push adapters take none.",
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
    def _name_is_a_plain_name(self) -> AdapterConfig:
        # The name is stamped on every stored record and is a file name too (a Singer tap's
        # bookmark, `<state folder>/<name>.json`): a path like `/tmp/evil` or `../x` would
        # point Loom at files it never created, so it is refused as a bundle's own name is
        # (`Bundle._name_is_a_plain_path_segment`).
        if not _PATH_SEGMENT_RE.fullmatch(self.name):
            raise ValueError(
                f"adapter name {self.name!r} must be a plain name (letters, digits, '_' and '-', "
                "starting with a letter, digit or '_'), never a path: it is the source stamped "
                "on every record and names a Singer tap's bookmark file"
            )
        return self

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

    def _refuse_mistyped_options(self, model: type[BaseModel]) -> None:
        # What a constructor would choke on or misread -- a number for a path, the string "no"
        # for a flag, a JSONPath that does not parse -- is refused here, naming each key.
        try:
            model.model_validate(self.options)
        except ValidationError as exc:
            problems = "; ".join(
                f"options.{'.'.join(map(str, e['loc']))} {e['msg']} (got {e['input']!r})"
                for e in exc.errors()
            )
            raise ValueError(
                f"adapter '{self.name}': transport '{self.transport.value}' cannot honor "
                f"its options: {problems}: fix the value"
            ) from None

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
            self._refuse_mistyped_options(NativeOptions)
        if self.transport is Transport.singer:
            command = self.options.get("command")
            if not (
                isinstance(command, list) and command and all(isinstance(c, str) for c in command)
            ):
                raise ValueError(
                    f"adapter '{self.name}': transport 'singer' requires options.command, a "
                    "non-empty list of argv strings launching the tap: set it"
                )
            self._refuse_mistyped_options(SingerOptions)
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

    @model_validator(mode="after")
    def _catalog_types_are_closed(self) -> AdapterConfig:
        # A field type outside `CATALOG_TYPES` names nothing any reader knows: loaded and
        # ignored. Defined after the extraction check, which keeps its own, more specific
        # reason for an `extract` field whose type the check cannot apply to.
        unknown = [
            f"{type_}.{name}: {kind!r}"
            for type_, field_map in self.catalog.items()
            for name, kind in field_map.items()
            if not (isinstance(kind, str) and kind in CATALOG_TYPES)
        ]
        if unknown:
            raise ValueError(
                f"adapter '{self.name}': catalog field types must be one of "
                f"{list(CATALOG_TYPES)}, but {unknown} are not: spell a decimal as 'number' "
                "and a whole number as 'integer'"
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

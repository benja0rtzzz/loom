"""Normalized observation — the input seam's universal shape.

Adapters turn anything into an Envelope. Standardize the *structure*, not the
content: `fields` is domain-specific, everything around it is uniform across
sources. Raw payloads stay at the source; `raw_ref` is a pointer.

The **keystone** — `id`, `timestamp`, `type` — is produced deterministically by
the normalization gate and is *never* model-sourced (ADR 0001). Everything
downstream (dedup, windowed measures, the type vocabulary measures compile
against) trusts these three. A human-readable `summary` is deliberately *not* a
field: it would be a lossy second source of truth that can drift from `fields`.
Readable one-liners are projected on demand at the context layer, not frozen here.

See DESIGN.md §4 and docs/decisions/0001-declarative-adapter-normalization.md.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class SetAsideReason(str, Enum):
    """Why a declared `extract`/`fallback_extract` field has no value: the closed reason beside
    the free text in `Envelope.unextracted`, so a count by reason never reads the text (ADR 0001 §8)."""

    not_in_text = "not_in_text"  # the model's value is not in the record's text, so it is held, never trusted
    no_value = "no_value"  # the model answered null for the field
    reply_malformed = "reply_malformed"  # the model's reply was no JSON object, or the value the wrong type
    model_failed = "model_failed"  # the model call failed: a transport error, a timeout included
    no_model = "no_model"  # no model was wired this cycle
    limits_tripped = "limits_tripped"  # the limits breaker stopped the extraction call
    no_text = "no_text"  # `extractor.from` did not resolve to text on this record
    kept_first = "kept_first"  # `on_conflict: ignore` kept the record as first stored, so nothing was asked
    rolled_up = "rolled_up"  # the record's key was already rolled up, so nothing was asked
    no_instruction = "no_instruction"  # the recipe has no `extract` instruction for the field
    no_catalog_type = "no_catalog_type"  # the catalog declares no string or number type for the field
    unrecorded = "unrecorded"  # held before reasons were recorded (a store older than version 12)


class PendingExtraction(BaseModel):
    """The gate/``_consume`` handshake, typed (ADR 0001 §8):
    which `extract`/`fallback_extract` fields a record still has unresolved,
    and the shared source text (``extractor.from``) to resolve them from.

    Set only by ``NormalizeGate._build``; ``core/loop.py::_consume`` is the
    sole reader -- it resolves every name in `fields` against `text` (the
    extraction call + E4's check) and clears this (sets it back to `None`)
    before the envelope is stored. A record carrying this is mid-handshake,
    not yet a finished observation, so it is never a value on its own
    ("illegal states unspellable", ADR 0007 §1) -- see `Envelope.pending_extraction`
    and `SqliteStorageBackend.write_envelope`, which refuses to store one.
    """

    model_config = ConfigDict(extra="forbid")

    fields: list[str] = Field(description="Names still awaiting extraction.")
    text: str | None = Field(
        default=None,
        description="The record's `extractor.from` text, when it resolved to one. "
        "`None` means every name above has nothing to extract from and will end up "
        "`unextracted` for that reason.",
    )


class Envelope(BaseModel):
    """A single normalized observation produced by an adapter."""

    id: str = Field(
        description="Deterministic, never model-sourced id; the per-source dedup key. "
        "Identity is (source, id) — the same real-world thing seen twice lands on the "
        "same id, so at-least-once ingest is idempotent.",
    )
    source: str = Field(
        description="Adapter-instance name, or '<adapter>.<stream>' for a declared stream "
        "(ADR 0001 §7, '.' refused in both names) — the first half of identity."
    )
    type: str = Field(
        description="Semantic observation kind (e.g. 'bank_transaction', 'build_result') — "
        "the declared-vocabulary discriminator measures filter on, not the transport medium.",
    )
    timestamp: datetime = Field(
        description="Event time from the source (when it happened), UTC. Distinct from "
        "ingested_at; windowed measures slice on this.",
    )
    ingested_at: datetime = Field(
        description="When Loom recorded the observation, UTC. Engine-stamped, never adapter-supplied.",
    )
    timestamp_imputed: bool = Field(
        default=False,
        description="True when the source had no usable event time and `timestamp` was "
        "imputed — by the gate from `ingested_at`, or by an envelope-mode tap from its own "
        "clock; downstream windowing can treat these specially.",
    )
    fields: dict[str, Any] = Field(
        default_factory=dict, description="Domain-specific structured data (per-field provenance)."
    )
    extracted: dict[str, str] = Field(
        default_factory=dict,
        description="field -> short snippet quoting where a model-extracted value (fields.<name>) "
        "was found in its source text. A key present here means that field was filled by the "
        "extractor cascade and passed the check; its value lives in `fields` as usual (ADR 0001 §8).",
    )
    unextracted: dict[str, str] = Field(
        default_factory=dict,
        description="field -> reason a declared `extract`/`fallback_extract` field has no value: "
        "the model's answer failed the verbatim check, no model was available this cycle, or the "
        "call failed. The record is still stored (ADR 0001 capture-generous); the field is simply "
        "absent from `fields`, never a guess (ADR 0001 §8).",
    )
    unextracted_reason: dict[str, SetAsideReason] = Field(
        default_factory=dict,
        description="field -> the closed `SetAsideReason` beside the text in `unextracted`: the same "
        "keys, one reason each. A held field given no reason reads `unrecorded`; a reason for a field "
        "that is not held is refused.",
    )
    pending_extraction: PendingExtraction | None = Field(
        default=None,
        exclude=True,
        description="Set by the gate when `extract`/`fallback_extract` fields are "
        "still unresolved; `_consume` is the sole reader, resolving and "
        "clearing it before the envelope reaches storage. The handshake is internal: "
        "never part of the stored or transmitted shape (excluded from serialization, so "
        "a dump drops it), and `write_envelope` refuses to store an envelope where this "
        "is still set (illegal states unspellable, ADR 0007 §1).",
    )
    tags: list[str] = Field(default_factory=list)
    raw_ref: str | None = Field(
        default=None,
        description="Pointer back to the source payload. Durable sources keep raw at rest; "
        "transient sources persist it locally (see AdapterConfig.ingest.durability).",
    )

    @model_validator(mode="after")
    def _every_held_field_has_a_reason(self) -> Envelope:
        stray = sorted(set(self.unextracted_reason) - set(self.unextracted))
        if stray:
            raise ValueError(f"unextracted_reason names fields that are not held: {stray}")
        for name in self.unextracted:
            self.unextracted_reason.setdefault(name, SetAsideReason.unrecorded)
        return self

    @field_validator("timestamp", "ingested_at")
    @classmethod
    def _require_utc(cls, dt: datetime) -> datetime:
        # The gate resolves naive source times to UTC before constructing an Envelope
        # (NormalizeSpec.source_timezone); a naive value here is a normalization bug.
        if dt.tzinfo is None:
            raise ValueError("timestamps must be timezone-aware (resolved to UTC by the gate)")
        return dt.astimezone(timezone.utc)

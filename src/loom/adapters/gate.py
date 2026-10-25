"""The generic normalize gate — ``NormalizeSpec`` in, ``Envelope``s out (ADR 0001).

One gate reads every adapter's declarative spec; no code-per-adapter. Guarantees
the Envelope keystone (``id``/``timestamp``/``type``) deterministically, never
from a model — see ADR 0001 for each mode's build/validate split. ``extract``
provenance (ADR 0001 §8) is built only for ``extractor.slm: inference``; any
other cascade shape stays refused at construction (``NormalizeGate.__init__``).

The gate never calls a model: ``Adapter.fetch()`` keeps yielding a bare
``Envelope`` either way, and a still-pending field carries the handshake to
``core/loop.py::_consume`` as a typed, serialization-excluded field --
``Envelope.pending_extraction`` -- cleared before storage.

Path expressions are JSONPath (``jsonpath-ng``) — the engine's concern, not the
schema's (``NormalizeSpec`` docstring).
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from ..contracts.adapter import (
    AdapterConfig,
    IdentityStrategy,
    NormalizeMode,
    NormalizeSpec,
    compile_jsonpath as _compile_jsonpath,
)
from ..contracts.envelope import Envelope, PendingExtraction
from ..util.time import now_utc, to_utc

__all__ = ["GateRejection", "NormalizeGate", "RefusalReason", "content_id"]

# The only `extractor.slm` cascade shape built in v1: reuse the
# bundle's own `inference` model. Any other value (or a declared `ner`) is
# refused -- see `AdapterConfig._refuse_unhonored` (the load-time refusal)
# and `NormalizeGate.__init__` (this module's own defence in depth).
_HONORED_SLM = "inference"

# Epoch values at or above this are taken as milliseconds (~5138 CE in seconds,
# ~1973 in ms — no realistic event time is ambiguous across the boundary).
_EPOCH_MS_THRESHOLD = 1e11

_ENVELOPE_KEYS = frozenset(Envelope.model_fields)

# Envelope keys only Loom's own extraction sets (ADR 0001 §8): a tap sending one
# would claim checked provenance (`extracted`) or a handshake state it cannot
# have, so an envelope-mode record carrying one is refused, never dropped.
_ENGINE_KEYS = frozenset({"extracted", "unextracted", "unextracted_reason", "pending_extraction"})


class RefusalReason(str, Enum):
    """Why the gate refused a record: the closed reason beside `GateRejection`'s text, so a
    count by reason never reads the message (which can quote the record)."""

    not_an_object = "not_an_object"  # the record is not a JSON object
    engine_key = "engine_key"  # an envelope-mode record sets a key only Loom's extraction sets
    unknown_key = "unknown_key"  # an envelope-mode record carries a key the Envelope has not
    id_missing = "id_missing"  # no usable id: none given, or a natural-key part resolved to nothing
    type_unresolved = "type_unresolved"  # `type_from` did not resolve to a non-empty string
    type_not_in_catalog = "type_not_in_catalog"  # the record's type is outside the adapter's catalog
    timestamp_invalid = "timestamp_invalid"  # an envelope-mode record's timestamp is missing, naive or unparseable
    shape_invalid = "shape_invalid"  # the built Envelope failed its own validation


class GateRejection(ValueError):
    """A record the gate refuses to admit into the observation log.

    Carries the reason as text (`str()`) and as the closed `kind`; callers are expected to
    log-and-skip so one bad record never stalls a poll cycle.
    """

    def __init__(self, message: str, kind: RefusalReason) -> None:
        super().__init__(message)
        self.kind = kind


class _Path:
    """A compiled JSONPath returning the first match or ``None``."""

    def __init__(self, expression: str, *, context: str) -> None:
        try:
            self._compiled = _compile_jsonpath(expression)
        except ValueError as exc:  # the contract refuses it at load; a spec built past it fails here, not per record
            raise ValueError(f"invalid JSONPath in {context}: {exc}") from exc
        self.expression = expression

    def resolve(self, record: Any) -> Any:
        matches = self._compiled.find(record)
        return matches[0].value if matches else None


class NormalizeGate:
    """Turns one adapter's raw records into validated Envelopes.

    Construct once per adapter (expressions compile eagerly, so a bad spec fails
    at startup); call :meth:`normalize` per record. ``ingested_at`` is stamped by
    the gate — engine-owned, never adapter-supplied.

    ``record: Any`` throughout this module is one raw adapter/tap record crossing
    the input seam — a boundary this gate does not control (CLAUDE.md "tolerate at
    the boundary, assert in the interior"); every ``isinstance``/``.get()`` check
    below is deliberate tolerance of that boundary, not scar tissue.

    ``normalize``/``source`` let a caller build one gate per declared
    *stream* instead of per adapter: ``normalize`` overrides which
    ``NormalizeSpec`` this instance reads (default ``config.normalize``, today's
    single-recipe path); ``source`` overrides the Envelope ``source`` it stamps
    (default ``config.name``) — a stream-routed caller passes
    ``f"{config.name}.{stream_name}"``.
    """

    def __init__(
        self,
        config: AdapterConfig,
        *,
        normalize: NormalizeSpec | None = None,
        source: str | None = None,
    ) -> None:
        self.config = config
        self._source = config.name if source is None else source
        spec = config.normalize if normalize is None else normalize
        if spec is None:
            raise ValueError(
                f"adapter '{self._source}' declares streams, so it has no top-level normalize: "
                "build one gate per stream, with normalize= and source="
            )
        self._spec = spec
        if spec.mode is NormalizeMode.custom:
            raise ValueError(
                f"adapter '{self._source}': normalize mode 'custom' does not pass through "
                "the gate — the handler owns the whole Envelope"
            )
        ctx = f"adapter '{self._source}'"
        self._timestamp_from = (
            _Path(spec.timestamp_from, context=f"{ctx} timestamp_from")
            if spec.timestamp_from
            else None
        )
        self._type_from = (
            _Path(spec.type_from, context=f"{ctx} type_from") if spec.type_from else None
        )
        self._identity_key = [
            _Path(expr, context=f"{ctx} identity.key") for expr in spec.identity.key
        ]
        self._source_tz = ZoneInfo(spec.source_timezone) if spec.source_timezone else None
        self._field_paths: dict[str, _Path] = {}
        self._extract_only: dict[str, str] = {}
        self._fallback_instructions: dict[str, str] = {}
        self._extractor_from: _Path | None = None
        if spec.extractor is not None:
            if spec.extractor.ner is not None or spec.extractor.slm != _HONORED_SLM:
                # Any cascade shape beyond `slm: inference` is not built yet;
                # refusing here is deliberate defence in depth — `AdapterConfig`
                # already refuses it at load, but a gate built directly from an
                # unvalidated config (tests bypass validation on purpose) must
                # never silently drop or guess a field.
                raise NotImplementedError(
                    f"{ctx}: normalize.extractor declares slm={spec.extractor.slm!r}"
                    f"{', ner=' + repr(spec.extractor.ner) if spec.extractor.ner else ''} "
                    f"-- only slm: {_HONORED_SLM!r} is built; the gate refuses the spec "
                    "rather than half-implement it"
                )
            self._extractor_from = _Path(spec.extractor.from_, context=f"{ctx} extractor.from")
        if spec.mode is NormalizeMode.declarative:
            for name, fs in spec.fields.items():
                if fs.path is not None:
                    self._field_paths[name] = _Path(fs.path, context=f"{ctx} fields.{name}")
                if fs.extract is not None:
                    self._extract_only[name] = fs.extract
                if fs.fallback_extract is not None:
                    self._fallback_instructions[name] = fs.fallback_extract

    # --- public API ---------------------------------------------------------------

    def normalize(self, record: Any, *, ingested_at: datetime | None = None) -> Envelope:
        """One raw record (or, in ``envelope`` mode, one tap-emitted Envelope dict)
        to one validated Envelope. Raises :class:`GateRejection` on refusal. A
        record with a still-pending `extract`/`fallback_extract` field carries
        the module docstring's gate/`_consume` handshake instead of a value for
        it -- never a half-finished guess, never a different return shape."""
        stamped = to_utc(ingested_at) if ingested_at is not None else now_utc()
        if self._spec.mode is NormalizeMode.envelope:
            return self._validate_envelope(record, stamped)
        return self._build(record, stamped)

    # --- envelope mode: validate, never build ---------------------------------------

    def _validate_envelope(self, record: Any, ingested_at: datetime) -> Envelope:
        if not isinstance(record, dict):
            raise GateRejection("envelope mode expects a JSON object per record", RefusalReason.not_an_object)
        claimed = sorted(set(record) & _ENGINE_KEYS)
        if claimed:
            raise GateRejection(
                f"envelope keys {claimed} are set by Loom's extraction check, never by a tap",
                RefusalReason.engine_key,
            )
        unknown = set(record) - _ENVELOPE_KEYS
        if unknown:
            # A key the Envelope doesn't carry would be silently dropped — reject so
            # a drifting tap is loud, not lossy.
            raise GateRejection(f"unknown envelope keys: {sorted(unknown)}", RefusalReason.unknown_key)
        id_ = record.get("id")
        if not isinstance(id_, str) or not id_.strip():
            raise GateRejection(
                "envelope-native records require a non-empty string 'id'", RefusalReason.id_missing
            )
        type_ = record.get("type")
        if not isinstance(type_, str) or type_ not in self.config.catalog:
            raise GateRejection(
                f"type {type_!r} is not in adapter '{self._source}' declared catalog "
                f"{sorted(self.config.catalog)}",
                RefusalReason.type_not_in_catalog,
            )
        raw_ts = record.get("timestamp")
        if raw_ts is None:
            raise GateRejection(
                "envelope-native records require a 'timestamp'", RefusalReason.timestamp_invalid
            )
        ts = _parse_timestamp(raw_ts)
        if ts is None or ts.tzinfo is None:
            # The tap owns keystone construction; an unparseable or naive event time
            # is a tap bug the gate cannot repair (it has no timezone hint here).
            raise GateRejection(
                f"envelope-native 'timestamp' must be a timezone-aware instant, got {raw_ts!r}",
                RefusalReason.timestamp_invalid,
            )
        try:
            return Envelope(
                id=id_,
                source=self._source,  # engine-owned: overwritten on arrival
                type=type_,
                timestamp=ts,
                ingested_at=ingested_at,  # engine-owned: overwritten on arrival
                timestamp_imputed=record.get("timestamp_imputed", False),
                fields=record.get("fields", {}),
                tags=record.get("tags", []),
                raw_ref=record.get("raw_ref"),
            )
        except ValidationError as exc:
            raise GateRejection(f"envelope shape invalid: {exc}", RefusalReason.shape_invalid) from exc

    # --- passthrough / declarative: build the keystone ------------------------------

    def _build(self, record: Any, ingested_at: datetime) -> Envelope:
        if not isinstance(record, dict):
            raise GateRejection("records must be JSON objects", RefusalReason.not_an_object)
        spec = self._spec
        type_ = self._resolve_type(record)
        timestamp, imputed = self._resolve_timestamp(record, ingested_at)
        id_ = self._resolve_identity(record)
        pending: dict[str, str] = {}
        if spec.mode is NormalizeMode.passthrough:
            fields: dict[str, Any] = dict(record)
        else:
            fields = {}
            for name, fs in spec.fields.items():
                if fs.literal is not None:
                    fields[name] = fs.literal
                elif fs.path is not None:  # path (incl. path-else-extract); unresolved is absent
                    value = self._field_paths[name].resolve(record)
                    if value is not None:
                        fields[name] = value
                # else: extract-only (fs.extract set, no path) -- nothing deterministic
                # to resolve here; it joins `pending` below.
            pending.update(self._extract_only)
            for name, instruction in self._fallback_instructions.items():
                if name not in fields:  # path resolved to nothing this record
                    pending[name] = instruction
        pending_extraction = None
        if pending:
            text = None
            if self._extractor_from is not None:
                resolved = self._extractor_from.resolve(record)
                if isinstance(resolved, str) and resolved:
                    text = resolved
            # The gate/`_consume` handshake (module docstring): the typed
            # `PendingExtraction` carries every still-pending name and the one
            # shared text (when `extractor.from` resolved) -- `_consume` is the
            # only reader, and resolves the real instruction from
            # `adapter.config` itself (static, not worth repeating per record
            # here) before clearing this and storing the envelope.
            pending_extraction = PendingExtraction(fields=list(pending), text=text)
        try:
            envelope = Envelope(
                id=id_,
                source=self._source,
                type=type_,
                timestamp=timestamp,
                ingested_at=ingested_at,
                timestamp_imputed=imputed,
                fields=fields,
                pending_extraction=pending_extraction,
                tags=list(spec.tags),
            )
        except ValidationError as exc:
            raise GateRejection(f"normalized record invalid: {exc}", RefusalReason.shape_invalid) from exc
        return envelope

    def _resolve_type(self, record: dict) -> str:
        spec = self._spec
        if spec.type:
            type_ = spec.type
        else:
            assert self._type_from is not None  # schema: exactly one of type|type_from
            value = self._type_from.resolve(record)
            if not isinstance(value, str) or not value:
                raise GateRejection(
                    f"type_from {self._type_from.expression!r} did not resolve to a "
                    f"non-empty string (got {value!r})",
                    RefusalReason.type_unresolved,
                )
            type_ = value
        # A declared catalog is the type vocabulary; when present, enforce it for
        # every mode (envelope mode *requires* one, build modes may omit it).
        if self.config.catalog and type_ not in self.config.catalog:
            raise GateRejection(
                f"type {type_!r} is not in adapter '{self._source}' declared catalog "
                f"{sorted(self.config.catalog)}",
                RefusalReason.type_not_in_catalog,
            )
        return type_

    def _resolve_timestamp(
        self, record: dict, ingested_at: datetime
    ) -> tuple[datetime, bool]:
        """Event time per ADR 0001: resolve to UTC; a *naive* value is resolved via
        the declared ``source_timezone``; anything unresolvable imputes
        ``ingested_at`` and flags it (capture-generous — never drop the record)."""
        if self._timestamp_from is None:
            return ingested_at, True
        value = self._timestamp_from.resolve(record)
        ts = _parse_timestamp(value)
        if ts is None:
            return ingested_at, True
        if ts.tzinfo is None:
            if self._source_tz is None:
                # Naive with no declared tz hint: genuinely unresolvable to UTC.
                return ingested_at, True
            ts = ts.replace(tzinfo=self._source_tz)
        return to_utc(ts), False

    def _resolve_identity(self, record: dict) -> str:
        strategy = self._spec.identity.strategy
        if strategy is IdentityStrategy.ephemeral:
            return uuid.uuid4().hex
        if strategy is IdentityStrategy.natural_key:
            values = []
            for path in self._identity_key:
                value = path.resolve(record)
                if value is None:
                    # An absent key part would silently merge distinct records under
                    # one hash — the exact corruption a natural key exists to prevent.
                    raise GateRejection(
                        f"natural key part {path.expression!r} resolved to nothing",
                        RefusalReason.id_missing,
                    )
                values.append(value)
            return _canonical_hash(values)
        return content_id(record)  # content: hash of the whole canonical payload


def _canonical_hash(payload: Any) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def content_id(record: Any) -> str:
    """The id identity strategy ``content`` gives a raw record -- what a record
    of an undeclared stream (`SkippedRecord.record_id`) would have been
    stored under had its stream been declared with the default identity."""
    return _canonical_hash(record)


def _parse_timestamp(value: Any) -> datetime | None:
    """ISO-8601 string ('Z' accepted), datetime, or numeric epoch (seconds, or
    milliseconds above ``_EPOCH_MS_THRESHOLD``) -> datetime; else ``None``.
    Returned value may be naive — the caller decides how naive resolves."""
    if isinstance(value, datetime):
        return value
    if isinstance(value, bool):  # bool is an int subclass; never a timestamp
        return None
    if isinstance(value, (int, float)):
        seconds = value / 1000.0 if abs(value) >= _EPOCH_MS_THRESHOLD else float(value)
        try:
            return datetime.fromtimestamp(seconds, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None

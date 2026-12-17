"""The heartbeat — one on-demand cycle (DESIGN.md §5, §6, §12).

Composes: consume (adapters -> observation log) -> refresh measures -> evaluate goal
-> (off-target) reason, every model-call attempt (retries too) gated by `limits`, then
an `inferred` ledger row (ADR 0013 §5) -> (`observability.stats` only) a proxy stats
sample of the emission's output text (ADR 0006) -> dispose proposals through the
safety pipeline -> notify (every cycle) -> deliver -> write status.
`run_cycle` turns exactly once; the scheduler calling it every `goal.evaluate_every`
(or `schedule.every`, goal-less) is external — launchd, via `python -m loom.config --launchd`.

Notification cooldown is caller-threaded, in-memory state (`last_notified` in/out);
when omitted, `run_cycle` seeds it from the persisted `notifications` table instead of
starting empty, writing survivors back post-suppression (ADR 0005 §7).
Delivery (ADR 0010 §1) sends each cooldown-survivor once per channel via
`safety.deliver.deliver_fired`; `secrets`/`http_client` pass straight through.
"""

from __future__ import annotations

import functools
import hashlib
import json
import re
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import httpx
import jsonschema

from ..audit.ledger import SESSION_LOST, AuditEntry, CheckpointStage, LedgerOutcome
from ..contracts.action import ActionProposal, ApprovalMode, Principal
from ..contracts.adapter import (
    Adapter,
    AdapterConfig,
    IngestSpec,
    NormalizeSpec,
    OnConflict,
    SkippedRecord,
    Transport,
)
from ..contracts.bindings import template_fields, template_root
from ..contracts.bundle import (
    HOST_PROVIDER,
    Bundle,
    HostTransport,
    NotificationRule,
    SessionMode,
)
from ..contracts.cel import measure_refs
from ..contracts.duration import parse_duration
from ..contracts.envelope import Envelope, PendingExtraction, SetAsideReason
from ..contracts.runtime import AgentStatus, Liveness, Notification, ObjectiveStatusView
from ..errors import LoomError
from ..inference.embeddings import Embedder, EmbeddingsUnavailable, LocalEmbedder, embeddings_importable
from ..inference.structured import (
    CycleEmission,
    EmissionInvalid,
    EmissionResult,
    parse_emission,
    request_emission,
)
from ..inference.transport import ChatTransport
from ..inference.types import Completion, Message, Role, SessionLost, SessionRef, TransportError
from ..memory.policies import assemble as assemble_memory_context
from ..safety.deliver import ChannelDeliveryResult, deliver_fired
from ..safety.evaluator import evaluate_objectives
from ..safety.executor import ExecutionResult, Executor
from ..safety.gate import GateDecision, evaluate_gate
from ..safety.limits import LimitsDecision, check_limits
from ..safety.measures import NO_DATA, MeasureValue
from ..safety.notify import FiredNotification, evaluate_notifications
from ..safety.registry import Registry
from ..safety.zone import validate_host_timezone
from ..secrets import SecretBackend
from ..storage.backend import KeptSession, SessionOwner, StorageBackend
from ..storage.records import (
    DeliveryRecord,
    LimitTripRecord,
    MeasureSample,
    ObjectiveLifecycle,
    ObjectiveStatus,
    SkipRecord,
    StatsFidelity,
    StatusRecord,
)
from ..util.cel_lock import CEL_COMPILE_LOCK
from ..util.time import now_utc
from .children import Boundary, Supervisor
from .definition import definition_view
from .lifecycle import is_served, resolve_objective
from .session import arrivals, outlived
from .value_check import check_extracted_value, parse_number

__all__ = ["CycleResult", "new_cycle_id", "run_cycle"]


def new_cycle_id() -> str:
    """The id one `run_cycle` turn runs under: minted here unless the caller names it."""
    return f"cycle-{uuid.uuid4().hex}"


@dataclass(frozen=True)
class CycleResult:
    """Everything one `run_cycle` turn produced. Not a `contracts/` type
    itself (mirrors `safety.executor.ExecutionResult`'s own non-contract
    convention) — `status` is the one field that IS a contract shape."""

    consumed: int
    skips: list[SkipRecord]
    measures: dict[str, MeasureValue]
    objective_status: dict[str, ObjectiveStatus]
    reasoned: bool
    emission: CycleEmission | None
    emission_errors: list[str]
    executions: list[ExecutionResult]
    notifications: list[Notification]
    deliveries: list[ChannelDeliveryResult]
    last_notified: dict[str, datetime]
    limits: LimitsDecision
    status: AgentStatus
    served: bool = False
    reaped: tuple[str, ...] = ()


def record_limit_trip(
    storage: StorageBackend, bundle: Bundle, decision: LimitsDecision, now: datetime, cycle_id: str | None
) -> None:
    """Write the durable row for a tripped breaker; `check_limits` always sets both `cap`
    and `reason` on a tripped decision (`safety/limits.py`). `cycle_id` is `None` for a
    trip outside any cycle (`core.intake`)."""
    assert decision.cap is not None and decision.reason is not None
    storage.write_limit_trip(
        LimitTripRecord(
            timestamp=now, cap=decision.cap, window=bundle.limits.window, reason=decision.reason,
            cycle_id=cycle_id,
        )
    )


def _stream_of(envelope: Envelope) -> str:
    """The stream half of `envelope.source` (`<adapter>.<stream>`), split on the
    first '.' -- safe because '.' is refused in both names (ADR 0001 §7);
    `''` for a source with no stream half."""
    return envelope.source.partition(".")[2]


def _recipe_for(config: AdapterConfig, envelope: Envelope) -> tuple[NormalizeSpec, IngestSpec] | None:
    """Which `normalize`/`ingest` recipe governs one envelope: its own stream's,
    when the adapter declares `streams` (`None` when `envelope.source` names a
    stream the bundle never declared); else the adapter's single top-level pair
    (today's path, unchanged)."""
    if not config.streams:
        assert config.normalize is not None  # `AdapterConfig` refuses neither streams nor normalize
        return config.normalize, config.ingest if config.ingest is not None else IngestSpec()
    declared = config.streams.get(_stream_of(envelope))
    return None if declared is None else (declared.normalize, declared.ingest)


def _tally_skip(
    skips: dict[tuple[str, str], SkipRecord], adapter: str, stream: str, record_id: str
) -> None:
    """Count one skipped record under its `(adapter, stream)`: the first one seen
    names the tally's `first_record_id` and later ones only raise the count -- the
    sufficient statistics ADR 0005 §6 keeps per cycle, not a row per record. The
    caller owns `skips` (one per `_consume` call), so nothing outlives the call."""
    prior = skips.get((adapter, stream))
    skips[(adapter, stream)] = (
        SkipRecord(adapter=adapter, stream=stream, count=1, first_record_id=record_id)
        if prior is None
        else prior.model_copy(update={"count": prior.count + 1})
    )


async def ingest_envelope(
    envelope: Envelope,
    config: AdapterConfig,
    storage: StorageBackend,
    *,
    bundle: Bundle | None,
    transport: ChatTransport | None,
    now: datetime | None,
    extraction_now: datetime,
    cycle_id: str | None,
    extraction_cycle_id: str | None,
    skip_identical: bool = False,
) -> tuple[Envelope, LimitsDecision | None] | None:
    """The one step from a gated envelope to a stored row, shared by a fetched record
    (`_consume`) and a handed-in one (`core.intake`): resolve its pending extraction
    against its text (ADR 0001 §8, `limits` counting every call), then `write_envelope`.
    Returns the envelope as stored and the breaker trip an extraction call hit, if any;
    `None` when its stream is one `config` never declared (nothing is stored).
    `cycle_id` stamps the row and `extraction_cycle_id` each extraction's ledger row; a
    caller outside any cycle passes `None` for both (ADR 0013 §6).

    `skip_identical` leaves a stored row alone when this record says nothing it does not
    already say. A fetch rewrites its row every cycle (the row names the cycle that last
    saw it) so it keeps the default; a resend must not move `ingested_at` or the cycle."""
    recipe = _recipe_for(config, envelope)
    if recipe is None:
        return None
    normalize, ingest = recipe
    stored = (
        storage.get_envelope(envelope.source, envelope.id)
        if skip_identical or envelope.pending_extraction is not None
        else None
    )
    tripped = None
    if envelope.pending_extraction is not None:
        envelope, tripped = await _resolve_extraction(
            envelope,
            envelope.pending_extraction,
            adapter_config=config,
            normalize=normalize,
            transport=transport,
            storage=storage,
            bundle=bundle,
            now=extraction_now,
            cycle_id=extraction_cycle_id,
            stored=stored,
            on_conflict=ingest.on_conflict,
        )
    if not (skip_identical and stored is not None and _same_record(envelope, stored)):
        storage.write_envelope(envelope, ingest.on_conflict, now=now, cycle_id=cycle_id)
    return envelope, tripped


def _same_record(new: Envelope, stored: Envelope) -> bool:
    """Whether `new` is the record `stored` already holds: every field but `ingested_at`
    (stamped on arrival) and, when neither source had an event time, `timestamp` (it is
    that arrival time, imputed)."""
    ignored = {"ingested_at"}
    if new.timestamp_imputed and stored.timestamp_imputed:
        ignored.add("timestamp")
    return new.model_dump(exclude=ignored) == stored.model_dump(exclude=ignored)


async def _consume(
    adapters: Sequence[Adapter],
    storage: StorageBackend,
    bundle: Bundle | None = None,
    transport: ChatTransport | None = None,
    now: datetime | None = None,
    cycle_id: str | None = None,
) -> tuple[int, datetime | None, LimitsDecision | None, list[SkipRecord]]:
    """Fetch every adapter's new envelopes into the observation log. Returns
    `(consumed, last_signal_at, limits_trip, skips)`: `limits_trip` is the first
    breaker trip an extraction call hit (`None` when none did), for `run_cycle`
    to record -- a trip on an on-target cycle has no other path
    out; `skips` tallies, per adapter and undeclared stream, the records
    that were skipped instead of stored (`_tally_skip`), read straight off
    `fetch()`'s own return channel, never adapter instance state.

    `adapters` are already-constructed `Adapter` instances — mapping
    `bundle.adapters` config (transport/source -> concrete class, a
    subprocess tap) to instances is a separate, unbuilt
    concern (only `FilesystemPollAdapter` exists today); this loop consumes
    whatever the caller wires up, it doesn't construct it. A `trigger: push`
    adapter has no instance: its records are handed in (`core.intake`). `now` is the cycle
    clock the store's retention sweeps run on (a `--now` replay sweeps as
    that day did). `cycle_id` is `run_cycle`'s own minted id,
    passed straight through to every `write_envelope` call — never read off
    any ambient instance state (a reused `storage` must never leak one
    cycle's id onto another's rows).

    Extraction runs here, not in the adapter (ADR 0001 §8): `Adapter.fetch()`
    yields a bare `Envelope`, and one with a still-pending `extract`/
    `fallback_extract` field carries `Envelope.pending_extraction`, which
    `_resolve_extraction` resolves and clears before the record is written.
    `bundle`/`transport` are the model the cycle would reason with
    (`extractor.slm: inference` reuses it, E1); with either absent, every
    pending field is recorded `unextracted` with a reason -- the record is
    stored either way (ADR 0001), never rejected for a missing or failed
    extraction.

    A re-poll re-yields records already stored (the filesystem adapter yields
    every file each cycle), so the stored envelope is read first and handed
    to `_resolve_extraction`: a value that still checks is reused, and under
    `on_conflict: ignore` a stored record skips extraction -- no model call
    spent, no good value overwritten by a held one. A tombstoned key (its row
    rolled up) is held the same way, without a call: the store drops the record.
    """
    consumed = 0
    skips: dict[tuple[str, str], SkipRecord] = {}
    last_signal_at: datetime | None = None
    limits_trip: LimitsDecision | None = None
    extraction_now = now if now is not None else now_utc()
    extraction_cycle_id = cycle_id if cycle_id is not None else f"cycle-{uuid.uuid4().hex}"
    for adapter in adapters:
        async for item in adapter.fetch():
            if isinstance(item, SkippedRecord):
                _tally_skip(skips, adapter.config.name, item.stream, item.record_id)
                continue
            envelope = item
            ingested = await ingest_envelope(
                envelope, adapter.config, storage, bundle=bundle, transport=transport, now=now,
                extraction_now=extraction_now, cycle_id=cycle_id,
                extraction_cycle_id=extraction_cycle_id,
            )
            if ingested is None:
                # A host adapter's own code built an Envelope naming a stream the
                # bundle never declared: the same skip as a tap's undeclared
                # stream -- counted and kept durably, never stored,
                # never a crash on a lookup into `config.streams`.
                _tally_skip(skips, adapter.config.name, _stream_of(envelope), envelope.id)
                continue
            envelope, tripped = ingested
            limits_trip = limits_trip or tripped
            consumed += 1
            if last_signal_at is None or envelope.timestamp > last_signal_at:
                last_signal_at = envelope.timestamp
    return consumed, last_signal_at, limits_trip, list(skips.values())


# --- extractor cascade: fill `extract`/`fallback_extract` fields, check every
# value before it reaches `fields` (ADR 0001 §8: checked against its source
# text, else held) -- the model proposes, code disposes, at the input seam ---


def _parse_json_object(text: str) -> dict[str, Any] | None:
    """Best-effort JSON object extraction from a model reply: bare JSON, then
    the outermost ``{...}`` span -- tolerant parsing at this trust boundary
    (CLAUDE.md "tolerate at the boundary"), mirroring
    `inference.structured._extract_json`'s own posture without reaching into
    that module's private helper -- this seam's reply shape (flat field ->
    value) is its own, not a `CycleEmission`."""
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            return data
    except ValueError:
        pass
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        try:
            data = json.loads(text[start : end + 1])
            if isinstance(data, dict):
                return data
        except ValueError:
            pass
    return None


def _extraction_schema(
    pending: Mapping[str, str], catalog_types: Mapping[str, str]
) -> dict[str, Any]:
    """JSON Schema for one extraction reply, projected off the adapter's own
    catalog (`inference/schema.py`'s posture: the contract stays the one source
    of truth, this only projects it): every field asked for, `string` or
    `number` per its catalog type, nullable ('I could not find it'), described
    by its `extract` instruction, no other key. Handed to the model verbatim
    and used to validate what comes back (`inference/structured.py`'s pattern)."""
    properties = {
        name: {"type": [kind, "null"], "description": pending[name]}
        for name, kind in catalog_types.items()
    }
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def _validate_extraction_reply(text: str, schema: Mapping[str, Any]) -> None:
    """Structural validation only (mirrors `inference.structured.parse_emission`'s
    own "Scope note"): a JSON object that validates against `schema`. Raises
    `ValueError` enumerating every violation, so `_LedgeredTransport` ledgers
    this attempt `invalid`. Whether a *present* value actually appears in the
    source text is `check_extracted_value`'s separate, later job (E4)."""
    data = _parse_json_object(text)
    if data is None:
        raise ValueError("no parseable JSON object found in the extraction reply")
    errors = sorted(
        jsonschema.Draft202012Validator(schema).iter_errors(data), key=lambda e: list(e.path)
    )
    if errors:
        raise ValueError(
            "; ".join(f"{'.'.join(str(p) for p in e.path) or '<root>'}: {e.message}" for e in errors)
        )


def _wrong_type(value: Any, field_schema: Mapping[str, Any]) -> str | None:
    """Why `value` is not the type `field_schema` declares, or `None` when it is.
    A quoted number is a wrong type: the model was told `number`."""
    error = next(iter(jsonschema.Draft202012Validator(field_schema).iter_errors(value)), None)
    return None if error is None else error.message


def _extraction_messages(schema: Mapping[str, Any], text: str) -> list[Message]:
    """The extraction prompt: one call per envelope, every pending field asked
    for together (one `extractor.from` text serves all of them). The schema
    carries each field's name, type and instruction, so the model is handed
    the types the reply is validated against (`structured.format_instruction`)."""
    return [
        Message(
            role=Role.system,
            content=(
                "Extract the fields below from the text you are given. Respond with a "
                "single JSON object and nothing else -- no prose outside it. It must "
                "validate against this JSON Schema (use null for a field you cannot "
                "find; no other keys):\n" + json.dumps(schema, indent=2)
            ),
        ),
        Message(role=Role.user, content=f"Text:\n{text}"),
    ]


def _catalog_type(adapter_config: AdapterConfig, type_: str, field_name: str) -> str | None:
    """The field's declared catalog type under this record's resolved `type`,
    or `None` when the catalog has no entry for it (E3 requires 'string'/
    'number' wherever a type IS declared; a field the catalog is silent on
    has no type to check against, so extraction is skipped with a reason
    rather than guessed)."""
    field_map = adapter_config.catalog.get(type_)
    return field_map.get(field_name) if field_map is not None else None


def _text_mark(text: str) -> str:
    """What ends the reason of a field the model failed on (the reply did not match, gave
    no value, or failed the check): a digest of that text, the only trace of it a store keeps.
    A held field with no mark, or another text's, failed for want of a model or a transport
    (no model, an error, the breaker) or on text since changed, so it is asked again; a
    marked one is final for this text and spends no further call."""
    return f" [text {hashlib.sha256(text.encode()).hexdigest()[:12]}]"


async def _resolve_extraction(
    envelope: Envelope,
    pending_extraction: PendingExtraction,
    *,
    adapter_config: AdapterConfig,
    normalize: NormalizeSpec,
    transport: ChatTransport | None,
    storage: StorageBackend,
    bundle: Bundle | None,
    now: datetime,
    cycle_id: str | None,
    stored: Envelope | None,
    on_conflict: OnConflict,
) -> tuple[Envelope, LimitsDecision | None]:
    """E5/E6: resolve every name in `pending_extraction.fields` to exactly one of
    `fields[name]` + `extracted[name]` (checked, E4) or `unextracted[name]` (a
    real reason), and clear `pending_extraction`, before the envelope is stored.
    A value that fails the check, or no model this cycle, never drops the
    record: identity/timestamp/type are deterministic (ADR 0001), only the
    field is left out. Returns the envelope and the breaker decision when an
    extraction call was blocked by `limits` (`None` otherwise).

    `stored` is the record's row from an earlier poll or send, if any. Under
    `on_conflict: ignore` it is kept as first stored and nothing is extracted.
    Otherwise a field it holds as `extracted` whose value still passes E4
    against the current text is reused with a fresh snippet, before any
    transport check or model call: unchanged text costs no call and survives an
    outage. A field it holds as `unextracted` goes to the model again unless the
    model already failed on this very text (`_text_mark`), and so does a field
    whose text changed. A key the store tombstoned is held with no call at all,
    `write_envelope` dropping the record as it always did.
    """
    fields = dict(envelope.fields)
    text = pending_extraction.text
    extracted = dict(envelope.extracted)
    unextracted = dict(envelope.unextracted)
    reasons = dict(envelope.unextracted_reason)

    def _hold(name: str, reason: SetAsideReason, why: str) -> None:
        # The text and the closed reason are set together here, so no held field has one without the other.
        unextracted[name], reasons[name] = why, reason

    # The instruction (`FieldSource.extract`, or `fallback_extract` when the
    # gate found no deterministic path value) is static per recipe -- the gate
    # doesn't repeat it per record, this looks it up per pending field in the
    # record's own `normalize` (its stream's, when the adapter declares streams).
    pending: dict[str, str] = {}
    for name in pending_extraction.fields:
        fs = normalize.fields.get(name)
        instruction = (fs.extract or fs.fallback_extract) if fs is not None else None
        if instruction:
            pending[name] = instruction
        else:
            _hold(name, SetAsideReason.no_instruction,
                  f"adapter '{envelope.source}' has no extract instruction for '{name}'")

    def _finish(tripped: LimitsDecision | None = None) -> tuple[Envelope, LimitsDecision | None]:
        resolved = envelope.model_copy(
            update={
                "fields": fields,
                "extracted": extracted,
                "unextracted": unextracted,
                "unextracted_reason": reasons,
                "pending_extraction": None,
            }
        )
        return resolved, tripped

    if not pending:
        return _finish()
    if stored is not None and on_conflict is OnConflict.ignore:
        for name in pending:
            _hold(name, SetAsideReason.kept_first, "record already stored; on_conflict: ignore keeps it as first stored")
        return _finish()
    if storage.is_rolled_up(envelope.source, envelope.id):
        for name in pending:
            _hold(name, SetAsideReason.rolled_up, "key already rolled up")
        return _finish()
    if not isinstance(text, str) or not text:
        for name in pending:
            _hold(name, SetAsideReason.no_text, "extractor.from did not resolve to text on this record")
        return _finish()

    catalog_types: dict[str, str] = {}
    for name in pending:
        kind = _catalog_type(adapter_config, envelope.type, name)
        if kind in ("string", "number"):
            catalog_types[name] = kind
        else:
            _hold(name, SetAsideReason.no_catalog_type, (
                f"adapter '{envelope.source}' catalog declares no 'string'/'number' "
                f"type for field '{name}' under type '{envelope.type}'"
            ))
    mark = _text_mark(text)
    if stored is not None:
        for name in list(catalog_types):
            if name in stored.extracted and name in stored.fields:
                ok, snippet = check_extracted_value(stored.fields[name], catalog_types[name], text)
                if ok:
                    fields[name], extracted[name] = stored.fields[name], snippet
                    del catalog_types[name]
            elif stored.unextracted.get(name, "").endswith(mark):
                # the model failed on this text: no second call
                _hold(name, stored.unextracted_reason[name], stored.unextracted[name])
                del catalog_types[name]
    if not catalog_types:
        return _finish()
    if transport is None or bundle is None:
        for name in catalog_types:
            _hold(name, SetAsideReason.no_model, "no model available this cycle")
        return _finish()

    schema = _extraction_schema(pending, catalog_types)
    ledgered = _LedgeredTransport(
        transport, storage, bundle, now, cycle_id,
        validate=lambda t: _validate_extraction_reply(t, schema),
    )
    try:
        completion = await ledgered.complete(_extraction_messages(schema, text))
    except _LimitsTripped as exc:
        for name in catalog_types:
            _hold(name, SetAsideReason.limits_tripped, "limits breaker tripped before this extraction call")
        return _finish(exc.decision)
    except TransportError as exc:
        for name in catalog_types:
            _hold(name, SetAsideReason.model_failed, f"transport error: {type(exc).__name__}: {exc}")
        return _finish()

    data = _parse_json_object(completion.text)
    for name, kind in catalog_types.items():
        if data is None:
            _hold(name, SetAsideReason.reply_malformed, "model reply was not a JSON object" + mark)
            continue
        value = data.get(name)
        if value is None:
            _hold(name, SetAsideReason.no_value, "model did not return a value for this field" + mark)
            continue
        wrong = _wrong_type(value, schema["properties"][name])
        if wrong is not None:
            _hold(name, SetAsideReason.reply_malformed, f"model reply does not match the schema: {wrong}" + mark)
            continue
        ok, detail = check_extracted_value(value, kind, text)
        if ok:
            fields[name] = parse_number(value) if kind == "number" else value
            extracted[name] = detail
        else:
            _hold(name, SetAsideReason.not_in_text, detail + mark)
    return _finish()


def _status_records(
    storage: StorageBackend, bundle: Bundle, objective_status: Mapping[str, ObjectiveStatus], now: datetime
) -> list[StatusRecord]:
    """Per-objective status rows for this cycle: each objective's lifecycle is resolved from
    its stored row and this cycle's evaluation (`core.lifecycle`, DESIGN.md §5). A goal-less bundle
    has none: no rows."""
    if bundle.goal is None:
        return []
    objectives = bundle.goal.resolved()
    window = parse_duration(bundle.goal.evaluate_every)
    return [
        resolve_objective(
            label, objectives[label], status, storage.get_status(label),
            now=now, revision=bundle.revision, window=window,
        )
        for label, status in objective_status.items()
    ]


def _capability_catalog_lines(bundle: Bundle) -> list[str]:
    """Per declared capability: method name, an optional description (the
    JSON-Schema-standard `description` key on `params_schema`, when the
    bundle author set one — `Capability` itself has no dedicated description
    field and this is a read of already-generic JSON Schema, not a second
    source of truth), and the compact params schema itself so the model can
    both choose the method and format its params. Empty
    when `bundle.capabilities` is empty — the caller only appends this
    block when it's non-empty, so the empty-catalog prompt stays
    byte-identical to today."""
    lines = ["", "Capabilities you may propose (method, description, params schema):"]
    for cap in bundle.capabilities:
        description = cap.params_schema.get("description") if cap.params_schema else None
        header = f"- {cap.method}" + (f": {description}" if description else "")
        lines.append(header)
        lines.append(f"  params schema: {json.dumps(cap.params_schema, sort_keys=True)}")
    return lines


def _build_messages(
    bundle: Bundle,
    measures: Mapping[str, MeasureValue],
    objective_status: Mapping[str, ObjectiveStatus],
    storage: StorageBackend | None = None,
    *,
    since: KeptSession | None = None,
) -> list[Message]:
    """The per-cycle prompt: behavior + goal status + measures + (when
    declared) the capability catalog + (`tiered`/`rolling_window` only,
    including the `tiered` default an omitted `memory:` resolves to) the memory-policy
    context block (`memory.policies.context.assemble`); the other policies are refused at
    load until built, so no loaded bundle selects them. `storage`
    is optional, mirroring `run_cycle`'s own `transport`/`embedder` gating:
    omitted means no query and no memory block, never an error. The catalog
    is static per-cycle bundle config, not memory — it belongs in the same
    system message as behavior/principles, not the per-cycle
    goal/measures/memory block below. With `since` (a kept session that has
    replied) the memory block is only what arrived after that reply
    (`core.session.arrivals`): the session holds the rest.
    """
    lines = [bundle.behavior.directive]
    if bundle.behavior.personality:
        lines.append(bundle.behavior.personality)
    lines.extend(f"- {p}" for p in bundle.behavior.principles)
    if bundle.capabilities:
        lines.extend(_capability_catalog_lines(bundle))
    system = "\n".join(lines)

    resolved = bundle.goal.resolved() if bundle.goal is not None else {}
    goal_lines = ["Objective status this cycle:"]
    for label, status in objective_status.items():
        goal_lines.append(f"- {label} ({resolved[label].condition}): {status.value}")
    goal_lines.append("")
    goal_lines.append("Measures:")
    goal_lines.extend(f"- m.{name} = {value!r}" for name, value in measures.items())

    if storage is not None and since is not None:
        goal_lines.append("")
        goal_lines.append(f"New since your last reply (memory: {bundle.memory.policy}):")
        goal_lines.extend(arrivals(bundle, storage, since) or ["- nothing new has arrived"])
    elif storage is not None:
        memory_lines = assemble_memory_context(bundle, storage)
        if memory_lines:
            goal_lines.append("")
            goal_lines.append(f"Recent context (memory: {bundle.memory.policy}):")
            goal_lines.extend(memory_lines)

    return [
        Message(role=Role.system, content=system),
        Message(role=Role.user, content="\n".join(goal_lines)),
    ]


async def _dispatch_proposal(
    registry: Registry,
    executor: Executor,
    actor: Principal,
    measures: Mapping[str, MeasureValue],
    proposal: ActionProposal,
    context_ref: str,
    *,
    handler_timeout: float | None = None,
    customer: str | None = None,
) -> ExecutionResult:
    """One proposal through the gate + executor (DESIGN.md §6 stages 3-4).
    An unregistered `method` has no `Capability` to gate against — `Executor.run()`
    still needs *a* `GateDecision`, so a `deny` stand-in proves it is never
    consulted (mirrors `tests/test_action_pipeline.py`'s unregistered-method case).
    `context_ref` is also this cycle's `cycle_id` — the one id
    `run_cycle` mints, threaded to `Executor.run` under both names: one gated,
    one not (ADR 0013 §6). `handler_timeout` is this call's bound (a turn's own); a cycle passes none.
    `customer` is the speaking customer of a turn: a capability that names a `customer` parameter gets it
    from here just before the gate, and a proposal that set it is refused by the gate with its own reason."""
    capability = registry.capability(proposal.method)
    refusal: GateDecision | None = None
    if capability is not None and capability.customer is not None and customer is not None:
        if capability.customer in proposal.params:
            refusal = GateDecision(
                mode=ApprovalMode.deny,
                reason=f"params.{capability.customer}: the customer is supplied by Loom from the turn, never proposed",
            )
        else:
            proposal = proposal.model_copy(update={"params": {**proposal.params, capability.customer: customer}})
    decision = (
        refusal if refusal is not None
        else evaluate_gate(capability, actor, measures, proposal) if capability is not None
        else GateDecision(mode=ApprovalMode.deny)
    )
    proposal_id = f"prop-{uuid.uuid4().hex}"
    return await executor.run(
        proposal, proposal_id, decision, context_ref=context_ref, cycle_id=context_ref,
        handler_timeout=handler_timeout,
    )


def _validate_host_wiring(
    bundle: Bundle, transport: ChatTransport | None, adapters: Sequence[Adapter]
) -> None:
    """ADR 0012 §4 "declare what the host supplies": every mismatch between a
    bundle's `host` declarations and what is actually wired into this call is
    refused before the first cycle, never trusted blind. A host-supplied
    transport self-declares by carrying a `locality` attribute
    (`contracts.bundle.HostTransport`); a host-supplied adapter self-declares
    through its own `config.transport is Transport.host` (adapters already
    carry that field, so no new type is needed there)."""
    is_host_transport = isinstance(transport, HostTransport)
    if bundle.inference.provider == HOST_PROVIDER and not is_host_transport:
        raise ValueError(
            "bundle declares inference.provider 'host' but no host-supplied "
            "transport was given -- pass a ChatTransport carrying a `locality` "
            "attribute as transport= (ADR 0012)"
        )
    if is_host_transport and bundle.inference.provider != HOST_PROVIDER:
        raise ValueError(
            f"a host-supplied transport (declares `locality`) was given, but "
            f"inference.provider is {bundle.inference.provider!r}, not 'host' -- "
            "a host never silently overrides a bundle's own inference block "
            "(ADR 0012)"
        )
    if is_host_transport and transport.locality is not bundle.inference.location:
        raise ValueError(
            f"host transport locality {transport.locality.value!r} disagrees with "
            f"inference.location {bundle.inference.location.value!r} -- refused "
            "before any cycle, never trusted blind (ADR 0012)"
        )

    declared_host = {a.name for a in bundle.adapters if a.transport is Transport.host}
    supplied_host = {a.config.name for a in adapters if a.config.transport is Transport.host}
    missing = sorted(declared_host - supplied_host)
    if missing:
        raise ValueError(
            f"adapter(s) {missing} declare transport 'host' but no matching "
            "host-supplied adapter was given (ADR 0012)"
        )
    extra = sorted(supplied_host - declared_host)
    if extra:
        raise ValueError(
            f"host-supplied adapter(s) {extra} have no matching 'host' "
            "declaration in bundle.adapters (ADR 0012)"
        )


def _validate_session_wiring(bundle: Bundle, transport: ChatTransport | None) -> None:
    """A bundle that keeps a session (`inference.session: keep`) is given a transport that can:
    a model that cannot would answer every cycle statelessly while the bundle says otherwise."""
    if bundle.inference.session is SessionMode.keep and transport is not None and not transport.keeps_sessions:
        raise ValueError(
            f"bundle declares inference.session 'keep' but the transport given ({type(transport).__name__}) "
            "keeps no session -- pass the coding-agent transport its provider names"
        )


async def _request(
    bundle: Bundle,
    storage: StorageBackend,
    transport: ChatTransport,
    now: datetime,
    cycle_id: str,
    messages: Sequence[Message],
    measures: Mapping[str, MeasureValue],
    status: Mapping[str, ObjectiveStatus],
) -> EmissionResult:
    """The cycle's model call, validated: `request_emission` over the ledgered transport.
    Under `inference.session: keep` it is made in the agent's own last session (read from the
    store, never held), sending only what arrived since that session last replied; with none
    yet, or one that never replied, the whole context. A session the agent finds gone, or that
    `core.session.outlived`, is replaced by a new one given the whole context, and the
    replacement notes the session it replaced on its rows."""
    if bundle.inference.session is not SessionMode.keep:
        return await request_emission(
            _LedgeredTransport(transport, storage, bundle, now, cycle_id), messages, bundle.output_schema,
            capabilities=bundle.capabilities, mode=bundle.inference.structured_output,
        )
    return await request_kept(
        bundle, storage, transport, now, cycle_id, kept=storage.kept_session(), messages=messages,
        resume=lambda since: _build_messages(bundle, measures, status, storage, since=since),
    )


def _check_turn_emission(text: str, bundle: Bundle) -> None:
    parse_emission(text, bundle.output_schema, bundle.capabilities, turn=True, choices=bundle.choices)


async def request_kept(
    bundle: Bundle,
    storage: StorageBackend,
    transport: ChatTransport,
    now: datetime,
    cycle_id: str,
    *,
    kept: KeptSession | None,
    messages: Sequence[Message],
    resume: Callable[[KeptSession], Sequence[Message]],
    owner: SessionOwner | None = None,
    turn: bool = False,
    checked: Bundle | None = None,
) -> EmissionResult:
    """A validated model call in a kept session, begun or resumed (`inference.session: keep`), for a
    cycle (`_request`) or a conversation's turn (`core.chat`); `kept` is the session the caller read
    from the store, `None` when there is none. A resumed session that has replied is sent `resume(kept)`,
    what it has not seen; a session that has not replied, or none, is sent `messages`, the whole
    context. A session the agent found gone, or that `core.session.outlived`, is replaced by a new
    one given the whole context, and the replacement notes the session it replaced on its rows.
    `owner` folds the calls' rows into that conversation's session instead of the bundle's; `turn` is a
    conversation's turn asking in its own output contract (`structured.format_instruction`); `checked` is the
    bundle a turn's proposals are validated against when the model is shown another (`core.chat`)."""
    against = checked if checked is not None else bundle
    check = (lambda text: _check_turn_emission(text, against)) if turn else None
    replaces = None
    if kept is not None and outlived(bundle, storage, kept):
        replaces, kept = kept.id, None
    resumed = SessionRef(id=kept.id if kept is not None else None)
    first = messages
    if kept is not None and kept.replied_at is not None:
        first = resume(kept)
    try:
        return await request_emission(
            _LedgeredTransport(
                transport, storage, bundle, now, cycle_id, replaces=replaces, owner=owner, validate=check,
            ), first,
            bundle.output_schema, capabilities=bundle.capabilities,
            mode=bundle.inference.structured_output, session=resumed, turn=turn,
            checked=against.capabilities, choices=bundle.choices,
        )
    except SessionLost:
        if resumed.id is None:  # a session begun just now cannot be gone: a refusal to start one is not retried
            raise
        return await request_emission(
            _LedgeredTransport(
                transport, storage, bundle, now, cycle_id, replaces=resumed.id, owner=owner, validate=check,
            ), messages,
            bundle.output_schema, capabilities=bundle.capabilities,
            mode=bundle.inference.structured_output, session=SessionRef(), turn=turn,
            checked=against.capabilities, choices=bundle.choices,
        )


def _validate_children_wiring(bundle: Bundle, supervisor: Supervisor | None) -> None:
    """A bundle that declares `agents.children` runs with the supervisor that spawns and
    reaps them, and one that declares none runs without: either mismatch is refused before the
    first cycle, as a host mismatch is (`_validate_host_wiring`), never trusted blind."""
    declared = bool(bundle.agents.children)
    if declared and supervisor is None:
        raise ValueError(
            "bundle declares agents.children but no `supervisor` was given -- its children would "
            "never be reaped (core.children.Supervisor, built with the bundle's wiring)"
        )
    if supervisor is not None and not declared:
        raise ValueError("a `supervisor` was given but the bundle declares no agents.children")


def _validate_stats_embedder(bundle: Bundle, embedder: Embedder | None) -> None:
    """`observability.stats: true` needs an embedder, so a host that passed
    none and has no `loom[embeddings]` extra is refused before any cycle work
    (ADR 0012 §2 "refuse where a capability is missing"): the probe asks
    whether the extra is importable, never which platform this is. Without
    this the cycle spent a model call and then raised mid-cycle. Refused on
    the declaration, not only on a cycle that reasons: the same bundle either
    runs on this host or is refused with a reason, never "usually fine"."""
    if bundle.observability.stats and embedder is None and not embeddings_importable():
        raise EmbeddingsUnavailable(
            "bundle declares observability.stats: true, but no embedder is "
            "available: install the `loom[embeddings]` extra, or pass an "
            "`embedder=` to run_cycle (ADR 0012) -- refused before the "
            "cycle, not after a model call is spent"
        )


_FAILURE_LINKS = 3  # a failure and two of its `__cause__` chain: the cause a record must name, not a dump
_FAILURE_CHARS = 300  # one link's message, cut


def failure_text(exc: BaseException) -> str:
    """A failure as one line a record holds: its type and message, then each `__cause__` down its chain
    (`_FAILURE_LINKS` links at most, each message cut to `_FAILURE_CHARS`). A bare failure reads as it
    always did, `TransportError: boom`; a chained one adds `; caused by OSError: no such model`, so a
    broken model and a bad reply tell apart."""
    parts: list[str] = []
    link: BaseException | None = exc
    while link is not None and len(parts) < _FAILURE_LINKS:
        message = str(link)[:_FAILURE_CHARS]
        parts.append(f"{type(link).__name__}: {message}" if message else type(link).__name__)
        link = link.__cause__
    return "; caused by ".join(parts)


class _LimitsTripped(LoomError):
    """The breaker tripped before a model-call attempt inside one cycle's retry
    loop. Control flow only: raised by `_LedgeredTransport`, caught by
    `run_cycle`, which ends the cycle limits-tripped."""

    def __init__(self, decision: LimitsDecision) -> None:
        super().__init__(decision.reason)
        self.decision = decision


class _LedgeredTransport(ChatTransport):
    """``inner``, checking `limits` before every model-call attempt and writing
    one ``inferred`` ledger row per attempt as it returns, on the cycle clock
    (ADR 0013 §5) — the rows `check_limits` counts, so every retry,
    rejected reply and transport failure spends the breaker's budget, and a
    tripped breaker stops the next retry, not just the next cycle. A
    wrapper because `request_emission` has no per-attempt hook and
    `EmissionInvalid` drops its completions. The verdict is the same
    `parse_emission` call `request_emission` makes on the reply, so the row
    records the verdict its retry loop acts on. Cycle-scoped: only
    ``complete`` is ledgered, and ``inner``'s lifecycle stays the caller's.

    ``gen_ai.client.operation.duration`` (OTel's name, seconds; ADR 0013 §3) is
    measured with ``time.monotonic()`` around ``inner.complete`` alone — the
    attempt itself, not the local ``parse_emission`` validation after it
    returns — so a slow structured-output check never inflates what this
    column reports as the provider's own latency. Recorded on every outcome,
    transport failures included, the same "every attempt, not just
    successes" posture `check_limits` already counts by.

    ``validate`` is the one injection point: it defaults to the
    cycle-reasoning check this class has always made (`parse_emission`
    against the bundle's own `output_schema`), but `_resolve_extraction`
    passes its own structural check (`_validate_extraction_reply`) instead --
    an extraction reply is never shaped like a `CycleEmission`, so reusing the
    default here would ledger every extraction attempt `invalid`. Either way
    the breaker/ledger mechanics (this class's whole reason to exist) are
    identical: checked before every attempt, written after every outcome
    (ADR 0013 §5: every extraction call is a model call).

    A call made in a kept session (`session`, passed by `request_emission` with each call) is
    ledgered with the session it used (`gen_ai.conversation.id`); one the agent found gone is
    marked so, and ``replaces`` (a replacement call's lost session) is noted on its rows.
    """

    def __init__(
        self,
        inner: ChatTransport,
        storage: StorageBackend,
        bundle: Bundle,
        now: datetime,
        cycle_id: str | None,
        *,
        validate: Callable[[str], None] | None = None,
        replaces: str | None = None,
        owner: SessionOwner | None = None,
    ) -> None:
        self._inner = inner
        self._storage = storage
        self._bundle = bundle
        self._now = now
        self._cycle_id = cycle_id
        self._validate = validate
        self._replaces = replaces
        self._owner = owner

    async def complete(
        self,
        messages: Sequence[Message],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        session: SessionRef | None = None,
    ) -> Completion:
        decision = check_limits(self._storage, self._bundle.limits, now=self._now)
        if decision.tripped:
            raise _LimitsTripped(decision)  # no call made, so no row written
        started = time.monotonic()
        asked = session.id if session is not None else None
        try:
            if session is None:
                completion = await self._inner.complete(
                    messages, temperature=temperature, max_tokens=max_tokens
                )
            else:
                completion = await self._inner.complete(
                    messages, temperature=temperature, max_tokens=max_tokens, session=session
                )
        except TransportError as exc:
            duration = time.monotonic() - started
            # A failing endpoint polled every cycle is a runaway loop too: it counts.
            self._write(
                messages, LedgerOutcome.transport_error, None,
                {"error": failure_text(exc), **({SESSION_LOST: True} if isinstance(exc, SessionLost) else {})},
                duration, exc.session or asked,
            )
            raise
        duration = time.monotonic() - started
        used = completion.session or asked
        validate = self._validate or self._validate_cycle_emission
        try:
            validate(completion.text)
        except ValueError as exc:
            self._write(messages, LedgerOutcome.invalid, completion, {"errors": [str(exc)]}, duration, used)
        else:
            self._write(messages, LedgerOutcome.success, completion, None, duration, used)
        return completion

    def _validate_cycle_emission(self, text: str) -> None:
        parse_emission(text, self._bundle.output_schema, self._bundle.capabilities)

    def _write(
        self,
        messages: Sequence[Message],
        outcome: LedgerOutcome,
        completion: Completion | None,
        validation_result: dict[str, Any] | None,
        duration: float,
        conversation: str | None = None,
    ) -> None:
        """No ``model_output``/``context_ref`` — the two columns
        ``audit.payloads`` gates — so a call row is identical under every
        policy; ``validation_result`` is written under every policy, as the
        executor writes its own. ``token_usage`` keeps the provider's raw
        ``usage`` payload when the reply carried one (ADR 0013 §3 sufficient
        statistic), else the transport's normalized count, else nothing.
        ``cycle_id`` (ADR 0013 §6) is the one exception to "no model_output/
        context_ref": the plain, ungated correlator, set from the id this
        transport was constructed with. ``duration`` is a second:
        ``gen_ai.client.operation.duration`` is never gated by
        ``audit.payloads`` either, same posture as the other `gen_ai.*`
        columns this method already writes unconditionally.
        ``bundle.audit.transcripts`` (ADR 0013 §8) is a third, independent exception
        -- gated here, at the call site, the same convention `write_stats`
        already uses (the primitive itself is ungated): when on, this
        attempt's exact ``messages``/``completion.text`` go to the companion
        transcript table, keyed to the ``inferred`` row's own id, never into
        `model_output`/`context_ref` themselves.

        Written through `write_model_call` -- the ledger row (duration
        included) and its transcript (when any) in one transaction, not two
        separate `write_audit`/`write_transcript` calls (ADR 0013 §8):
        a `/stream` reader tails the ledger by row id and never revisits one
        it already read, so two commits left a real window where it could
        see the row with no transcript yet and never come back for it."""
        if self._replaces is not None:
            validation_result = {**(validation_result or {}), "replaces_session": self._replaces}
        usage = completion.usage if completion is not None else None
        raw_usage = completion.raw.get("usage") if completion is not None else None
        if isinstance(raw_usage, dict):
            token_usage: dict[str, Any] | None = raw_usage
        else:
            token_usage = usage.model_dump() if usage is not None else None
        entry = AuditEntry(
            proposal_id=f"call-{uuid.uuid4().hex}",
            timestamp=self._now,
            checkpoint_stage=CheckpointStage.inferred,
            cycle_id=self._cycle_id,
            outcome=outcome,
            validation_result=validation_result,
            token_usage=token_usage,
            # `model` is optional only under `provider: host`
            # (contracts/bundle.py) -- None there unless the host gives a
            # label, never a sentinel. `gen_ai_provider_name` is the
            # dedicated column that names who answered, for every
            # provider, not only `host` (ADR 0013 §3).
            gen_ai_request_model=self._bundle.inference.model,
            gen_ai_response_model=completion.model if completion is not None else None,
            gen_ai_usage_input_tokens=usage.prompt_tokens if usage is not None else None,
            gen_ai_usage_output_tokens=usage.completion_tokens if usage is not None else None,
            gen_ai_provider_name=self._bundle.inference.provider,
            gen_ai_client_operation_duration=duration,
            gen_ai_conversation_id=conversation,
            gen_ai_usage_cache_read_input_tokens=usage.cache_read_tokens if usage is not None else None,
            gen_ai_usage_cache_creation_input_tokens=usage.cache_write_tokens if usage is not None else None,
            gen_ai_usage_reasoning_output_tokens=usage.reasoning_tokens if usage is not None else None,
        )
        if self._bundle.audit.transcripts:
            self._storage.write_model_call(
                entry,
                prompt=[m.model_dump(mode="json") for m in messages],
                answer=completion.text if completion is not None else None,
                conversation=self._owner,
            )
        else:
            self._storage.write_model_call(entry, conversation=self._owner)


def _reads_output(rule: NotificationRule) -> bool:
    """Whether the rule references model output (`out.*`) in its `when` or its
    `message` template — such a rule has nothing to
    read or render on a cycle with no emission. `when` uses the same static
    reference walk as the loader and `safety/notify.py`; `message` uses
    `contracts.bindings.template_fields`, the one reader of the template grammar the load
    check and `safety/notify.py::_render_text` share."""
    with CEL_COMPILE_LOCK:  # measure_refs compiles (util/cel_lock.py)
        if measure_refs(rule.when, root="out"):
            return True
    if rule.message is None:
        return False
    return any(template_root(field) == "out" for field in template_fields(rule.message))


def _apply_cooldown(
    fired: Sequence[FiredNotification],
    rules: Mapping[str, NotificationRule],
    last_notified: Mapping[str, datetime],
    now: datetime,
) -> tuple[list[FiredNotification], dict[str, datetime]]:
    """Cooldown debounce, applied here — `safety/notify.py`'s evaluator is
    pure/stateless by its own design and says so ("a caller that wires
    storage applies cooldown there"). This function itself stays pure
    in-memory debounce logic; `run_cycle` is the caller that seeds its
    `last_notified` argument from `storage.last_notification_times()` and
    persists the survivors afterward (module docstring) — this function
    never touches storage.

    Returns the surviving `FiredNotification`s themselves, not the
    `Notification` contract shape — `run_cycle` is the one place that needs
    both the typed contract rows (for `storage.write_notification` /
    `CycleResult.notifications`) and the dataclass `deliver_fired` actually
    takes; converting once at that single call site, instead of
    here, avoids a shape neither of this function's two callers-of-callers
    needs before it does (`test_apply_cooldown_*` in `tests/test_core_loop.py`
    only ever asserts on `.rule`, so it's untouched by this change)."""
    kept: list[FiredNotification] = []
    updated = dict(last_notified)
    for f in fired:
        rule = rules[f.rule]
        prior = last_notified.get(f.rule)
        if rule.cooldown is not None and prior is not None and (now - prior) < parse_duration(rule.cooldown):
            continue
        kept.append(f)
        updated[f.rule] = now
    return kept, updated


def _apply_cap(
    fired: Sequence[FiredNotification],
    rules: Mapping[str, NotificationRule],
    delivered_in_day: Mapping[str, int],
) -> tuple[list[FiredNotification], list[FiredNotification]]:
    """Daily cap (`max_per_day`), applied after `_apply_cooldown`. Pure, like it: `run_cycle`
    passes each capped rule's count of delivered firings in the 24 hours before `now`
    (`storage.count_notifications_since`). A firing over its rule's cap is held back: returned
    apart, to be stored as suppressed and delivered to no channel (ADR 0010 §1). Each kept
    firing counts toward the rest of this cycle's firings too.

    Returns ``(kept, held)``."""
    kept: list[FiredNotification] = []
    held: list[FiredNotification] = []
    counted = dict(delivered_in_day)
    for f in fired:
        cap = rules[f.rule].max_per_day
        if cap is not None and counted.get(f.rule, 0) >= cap:
            held.append(f)
            continue
        kept.append(f)
        counted[f.rule] = counted.get(f.rule, 0) + 1
    return kept, held


def _proxy_text(output: Mapping[str, Any]) -> str:
    """One deterministic string from the cycle's validated `output` fields —
    stable (sorted) key order so the same emission always embeds to the same
    text; ADR 0006 proxy fidelity is "embed the agent's validated output text
    (recommendation/rationale + declared out.*)"."""
    return "\n".join(f"{key}: {value}" for key, value in sorted(output.items()))


def _overall_objective_status(objective_status: Mapping[str, ObjectiveStatus]) -> ObjectiveStatus:
    """Collapse this cycle's per-objective outcomes to the single value the
    `stats` row's grouping column needs (`StatsRow.objective_status` is one
    enum, not a per-objective map). Worst-first: one `failed` objective makes
    the cycle's outcome `failed` even if others passed (matches `off_target`'s
    own `any(... failed ...)` test); `no_data` beats an all-`passed` result
    since "not yet measured" isn't a clean pass."""
    values = set(objective_status.values())
    if ObjectiveStatus.failed in values:
        return ObjectiveStatus.failed
    if ObjectiveStatus.no_data in values:
        return ObjectiveStatus.no_data
    return ObjectiveStatus.passed


def _one_cycle_per_store(turn: Callable[..., Any]) -> Callable[..., Any]:
    """Run `turn` holding its store's cycle lock for the whole turn, so a cycle
    asked for while another runs on that store, in this process or any other, is
    refused with `CycleRunning` naming the running one (`StorageBackend.hold_cycle`).
    Every path that runs a cycle calls `run_cycle`, so this is the one guard."""

    @functools.wraps(turn)
    async def guarded(bundle: Bundle, storage: StorageBackend, *args: Any, cycle_id: str | None = None, **kwargs: Any):
        cycle_id = cycle_id if cycle_id is not None else new_cycle_id()
        with storage.hold_cycle(cycle_id):
            return await turn(bundle, storage, *args, cycle_id=cycle_id, **kwargs)

    return guarded


@_one_cycle_per_store
async def run_cycle(
    bundle: Bundle,
    storage: StorageBackend,
    registry: Registry,
    executor: Executor,
    *,
    actor: Principal,
    transport: ChatTransport | None = None,
    embedder: Embedder | None = None,
    adapters: Sequence[Adapter] = (),
    last_notified: Mapping[str, datetime] | None = None,
    now: datetime | None = None,
    secrets: SecretBackend | None = None,
    http_client: httpx.AsyncClient | None = None,
    timezone: str | None = None,
    cycle_id: str | None = None,
    supervisor: Supervisor | None = None,
) -> CycleResult:
    """One on-demand heartbeat turn (DESIGN.md §5's "run now" overlay).

    `registry`/`executor` are built once per bundle upstream (same convention
    as `safety.executor.Executor`'s own docstring); `transport` is required
    only when an off-target cycle actually needs to reason — an on-target
    cycle never touches it, so a caller with nothing failing may omit it.
    Before any of that, `_validate_host_wiring` refuses a mismatch between
    `bundle`'s `host` declarations and the actual `transport`/`adapters`
    given here (ADR 0012) — a host embedding Loom loads its bundle via
    `load_bundle(path, allow_host=True)` (`config/loader.py`), then calls
    this function directly with its own transport/adapters.

    `embedder` is the proxy-stats seam: only touched when
    `bundle.observability.stats` is true AND this cycle actually produced a
    valid emission to embed. A cycle that never reasons, or reasons but never
    gets a valid emission, writes zero stats rows and never constructs or
    touches an embedder — `LocalEmbedder`'s lazy `sentence_transformers`
    import (`inference/embeddings.py`) is only ever reached from inside that
    gated branch, the zero-cost-when-off half of the DoD. A missing
    `embedder` falls through to constructing a real `LocalEmbedder()` at the
    point of use (ADR 0006 pins one embedding model, so there is a canonical
    default) -- but only where the `loom[embeddings]` extra is importable:
    `_validate_stats_embedder` refuses a `stats: true` bundle with neither
    before any cycle work (ADR 0012 §2). Sampling runs after the proposals are
    dispatched, so a failure there never discards them. `Embedder` is
    still its own ABC seam (`inference/embeddings.py`, same shape as
    `ChatTransport`) so tests inject a fake and the suite never pays for a
    real model load.

    The turn holds the store's cycle lock throughout (`_one_cycle_per_store`): a cycle
    already running on that store, in any process, raises `CycleRunning` naming it before
    any work. `cycle_id` names the turn up front, for a caller that holds the lock itself
    and claims a key under it (`core.commands`); omitted, the turn mints its own.

    `timezone` is the host's IANA zone name, required every cycle when the bundle
    declares `timezone: host` and refused otherwise (`safety/zone.py::validate_host_timezone`,
    ADR 0012); the measures' calendar periods are read in it (ADR 0004).

    `secrets`/`http_client` are `safety.deliver.deliver_fired`'s own
    injection seam, passed straight through — `None` is a legal value for
    both (a webhook channel needing `secret_ref` with no `secrets` degrades
    that channel's delivery to `ok=False`, never raises past this function).
    Only touched when a firing survives cooldown; a cycle that notifies
    nothing constructs no HTTP client (mirrors the `embedder` gating above).

    `supervisor` is the agent's children (`core.children`), required exactly when the bundle
    declares `agents.children`. A cycle reaps at its boundaries and nowhere else (DESIGN.md §5):
    at the start, children that ended on their own, ran past their `ttl` or were left by a cycle
    that ended without reaping them; at the end, those and every child whose policy is `reap`.
    The ones reaped are `CycleResult.reaped`.
    """
    _validate_host_wiring(bundle, transport, adapters)
    _validate_session_wiring(bundle, transport)
    _validate_children_wiring(bundle, supervisor)
    host_zone = validate_host_timezone(bundle, timezone, caller="run_cycle")
    _validate_stats_embedder(bundle, embedder)
    live = now is None  # no pinned `now` -- a real "run now" turn, not a replay/test/host
    now = now if now is not None else now_utc()
    reaped: list[str] = []
    if supervisor is not None:
        reaped += await supervisor.reap_boundary(Boundary.start, now)
    # Wall-clock elapsed, measured the same way
    # `_LedgeredTransport` already measures one model-call attempt's own
    # duration (`time.monotonic()`) -- never from `now`, which may be a
    # `--now` replay's fixed instant and would make every cycle's duration
    # read zero.
    cycle_started_monotonic = time.monotonic()
    context_ref = cycle_id if cycle_id is not None else new_cycle_id()
    # The one id this turn mints, reused as `context_ref` below (gated,
    # DESIGN.md §9/ADR 0013 §7's existing meaning) AND passed explicitly, as
    # `cycle_id`, to every write this cycle makes (ADR 0013 §6) --
    # `_consume`'s `write_envelope`, `write_status` below, `write_stats`,
    # `write_notification`, `_LedgeredTransport`'s own ledger row, and
    # `Executor`'s own ledger writes inside `_dispatch_proposal`. Never
    # ambient instance state: a `storage` instance reused across cycles (an
    # embedded host) or by a later out-of-cycle write (a human release
    # through `/proposals`) must never leak one cycle's id onto another's row.
    consumed, last_signal_at, extraction_trip, skips = await _consume(
        adapters, storage, bundle=bundle, transport=transport, now=now, cycle_id=context_ref
    )

    # ADR 0004 §10: a live cycle's windowed measures anchor on the
    # instant ingestion just finished, not the cycle-start `now` fixed above --
    # a source that stamps a record at emit time always stamps it after that
    # `now`, so the unmoved anchor would hide the cycle's own fresh data from
    # its own windowed measures until the next cycle. Every other timestamp
    # this cycle writes (status, limits, notifications, the ledger) still
    # reads `now`, cycle-start, unchanged. A pinned `now` (a `--now` replay,
    # a test, an embedding host) is unaffected: `live` is False, so the same
    # value anchors both the cycle and the window, exactly as before.
    measures_now = now_utc() if live else now
    if host_zone is not None:
        # The same instant, seen in the host's zone: a `period` is read off `now`'s own
        # zone (`safety/measures.py::_period_start`). A bundle-declared zone is applied
        # by the store, for every caller, not just this one.
        measures_now = measures_now.astimezone(host_zone)
    measures = storage.compute_measures(bundle.measures, now=measures_now)
    objective_status = evaluate_objectives(bundle.goal, measures) if bundle.goal is not None else {}
    records = _status_records(storage, bundle, objective_status, now)
    for record in records:
        storage.write_status(record, cycle_id=context_ref)
    # A met or expired objective is retired: the model neither sees it nor is asked to fix it
    # (DESIGN.md §5), and with nothing active left the agent is served and reasons no more.
    active = {r.objective for r in records if r.lifecycle is ObjectiveLifecycle.active}
    served = is_served(records)

    # A cycle that raises past this
    # point (measures/objective_status already final -- a `TransportError`
    # mid-reasoning is the case a host hits first) still leaves a record;
    # the exception itself always propagates unchanged. A cycle that
    # raises *before* this point (still inside `_consume`/
    # `compute_measures`, above) never reaches this `try` at all, so it
    # leaves no record -- nothing to attach an error to yet.
    error_text: str | None = None
    original_exc: BaseException | None = None
    try:
        off_target = any(objective_status[label] is ObjectiveStatus.failed for label in active)

        emission: CycleEmission | None = None
        emission_errors: list[str] = []
        executions: list[ExecutionResult] = []
        deliveries: list[ChannelDeliveryResult] = []
        # `last_notified is None` means the caller isn't threading cooldown state
        # itself -- the real `python -m loom.core` shape, one process per cycle
        # (`core/__main__.py::_run` never passes it). Seed from the persisted
        # table instead of an empty dict there, so cooldown survives a fresh
        # process; an explicit (even empty) mapping is respected as-is, e.g. a
        # test that wants deterministic in-memory behavior without touching
        # storage. Skipped entirely when the bundle declares no notification
        # rules -- nothing to seed, no reason to pay for the query.
        if last_notified is not None:
            updated_last_notified = dict(last_notified)
        elif bundle.notifications:
            updated_last_notified = storage.last_notification_times()
        else:
            updated_last_notified = {}
        # An extraction call the breaker blocked during ingest (ADR 0013 §5)
        # trips this cycle like a blocked reasoning call: recorded below even
        # when the cycle is on-target and never reasons.
        limits_decision = extraction_trip if extraction_trip is not None else LimitsDecision(tripped=False)
        reasoned = False

        if off_target:
            # `_LedgeredTransport` re-checks before every attempt; this first check
            # lets a tripped cycle skip the prompt and need no `transport`.
            limits_decision = check_limits(storage, bundle.limits, now=now)
            if not limits_decision.tripped:
                if transport is None:
                    raise ValueError(
                        "cycle is off-target and needs to reason, but no `transport` was given"
                    )
                reasoned = True
                active_status = {k: v for k, v in objective_status.items() if k in active}
                messages = _build_messages(bundle, measures, active_status, storage)
                try:
                    result = await _request(
                        bundle, storage, transport, now, context_ref, messages, measures, active_status
                    )
                except EmissionInvalid as exc:
                    # Parked errored: last-good state untouched (DESIGN.md §5) — the
                    # status written above already reflects this cycle's measures.
                    emission_errors = exc.errors
                except _LimitsTripped as exc:
                    # A retry reached the cap: a limits-tripped cycle, not an emission error.
                    limits_decision = exc.decision
                else:
                    emission = result.emission
                    for proposal in emission.proposals:
                        executions.append(
                            await _dispatch_proposal(
                                registry, executor, actor, measures, proposal, context_ref
                            )
                        )
                    # After the dispatch loop: stats are observability, and a
                    # failure here still fails the cycle loudly, but never before its
                    # proposals are parked -- the model call is already spent.
                    if bundle.observability.stats:
                        # `goal_present` is the ADR 0006 experimental manipulation — "a
                        # knob turned before the cycle runs". A goal-less bundle never
                        # reasons (no objective can be off-target), so this branch runs only
                        # for a bundle with a goal, and `True` is the accurate value here.
                        proxy_embedder: Embedder = embedder if embedder is not None else LocalEmbedder()
                        vector = proxy_embedder.embed_one(_proxy_text(emission.output))
                        storage.write_stats(
                            vector=[float(x) for x in vector],
                            fidelity=StatsFidelity.proxy,
                            goal_present=True,
                            objective_status=_overall_objective_status(objective_status),
                            model=getattr(proxy_embedder, "model_name", None),
                            context_ref=context_ref,
                            cycle_id=context_ref,
                            timestamp=now,
                        )

        if limits_decision.tripped:
            # Today this fact only reaches `core/__main__.py`'s own
            # `_report` print -- a cycle that trips the breaker and is never
            # re-run (or whose stdout nobody kept) leaves no durable trace at
            # all. Whichever of the two trip sites produced it (the pre-reasoning
            # check above, or a retry blocked mid-loop via `_LimitsTripped`).
            record_limit_trip(storage, bundle, limits_decision, now, context_ref)

        # Every cycle, not only when the model reasoned. A rule whose
        # `when` reads `out.*` has nothing to read without an emission, so it is
        # evaluated only on emitting cycles; every other rule is evaluated each cycle.
        if emission is not None:
            notify_rules, notify_output = bundle.notifications, emission.output
        else:
            notify_rules = {
                label: rule
                for label, rule in bundle.notifications.items()
                if not _reads_output(rule)
            }
            notify_output = {}
        raw_fired = evaluate_notifications(notify_rules, notify_output, measures)
        cooled, _ = _apply_cooldown(raw_fired, bundle.notifications, updated_last_notified, now)
        delivered_in_day = {
            f.rule: storage.count_notifications_since(f.rule, now - timedelta(hours=24))
            for f in cooled
            if bundle.notifications[f.rule].max_per_day is not None
        }
        survived, held = _apply_cap(cooled, bundle.notifications, delivered_in_day)
        # A capped firing never starts a cooldown: only what is kept seeds it (ADR 0010 §1).
        updated_last_notified = {**updated_last_notified, **{f.rule: now for f in survived}}
        # Post-cooldown only (ADR 0005 §7): a suppressed rule
        # didn't notify anyone, so recording it would make the table lie
        # the same way the missing table used to. `notifications` is the
        # typed contract shape persisted/returned; `survived` is what
        # actually gets delivered below — a cooldown-suppressed firing
        # never reaches `deliver_fired` either (the
        # same "table lies about what was delivered" failure one layer up).
        notifications: list[Notification] = [
            Notification(
                rule=f.rule, severity=f.severity, text=f.text, ts=f.ts, context=dict(f.context)
            )
            for f in survived
        ]
        notification_ids = [
            storage.write_notification(notification, cycle_id=context_ref) for notification in notifications
        ]
        for f in held:
            storage.write_notification(
                Notification(rule=f.rule, severity=f.severity, text=f.text, ts=f.ts, context=dict(f.context)),
                cycle_id=context_ref,
                suppressed=True,
            )
        if survived:
            deliveries = await deliver_fired(
                survived, bundle, secrets=secrets, http_client=http_client
            )
            # ADR 0010 §1: key each in-memory delivery outcome back to the
            # `notifications` row it belongs to. `rule` unambiguously picks that row -- a rule fires
            # at most once per cycle (`evaluate_notifications` iterates rule
            # labels), so `notifications`/`notification_ids` never carry the same
            # rule twice here.
            notification_id_by_rule = dict(zip((n.rule for n in notifications), notification_ids))
            for d in deliveries:
                storage.write_delivery(
                    DeliveryRecord(
                        notification_id=notification_id_by_rule[d.rule],
                        channel=d.channel,
                        transport=d.transport,
                        ok=d.ok,
                        error=d.error,
                        ts=now,
                        cycle_id=context_ref,
                    )
                )
    except BaseException as exc:  # a cancelled cycle (CancelledError) is recorded too, never as a success
        error_text = f"{type(exc).__name__}: {exc}"
        original_exc = exc
        raise
    finally:
        # ADR 0005 §5: every cycle leaves one summary record, quiet or not -- this
        # turn's own `measures`/`objective_status`, never recomputed after the
        # fact (the DoD's own words). `NO_DATA` is a live sentinel only
        # `core`/`safety` import (storage never does, `storage/backend.py`
        # module docstring); translating it to `MeasureSample.no_data` here,
        # the one seam that already imports both sides, is what lets
        # `write_cycle_record` stay ignorant of it. `ended_at` anchors on `now`
        # (deterministic under `--now` replay, like every other timestamp this
        # function writes) plus the real wall-clock elapsed since this turn
        # started -- never `now` twice, which would always read a zero duration.
        # `error_text` (governor SCOPE amendment) is set by the `except`
        # clause above when this turn raised; `None` on an ordinary cycle --
        # either way this `finally` runs exactly once, success or failure,
        # because reaching this `try` already means measures/objective_status
        # exist. The boundary reap comes first so a failing record write cannot skip it,
        # and its own failure is held until the record is written.
        reap_error: Exception | None = None
        if supervisor is not None:
            try:
                reaped += await supervisor.reap_boundary(Boundary.end, now)
            except Exception as exc:
                reap_error = exc
        measure_samples = {
            name: MeasureSample(no_data=True) if value is NO_DATA else MeasureSample(value=value)
            for name, value in measures.items()
        }
        ended_at = now + timedelta(seconds=time.monotonic() - cycle_started_monotonic)
        try:
            # This loop builds the one redacted view
            # (`core.definition.definition_view`, the same builder `GET /definition`
            # uses) and hands storage its JSON -- storage stores what it is given
            # and never dumps the bundle itself, so a `bundle_revisions` row can
            # never carry more than `/definition` already exposes (ADR 0008).
            storage.write_cycle_record(
                bundle,
                cycle_id=context_ref,
                started_at=now,
                ended_at=ended_at,
                measures=measure_samples,
                objective_status=objective_status,
                definition=definition_view(bundle).model_dump(mode="json"),
                error=error_text,
                skips=skips,
            )
        except Exception as record_exc:
            # The cycle is already failing
            # (`original_exc` set by the `except` above) -- that original
            # exception is what must reach the caller unchanged (this
            # unit's own DoD). Letting `record_exc` propagate from this
            # `finally` would replace it outright (a `finally`'s raise
            # always wins over the exception it ran during), silently
            # swapping "the cycle failed because X" for "the record write
            # failed because Y". `add_note` (Python >=3.11, pyproject
            # `requires-python`) attaches Y to X without masking it --
            # visible in X's traceback, not raised in its place. No
            # `original_exc` means the cycle itself succeeded and this
            # write failure is the only error there is, so it propagates
            # normally.
            if original_exc is not None:
                original_exc.add_note(
                    f"cycle record write also failed: {type(record_exc).__name__}: {record_exc}"
                )
            else:
                raise
        if reap_error is not None:
            if original_exc is None:
                raise reap_error
            original_exc.add_note(f"reaping children also failed: {type(reap_error).__name__}: {reap_error}")

    status = AgentStatus(
        name=bundle.name,
        revision=bundle.revision,
        objectives=[
            ObjectiveStatusView(
                objective=r.objective,
                status=r.status.value,
                lifecycle=r.lifecycle.value,
                evaluated_at=r.evaluated_at,
            )
            for r in storage.list_status()
        ],
        liveness=Liveness(
            last_signal_at=last_signal_at, last_cycle_at=now, idle=last_signal_at is None
        ),
    )

    return CycleResult(
        consumed=consumed,
        skips=skips,
        measures=measures,
        objective_status=objective_status,
        reasoned=reasoned,
        emission=emission,
        emission_errors=emission_errors,
        executions=executions,
        notifications=notifications,
        deliveries=deliveries,
        last_notified=updated_last_notified,
        limits=limits_decision,
        status=status,
        served=served,
        reaped=tuple(reaped),
    )

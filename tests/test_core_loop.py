"""The heartbeat — `run_cycle` composes consume -> measures ->
evaluate -> (off-target) reason -> dispose -> notify -> status.

Proves the DoD against real pieces of `tests/bundles/bundle.reference.yaml`
(its `append_note` capability, `codex-cli`-shaped notification/output
patterns) without needing that bundle's own unbuilt adapters (a subprocess
Singer tap, a push HTTP receiver) — a hand-built small bundle plays the same
role `tests/test_action_pipeline.py` already established for the safety
pipeline. Helper functions (`_apply_cooldown`, `_build_messages`, `_consume`)
are tested directly, mirroring `test_inference.py`'s `_extract_json` precedent
for a private-but-worth-pinning unit.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import sqlite3
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from loom.adapters import FilesystemPollAdapter
from loom.contracts import (
    AdapterConfig,
    ApprovalMode,
    AuditConfig,
    AuditPayloads,
    BehaviorSpec,
    Bundle,
    Capability,
    EntityMemory,
    Envelope,
    ExtractorCascade,
    FieldSource,
    IdentitySpec,
    IdentityStrategy,
    InferenceConfig,
    IngestSpec,
    Limits,
    Locality,
    NormalizeMode,
    NormalizeSpec,
    NotificationChannel,
    NotificationRule,
    NotificationTransport,
    ObjectiveSpec,
    OnConflict,
    OutputField,
    OutputFieldType,
    OutputSchema,
    PendingExtraction,
    Principal,
    PrincipalKind,
    RetentionSpec,
    RiskTier,
    RollingWindowMemory,
    Severity,
    SkippedRecord,
    StorageConfig,
    StreamSpec,
    StructuredOutputMode,
    TieredMemory,
    TriggerMode,
    TriggerSpec,
)
from loom.core.loop import (
    CycleResult,
    _apply_cap,
    _apply_cooldown,
    _build_messages,
    _consume,
    run_cycle,
)
from loom.util.time import now_utc
from loom.core.value_check import check_extracted_value as _check_extracted_value
from loom.inference import ChatTransport, Completion, Role, TokenUsage, TransportError
from loom.inference.embeddings import Embedder
from loom.contracts.runtime import Notification
from loom.safety.executor import Executor
from loom.safety.notify import FiredNotification
from loom.safety.registry import Registry
from loom.safety.release import list_pending
from loom.secrets import SecretBackend
from loom.core import history
from loom.storage import LimitsCap, ObjectiveStatus, SkipRecord, SqliteStorageBackend, workspace_dir
from loom.storage.records import MeasureSample, ObjectiveOutcome

from .support import make_bundle, mlx_lm_importable, wire
from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)
from .one_certificate import one_certificate  # noqa: F401  (a fixture)

_NOW = datetime(2026, 7, 26, 12, 0, 0, tzinfo=timezone.utc)

_ACTOR = Principal(id="scheduler", kind=PrincipalKind.schedule, roles=[], authenticated=True)

_NOTE_CAPABILITY = Capability(
    method="append_note",
    risk=RiskTier.mutating,
    approval=ApprovalMode.auto,
    params_schema={
        "type": "object",
        "properties": {
            "patron_id": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9._-]*$"},
            "note": {"type": "string"},
        },
        "required": ["patron_id", "note"],
    },
    handler="loom_example.actions:append_note",
    workspace=True,
)

_FLAG_EMISSION = {
    "proposals": [
        {
            "method": "append_note",
            "params": {"patron_id": "patron-1", "note": "overdue loan"},
            "rationale": "count_x is 0",
        }
    ],
    "output": {"recommendation": "flag", "rationale": "measure is off-target"},
}


class _ScriptedTransport(ChatTransport):
    """Replays canned replies in order; records every conversation handed to it and the session each call was
    made in. It stands in for a coding-agent CLI too (`inference.session: keep`): a session it begins is named
    (`scripted-N`, N counting every one begun by any instance, so no two are alike) and one it resumes keeps its id."""

    keeps_sessions = True
    _begun = itertools.count(1)

    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)
        self.calls: list[list] = []
        self.sessions: list = []

    async def complete(self, messages, *, temperature=None, max_tokens=None, session=None) -> Completion:
        self.calls.append(list(messages))
        self.sessions.append(session)
        named = None if session is None else session.id or f"scripted-{next(_ScriptedTransport._begun)}"
        return Completion(text=self.replies[len(self.calls) - 1], session=named)


class _FakeEmbedder(Embedder):
    """Zero-cost stand-in for `LocalEmbedder` — no torch, no model
    load, so the suite's 60s budget never pays for a real sentence-transformers
    encode. Only needed here because `bundle.reference.yaml` itself sets
    `observability.stats: true`."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def embed_one(self, text: str) -> list[float]:
        self.calls.append(text)
        return [0.0, 0.0, 0.0]


def _bundle(**overrides) -> Bundle:
    defaults = dict(
        measures={
            "count_x": {"aggregation": "count", "filter": "type == 'x'", "default": 0},
        },
        behavior=BehaviorSpec(
            directive="a terse test agent",
            principles=["never nag"],
            personality="dry",
        ),
        capabilities=[_NOTE_CAPABILITY],
        notifications={
            "flagged": NotificationRule(
                when="out.recommendation == 'flag'",
                severity=Severity.warning,
                message="flagged!",
                cooldown="1h",
            )
        },
    )
    return make_bundle("loop-test", objectives={"has_x": "m.count_x > 0"}, **{**defaults, **overrides})


def _on_target_bundle(**overrides) -> Bundle:
    kwargs = dict(
        name="loop-on-target-test",
        schema_version="v1",
        goal=ObjectiveSpec(objectives={"trivial": "1 == 1"}),
        behavior=BehaviorSpec(directive="a terse test agent"),
        inference=InferenceConfig(
            provider="local", model="m", endpoint="http://127.0.0.1:8080/v1", location=Locality.local,
            structured_output=StructuredOutputMode.prompt_fallback,
        ),
    )
    kwargs.update(overrides)
    with warnings.catch_warnings():  # no measures at all -> nothing unreferenced to warn about
        warnings.simplefilter("ignore")
        return Bundle(**kwargs)


def _write_obs(storage, *, source: str, type: str, ts: datetime, **fields) -> None:
    """One observation into `storage`'s log -- the write-side counterpart
    memory context assembly reads back via `query_observations`."""
    storage.write_envelope(
        Envelope(
            id=f"{source}-{ts.isoformat()}",
            source=source,
            type=type,
            timestamp=ts,
            ingested_at=ts,
            fields=fields,
        ),
        OnConflict.update,
    )


# --- _apply_cooldown: pure debounce logic --------------------------------------


def test_cooldown_unconfigured_fires():
    rules = {"r": NotificationRule(when="true", severity=Severity.info)}
    fired = [FiredNotification(rule="r", severity=Severity.info, text="t", ts=_NOW, context={})]
    kept, updated = _apply_cooldown(fired, rules, {}, _NOW)
    assert [n.rule for n in kept] == ["r"]
    assert updated == {"r": _NOW}


def test_cooldown_first_fire():
    rules = {"r": NotificationRule(when="true", severity=Severity.info, cooldown="1h")}
    fired = [FiredNotification(rule="r", severity=Severity.info, text="t", ts=_NOW, context={})]
    kept, updated = _apply_cooldown(fired, rules, {}, _NOW)
    assert [n.rule for n in kept] == ["r"]
    assert updated == {"r": _NOW}


def test_cooldown_suppresses_in_window():
    rules = {"r": NotificationRule(when="true", severity=Severity.info, cooldown="1h")}
    fired = [FiredNotification(rule="r", severity=Severity.info, text="t", ts=_NOW, context={})]
    prior = {"r": _NOW - timedelta(minutes=30)}
    kept, updated = _apply_cooldown(fired, rules, prior, _NOW)
    assert kept == []
    assert updated == prior  # a suppressed rule never fired -> its last-fired time is unchanged


def test_cooldown_fires_after_window():
    rules = {"r": NotificationRule(when="true", severity=Severity.info, cooldown="1h")}
    fired = [FiredNotification(rule="r", severity=Severity.info, text="t", ts=_NOW, context={})]
    prior = {"r": _NOW - timedelta(hours=2)}
    kept, updated = _apply_cooldown(fired, rules, prior, _NOW)
    assert [n.rule for n in kept] == ["r"]
    assert updated == {"r": _NOW}


# --- _build_messages ------------------------------------------------------------


def test_build_messages_goal_measures():
    bundle = _bundle()
    measures = {"count_x": 0}
    status = {"has_x": ObjectiveStatus.failed}
    system, user = _build_messages(bundle, measures, status)
    assert "a terse test agent" in system.content
    assert "dry" in system.content
    assert "never nag" in system.content
    assert "has_x" in user.content and "fail" in user.content
    assert "m.count_x = 0" in user.content


def test_build_messages_catalog():
    # Per declared capability, the prompt carries the method name
    # and its (compact) params schema, so the model can both choose the method and
    # format its params. Two capabilities, so "every declared method" (DoD wording)
    # is actually exercised, not just the fixture's lone default.
    escalate = Capability(
        method="escalate",
        risk=RiskTier.dangerous,
        approval=ApprovalMode.human,
        params_schema={"type": "object", "properties": {"reason": {"type": "string"}}},
    )
    bundle = _bundle(capabilities=[_NOTE_CAPABILITY, escalate])
    system, _ = _build_messages(bundle, {"count_x": 0}, {"has_x": ObjectiveStatus.failed})
    assert "append_note" in system.content
    assert "patron_id" in system.content  # a params_schema property, not restated by hand
    assert json.dumps(_NOTE_CAPABILITY.params_schema, sort_keys=True) in system.content
    assert "escalate" in system.content
    assert json.dumps(escalate.params_schema, sort_keys=True) in system.content


def test_build_messages_cap_header():
    # Governor amendment (blind-judge catch): no prior test built a capability
    # whose params_schema carries a top-level "description" key, so
    # _capability_catalog_lines's `- method: description` branch had zero
    # coverage. Pins both sides of the `if description else` conditional in one
    # test: a described capability gets the `: <description>` suffix, a
    # description-less one gets the bare `- <method>` header, immediately
    # followed by its params-schema line.
    described = Capability(
        method="notify_ops",
        risk=RiskTier.mutating,
        approval=ApprovalMode.auto,
        params_schema={
            "type": "object",
            "description": "Page the on-call channel.",
            "properties": {"message": {"type": "string"}},
        },
    )
    bare = Capability(
        method="archive_thread",
        risk=RiskTier.mutating,
        approval=ApprovalMode.auto,
        params_schema={"type": "object", "properties": {"thread_id": {"type": "string"}}},
    )
    bundle = _bundle(capabilities=[described, bare])
    system, _ = _build_messages(bundle, {"count_x": 0}, {"has_x": ObjectiveStatus.failed})
    assert "- notify_ops: Page the on-call channel.\n" in system.content
    assert "- archive_thread\n  params schema:" in system.content
    assert "- archive_thread:" not in system.content  # no leaked/fabricated description


def test_build_messages_empty_catalog():
    # Zero declared capabilities -> prompt unchanged from
    # today. Exact equality against a hand-reconstructed system message without a
    # catalog, not a smoke test.
    bundle = _bundle(capabilities=[])
    system, _ = _build_messages(bundle, {"count_x": 0}, {"has_x": ObjectiveStatus.failed})
    pre_change_lines = [bundle.behavior.directive]
    if bundle.behavior.personality:
        pre_change_lines.append(bundle.behavior.personality)
    pre_change_lines.extend(f"- {p}" for p in bundle.behavior.principles)
    assert system.content == "\n".join(pre_change_lines)


# --- _build_messages: memory-policy context assembly ----------------


def test_build_messages_tiered_default(tmp_path):
    # A bundle without `memory:` gets the same context block as
    # one declaring the default explicitly. Proven against a populated log so
    # a restored `model_fields_set` gate (omitted -> no block) fails here.
    omitted = _bundle()
    assert "memory" not in omitted.model_fields_set
    explicit = _bundle(memory=TieredMemory())
    storage, _, _ = wire(tmp_path, omitted)
    _write_obs(storage, source="s", type="obs", ts=_NOW, note="must surface")

    measures = {"count_x": 0}
    status = {"has_x": ObjectiveStatus.failed}
    _, from_omitted = _build_messages(omitted, measures, status, storage)
    _, from_explicit = _build_messages(explicit, measures, status, storage)
    assert from_omitted.content == from_explicit.content
    assert "Recent context (memory: tiered):" in from_omitted.content
    assert "must surface" in from_omitted.content


def test_build_messages_rolling_window(tmp_path):
    bundle = _bundle(memory=RollingWindowMemory(policy="rolling_window", window=2, token_budget=8000))
    storage, _, _ = wire(tmp_path, bundle)
    _write_obs(storage, source="s", type="obs", ts=_NOW - timedelta(minutes=3), note="oldest")
    _write_obs(storage, source="s", type="obs", ts=_NOW - timedelta(minutes=2), note="middle")
    _write_obs(storage, source="s", type="obs", ts=_NOW - timedelta(minutes=1), note="newest")

    _, user = _build_messages(bundle, {"count_x": 0}, {"has_x": ObjectiveStatus.failed}, storage)
    assert "newest" in user.content
    assert "middle" in user.content
    assert "oldest" not in user.content  # window=2 -> only the 2 most recent
    assert "Recent context (memory: rolling_window):" in user.content


def test_build_messages_tiered_hot_count(tmp_path):
    bundle = _bundle(memory=TieredMemory(hot=1, token_budget=8000))
    storage, _, _ = wire(tmp_path, bundle)
    _write_obs(storage, source="s", type="obs", ts=_NOW - timedelta(minutes=2), note="older")
    _write_obs(storage, source="s", type="obs", ts=_NOW - timedelta(minutes=1), note="newer")

    _, user = _build_messages(bundle, {"count_x": 0}, {"has_x": ObjectiveStatus.failed}, storage)
    assert "newer" in user.content
    assert "older" not in user.content  # hot=1 -> only the single most-recent
    assert "Recent context (memory: tiered):" in user.content


def test_build_messages_tiered_budget(tmp_path):
    # hot=5 would admit both rows; a token_budget too small for both must still
    # cut the list down to what fits -- the two bounds (`context._within_budget`)
    # are independent, so a generous `hot` with a tight budget isn't silently
    # ignored.
    bundle = _bundle(memory=TieredMemory(hot=5, token_budget=50))
    storage, _, _ = wire(tmp_path, bundle)
    _write_obs(storage, source="s", type="obs", ts=_NOW - timedelta(minutes=1), note="x" * 500)
    _write_obs(storage, source="s", type="obs", ts=_NOW, note="tiny")

    _, user = _build_messages(bundle, {"count_x": 0}, {"has_x": ObjectiveStatus.failed}, storage)
    assert "tiny" in user.content  # newest row fits within budget
    assert "x" * 500 not in user.content  # older, oversized row is trimmed by budget


def test_build_messages_entity_policy(tmp_path):
    # `entity` (like `summary_buffer`/`retrieval`) sizes
    # separately. Declaring it must not crash and must not silently pull in the
    # tiered/rolling_window read path -- `assemble` returns `None` for it.
    # `entity` is refused at load, so the policy is swapped in
    # past validation to keep the loop's own no-reader branch pinned.
    bundle = _bundle().model_copy(
        update={"memory": EntityMemory(policy="entity", entity_key="fields.id")}
    )
    storage, _, _ = wire(tmp_path, bundle)
    _write_obs(storage, source="s", type="obs", ts=_NOW, note="irrelevant")

    _, user = _build_messages(bundle, {"count_x": 0}, {"has_x": ObjectiveStatus.failed}, storage)
    assert "Recent context" not in user.content
    assert "irrelevant" not in user.content


# --- _consume --------------------------------------------------------------------


def _fs_adapter(tmp_path) -> FilesystemPollAdapter:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "note.md").write_text("hello")
    config = AdapterConfig(
        name="notes",
        trigger=TriggerSpec(mode=TriggerMode.poll),
        normalize=NormalizeSpec(mode=NormalizeMode.passthrough, type="x"),
        options={"path": str(tmp_path)},
    )
    return FilesystemPollAdapter(config)


async def test_consume_writes_last_signal(tmp_path):
    bundle = _bundle()
    storage, _, _ = wire(tmp_path / "db", bundle)
    adapter = _fs_adapter(tmp_path / "notes")

    consumed, last_signal_at, _, skips = await _consume([adapter], storage)

    assert consumed == 1
    assert skips == []
    assert last_signal_at is not None
    rows = storage.compute_measures(bundle.measures, now=_NOW)
    assert rows["count_x"] == 1  # the note landed as type 'x', the measure's filter


async def test_consume_no_adapters_nothing(tmp_path):
    storage, _, _ = wire(tmp_path, _bundle())
    consumed, last_signal_at, _, skips = await _consume([], storage)
    assert consumed == 0
    assert skips == []
    assert last_signal_at is None


class _FixtureAdapter:
    """A poll source that re-emits the same stamped history every cycle."""

    def __init__(self, envelopes: list[Envelope]) -> None:
        self.envelopes = envelopes
        self.config = AdapterConfig(
            name="fixture",
            trigger=TriggerSpec(mode=TriggerMode.poll),
            normalize=NormalizeSpec(mode=NormalizeMode.passthrough, type="x"),
            options={"path": "unused"},  # native's required option; never polled
        )

    async def fetch(self):
        for envelope in self.envelopes:
            yield envelope


async def test_retention_cycle_not_wall_clock(tmp_path):
    # Replaying a fixed past day (`--now`) sweeps as that day
    # would -- rows inside raw_window of the cycle clock stay, older ones roll up.
    bundle = _on_target_bundle(storage=StorageConfig(retention=RetentionSpec(raw_window="1d")))
    stamped = {
        "in_2h": _NOW - timedelta(hours=2),
        "in_20h": _NOW - timedelta(hours=20),
        "out_3d": _NOW - timedelta(days=3),
    }
    adapter = _FixtureAdapter(
        [Envelope(id=i, source="fixture", type="x", timestamp=ts, ingested_at=ts) for i, ts in stamped.items()]
    )
    for _cycle in range(2):  # one store open per cycle, as `python -m loom.core` runs
        storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
        registry = Registry(bundle)
        await run_cycle(
            bundle, storage, registry, Executor(registry, storage), actor=_ACTOR, adapters=[adapter], now=_NOW
        )
        ids = {r["id"] for r in storage.query_observations(select=["id"], limit=10).rows}
        storage.close()
    assert ids == {"in_2h", "in_20h"}


# --- a live cycle counts its own fresh data (ADR 0004 §10) ---------------------------------


async def test_windowed_measure_sees_own_ingest(
    tmp_path, monkeypatch
):
    """A live cycle (no pinned `now`) fixes `now` before `_consume` ingests; a
    source that stamps a record at its own emit time always stamps it after
    that `now`. This fixture stamps `t_mid`, strictly between the cycle-start
    instant and the instant ingestion finishes -- on pre-fix code the window's
    recent edge stayed at cycle-start and excluded it (`count_x` read 0, one
    cycle stale); after the fix the edge is the post-ingestion instant, so the
    same cycle's own windowed measure counts it."""
    t_start = datetime(2026, 9, 30, 12, 0, 0, tzinfo=timezone.utc)
    t_mid = t_start + timedelta(seconds=1)
    t_after_consume = t_start + timedelta(seconds=2)
    clock = iter([t_start, t_after_consume])
    monkeypatch.setattr("loom.core.loop.now_utc", lambda: next(clock))

    bundle = _on_target_bundle(
        goal=ObjectiveSpec(objectives={"has_recent_x": "m.count_x > 0"}),
        measures={
            "count_x": {
                "aggregation": "count",
                "filter": "type == 'x'",
                "window": "1h",
                "default": 0,
            },
        },
    )
    storage, registry, executor = wire(tmp_path, bundle)
    adapter = _FixtureAdapter(
        [Envelope(id="fresh", source="fixture", type="x", timestamp=t_mid, ingested_at=t_mid)]
    )
    # Only reached if the measure stays stale (pre-fix): `has_recent_x` would
    # read off-target and reason. A harmless no-op reply keeps either outcome
    # from raising, so this test isolates the measure/edge bug, not reasoning.
    transport = _ScriptedTransport(
        [json.dumps({"proposals": [], "output": {"recommendation": "ok", "rationale": "r"}})]
    )

    result = await run_cycle(
        bundle, storage, registry, executor,
        actor=_ACTOR, transport=transport, adapters=[adapter],
    )

    assert result.consumed == 1
    assert result.measures["count_x"] == 1
    assert result.objective_status == {"has_recent_x": ObjectiveStatus.passed}
    assert result.reasoned is False
    # The cycle's other timestamps stay at cycle-start -- only the measures
    # anchor floats to the post-ingestion instant (ADR 0004).
    assert result.status.liveness.last_cycle_at == t_start


async def test_pinned_now_replay_same_fixture(tmp_path, monkeypatch):
    """The DoD's other half: a caller that pins `now` (replay/test/host) must
    see the measure anchored at that one value, exactly as before this fix --
    a record stamped after the pinned `now` stays outside the window."""
    t_start = datetime(2026, 9, 30, 12, 0, 0, tzinfo=timezone.utc)
    t_after = t_start + timedelta(seconds=1)  # stamped after the pinned `now`
    # The wall clock reads just past the record: a pinned cycle that consulted
    # it would count the record, so this pins "never the clock when pinned".
    monkeypatch.setattr("loom.core.loop.now_utc", lambda: t_start + timedelta(seconds=2))

    bundle = _on_target_bundle(
        goal=ObjectiveSpec(objectives={"has_recent_x": "m.count_x > 0"}),
        measures={
            "count_x": {
                "aggregation": "count",
                "filter": "type == 'x'",
                "window": "1h",
                "default": 0,
            },
        },
    )
    storage, registry, executor = wire(tmp_path, bundle)
    adapter = _FixtureAdapter(
        [Envelope(id="late", source="fixture", type="x", timestamp=t_after, ingested_at=t_after)]
    )
    transport = _ScriptedTransport(
        [json.dumps({"proposals": [], "output": {"recommendation": "ok", "rationale": "r"}})]
    )

    result = await run_cycle(
        bundle, storage, registry, executor,
        actor=_ACTOR, transport=transport, adapters=[adapter], now=t_start,
    )

    assert result.consumed == 1
    assert result.measures["count_x"] == 0  # pinned `now` is still the edge, unmoved
    assert result.objective_status == {"has_recent_x": ObjectiveStatus.failed}


# --- extractor cascade (ADR 0001 §8): fill, check, hold ---------------------------


def _extraction_adapter_config(
    fields: list[str] | None = None, *, phantom: dict[str, dict[str, str]] | None = None,
    **catalog_types: str,
) -> AdapterConfig:
    # `fields` (every one declared `extract` provenance) defaults to exactly
    # the catalog's own keys. `phantom` adds extra catalog type entries this
    # adapter never emits -- the load check (ADR 0001 §8) refuses a field that has
    # NO checkable catalog type anywhere, so a test that
    # wants the per-record runtime fallback (`core/loop.py::_resolve_
    # extraction`'s own `_catalog_type` lookup, scoped to one record's
    # resolved type) must still declare the field's type somewhere globally,
    # just not under the type this record resolves to.
    declared = fields if fields is not None else list(catalog_types)
    catalog = {"purchase": dict(catalog_types)}
    if phantom:
        catalog.update(phantom)
    return AdapterConfig(
        name="bank",
        trigger=TriggerSpec(mode=TriggerMode.poll),
        normalize=NormalizeSpec(
            mode=NormalizeMode.declarative,
            type="purchase",
            fields={name: FieldSource(extract=f"the {name}") for name in declared},
            extractor=ExtractorCascade(slm="inference", from_="$.body_text"),
        ),
        catalog=catalog,
        options={"path": "unused"},  # native's required option; never polled
    )


class _PendingExtractionAdapter:
    """One already-gated envelope per `fetch()` call, carrying the gate's own
    typed `pending_extraction` handshake (`Envelope.pending_extraction`) --
    the shape `NormalizeGate._build` produces for a declarative spec with
    `extract` fields, built here directly so these tests pin `_consume`'s own
    half without needing a real adapter/tap underneath."""

    def __init__(self, config: AdapterConfig, envelopes: list[Envelope]) -> None:
        self.config = config
        self.envelopes = envelopes

    async def fetch(self):
        for envelope in self.envelopes:
            yield envelope


def _pending_envelope(id_: str, text: str, *fields: str) -> Envelope:
    return Envelope(
        id=id_, source="bank", type="purchase", timestamp=_NOW, ingested_at=_NOW,
        pending_extraction=PendingExtraction(fields=list(fields), text=text),
    )


async def test_consume_extract_checks_source(tmp_path):
    # E1/E4/E6: `slm: inference` reuses the cycle's own transport; a value
    # the model returns that genuinely appears (after normalizing currency/
    # grouping) in the source text lands in `fields`, snippet in `extracted`,
    # and the private handshake key never reaches storage.
    bundle = _bundle()
    storage, _, _ = wire(tmp_path, bundle)
    config = _extraction_adapter_config(amount="number", merchant="string")
    adapter = _PendingExtractionAdapter(
        config, [_pending_envelope("o1", "Paid $45.00 to Acme Corp on Monday.", "amount", "merchant")]
    )
    transport = _ScriptedTransport(['{"amount": 45.0, "merchant": "Acme Corp"}'])

    consumed, _, _, _ = await _consume([adapter], storage, bundle=bundle, transport=transport, now=_NOW, cycle_id="c1")

    assert consumed == 1
    env = storage.get_envelope("bank", "o1")
    assert env is not None
    assert env.fields == {"amount": 45.0, "merchant": "Acme Corp"}
    assert env.unextracted == {}
    assert set(env.extracted) == {"amount", "merchant"}
    assert "45.00" in env.extracted["amount"] and "Acme Corp" in env.extracted["merchant"]


async def test_consume_holds_failed_check(tmp_path):
    # E4/E5: the check is pinned here, not merely trusted -- a model value
    # that does NOT appear in the source text must never reach `fields`,
    # whatever else about the reply was well-formed. This is the test that
    # fails if `_check_extracted_value` is bypassed: removing the check call
    # in `_resolve_extraction` would let "Globex Corp" straight into `fields`.
    bundle = _bundle()
    storage, _, _ = wire(tmp_path, bundle)
    config = _extraction_adapter_config(amount="number", merchant="string")
    adapter = _PendingExtractionAdapter(
        config, [_pending_envelope("o1", "Paid $45.00 to Acme Corp on Monday.", "amount", "merchant")]
    )
    # amount checks out; merchant does not appear in the text at all.
    transport = _ScriptedTransport(['{"amount": 45.0, "merchant": "Globex Corp"}'])

    await _consume([adapter], storage, bundle=bundle, transport=transport, now=_NOW, cycle_id="c1")

    env = storage.get_envelope("bank", "o1")
    assert env is not None
    assert env.fields == {"amount": 45.0}  # merchant never lands
    assert "merchant" in env.unextracted and "amount" not in env.unextracted
    assert "Globex Corp" in env.unextracted["merchant"]
    assert "amount" in env.extracted and "merchant" not in env.extracted


async def test_consume_holds_no_transport(tmp_path):
    # E5: "or no model" -- an on-target-free cycle that never built a
    # transport still stores the record; every pending field gets a clear
    # reason, never silently dropped or guessed.
    bundle = _bundle()
    storage, _, _ = wire(tmp_path, bundle)
    config = _extraction_adapter_config(amount="number", merchant="string")
    adapter = _PendingExtractionAdapter(
        config, [_pending_envelope("o1", "Paid $45.00 to Acme Corp.", "amount", "merchant")]
    )

    consumed, _, _, _ = await _consume([adapter], storage, now=_NOW, cycle_id="c1")  # no bundle/transport

    assert consumed == 1
    env = storage.get_envelope("bank", "o1")
    assert env is not None
    assert env.fields == {}
    assert env.unextracted == {
        "amount": "no model available this cycle", "merchant": "no model available this cycle"
    }


async def test_consume_holds_uncheckable_type(tmp_path):
    # A field pending extraction whose resolved type's catalog entry doesn't
    # declare it has nothing to check against for THIS record -- held, not
    # guessed. `merchant` is declared `string` only under a phantom 'refund'
    # catalog type this adapter never emits, so the load-time refusal
    # (`AdapterConfig._extract_fields_need_checkable_catalog_types`)
    # is satisfied globally while the per-record runtime fallback
    # (`_catalog_type`, scoped to this envelope's own type 'purchase') still
    # has nothing to check 'merchant' against.
    bundle = _bundle()
    storage, _, _ = wire(tmp_path, bundle)
    config = _extraction_adapter_config(
        ["amount", "merchant"], amount="number", phantom={"refund": {"merchant": "string"}}
    )
    adapter = _PendingExtractionAdapter(
        config, [_pending_envelope("o1", "Paid $45.00 to Acme Corp.", "amount", "merchant")]
    )
    transport = _ScriptedTransport(['{"amount": 45.0}'])

    await _consume([adapter], storage, bundle=bundle, transport=transport, now=_NOW, cycle_id="c1")

    env = storage.get_envelope("bank", "o1")
    assert env is not None
    assert env.fields == {"amount": 45.0}
    assert "catalog" in env.unextracted["merchant"]


async def test_extraction_ledgered_and_limited(tmp_path):
    # E7: every extraction call is a model call -- ledgered (`inferred`
    # checkpoint stage) and counted by the SAME breaker reasoning calls spend.
    from loom.audit import CheckpointStage, LedgerOutcome

    bundle = _bundle(limits=Limits(max_calls=1, window="1d"))
    storage, _, _ = wire(tmp_path, bundle)
    config = _extraction_adapter_config(amount="number")
    adapter = _PendingExtractionAdapter(
        config,
        [
            _pending_envelope("o1", "Paid $10.00 total.", "amount"),
            _pending_envelope("o2", "Paid $20.00 total.", "amount"),
        ],
    )
    transport = _ScriptedTransport(['{"amount": 10.0}', '{"amount": 20.0}'])

    await _consume([adapter], storage, bundle=bundle, transport=transport, now=_NOW, cycle_id="c1")

    inferred = [r for r in storage.query_audit() if r.checkpoint_stage is CheckpointStage.inferred]
    assert len(inferred) == 1  # the breaker trips before a call is made -- no row for the second
    # A well-formed extraction reply is `success`: the default cycle-emission
    # check would ledger it `invalid` (it is not a `CycleEmission`), so this
    # fails if `_resolve_extraction` stops passing its own `validate`.
    assert inferred[0].outcome is LedgerOutcome.success
    assert len(transport.calls) == 1  # the second call never reached the transport at all
    # o1's call tripped the breaker open for o2 -- held with a clear reason,
    # not silently skipped.
    env1, env2 = storage.get_envelope("bank", "o1"), storage.get_envelope("bank", "o2")
    assert env1.fields == {"amount": 10.0}
    assert "limits" in env2.unextracted["amount"] or "breaker" in env2.unextracted["amount"]


# --- the extraction reply's output schema, built from the catalog types ----------------------------


async def test_extraction_prompt_json_schema(tmp_path):
    # The model is handed the types the reply is validated against: a JSON
    # schema in the prompt, projected off the adapter's catalog (`number` /
    # `string`, each nullable, each described by its `extract` instruction, no
    # other key) -- `inference/structured.py`'s pattern. Fails if the prompt goes
    # back to naming fields without their types.
    bundle = _bundle()
    storage, _, _ = wire(tmp_path, bundle)
    config = _extraction_adapter_config(amount="number", merchant="string")
    adapter = _PendingExtractionAdapter(
        config, [_pending_envelope("o1", "Paid $45.00 to Acme Corp on Monday.", "amount", "merchant")]
    )
    transport = _ScriptedTransport(['{"amount": 45.0, "merchant": "Acme Corp"}'])

    await _consume([adapter], storage, bundle=bundle, transport=transport, now=_NOW, cycle_id="c1")

    [system, user] = transport.calls[0]
    assert system.role is Role.system and "Paid $45.00 to Acme Corp on Monday." in user.content
    schema = json.loads(system.content[system.content.index("{"):])
    assert schema == {
        "type": "object",
        "properties": {
            "amount": {"type": ["number", "null"], "description": "the amount"},
            "merchant": {"type": ["string", "null"], "description": "the merchant"},
        },
        "required": ["amount", "merchant"],
        "additionalProperties": False,
    }


async def test_wrong_type_held_rest_land(tmp_path):
    # The reply is validated against the schema the model was handed: a quoted
    # number is the wrong type for `number` (the E4 check alone would have read
    # "45.00" as 45), so it is held with the schema's own reason, while the
    # well-typed field is still checked and stored. The attempt is ledgered
    # `invalid`. Fails if the type validation is removed (amount would land).
    from loom.audit import CheckpointStage, LedgerOutcome

    bundle = _bundle()
    storage, _, _ = wire(tmp_path, bundle)
    config = _extraction_adapter_config(amount="number", merchant="string")
    adapter = _PendingExtractionAdapter(
        config, [_pending_envelope("o1", "Paid $45.00 to Acme Corp on Monday.", "amount", "merchant")]
    )
    transport = _ScriptedTransport(['{"amount": "45.00", "merchant": "Acme Corp"}'])

    await _consume([adapter], storage, bundle=bundle, transport=transport, now=_NOW, cycle_id="c1")

    env = storage.get_envelope("bank", "o1")
    assert env is not None
    assert env.fields == {"merchant": "Acme Corp"} and set(env.extracted) == {"merchant"}
    assert "not of type 'number'" in env.unextracted["amount"] and "'45.00'" in env.unextracted["amount"]
    [row] = [r for r in storage.query_audit() if r.checkpoint_stage is CheckpointStage.inferred]
    assert row.outcome is LedgerOutcome.invalid
    assert row.validation_result["errors"][0].startswith("amount: ")


async def test_extra_reply_key_ledgered_invalid(tmp_path):
    # `additionalProperties: false` is part of the schema the reply is validated
    # against, so the attempt reads `invalid` in the ledger; the declared fields
    # are each still checked on their own, and the stray key goes nowhere.
    from loom.audit import CheckpointStage, LedgerOutcome

    bundle = _bundle()
    storage, _, _ = wire(tmp_path, bundle)
    config = _extraction_adapter_config(amount="number")
    adapter = _PendingExtractionAdapter(config, [_pending_envelope("o1", "Paid $45.00 total.", "amount")])
    transport = _ScriptedTransport(['{"amount": 45.0, "tip": 5}'])

    await _consume([adapter], storage, bundle=bundle, transport=transport, now=_NOW, cycle_id="c1")

    env = storage.get_envelope("bank", "o1")
    assert env is not None and env.fields == {"amount": 45.0} and "tip" not in env.fields
    [row] = [r for r in storage.query_audit() if r.checkpoint_stage is CheckpointStage.inferred]
    assert row.outcome is LedgerOutcome.invalid and "tip" in row.validation_result["errors"][0]


# --- E4's number check: the decimal mark, grouping, an invented value -------------


@pytest.mark.parametrize(
    ("value", "text"),
    [
        ("$1,234.50", "Total: $1,234.50 due"),
        (1234.5, "Total: $1,234.50 due"),
        ("1234.5", "Total: 1.234,50 EUR"),  # '.' grouping, ',' the decimal mark
        (45, "Paid 45,00 EUR to Acme"),  # a comma before two digits is the decimal mark
        ("45,00 €", "Paid €45,00 to Acme"),
        (1.5, "Weight 1,5 kg"),
        (1234567.89, "Sum 1,234,567.89 today"),
        (1234, "1,234 units shipped"),  # ambiguous lone ',' keeps the grouping reading
        (1.234, "ratio 1.234"),  # ambiguous lone '.' keeps the decimal reading
        (0.125, "rate 0,125"),  # no grouping can start with a zero
        (1234.567, "Weight 1234,567 kg"),  # a group head holds at most three digits
        (45, "Paid 45."),  # a sentence-final '.' is punctuation, not a decimal mark
        (-5, "Refund -$5.00 issued"),
    ],
)
def test_number_check_decimal_convention(value, text):
    ok, snippet = _check_extracted_value(value, "number", text)
    assert ok, snippet


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (4500, "Paid 45,00 EUR to Acme"),  # the 100x-wrong reading the old check let through
        (15, "Weight 1,5 kg"),
        (1234567, "Weight 1234,567 kg"),  # the 1000x-wrong grouping reading
        (1234, "Total 1.234,50 EUR"),
        (99, "Paid $45.00 to Acme"),  # invented: nowhere in the text
        (1234, "ratio 1.234"),
        (-10, "dated 2026-10-03"),  # the '-' of a date is a separator, never a minus
        ("about forty", "Paid $45.00"),
        (True, "Paid 1 time"),  # a bool is not a number
    ],
)
def test_number_check_refuses_absent(value, text):
    ok, reason = _check_extracted_value(value, "number", text)
    assert not ok
    assert "number" in reason or "does not appear" in reason


# --- extraction paths: outage, rejected reply, re-poll, breaker --------------------

_PURCHASE_TEXT = "Paid $45.00 to Acme Corp on Monday."


class _DownTransport(ChatTransport):
    """An endpoint that is down: every call raises, and counts."""

    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, messages, *, temperature=None, max_tokens=None) -> Completion:
        self.calls += 1
        raise TransportError("endpoint down")


def _fs_extraction_config(directory: Path, *, on_conflict: OnConflict = OnConflict.update) -> AdapterConfig:
    """A real `FilesystemPollAdapter` config whose files are `purchase` records
    with `amount`/`merchant` extracted from the file text; the file stem is the
    identity, so rewriting a file is the same record with new text."""
    return AdapterConfig(
        name="bank",
        trigger=TriggerSpec(mode=TriggerMode.poll),
        normalize=NormalizeSpec(
            mode=NormalizeMode.declarative,
            type="purchase",
            identity=IdentitySpec(strategy=IdentityStrategy.natural_key, key=["$.stem"]),
            fields={
                "amount": FieldSource(extract="the purchase amount"),
                "merchant": FieldSource(extract="the merchant name"),
            },
            extractor=ExtractorCascade(slm="inference", from_="$.content"),
        ),
        catalog={"purchase": {"amount": "number", "merchant": "string"}},
        ingest=IngestSpec(on_conflict=on_conflict),
        options={"path": str(directory), "pattern": "*.txt"},
    )


def _fs_extraction_adapter(directory: Path, texts: dict[str, str], **kwargs) -> FilesystemPollAdapter:
    directory.mkdir(parents=True, exist_ok=True)
    for stem, text in texts.items():
        (directory / f"{stem}.txt").write_text(text)
    return FilesystemPollAdapter(_fs_extraction_config(directory, **kwargs))


async def _stored_purchase(storage, adapter: FilesystemPollAdapter) -> Envelope:
    """The one record the adapter currently yields, as the store holds it."""
    [fetched] = [e async for e in adapter.fetch()]
    stored = storage.get_envelope("bank", fetched.id)
    assert stored is not None
    return stored


async def _poll(adapter, storage, bundle, transport, cycle_id):
    """`_consume`'s `(consumed, last_signal_at, limits_trip)` -- these tests
    pin extraction, not skips (`skips` is its fourth element)."""
    consumed, last_signal_at, trip, _ = await _consume(
        [adapter], storage, bundle=bundle, transport=transport, now=_NOW, cycle_id=cycle_id
    )
    return consumed, last_signal_at, trip


async def test_extraction_transport_error_holds(tmp_path):
    # The model endpoint is down: the record is still stored (identity, type
    # and timestamp are deterministic, ADR 0001), each field is held with the
    # error as its reason, and the failed attempt is ledgered `transport_error`
    # -- it counts against `limits` like any attempt. Fails if `_resolve_
    # extraction` stops catching `TransportError` (the cycle would raise).
    from loom.audit import CheckpointStage, LedgerOutcome

    bundle = _bundle()
    storage, _, _ = wire(tmp_path / "db", bundle)
    adapter = _fs_extraction_adapter(tmp_path / "in", {"p1": _PURCHASE_TEXT})
    transport = _DownTransport()

    consumed, _, trip = await _poll(adapter, storage, bundle, transport, "c1")

    assert (consumed, transport.calls, trip) == (1, 1, None)
    env = await _stored_purchase(storage, adapter)
    assert env.type == "purchase" and env.fields == {} and env.extracted == {}
    assert set(env.unextracted) == {"amount", "merchant"}
    assert all(r.startswith("transport error: TransportError") for r in env.unextracted.values())
    [row] = [r for r in storage.query_audit() if r.checkpoint_stage is CheckpointStage.inferred]
    assert row.outcome is LedgerOutcome.transport_error


async def test_non_object_reply_ledgered_invalid(tmp_path):
    # `_validate_extraction_reply` is the extraction call's own verdict: a
    # prose reply is `invalid` in the ledger (counted like any attempt) and
    # every field is held with a reason that says so. Fails if that validation
    # stops rejecting (the row would read `success`).
    from loom.audit import CheckpointStage, LedgerOutcome

    bundle = _bundle()
    storage, _, _ = wire(tmp_path / "db", bundle)
    adapter = _fs_extraction_adapter(tmp_path / "in", {"p1": _PURCHASE_TEXT})
    transport = _ScriptedTransport(["I could not find any of those fields."])

    await _poll(adapter, storage, bundle, transport, "c1")

    env = await _stored_purchase(storage, adapter)
    assert env.fields == {} and env.extracted == {}
    assert set(env.unextracted) == {"amount", "merchant"}
    assert all("not a JSON object" in r for r in env.unextracted.values())
    [row] = [r for r in storage.query_audit() if r.checkpoint_stage is CheckpointStage.inferred]
    assert row.outcome is LedgerOutcome.invalid
    assert "no parseable JSON object" in row.validation_result["errors"][0]


_AMOUNT_AND_MERCHANT = '{"amount": 45.0, "merchant": "Acme Corp"}'


async def test_repoll_unchanged_reuses_values(tmp_path):
    # The filesystem adapter re-yields every file each cycle: the second cycle
    # reads the stored envelope, re-checks its values against the same text and
    # reuses them. Fails if the reuse is removed (a second model call is made).
    bundle = _bundle()
    storage, _, _ = wire(tmp_path / "db", bundle)
    adapter = _fs_extraction_adapter(tmp_path / "in", {"p1": _PURCHASE_TEXT})
    transport = _ScriptedTransport([_AMOUNT_AND_MERCHANT, _AMOUNT_AND_MERCHANT])

    await _poll(adapter, storage, bundle, transport, "c1")
    first = await _stored_purchase(storage, adapter)
    await _poll(adapter, storage, bundle, transport, "c2")

    assert len(transport.calls) == 1
    second = await _stored_purchase(storage, adapter)
    assert second.fields == first.fields == {"amount": 45.0, "merchant": "Acme Corp"}
    assert second.extracted == first.extracted and set(second.extracted) == {"amount", "merchant"}
    assert second.unextracted == {}


async def test_repoll_changed_text_re_extracts(tmp_path):
    # The stored value is reused only while it still passes E4 against the
    # CURRENT text. Fails if the reuse skips that re-check (the old 45.0 would
    # stay beside text that now says $60.00).
    bundle = _bundle()
    storage, _, _ = wire(tmp_path / "db", bundle)
    adapter = _fs_extraction_adapter(tmp_path / "in", {"p1": _PURCHASE_TEXT})
    transport = _ScriptedTransport([_AMOUNT_AND_MERCHANT, '{"amount": 60}'])

    await _poll(adapter, storage, bundle, transport, "c1")
    (tmp_path / "in" / "p1.txt").write_text("Paid $60.00 to Acme Corp on Tuesday.")
    await _poll(adapter, storage, bundle, transport, "c2")

    env = await _stored_purchase(storage, adapter)
    assert env.fields == {"amount": 60.0, "merchant": "Acme Corp"}
    assert "60.00" in env.extracted["amount"]
    assert len(transport.calls) == 2  # the merchant still checked, but the call was needed for the amount
    assert "the purchase amount" in transport.calls[1][0].content
    assert "the merchant name" not in transport.calls[1][0].content  # only what no longer checks is asked


async def test_held_field_retried_next_poll(tmp_path):
    # A field the model failed on is final for that text: the next poll of it spends no call.
    # Only changed text asks again, and then for the held field alone.
    bundle = _bundle()
    storage, _, _ = wire(tmp_path / "db", bundle)
    adapter = _fs_extraction_adapter(tmp_path / "in", {"p1": _PURCHASE_TEXT})
    transport = _ScriptedTransport(
        ['{"amount": 45.0, "merchant": "Globex Corp"}', '{"merchant": "Acme Corp"}']
    )

    await _poll(adapter, storage, bundle, transport, "c1")
    held = await _stored_purchase(storage, adapter)
    assert set(held.fields) == {"amount"} and set(held.unextracted) == {"merchant"}
    await _poll(adapter, storage, bundle, transport, "c2")
    assert len(transport.calls) == 1  # same text, already failed on: no second call
    assert (await _stored_purchase(storage, adapter)).unextracted == held.unextracted
    (tmp_path / "in" / "p1.txt").write_text("Paid $45.00 to Acme Corp on Tuesday.")
    await _poll(adapter, storage, bundle, transport, "c3")

    env = await _stored_purchase(storage, adapter)
    assert env.fields == {"amount": 45.0, "merchant": "Acme Corp"}
    assert env.unextracted == {}
    assert "the merchant name" in transport.calls[1][0].content
    assert "the purchase amount" not in transport.calls[1][0].content


async def test_outage_hold_heals_next_poll(tmp_path):
    # A hold for want of an answer (the endpoint was down) is not final: the next poll asks again.
    bundle = _bundle()
    storage, _, _ = wire(tmp_path / "db", bundle)
    adapter = _fs_extraction_adapter(tmp_path / "in", {"p1": _PURCHASE_TEXT})
    transport = _ScriptedTransport([_AMOUNT_AND_MERCHANT])

    await _poll(adapter, storage, bundle, _DownTransport(), "c1")
    assert set((await _stored_purchase(storage, adapter)).unextracted) == {"amount", "merchant"}
    await _poll(adapter, storage, bundle, transport, "c2")

    env = await _stored_purchase(storage, adapter)
    assert env.fields == {"amount": 45.0, "merchant": "Acme Corp"} and env.unextracted == {}
    assert len(transport.calls) == 1


async def test_repoll_outage_keeps_values(tmp_path):
    # Without the reuse, the record would be overwritten (`on_conflict: update`)
    # by one that has lost the good value to the outage -- downgraded. Here
    # `merchant` was never read and its text has since changed, so it alone is asked and held.
    bundle = _bundle()
    storage, _, _ = wire(tmp_path / "db", bundle)
    adapter = _fs_extraction_adapter(tmp_path / "in", {"p1": _PURCHASE_TEXT})

    await _poll(adapter, storage, bundle, _ScriptedTransport(['{"amount": 45.0}']), "c1")
    (tmp_path / "in" / "p1.txt").write_text("Paid $45.00 to Acme Corp on Tuesday.")
    down = _DownTransport()
    await _poll(adapter, storage, bundle, down, "c2")

    env = await _stored_purchase(storage, adapter)
    assert env.fields == {"amount": 45.0}  # kept through the outage
    assert "45.00" in env.extracted["amount"]
    assert list(env.unextracted) == ["merchant"] and "endpoint down" in env.unextracted["merchant"]
    assert down.calls == 1  # asked for the one field it still lacked

    # With no model at all (a cycle that built no transport) the value survives too.
    await _consume([adapter], storage, now=_NOW, cycle_id="c3")
    assert (await _stored_purchase(storage, adapter)).fields == {"amount": 45.0}


async def test_on_conflict_ignore_no_extract(tmp_path):
    # `ignore` keeps the first-stored row, so a model call for it would be
    # spent for nothing. A record not yet stored is still extracted.
    bundle = _bundle()
    storage, _, _ = wire(tmp_path / "db", bundle)
    adapter = _fs_extraction_adapter(tmp_path / "in", {"p1": _PURCHASE_TEXT}, on_conflict=OnConflict.ignore)
    transport = _ScriptedTransport([_AMOUNT_AND_MERCHANT, '{"amount": 99.0, "merchant": "Other"}'])

    await _poll(adapter, storage, bundle, transport, "c1")
    assert len(transport.calls) == 1  # first sight: extracted
    (tmp_path / "in" / "p1.txt").write_text("Paid $99.00 to Other.")
    await _poll(adapter, storage, bundle, transport, "c2")

    assert len(transport.calls) == 1  # stored: skipped, though the text changed
    env = await _stored_purchase(storage, adapter)
    assert env.fields == {"amount": 45.0, "merchant": "Acme Corp"}  # first-stored, as `ignore` means


async def test_extraction_trip_on_target(tmp_path):
    # The cycle is on-target and never reasons, so the breaker an extraction
    # call hit has no other way into `limit_trips`. Fails if
    # `run_cycle` stops taking `_consume`'s trip.
    bundle = _on_target_bundle(limits=Limits(max_calls=1, window="1d"))
    storage, registry, executor = wire(tmp_path / "db", bundle)
    adapter = _fs_extraction_adapter(
        tmp_path / "in", {"p1": _PURCHASE_TEXT, "p2": "Paid $20.00 to Globex Corp on Friday."}
    )
    transport = _ScriptedTransport([_AMOUNT_AND_MERCHANT, '{"amount": 20.0, "merchant": "Globex Corp"}'])

    result = await run_cycle(
        bundle, storage, registry, executor, actor=_ACTOR, transport=transport, adapters=[adapter], now=_NOW
    )

    assert result.reasoned is False and result.consumed == 2
    assert result.limits.tripped is True
    assert len(transport.calls) == 1  # p2's call was blocked, never made
    cycle_id = storage.get_status("trivial").cycle_id
    [trip] = storage.query_limit_trips()
    assert trip.cap is LimitsCap.max_calls and trip.window == "1d" and trip.cycle_id == cycle_id
    stored = [storage.get_envelope("bank", f.id) async for f in adapter.fetch()]
    held = [e for e in stored if e.unextracted]
    assert len(held) == 1 and "breaker" in held[0].unextracted["amount"]


async def test_extraction_within_limits_no_trip(tmp_path):
    bundle = _on_target_bundle(limits=Limits(max_calls=5, window="1d"))
    storage, registry, executor = wire(tmp_path / "db", bundle)
    adapter = _fs_extraction_adapter(tmp_path / "in", {"p1": _PURCHASE_TEXT})
    transport = _ScriptedTransport([_AMOUNT_AND_MERCHANT])

    result = await run_cycle(
        bundle, storage, registry, executor, actor=_ACTOR, transport=transport, adapters=[adapter], now=_NOW
    )

    assert result.limits.tripped is False
    assert storage.query_limit_trips() == []


async def test_extraction_trip_off_target(tmp_path):
    # Extraction spent the whole budget, then the off-target cycle's own
    # pre-reasoning check trips on the same ledger: one cycle, one row.
    bundle = _bundle(limits=Limits(max_calls=1, window="1d"))
    storage, registry, executor = wire(tmp_path / "db", bundle)
    adapter = _fs_extraction_adapter(
        tmp_path / "in", {"p1": _PURCHASE_TEXT, "p2": "Paid $20.00 to Globex Corp on Friday."}
    )
    transport = _ScriptedTransport([_AMOUNT_AND_MERCHANT])

    result = await run_cycle(
        bundle, storage, registry, executor, actor=_ACTOR, transport=transport, adapters=[adapter], now=_NOW
    )

    assert result.objective_status == {"has_x": ObjectiveStatus.failed}  # off-target (no `x` records)
    assert result.reasoned is False and result.limits.tripped is True
    assert len(transport.calls) == 1
    assert len(storage.query_limit_trips()) == 1


@pytest.mark.real_inference
@pytest.mark.skipif(
    not mlx_lm_importable(),
    reason=(
        "real-inference tier: requires loom[mlx] extra (Apple Silicon only). "
        "Unset/not-importable means skip, never a failure."
    ),
)
async def test_real_model_extracts_field(tmp_path):
    # DoD: real local inference (`provider: mlx`, pinned `~/models/Qwen3-4B-
    # 4bit`), no fakes on the extraction call itself -- same tier and pin as
    # `tests/test_finance_demo_e2e.py`. Marked `real_inference`: deselected
    # by default, skips VISIBLY when loom[mlx]/weights are absent.
    #
    # Drives a whole cycle: a real `FilesystemPollAdapter` and `NormalizeGate`
    # hand the free-text file to `run_cycle`, whose ingest path calls the real
    # model and stores the record. Real output is nondeterministic, so the
    # assertion is not "which fields" but that extraction demonstrably
    # happened: at least one field landed in `fields` with an `extracted`
    # snippet, and its value passes E4 against the file's own text -- a model
    # that returns nothing usable (everything `unextracted`) fails this test.
    import re

    model_path = Path.home() / "models" / "Qwen3-4B-4bit"
    if not model_path.exists():
        pytest.skip(f"pinned model not found at {model_path}")

    from loom.inference import MlxChatTransport

    bundle = _on_target_bundle()
    storage, registry, executor = wire(tmp_path / "db", bundle)
    adapter = _fs_extraction_adapter(tmp_path / "in", {"p1": _PURCHASE_TEXT})
    transport = MlxChatTransport(model="~/models/Qwen3-4B-4bit")

    await run_cycle(
        bundle, storage, registry, executor, actor=_ACTOR, transport=transport, adapters=[adapter], now=_NOW
    )

    env = await _stored_purchase(storage, adapter)
    kinds = {"amount": "number", "merchant": "string"}
    checked = [name for name in kinds if name in env.fields and name in env.extracted]
    assert checked, (env.fields, env.extracted, env.unextracted)
    for name in checked:
        ok, _ = _check_extracted_value(env.fields[name], kinds[name], _PURCHASE_TEXT)
        assert ok, (name, env.fields[name])
        assert env.extracted[name].strip("…") in re.sub(r"\s+", " ", _PURCHASE_TEXT)
    for name in kinds:  # every field is either read or held with a reason, never both, never neither
        assert (name in env.fields) != (name in env.unextracted), (env.fields, env.unextracted)


# --- run_cycle: on-target path ----------------------------------------------------


async def test_run_cycle_on_target_no_reasoning(tmp_path):
    bundle = _on_target_bundle()
    storage, registry, executor = wire(tmp_path, bundle)

    result = await run_cycle(
        bundle, storage, registry, executor, actor=_ACTOR, now=_NOW,
    )

    assert isinstance(result, CycleResult)
    assert result.consumed == 0
    assert result.objective_status == {"trivial": ObjectiveStatus.passed}
    assert result.reasoned is False
    assert result.emission is None
    assert result.executions == []
    assert result.notifications == []
    assert result.limits.tripped is False

    assert result.status.name == "loop-on-target-test"
    assert result.status.revision == bundle.revision
    assert [o.status for o in result.status.objectives] == ["pass"]
    assert result.status.liveness.last_cycle_at == _NOW
    assert result.status.liveness.last_signal_at is None
    assert result.status.liveness.idle is True

    stored = storage.get_status("trivial")
    assert stored is not None and stored.status == ObjectiveStatus.passed


# --- run_cycle: every cycle leaves one summary record (ADR 0005 §5) -----------------


async def test_run_cycle_quiet_record(tmp_path):
    # DoD: "Quiet cycles write a record too, and nothing is recomputed after
    # the fact." `_on_target_bundle` reasons about nothing and asks no model.
    bundle = _on_target_bundle()
    storage, registry, executor = wire(tmp_path, bundle)

    result = await run_cycle(bundle, storage, registry, executor, actor=_ACTOR, now=_NOW)

    [record] = storage.query_cycle_records()
    assert record.cycle_id == storage.get_status("trivial").cycle_id
    assert record.started_at == _NOW
    assert record.ended_at >= _NOW  # real wall-clock elapsed, never `now` twice
    assert record.revision == bundle.revision
    assert record.objectives == {"trivial": ObjectiveOutcome(status=ObjectiveStatus.passed, margin=None)}
    assert record.measures == {}  # `_on_target_bundle` declares no measures at all


async def test_run_cycle_record_measures_margin(tmp_path):
    bundle = _bundle()  # goal: "has_x": "m.count_x > 0"
    storage, registry, executor = wire(tmp_path, bundle)
    _write_obs(storage, source="s", type="x", ts=_NOW - timedelta(minutes=1))

    result = await run_cycle(bundle, storage, registry, executor, actor=_ACTOR, now=_NOW)

    assert result.objective_status == {"has_x": ObjectiveStatus.passed}
    [record] = storage.query_cycle_records()
    assert record.measures == {"count_x": MeasureSample(value=1)}
    # condition is `m.count_x > 0` -> margin = threshold(0) - value(1) = -1
    assert record.objectives == {"has_x": ObjectiveOutcome(status=ObjectiveStatus.passed, margin=-1.0)}


async def test_run_cycle_record_no_data_measure(tmp_path):
    bundle = _bundle(
        measures={"count_y": {"aggregation": "count", "filter": "type == 'y'"}},  # no `default`
        goal=ObjectiveSpec(objectives={"has_y": "m.count_y > 0"}),
    )
    storage, registry, executor = wire(tmp_path, bundle)

    result = await run_cycle(bundle, storage, registry, executor, actor=_ACTOR, now=_NOW)

    assert result.objective_status == {"has_y": ObjectiveStatus.no_data}
    [record] = storage.query_cycle_records()
    assert record.measures["count_y"].no_data is True
    assert record.measures["count_y"].value is None
    assert record.objectives["has_y"] == ObjectiveOutcome(status=ObjectiveStatus.no_data, margin=None)


async def test_run_cycle_records_accumulate(tmp_path):
    bundle = _on_target_bundle()
    storage, registry, executor = wire(tmp_path, bundle)
    await run_cycle(bundle, storage, registry, executor, actor=_ACTOR, now=_NOW)
    await run_cycle(bundle, storage, registry, executor, actor=_ACTOR, now=_NOW)
    records = storage.query_cycle_records()
    assert len(records) == 2
    assert records[0].cycle_id != records[1].cycle_id
    # One revision, written once, however many cycles ran under it (ADR 0005 §8).
    [(count,)] = storage._conn.execute("SELECT COUNT(*) FROM bundle_revisions").fetchall()
    assert count == 1


class _RaisingTransport(ChatTransport):
    """Always fails the way a real host transport does (a `TransportError` is
    the case a host hits first)."""

    async def complete(self, messages, *, temperature=None, max_tokens=None) -> Completion:
        raise TransportError("host transport unreachable")


async def test_run_cycle_record_on_error(tmp_path):
    # A cycle that raises after its
    # measures/objective_status are already final still leaves a record,
    # carrying the exception's type+message, and the exception itself
    # still propagates unchanged -- never swallowed, never substituted.
    bundle = _bundle()  # off-target with no 'x' observations: "m.count_x > 0" is 0 > 0
    storage, registry, executor = wire(tmp_path, bundle)

    with pytest.raises(TransportError, match="host transport unreachable"):
        await run_cycle(
            bundle, storage, registry, executor, actor=_ACTOR, transport=_RaisingTransport(), now=_NOW,
        )

    [record] = storage.query_cycle_records()
    assert record.error == "TransportError: host transport unreachable"
    assert record.measures == {"count_x": MeasureSample(value=0)}
    assert record.objectives == {"has_x": ObjectiveOutcome(status=ObjectiveStatus.failed, margin=0.0)}


async def test_run_cycle_no_record_pre_measure(tmp_path, monkeypatch):
    # The other half of the same amendment: a cycle that never gets as far
    # as computing its measures has nothing a record could carry yet, so
    # it leaves none at all -- never a half-filled row.
    bundle = _on_target_bundle()
    storage, registry, executor = wire(tmp_path, bundle)

    def _boom(*args, **kwargs):
        raise RuntimeError("storage is unavailable")

    monkeypatch.setattr(storage, "compute_measures", _boom)

    with pytest.raises(RuntimeError, match="storage is unavailable"):
        await run_cycle(bundle, storage, registry, executor, actor=_ACTOR, now=_NOW)

    assert storage.query_cycle_records() == []


async def test_run_cycle_record_fail_no_mask(tmp_path, monkeypatch):
    # `write_cycle_record` itself raising from the
    # `finally` while the cycle is already failing must never replace the
    # original exception -- a `finally`'s own raise otherwise wins outright,
    # silently swapping "the cycle failed because of X" for "the record
    # write failed because of Y". The original must still be what the
    # caller sees, with Y attached as a note, not raised in its place.
    bundle = _bundle()  # off-target with no 'x' observations, same as the transport-error test above
    storage, registry, executor = wire(tmp_path, bundle)

    def _boom(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(storage, "write_cycle_record", _boom)

    with pytest.raises(TransportError, match="host transport unreachable") as exc_info:
        await run_cycle(
            bundle, storage, registry, executor, actor=_ACTOR, transport=_RaisingTransport(), now=_NOW,
        )

    notes = getattr(exc_info.value, "__notes__", [])
    assert any("disk full" in note for note in notes)


# --- run_cycle: cycle_id is explicit, never ambient instance state (ADR 0013 §6) ----


async def test_two_run_cycles_no_cycle_id_leak(tmp_path):
    """An embedded host can call `run_cycle` more than once against the same
    `StorageBackend` instance (and the Agent API can write to it between
    cycles, e.g. a human release through `/proposals`). A prior ambient-state
    design (`begin_cycle`) would leak the first cycle's id onto a write made
    between cycles, or -- absent a reset someone remembered to add -- onto
    the second cycle's own rows too. Passing the id explicitly on every
    write, with no instance state at all, rules both out structurally."""
    bundle = _on_target_bundle()
    storage, registry, executor = wire(tmp_path, bundle)

    await run_cycle(bundle, storage, registry, executor, actor=_ACTOR, now=_NOW)
    first_cycle_id = storage.get_status("trivial").cycle_id
    assert first_cycle_id is not None

    # A write made between cycles, outside any `run_cycle` call, carries no
    # cycle at all -- never the previous cycle's id.
    _write_obs(storage, source="s", type="mid", ts=_NOW)
    mid_row = storage.query_observations(
        select=["cycle_id"], filter="type == 'mid'", limit=1
    ).rows[0]
    assert mid_row["cycle_id"] is None

    await run_cycle(bundle, storage, registry, executor, actor=_ACTOR, now=_NOW)
    second_cycle_id = storage.get_status("trivial").cycle_id
    assert second_cycle_id is not None
    assert second_cycle_id != first_cycle_id


# --- run_cycle: off-target path — full chain --------------------------------------


class _Metered(_ScriptedTransport):
    """A scripted transport whose every reply reports the same usage, as OpenRouter's cache and reasoning counts do."""

    async def complete(self, messages, *, temperature=None, max_tokens=None, session=None) -> Completion:
        done = await super().complete(messages, temperature=temperature, max_tokens=max_tokens, session=session)
        return done.model_copy(update={"usage": TokenUsage(
            prompt_tokens=10, completion_tokens=5, cache_read_tokens=4, cache_write_tokens=2, reasoning_tokens=3,
        )})


async def test_model_call_row_carries_token_counts(tmp_path):
    # The reported cache and reasoning counts land on the call's own ledger row, beside its input and output.
    # Fails if the loop stops passing them through: the row would read None for all three.
    from loom.audit import CheckpointStage

    bundle = _bundle()
    storage, registry, executor = wire(tmp_path / "db", bundle)
    transport = _Metered([json.dumps(_FLAG_EMISSION)])

    await run_cycle(bundle, storage, registry, executor, actor=_ACTOR, transport=transport, now=_NOW)

    [call] = [e for e in storage.query_audit() if e.checkpoint_stage is CheckpointStage.inferred]
    assert (call.gen_ai_usage_input_tokens, call.gen_ai_usage_output_tokens) == (10, 5)
    assert (
        call.gen_ai_usage_cache_read_input_tokens,
        call.gen_ai_usage_cache_creation_input_tokens,
        call.gen_ai_usage_reasoning_output_tokens,
    ) == (4, 2, 3)


async def test_run_cycle_off_target_disposes(tmp_path):
    bundle = _bundle()
    storage, registry, executor = wire(tmp_path / "db", bundle)
    transport = _ScriptedTransport([json.dumps(_FLAG_EMISSION)])

    result = await run_cycle(
        bundle, storage, registry, executor,
        actor=_ACTOR, transport=transport, now=_NOW,
    )

    assert result.objective_status == {"has_x": ObjectiveStatus.failed}
    assert result.reasoned is True
    assert result.emission is not None
    assert result.emission.output["recommendation"] == "flag"

    assert len(result.executions) == 1
    execution = result.executions[0]
    assert execution.checkpoint_stage.value == "executed"
    assert execution.outcome == "success"
    # Into the workspace Loom made for the capability, the folder beside the store (ADR 0008 §1).
    written = workspace_dir(bundle, "append_note", base_dir=tmp_path / "db") / "patron-1.jsonl"
    assert written.exists()

    assert [n.rule for n in result.notifications] == ["flagged"]
    assert result.notifications[0].text == "flagged!"
    assert result.last_notified == {"flagged": _NOW}

    # The survivor is delivered too, to its one (default stdout)
    # channel -- exactly one attempt, surfaced in-memory on `CycleResult`.
    assert [d.rule for d in result.deliveries] == ["flagged"]
    assert result.deliveries[0].channel == "stdout"
    assert result.deliveries[0].ok is True

    # The fired-and-kept notification is persisted (ADR 0005 §7) -- the table
    # records what was actually emitted, exactly the in-memory `Notification`.
    persisted = storage.query_notifications()
    assert [n.rule for n in persisted] == ["flagged"]
    assert persisted[0].text == "flagged!"
    # `ts` is the emission's own wall-clock fire time (`safety.notify.evaluate_
    # notifications`'s `now_utc()`, not the `now=` injected here for the cycle/
    # cooldown boundary) -- persisted exactly matches what `result.notifications`
    # itself carries, never re-derived.
    assert persisted[0].ts == result.notifications[0].ts
    assert storage.last_notification_times() == {"flagged": persisted[0].ts}

    assert [o.status for o in result.status.objectives] == ["fail"]

    # The model call's own `inferred` row first (ADR 0013 §5), then the one
    # proposal's pipeline trail.
    audit_rows = storage.query_audit()
    stages = [r.checkpoint_stage.value for r in audit_rows]
    assert stages == ["inferred", "proposed", "validated", "approved", "executed"]


# --- audit.transcripts (ADR 0013 §8): exact prompt/answer, keyed to the inferred row --


async def test_run_cycle_transcripts_exact(tmp_path):
    bundle = _bundle(audit=AuditConfig(transcripts=True))
    storage, registry, executor = wire(tmp_path / "db", bundle)
    transport = _ScriptedTransport([json.dumps(_FLAG_EMISSION)])

    await run_cycle(bundle, storage, registry, executor, actor=_ACTOR, transport=transport, now=_NOW)

    inferred = [r for r in storage.query_audit() if r.checkpoint_stage.value == "inferred"]
    assert len(inferred) == 1
    transcript = storage.get_transcript(inferred[0].id)
    assert transcript is not None
    assert transcript.prompt == [m.model_dump(mode="json") for m in transport.calls[0]]
    assert transcript.answer == json.dumps(_FLAG_EMISSION)


async def test_run_cycle_transcript_per_retry(tmp_path):
    # Every model-call attempt (retries too) gets its own
    # transcript, keyed to its own `inferred` row -- not just the surviving
    # final attempt (mirrors test_run_cycle_undeclared_retried's
    # own retry scenario).
    bundle = _bundle(audit=AuditConfig(transcripts=True))
    storage, registry, executor = wire(tmp_path / "db", bundle)
    bad_emission = {
        "proposals": [{"method": "delete_everything", "params": {}, "rationale": "r"}],
        "output": {"recommendation": "ok", "rationale": "r"},
    }
    transport = _ScriptedTransport([json.dumps(bad_emission), json.dumps(_FLAG_EMISSION)])

    await run_cycle(bundle, storage, registry, executor, actor=_ACTOR, transport=transport, now=_NOW)

    assert len(transport.calls) == 2
    inferred = [r for r in storage.query_audit() if r.checkpoint_stage.value == "inferred"]
    assert len(inferred) == 2
    transcripts = [storage.get_transcript(r.id) for r in inferred]
    assert all(t is not None for t in transcripts)
    assert transcripts[0].prompt == [m.model_dump(mode="json") for m in transport.calls[0]]
    assert transcripts[0].answer == json.dumps(bad_emission)
    assert transcripts[1].prompt == [m.model_dump(mode="json") for m in transport.calls[1]]
    assert transcripts[1].answer == json.dumps(_FLAG_EMISSION)


async def test_transcripts_off_no_text_in_store(tmp_path):
    # With the flag off (its default), a reasoning cycle
    # leaves no prompt or answer text anywhere in the store. `payloads: lean`
    # already proves the ledger's own `model_output`/`context_ref` columns
    # keep no model text (unaffected by transcripts); what
    # transcripts add is the one new place prompt/answer text COULD land --
    # `model_call_transcripts` -- so this plants a sentinel in both the
    # prompt (the bundle's own directive) and the answer (the emission's
    # rationale) and scans every table in the live file for either, the new
    # table included, not just the ledger.
    sentinel_prompt = "SENTINEL-PROMPT-7f3a9c"
    sentinel_answer = "SENTINEL-ANSWER-9c21af"
    bundle = _bundle(
        behavior=BehaviorSpec(directive=f"a terse test agent {sentinel_prompt}"),
        audit=AuditConfig(payloads=AuditPayloads.lean),
    )
    storage, registry, executor = wire(tmp_path / "db", bundle)
    emission = {
        "proposals": [
            {
                "method": "append_note",
                "params": {"patron_id": "patron-1", "note": "overdue loan"},
                "rationale": sentinel_answer,
            }
        ],
        "output": {"recommendation": "flag", "rationale": "measure is off-target"},
    }
    transport = _ScriptedTransport([json.dumps(emission)])

    await run_cycle(bundle, storage, registry, executor, actor=_ACTOR, transport=transport, now=_NOW)

    assert storage._conn.execute("SELECT COUNT(*) FROM model_call_transcripts").fetchone()[0] == 0

    tables = [
        r[0] for r in storage._conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    ]
    assert "model_call_transcripts" in tables  # the scan below must cover it
    # `bundle_revisions` is no longer exempt: the row it
    # stores is `core.definition
    # .definition_view(bundle)`'s own redacted JSON, never a wholesale
    # `bundle.model_dump()` -- and that view has no `behavior` field at all
    # (`core/definition.py`'s `BundleDefinitionView`), so `behavior.directive`
    # (this test's own prompt sentinel) can never reach it either. No
    # exemption needed: the scan below covers every table, this one included.
    for table in tables:
        for row in storage._conn.execute(f"SELECT * FROM {table}").fetchall():
            for value in row:
                text = str(value)
                assert sentinel_prompt not in text, f"{table} leaked the prompt: {value!r}"
                assert sentinel_answer not in text, f"{table} leaked the answer: {value!r}"


async def test_transcript_write_failure_no_row(
    tmp_path, monkeypatch
):
    # The inferred row and its transcript are one
    # fact (ADR 0013 §8). `python -m loom.core` writes, a separate `python -m loom.api`
    # process polls `/stream` by row id and never revisits a row once read --
    # two separate commits (the original shape) left a real window where that
    # reader could see the ledger row with no transcript yet and never come
    # back for it. Failing on the current two-commit code: forces the
    # transcript insert itself to raise and asserts the ledger row never
    # landed either -- both or neither, never a half-written model-call fact.
    from loom.audit import ledger as audit_ledger

    monkeypatch.setattr(audit_ledger, "TRANSCRIPT_INSERT_SQL", "INSERT INTO no_such_table (x) VALUES (?)")
    bundle = _bundle(audit=AuditConfig(transcripts=True))
    storage, registry, executor = wire(tmp_path / "db", bundle)
    transport = _ScriptedTransport([json.dumps(_FLAG_EMISSION)])

    with pytest.raises(sqlite3.OperationalError):
        await run_cycle(bundle, storage, registry, executor, actor=_ACTOR, transport=transport, now=_NOW)

    assert storage.query_audit() == []
    assert storage._conn.execute("SELECT COUNT(*) FROM model_call_transcripts").fetchone()[0] == 0


async def test_run_cycle_rolling_memory_prompt(tmp_path):
    # DoD: "a bundle declaring rolling_window memory turns a cycle whose model
    # messages contain the policy-selected window (asserted on the assembled
    # messages, not config)". End-to-end through `run_cycle`, not `_build_
    # messages` directly -- proves the wiring, not just the
    # assembler in isolation.
    bundle = _bundle(memory=RollingWindowMemory(policy="rolling_window", window=1, token_budget=8000))
    storage, registry, executor = wire(tmp_path / "db", bundle)
    _write_obs(storage, source="s", type="obs", ts=_NOW - timedelta(minutes=5), note="stale")
    _write_obs(storage, source="s", type="obs", ts=_NOW - timedelta(minutes=1), note="live")
    transport = _ScriptedTransport([json.dumps(_FLAG_EMISSION)])

    await run_cycle(
        bundle, storage, registry, executor, actor=_ACTOR, transport=transport, now=_NOW,
    )

    assert len(transport.calls) == 1
    # `request_emission` prepends its own format-instruction system message
    # (`inference/structured.py`), so the cycle's own messages are [1:] --
    # index 2 is the user message `_build_messages` built.
    user_message = transport.calls[0][2]
    assert "live" in user_message.content
    assert "stale" not in user_message.content  # window=1 -> only the newest row


async def test_run_cycle_tiered_cold_prompt(tmp_path):
    # A `tiered` bundle whose store holds rolled-up history turns
    # a cycle whose prompt carries the compacted statistic itself (3 retired
    # rows), which neither the hot window (only the live row) nor the merged
    # `m.count_x = 4` shows.
    # Off target (4 < 10), so the cycle reasons at all.
    bundle = _bundle(memory=TieredMemory(hot=5), goal=ObjectiveSpec(objectives={"has_x": "m.count_x > 10"}))
    storage, registry, executor = wire(tmp_path / "db", bundle)
    for i in range(3):
        _write_obs(storage, source="s", type="x", ts=_NOW - timedelta(days=3, minutes=i), n=i)
    storage.compact(bundle.measures, _NOW - timedelta(days=1))
    _write_obs(storage, source="s", type="x", ts=_NOW - timedelta(minutes=1), n=99)
    transport = _ScriptedTransport([json.dumps(_FLAG_EMISSION)])

    await run_cycle(
        bundle, storage, registry, executor, actor=_ACTOR, transport=transport, now=_NOW,
    )

    user_message = transport.calls[0][2].content
    assert "- m.count_x = 4" in user_message
    assert "Compacted history (cold tier" in user_message
    assert "- m.count_x: count=3" in user_message


async def test_run_cycle_seeds_cooldown_storage(tmp_path):
    # `python -m loom.core` never threads `last_notified`
    # between invocations (one process per cycle) -- `_run` never passes it, so
    # `run_cycle` must fall back to `storage.last_notification_times()` itself.
    # Two `run_cycle` calls against the *same* storage, neither passing
    # `last_notified`, is the in-process proxy for that -- the real cross-process
    # proof is `tests/test_core_main.py`'s subprocess DoD test.
    bundle = _bundle()  # 'flagged' rule, cooldown=1h
    storage, registry, executor = wire(tmp_path / "db", bundle)
    transport = _ScriptedTransport([json.dumps(_FLAG_EMISSION), json.dumps(_FLAG_EMISSION)])

    first = await run_cycle(bundle, storage, registry, executor, actor=_ACTOR, transport=transport)
    assert [n.rule for n in first.notifications] == ["flagged"]

    # No `last_notified` passed here either -- if cooldown were still in-memory-
    # only (the bug this unit fixes), this second call would have no idea the
    # first one just fired and would notify again.
    second = await run_cycle(bundle, storage, registry, executor, actor=_ACTOR, transport=transport)
    assert second.notifications == []  # suppressed: cooldown seeded from storage
    # A cooldown-suppressed firing must not deliver either --
    # the "table lies about what was delivered" failure one layer up.
    assert second.deliveries == []


# --- run_cycle: delivery wiring (ADR 0010 §1) -----------------------


def _delivery_bundle(**overrides) -> Bundle:
    """`_bundle()` plus a two-channel routed 'flagged' rule -- 'console'
    (stdout) and 'ops' (webhook) -- so delivery tests can assert on both
    transports in one cycle without touching `notify.py`'s own evaluation."""
    kwargs = dict(
        notification_channels={
            "console": NotificationChannel(transport=NotificationTransport.stdout),
            "ops": NotificationChannel(
                transport=NotificationTransport.webhook, target="https://hooks.example/ops"
            ),
        },
        notifications={
            "flagged": NotificationRule(
                when="out.recommendation == 'flag'",
                severity=Severity.warning,
                message="flagged!",
                cooldown="1h",
                channels=["console", "ops"],
            )
        },
    )
    kwargs.update(overrides)
    return _bundle(**kwargs)


async def test_run_cycle_delivers_every_channel(tmp_path):
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200)

    bundle = _delivery_bundle()
    storage, registry, executor = wire(tmp_path / "db", bundle)
    transport = _ScriptedTransport([json.dumps(_FLAG_EMISSION)])
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    result = await run_cycle(
        bundle, storage, registry, executor,
        actor=_ACTOR, transport=transport, now=_NOW, http_client=http_client,
    )

    assert {(d.channel, d.ok) for d in result.deliveries} == {("console", True), ("ops", True)}
    assert len(calls) == 1  # exactly one delivery attempt for the one webhook channel

    # Both outcomes are also durably recorded, keyed to the one
    # notification row they both belong to.
    [notification] = storage.query_notifications()
    persisted = storage.query_deliveries()
    assert {(d.channel, d.ok) for d in persisted} == {("console", True), ("ops", True)}
    assert all(d.notification_id for d in persisted)
    # `write_notification`'s own rowid is 1 here (the only row in a fresh
    # store) -- every delivery keys to it, never a mismatched id.
    assert {d.notification_id for d in persisted} == {1}
    assert notification.rule == "flagged"


async def test_run_cycle_webhook_failure_isolated(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    bundle = _delivery_bundle()
    storage, registry, executor = wire(tmp_path / "db", bundle)
    transport = _ScriptedTransport([json.dumps(_FLAG_EMISSION)])
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    result = await run_cycle(
        bundle, storage, registry, executor,
        actor=_ACTOR, transport=transport, now=_NOW, http_client=http_client,
    )

    by_channel = {d.channel: d for d in result.deliveries}
    assert by_channel["console"].ok is True  # stdout channel unaffected by the webhook failure
    assert by_channel["ops"].ok is False
    assert by_channel["ops"].error is not None
    # a failed channel degrades that channel only -- never the cycle itself
    assert result.objective_status == {"has_x": ObjectiveStatus.failed}
    assert len(result.executions) == 1
    assert result.executions[0].outcome == "success"

    # The failure is durably recorded too, error text included --
    # a delivery failure degrades that channel's record, not the capture itself.
    persisted_by_channel = {d.channel: d for d in storage.query_deliveries()}
    assert persisted_by_channel["ops"].ok is False
    assert persisted_by_channel["ops"].error == by_channel["ops"].error


class _FakeSecretBackend(SecretBackend):
    def __init__(self, values: dict[str, str]) -> None:
        self._values = values

    def resolve(self, ref: str) -> str:
        return self._values[ref]


async def test_run_cycle_secrets_to_webhook(tmp_path):
    seen_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update(request.headers)
        return httpx.Response(200)

    bundle = _delivery_bundle(
        secrets={"namespaces": ["webhook"]},
        notification_channels={
            "console": NotificationChannel(transport=NotificationTransport.stdout),
            "ops": NotificationChannel(
                transport=NotificationTransport.webhook,
                target="https://hooks.example/ops",
                secret_ref="vault://webhook/token",
            ),
        },
    )
    storage, registry, executor = wire(tmp_path / "db", bundle)
    transport = _ScriptedTransport([json.dumps(_FLAG_EMISSION)])
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    secrets = _FakeSecretBackend({"vault://webhook/token": "s3cr3t"})

    result = await run_cycle(
        bundle, storage, registry, executor,
        actor=_ACTOR, transport=transport, now=_NOW,
        http_client=http_client, secrets=secrets,
    )

    assert {d.channel: d.ok for d in result.deliveries} == {"console": True, "ops": True}
    assert seen_headers["authorization"] == "Bearer s3cr3t"

    # The table itself still holds exactly the one row the first cycle wrote --
    # the suppressed second firing was never recorded (post-cooldown only).
    assert len(storage.query_notifications()) == 1


async def test_run_cycle_off_target_transport(tmp_path):
    bundle = _bundle()
    storage, registry, executor = wire(tmp_path, bundle)
    with pytest.raises(ValueError, match="transport"):
        await run_cycle(bundle, storage, registry, executor, actor=_ACTOR, now=_NOW)


async def test_run_cycle_unregistered_rejected(tmp_path):
    # `bundle.capabilities` threads into the emission-validation enum, so an
    # undeclared method is now caught *before* dispatch whenever the bundle declares
    # any capabilities at all. This test's own scenario -- an unregistered method
    # reaching the registry/executor -- only still exists for the zero-capability
    # bundle (zero declared capabilities -> unchanged);
    # a non-empty catalog's version of this same rejection is
    # `test_run_cycle_undeclared_retried` below.
    bundle = _bundle(capabilities=[])
    storage, registry, executor = wire(tmp_path, bundle)
    bad_emission = {
        "proposals": [{"method": "delete_everything", "params": {}, "rationale": "r"}],
        "output": {"recommendation": "ok", "rationale": "r"},
    }
    transport = _ScriptedTransport([json.dumps(bad_emission)])

    result = await run_cycle(
        bundle, storage, registry, executor,
        actor=_ACTOR, transport=transport, now=_NOW,
    )

    assert len(result.executions) == 1
    assert result.executions[0].checkpoint_stage.value == "failed"
    assert result.executions[0].outcome == "invalid"
    assert any("unknown capability method" in e for e in result.executions[0].errors)
    # 'ok' output never satisfies the 'flagged' notification's condition
    assert result.notifications == []


async def test_run_cycle_undeclared_retried(
    tmp_path
):
    # DoD proof at the run_cycle seam (mirrors test_inference.py's request_emission-level
    # proof): the declared-capabilities bundle rejects a wrong method INSIDE the emission
    # validation loop and retries -- it never reaches dispatch/executor at all.
    bundle = _bundle()  # capabilities=[_NOTE_CAPABILITY] (method "append_note")
    storage, registry, executor = wire(tmp_path / "db", bundle)
    bad_emission = {
        "proposals": [{"method": "delete_everything", "params": {}, "rationale": "r"}],
        "output": {"recommendation": "ok", "rationale": "r"},
    }
    transport = _ScriptedTransport([json.dumps(bad_emission), json.dumps(_FLAG_EMISSION)])

    result = await run_cycle(
        bundle, storage, registry, executor,
        actor=_ACTOR, transport=transport, now=_NOW,
    )

    assert len(transport.calls) == 2  # retried once, inside request_emission
    correction = transport.calls[1][-1]
    assert "delete_everything" in correction.content
    assert "not a declared capability" in correction.content
    # the surviving emission's proposal (append_note, from _FLAG_EMISSION) is the one
    # that actually dispatched -- 'delete_everything' never reached the executor.
    assert len(result.executions) == 1
    assert result.executions[0].checkpoint_stage.value == "executed"
    assert result.executions[0].outcome == "success"


# A bad param is re-asked inside the emission loop, not ended at the gate:
# the finance demo's own shape -- a human-gated capability whose `alert_file` is a `const`
# the model has to copy (an on-device model wrote /tmp/... and the proposal died).

_ALERT_FILE = "~/.loom/demo-budget-alert"
_ALERT_CAPABILITY = Capability(
    method="write_budget_alert",
    risk=RiskTier.dangerous,
    approval=ApprovalMode.human,
    params_schema={
        "type": "object",
        "properties": {"alert_file": {"type": "string", "const": _ALERT_FILE}, "message": {"type": "string"}},
        "required": ["alert_file", "message"],
    },
    handler="loom_finance.actions:write_alert",
    workspace=True,  # the handler requires `workspace=`; `_pipeline` supplies the folder
)


def _alert_reply(alert_file: str) -> str:
    return json.dumps(
        {
            "proposals": [
                {
                    "method": "write_budget_alert",
                    "params": {"alert_file": alert_file, "message": "spending crossed the budget"},
                    "rationale": "total_spending is over the cap",
                }
            ],
            "output": {"recommendation": "alert", "rationale": "over budget"},
        }
    )


_MISQUOTED = _alert_reply("/tmp/demo-budget-alert.txt")


async def test_run_cycle_misquoted_param_re_ask(tmp_path):
    bundle = _bundle(capabilities=[_ALERT_CAPABILITY])
    storage, registry, executor = wire(tmp_path / "db", bundle)
    transport = _ScriptedTransport([_MISQUOTED, _alert_reply(_ALERT_FILE)])

    result = await run_cycle(
        bundle, storage, registry, executor, actor=_ACTOR, transport=transport, now=_NOW
    )

    # The model was told which proposal, which param, and what the schema wanted.
    assert len(transport.calls) == 2
    correction = transport.calls[1][-1].content
    assert "proposals[0].params.alert_file: '~/.loom/demo-budget-alert' was expected" in correction
    assert "write_budget_alert" in correction
    # The corrected proposal parks at the human gate; the misquoted one never reached it.
    assert result.emission_errors == []
    assert [(e.checkpoint_stage.value, e.outcome.value) for e in result.executions] == [
        ("validated", "pending")
    ]
    pending = list_pending(storage)
    assert [(p.method, p.params["alert_file"]) for p in pending] == [("write_budget_alert", _ALERT_FILE)]
    # The ledger shows both calls -- the rejected reply with the reason, then the good one --
    # and exactly one proposal trail.
    rows = storage.query_audit()
    assert [r.checkpoint_stage.value for r in rows] == [
        "inferred", "inferred", "proposed", "validated", "validated"
    ]
    rejected, accepted = rows[0], rows[1]
    assert rejected.outcome.value == "invalid"
    assert "params.alert_file" in rejected.validation_result["errors"][0]
    assert accepted.outcome.value == "success"


async def test_run_cycle_param_never_corrected(tmp_path):
    bundle = _bundle(capabilities=[_ALERT_CAPABILITY])
    storage, registry, executor = wire(tmp_path / "db", bundle)
    transport = _ScriptedTransport([_MISQUOTED] * 3)  # 1 ask + max_retries(2) re-asks

    result = await run_cycle(
        bundle, storage, registry, executor, actor=_ACTOR, transport=transport, now=_NOW
    )

    assert len(transport.calls) == 3
    assert result.emission is None
    assert any("params.alert_file" in e for e in result.emission_errors)
    assert result.executions == []
    assert list_pending(storage) == []
    rows = storage.query_audit()
    assert [(r.checkpoint_stage.value, r.outcome.value) for r in rows] == [("inferred", "invalid")] * 3
    stored = storage.get_status("has_x")
    assert stored is not None and stored.status == ObjectiveStatus.failed


async def test_run_cycle_param_re_ask_budget(tmp_path):
    # The re-ask rides `_LedgeredTransport`, so a breaker with room for one call stops
    # the retry: a limits-tripped cycle, not an emission error and not a proposal at the gate.
    bundle = _bundle(capabilities=[_ALERT_CAPABILITY], limits=Limits(max_calls=1, window="1d"))
    storage, registry, executor = wire(tmp_path / "db", bundle)
    transport = _ScriptedTransport([_MISQUOTED, _alert_reply(_ALERT_FILE)])

    result = await run_cycle(
        bundle, storage, registry, executor, actor=_ACTOR, transport=transport, now=_NOW
    )

    assert len(transport.calls) == 1
    assert result.limits.tripped is True
    assert result.emission is None and result.emission_errors == []
    assert result.executions == []


async def test_run_cycle_emission_invalid(tmp_path):
    bundle = _bundle()
    storage, registry, executor = wire(tmp_path, bundle)
    invalid = json.dumps({"proposals": [], "output": {}})  # missing required recommendation/rationale
    transport = _ScriptedTransport([invalid] * 3)  # 1 ask + max_retries(2) re-asks

    result = await run_cycle(
        bundle, storage, registry, executor,
        actor=_ACTOR, transport=transport, now=_NOW,
    )

    assert result.reasoned is True
    assert result.emission is None
    assert result.emission_errors  # last attempt's errors surfaced
    assert result.executions == []
    assert result.notifications == []
    # last-good state untouched, but this cycle's measure-derived status still lands
    stored = storage.get_status("has_x")
    assert stored is not None and stored.status == ObjectiveStatus.failed


# --- run_cycle: limits circuit breaker --------------------------------------------


async def test_run_cycle_tripped_limits_skip(tmp_path):
    bundle = _bundle(limits=Limits(max_calls=1, window="1d"))
    storage, registry, executor = wire(tmp_path, bundle)

    from loom.audit import AuditEntry, CheckpointStage

    storage.write_audit(
        AuditEntry(
            proposal_id="prior",
            timestamp=_NOW - timedelta(minutes=5),
            checkpoint_stage=CheckpointStage.inferred,
            outcome="success",
            gen_ai_usage_input_tokens=10,
            gen_ai_usage_output_tokens=5,
        )
    )

    result = await run_cycle(
        bundle, storage, registry, executor, actor=_ACTOR, now=_NOW,
    )

    assert result.objective_status == {"has_x": ObjectiveStatus.failed}
    assert result.limits.tripped is True
    assert result.reasoned is False
    assert result.emission is None
    assert result.executions == []
    assert result.notifications == []


# --- run_cycle: four durable captures, all queryable by cycle ---------------------------------


async def test_dod_round_trip_by_cycle(tmp_path):
    """After a cycle that reasons, trips the breaker,
    and delivers a notification, each of the four captures can be queried
    back, tagged with that cycle. Removing any one of the four writes this
    test pins would fail one of the four blocks below."""
    from loom.audit import CheckpointStage

    bundle = _bundle(
        limits=Limits(max_calls=1, window="1d"),
        notifications={"always": NotificationRule(when="true", severity=Severity.info)},
    )
    storage, registry, executor = wire(tmp_path, bundle)
    # One attempt, rejected -> the retry loop's second attempt is the one the
    # cap (reached by the first, now-spent attempt) blocks mid-cycle.
    invalid_emission = json.dumps({"proposals": [], "output": {}})
    transport = _ScriptedTransport([invalid_emission])

    result = await run_cycle(
        bundle, storage, registry, executor, actor=_ACTOR, transport=transport, now=_NOW,
    )

    assert result.reasoned is True
    assert result.limits.tripped is True
    assert [n.rule for n in result.notifications] == ["always"]

    # Every write this cycle made carries the same id -- read off the status
    # row `run_cycle` always writes, whatever else happens this cycle.
    cycle_id = storage.get_status("has_x").cycle_id
    assert cycle_id is not None

    # 1. Model-call duration, on the one `inferred` row this cycle wrote.
    [call] = [e for e in storage.query_audit() if e.checkpoint_stage is CheckpointStage.inferred]
    assert call.cycle_id == cycle_id
    assert isinstance(call.gen_ai_client_operation_duration, float)
    assert call.gen_ai_client_operation_duration >= 0.0

    # 2. Append-only objective-status history.
    [history] = storage.query_status_history("has_x")
    assert history.cycle_id == cycle_id
    assert history.status is ObjectiveStatus.failed

    # 3. The breaker trip: which cap, the window, the cycle.
    [trip] = storage.query_limit_trips()
    assert trip.cycle_id == cycle_id
    assert trip.cap is LimitsCap.max_calls
    assert trip.window == "1d"

    # 4. The delivery outcome, keyed to its notification row.
    [notification] = storage.query_notifications()
    [delivery] = storage.query_deliveries()
    assert delivery.cycle_id == cycle_id
    assert delivery.ok is True
    assert delivery.channel == "stdout"
    assert notification.rule == "always"
    storage.close()


# --- run_cycle: notifications evaluate every cycle --------------------


def _every_cycle_rules(m_only_when: str) -> dict[str, NotificationRule]:
    """One `m.*`-only rule, one `out.*`-only rule, one rule mixing both — the
    two kinds told apart by the rule's CEL references."""
    return {
        "measure_only": NotificationRule(when=m_only_when, severity=Severity.critical),
        "flagged": NotificationRule(when="out.recommendation == 'flag'"),
        "mixed": NotificationRule(when="m.count_x >= 0 && out.recommendation == 'flag'"),
    }


async def test_run_cycle_measure_rule_on_target(tmp_path):
    bundle = _bundle(notifications=_every_cycle_rules("m.count_x > 0"))
    storage, registry, executor = wire(tmp_path, bundle)
    _write_obs(storage, source="s", type="x", ts=_NOW - timedelta(minutes=1))

    result = await run_cycle(bundle, storage, registry, executor, actor=_ACTOR, now=_NOW)

    assert result.objective_status == {"has_x": ObjectiveStatus.passed}
    assert result.reasoned is False
    assert [n.rule for n in result.notifications] == ["measure_only"]
    assert result.notifications[0].context == {}  # no emission, nothing out.* to carry
    assert [n.rule for n in storage.query_notifications()] == ["measure_only"]
    assert [d.rule for d in result.deliveries] == ["measure_only"]
    assert result.last_notified == {"measure_only": _NOW}


async def test_run_cycle_measure_rule_tripped(tmp_path):
    bundle = _bundle(
        limits=Limits(max_calls=1, window="1d"),
        notifications=_every_cycle_rules("m.count_x == 0"),
    )
    storage, registry, executor = wire(tmp_path, bundle)
    from loom.audit import AuditEntry, CheckpointStage

    storage.write_audit(
        AuditEntry(
            proposal_id="prior",
            timestamp=_NOW - timedelta(minutes=5),
            checkpoint_stage=CheckpointStage.inferred,
            outcome="success",
            gen_ai_usage_input_tokens=10,
            gen_ai_usage_output_tokens=5,
        )
    )

    result = await run_cycle(bundle, storage, registry, executor, actor=_ACTOR, now=_NOW)

    assert result.limits.tripped is True
    assert result.reasoned is False
    assert [n.rule for n in result.notifications] == ["measure_only"]
    assert [n.rule for n in storage.query_notifications()] == ["measure_only"]


async def test_run_cycle_out_message_rule_skipped(tmp_path):
    # An `{out.*}` placeholder in `message` reads model
    # output as much as `out.*` in `when` does -- skipped, never rendered or raised.
    rules = {
        "measure_only": NotificationRule(when="m.count_x > 0"),
        "out_message": NotificationRule(
            when="m.count_x > 0", message="advice: {out.recommendation}"
        ),
    }
    bundle = _bundle(notifications=rules)
    storage, registry, executor = wire(tmp_path, bundle)
    _write_obs(storage, source="s", type="x", ts=_NOW - timedelta(minutes=1))

    result = await run_cycle(bundle, storage, registry, executor, actor=_ACTOR, now=_NOW)

    assert result.objective_status == {"has_x": ObjectiveStatus.passed}
    assert [n.rule for n in result.notifications] == ["measure_only"]


async def test_run_cycle_output_rule_no_emission(tmp_path):
    # Reasoned, but the emission never validated: no `out.*` to read, so the
    # output-referencing rules (pure and mixed) are skipped -- never fired and
    # never raised on a missing field -- while the m.*-only rule still fires.
    bundle = _bundle(notifications=_every_cycle_rules("m.count_x == 0"))
    storage, registry, executor = wire(tmp_path, bundle)
    invalid = json.dumps({"proposals": [], "output": {}})
    transport = _ScriptedTransport([invalid] * 3)

    result = await run_cycle(
        bundle, storage, registry, executor, actor=_ACTOR, transport=transport, now=_NOW,
    )

    assert result.reasoned is True
    assert result.emission is None
    assert [n.rule for n in result.notifications] == ["measure_only"]
    assert [n.rule for n in storage.query_notifications()] == ["measure_only"]


async def test_run_cycle_output_rules_emitting(tmp_path):
    bundle = _bundle(notifications=_every_cycle_rules("m.count_x == 0"))
    storage, registry, executor = wire(tmp_path / "db", bundle)
    transport = _ScriptedTransport([json.dumps(_FLAG_EMISSION)])

    result = await run_cycle(
        bundle, storage, registry, executor, actor=_ACTOR, transport=transport, now=_NOW,
    )

    assert [n.rule for n in result.notifications] == ["measure_only", "flagged", "mixed"]


# --- DoD: pieces of the real reference bundle drive a real cycle -------------


def _real_capability(name: str) -> Capability:
    from loom.config import load_config

    data = load_config("tests/bundles/bundle.reference.yaml")
    (raw,) = [c for c in data["capabilities"] if c["method"] == name]
    cap = Capability(**raw)
    # routine (mirrors tests/test_action_pipeline.py): the real bundle declares
    # `human` approval; activating a human-approval loop is out of this issue's
    # scope (DESIGN.md §12's resume-a-parked-proposal seam, not built yet).
    return cap.model_copy(update={"approval": ApprovalMode.auto})


async def test_run_cycle_real_reference_pieces(tmp_path):
    """The DoD, honestly scoped: `bundle.reference.yaml`'s own goal, measures,
    output_schema, notifications, and `append_note` capability drive one real
    `run_cycle` turn. Its `loan-records`/`hold-desk` adapters (a Singer tap,
    a filesystem poll) read sources that exist on no test machine —
    `adapters=()` here, seeded observations play their part instead, same
    substitution `tests/test_action_pipeline.py` already established for this
    bundle."""
    from loom.config import load_bundle

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # total_loans_all_time is logged, not referenced
        bundle = load_bundle("tests/bundles/bundle.reference.yaml")
    bundle = bundle.model_copy(
        update={"capabilities": [_real_capability("append_note")]}
    )
    storage, registry, executor = wire(tmp_path / "db", bundle)

    # Seed one overdue loan for patron 'alpha' — a loan_record row exactly as
    # the real adapter's catalog documents: overdue_by_patron.all(k,
    # ...==0) then fails for 'alpha'.
    from loom.contracts import Envelope

    storage.write_envelope(
        Envelope(
            id="s1",
            source="loan-records",
            type="loan_record",
            timestamp=_NOW - timedelta(hours=1),
            ingested_at=_NOW - timedelta(hours=1),
            fields={"patron_id": "alpha", "overdue_loans": 1},
        ),
        on_conflict="update",
    )

    emission = {
        "proposals": [
            {
                "method": "append_note",
                "params": {"patron_id": "alpha", "note": "flagged an overdue loan"},
                "rationale": "overdue_by_patron['alpha'] > 0",
            }
        ],
        "output": {
            "recommendation": "check the alpha loan",
            "rationale": "overdue_by_patron shows alpha > 0",
            "overdue_loans": ["alpha: unknown book"],
            "open_holds": [],
            "next_action": "check the alpha loan",
        },
    }
    transport = _ScriptedTransport([json.dumps(emission)])

    result = await run_cycle(
        bundle, storage, registry, executor,
        actor=_ACTOR, transport=transport, embedder=_FakeEmbedder(), now=_NOW,
    )

    assert result.objective_status["no_overdue_loans"] == ObjectiveStatus.failed
    assert result.reasoned is True
    assert len(result.executions) == 1
    assert result.executions[0].checkpoint_stage.value == "executed"
    workspace = workspace_dir(bundle, "append_note", base_dir=tmp_path / "db")
    assert (workspace / "alpha.jsonl").exists()
    assert [n.rule for n in result.notifications] == ["overdue_loan"]
    assert {o.objective for o in result.status.objectives} == {
        "no_overdue_loans",
        "no_open_holds",
    }


async def test_run_cycle_never_stores_secret_ref(tmp_path):
    # The loop itself must hand storage the redacted view,
    # so a run_cycle-level leak fails here, not only by accident elsewhere.
    from loom.contracts import AuthSpec, AuthType, Transport

    adapter = AdapterConfig(
        name="secret-source", transport=Transport.singer,
        trigger=TriggerSpec(mode=TriggerMode.poll),
        normalize=NormalizeSpec(type="note"), options={"command": ["true"]},
        auth=AuthSpec(type=AuthType.api_token, secret_ref="vault://fixture/token"),
    )
    bundle = _on_target_bundle(adapters=[adapter], secrets={"namespaces": ["fixture"]})
    storage, registry, executor = wire(tmp_path, bundle)
    await run_cycle(bundle, storage, registry, executor, actor=_ACTOR, now=_NOW)
    raw = json.dumps(storage.get_revision(bundle.revision).definition)
    assert "vault://" not in raw and "secret_ref" not in raw


class _CancelledTransport(ChatTransport):
    async def complete(self, messages, *, temperature=None, max_tokens=None) -> Completion:
        raise asyncio.CancelledError()


async def test_run_cycle_cancelled_is_failed(tmp_path):
    # An iOS host cancels background work; a cycle cancelled
    # mid-reasoning must leave a record naming the cancellation, never error=None.
    bundle = _bundle()
    storage, registry, executor = wire(tmp_path, bundle)
    with pytest.raises(asyncio.CancelledError):
        await run_cycle(bundle, storage, registry, executor, actor=_ACTOR, transport=_CancelledTransport(), now=_NOW)
    [record] = storage.query_cycle_records()
    assert record.error is not None and record.error.startswith("CancelledError")


async def test_run_cycle_multi_thread_sqlite(tmp_path, monkeypatch):
    # A host on a system SQLite reporting threadsafety == 1 (iOS)
    # constructs the backend and turns a real cycle; nothing is shared across threads.
    monkeypatch.setattr(sqlite3, "threadsafety", 1)
    bundle = _on_target_bundle()
    storage, registry, executor = wire(tmp_path, bundle)
    result = await run_cycle(bundle, storage, registry, executor, actor=_ACTOR, now=_NOW)
    assert result.status.objectives[0].status == "pass"
    assert len(storage.query_cycle_records()) == 1


# --- streams x extraction x skips (ADR 0001 §7, §8) ---------------------------------


def _json_recipe(
    type_: str, *, extractor: ExtractorCascade | None = None, **fields: FieldSource
) -> NormalizeSpec:
    """A declarative recipe over a JSON file's `$.data`: identity is `$.data.id`."""
    return NormalizeSpec(
        mode=NormalizeMode.declarative,
        type=type_,
        identity=IdentitySpec(strategy=IdentityStrategy.natural_key, key=["$.data.id"]),
        fields=fields,
        extractor=extractor,
    )


def _streamed_config(directory: Path) -> AdapterConfig:
    """One native adapter, JSON files told apart by `$.data.kind`: `purchases`
    extract their amount/merchant from the text and UPSERT; `notes` take their
    text by path and keep the first-stored row. Any other kind is undeclared."""
    purchases = _json_recipe(
        "purchase",
        extractor=ExtractorCascade(slm="inference", from_="$.data.text"),
        amount=FieldSource(extract="the purchase amount"),
        merchant=FieldSource(extract="the merchant name"),
    )
    return AdapterConfig(
        name="bank",
        trigger=TriggerSpec(mode=TriggerMode.poll),
        streams={
            "purchases": StreamSpec(normalize=purchases, ingest=IngestSpec(on_conflict=OnConflict.update)),
            "notes": StreamSpec(
                normalize=_json_recipe("note", text=FieldSource(path="$.data.text")),
                ingest=IngestSpec(on_conflict=OnConflict.ignore),
            ),
        },
        catalog={"purchase": {"amount": "number", "merchant": "string"}, "note": {"text": "string"}},
        options={"path": str(directory), "pattern": "*.json", "format": "json", "stream_from": "$.data.kind"},
    )


def _write_json(directory: Path, stem: str, **payload) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{stem}.json").write_text(json.dumps(payload))


def _stored(storage, source: str) -> Envelope:
    """The one record stored under `source`."""
    [row] = storage.query_observations(select=["id"], filter=f"source == '{source}'", limit=10).rows
    envelope = storage.get_envelope(source, row["id"])
    assert envelope is not None
    return envelope


async def test_stream_own_recipe_and_conflict(tmp_path):
    # `_consume` must hand extraction the record's own
    # stream's `normalize` (a streams-only adapter has no top-level one) and write
    # it under that stream's own `on_conflict`. Fails if `_resolve_extraction`
    # reads `adapter_config.normalize` (None here: the cycle raises), or if the
    # write uses the wrong stream's conflict policy (the note would be overwritten).
    bundle = _bundle()
    storage, _, _ = wire(tmp_path / "db", bundle)
    directory = tmp_path / "in"
    _write_json(directory, "p1", kind="purchases", id="p1", text="Paid $45.00 to Acme Corp.")
    _write_json(directory, "n1", kind="notes", id="n1", text="first")
    adapter = FilesystemPollAdapter(_streamed_config(directory))
    transport = _ScriptedTransport([_AMOUNT_AND_MERCHANT, '{"amount": 99.0, "merchant": "Acme Corp"}'])

    consumed, _, trip, skips = await _consume(
        [adapter], storage, bundle=bundle, transport=transport, now=_NOW, cycle_id="c1"
    )

    assert (consumed, trip, skips) == (2, None, [])
    assert len(transport.calls) == 1  # only `purchases` declares an extractor
    purchase, note = _stored(storage, "bank.purchases"), _stored(storage, "bank.notes")
    assert purchase.fields == {"amount": 45.0, "merchant": "Acme Corp"}
    assert set(purchase.extracted) == {"amount", "merchant"} and purchase.unextracted == {}
    assert note.fields == {"text": "first"} and note.extracted == {}

    _write_json(directory, "p1", kind="purchases", id="p1", text="Paid $99.00 to Acme Corp.")
    _write_json(directory, "n1", kind="notes", id="n1", text="second")
    await _consume([adapter], storage, bundle=bundle, transport=transport, now=_NOW, cycle_id="c2")

    assert _stored(storage, "bank.purchases").fields["amount"] == 99.0  # `update`: re-extracted
    assert _stored(storage, "bank.notes").fields == {"text": "first"}  # `ignore`: first stored


class _ItemsAdapter:
    """Yields exactly the items it is given, whatever their shape (a tap's
    `SkippedRecord`, or an `Envelope` a host adapter built itself)."""

    def __init__(self, config: AdapterConfig, items: list) -> None:
        self.config = config
        self.items = items

    async def fetch(self):
        for item in self.items:
            yield item


def _skipping_config(name: str) -> AdapterConfig:
    return AdapterConfig(
        name=name,
        trigger=TriggerSpec(mode=TriggerMode.poll),
        streams={"a": StreamSpec(normalize=NormalizeSpec(mode=NormalizeMode.passthrough, type="x"))},
        options={"path": "unused", "stream_from": "$.kind"},
    )


async def test_consume_skips_per_adapter_stream(tmp_path):
    # Sufficient statistics, not a row per record: a count and the FIRST record
    # seen, per adapter and undeclared stream, in the order first seen. Fails if
    # a later skip overwrites the first id, or if adapters share one tally.
    storage, _, _ = wire(tmp_path, _bundle())
    x = _ItemsAdapter(
        _skipping_config("x"),
        [
            SkippedRecord(stream="gone", record_id="g1"),
            SkippedRecord(stream="other", record_id="o1"),
            SkippedRecord(stream="gone", record_id="g2"),
            SkippedRecord(stream="gone", record_id="g3"),
        ],
    )
    y = _ItemsAdapter(_skipping_config("y"), [SkippedRecord(stream="gone", record_id="y1")])

    consumed, _, _, skips = await _consume([x, y], storage, now=_NOW, cycle_id="c1")

    assert consumed == 0
    assert skips == [
        SkipRecord(adapter="x", stream="gone", count=3, first_record_id="g1"),
        SkipRecord(adapter="x", stream="other", count=1, first_record_id="o1"),
        SkipRecord(adapter="y", stream="gone", count=1, first_record_id="y1"),
    ]


def _host_envelope(source: str, id_: str) -> Envelope:
    return Envelope(id=id_, source=source, type="x", timestamp=_NOW, ingested_at=_NOW)


async def test_consume_skips_undeclared_stream(tmp_path):
    # A host adapter builds its own Envelopes (ADR 0012), so `source` is the one
    # place an undeclared stream can still arrive: it is the same E4 skip, never
    # stored and never a crash on the stream lookup. Fails if `_consume` indexes
    # `config.streams` unguarded (a KeyError) or stores the record.
    storage, _, _ = wire(tmp_path, _bundle())
    adapter = _ItemsAdapter(
        _skipping_config("x"),
        [_host_envelope("x.a", "e1"), _host_envelope("x.zzz", "e2"), _host_envelope("x", "e3")],
    )

    consumed, _, _, skips = await _consume([adapter], storage, now=_NOW, cycle_id="c1")

    assert consumed == 1
    assert skips == [
        SkipRecord(adapter="x", stream="zzz", count=1, first_record_id="e2"),
        SkipRecord(adapter="x", stream="", count=1, first_record_id="e3"),
    ]
    assert storage.get_envelope("x.a", "e1") is not None
    assert storage.get_envelope("x.zzz", "e2") is None and storage.get_envelope("x", "e3") is None


async def test_run_cycle_stores_skips(tmp_path):
    # Skips are durable, in the cycle's own record transaction,
    # and the cycle's detail returns them. Fails if `run_cycle` stops handing
    # `skips` to `write_cycle_record` (the store and the detail stay empty).
    bundle = _on_target_bundle()
    storage, registry, executor = wire(tmp_path, bundle)
    adapter = _ItemsAdapter(
        _skipping_config("anki"),
        [SkippedRecord(stream="leeches", record_id="r7"), SkippedRecord(stream="leeches", record_id="r8")],
    )

    result = await run_cycle(
        bundle, storage, registry, executor, actor=_ACTOR, adapters=[adapter], now=_NOW
    )

    expected = [SkipRecord(adapter="anki", stream="leeches", count=2, first_record_id="r7")]
    assert result.skips == expected
    [record] = storage.query_cycle_records()
    assert storage.query_skips(record.cycle_id) == expected
    detail = history.cycle_detail(storage, record.cycle_id)
    assert detail is not None and detail.skips == expected


async def test_no_skips_no_skip_rows(tmp_path):
    bundle = _on_target_bundle()
    storage, registry, executor = wire(tmp_path, bundle)

    result = await run_cycle(bundle, storage, registry, executor, actor=_ACTOR, now=_NOW)

    assert result.skips == []
    [record] = storage.query_cycle_records()
    assert storage.query_skips(record.cycle_id) == []


# --- max_per_day: the daily cap (`_apply_cap`, pure) and run_cycle over it (ADR 0010 §1) ----


def _fired(rule: str, *, ts: datetime = _NOW) -> FiredNotification:
    return FiredNotification(rule=rule, severity=Severity.info, text="t", ts=ts, context={})


def test_max_per_day_absent_is_no_cap():
    assert NotificationRule(when="true", severity=Severity.info).max_per_day is None


@pytest.mark.parametrize("bad", [0, -1])
def test_max_per_day_refused_unless_positive(bad):
    with pytest.raises(ValidationError):
        NotificationRule(when="true", severity=Severity.info, max_per_day=bad)


def test_apply_cap_keeps_under_the_cap():
    rules = {"r": NotificationRule(when="true", severity=Severity.info, max_per_day=3)}
    kept, held = _apply_cap([_fired("r")], rules, {"r": 2})
    assert [f.rule for f in kept] == ["r"]
    assert held == []


def test_apply_cap_holds_a_firing_at_the_cap():
    rules = {"r": NotificationRule(when="true", severity=Severity.info, max_per_day=3)}
    kept, held = _apply_cap([_fired("r")], rules, {"r": 3})
    assert kept == []
    assert [f.rule for f in held] == ["r"]


def test_cap_counts_same_cycle_firings():
    # Two firings of one rule in one cycle, with 2 already delivered in the day, cap 3:
    # the first is kept and the second is held -- the cap is reached mid-cycle.
    rules = {"r": NotificationRule(when="true", severity=Severity.info, max_per_day=3)}
    kept, held = _apply_cap([_fired("r"), _fired("r")], rules, {"r": 2})
    assert len(kept) == 1
    assert len(held) == 1


def test_cap_is_per_rule():
    rules = {
        "a": NotificationRule(when="true", severity=Severity.info, max_per_day=1),
        "b": NotificationRule(when="true", severity=Severity.info, max_per_day=2),
        "c": NotificationRule(when="true", severity=Severity.info),
    }
    kept, held = _apply_cap([_fired("a"), _fired("b"), _fired("c")], rules, {"a": 1, "b": 1, "c": 99})
    assert [f.rule for f in kept] == ["b", "c"]
    assert [f.rule for f in held] == ["a"]


def _capped_bundle(**rules) -> Bundle:
    rule = dict(
        when="out.recommendation == 'flag'", severity=Severity.warning, message="flagged!", max_per_day=3
    )
    if not rules:
        rules = {"flagged": {}}
    return _bundle(notifications={label: NotificationRule(**{**rule, **over}) for label, over in rules.items()})


def _stored_suppressed(storage) -> list[int]:
    return [r[0] for r in storage._conn.execute("SELECT suppressed FROM notifications ORDER BY id")]


async def test_cycle_caps_a_rule_at_three(tmp_path):
    bundle = _capped_bundle()
    storage, registry, executor = wire(tmp_path / "db", bundle)
    transport = _ScriptedTransport([json.dumps(_FLAG_EMISSION)] * 4)
    base = now_utc()  # a firing is stamped with the wall clock (safety.notify), so the cycles are too
    results = [
        await run_cycle(
            bundle, storage, registry, executor, actor=_ACTOR, transport=transport, now=base + timedelta(hours=i)
        )
        for i in range(4)
    ]
    assert [len(r.notifications) for r in results] == [1, 1, 1, 0]
    assert results[3].deliveries == []  # the fourth is stored suppressed and delivered to no channel
    assert _stored_suppressed(storage) == [0, 0, 0, 1]


async def test_cycle_cap_holds_across_restart(tmp_path):
    bundle = _capped_bundle()
    storage, registry, executor = wire(tmp_path / "db", bundle)
    transport = _ScriptedTransport([json.dumps(_FLAG_EMISSION)] * 4)
    base = now_utc()  # a firing is stamped with the wall clock (safety.notify), so the cycles are too
    for i in range(3):
        await run_cycle(
            bundle, storage, registry, executor, actor=_ACTOR, transport=transport, now=base + timedelta(hours=i)
        )
    storage2, registry2, executor2 = wire(tmp_path / "db", bundle)  # a fresh store open, as a new process
    fourth = await run_cycle(
        bundle, storage2, registry2, executor2, actor=_ACTOR, transport=transport, now=base + timedelta(hours=3)
    )
    assert fourth.notifications == []
    assert _stored_suppressed(storage2) == [0, 0, 0, 1]


async def test_run_cycle_caps_two_rules_separately(tmp_path):
    bundle = _capped_bundle(flagged={"max_per_day": 1}, watch={"max_per_day": 2})
    storage, registry, executor = wire(tmp_path / "db", bundle)
    transport = _ScriptedTransport([json.dumps(_FLAG_EMISSION)] * 3)
    base = now_utc()  # a firing is stamped with the wall clock (safety.notify), so the cycles are too
    results = [
        await run_cycle(
            bundle, storage, registry, executor, actor=_ACTOR, transport=transport, now=base + timedelta(hours=i)
        )
        for i in range(3)
    ]
    assert [sorted(n.rule for n in r.notifications) for r in results] == [
        ["flagged", "watch"],
        ["watch"],
        [],
    ]


async def test_cycle_cooldown_and_cap_one_rule(tmp_path):
    bundle = _capped_bundle(flagged={"cooldown": "1h", "max_per_day": 2})
    storage, registry, executor = wire(tmp_path / "db", bundle)
    transport = _ScriptedTransport([json.dumps(_FLAG_EMISSION)] * 4)
    base = now_utc()  # a firing is stamped with the wall clock (safety.notify), so the cycles are too
    offsets = [timedelta(0), timedelta(minutes=30), timedelta(hours=2), timedelta(hours=3)]
    results = [
        await run_cycle(
            bundle, storage, registry, executor, actor=_ACTOR, transport=transport, now=base + offset
        )
        for offset in offsets
    ]
    assert [len(r.notifications) for r in results] == [1, 0, 1, 0]
    # The cooldown-dropped firing is never stored; the capped one is stored, suppressed.
    assert _stored_suppressed(storage) == [0, 0, 1]



def _delivered_row(rule: str, *, ts: datetime) -> Notification:
    return Notification(rule=rule, severity=Severity.warning, text="earlier", ts=ts, context={})


async def test_cap_window_holds_just_inside_24h(tmp_path):
    # The window is the 24 hours before the cycle: a delivery 23h59m back still counts against the cap.
    bundle = _capped_bundle(flagged={"max_per_day": 1})
    storage, registry, executor = wire(tmp_path / "db", bundle)
    base = now_utc()  # a firing is stamped with the wall clock (safety.notify), so the cycle is too
    storage.write_notification(_delivered_row("flagged", ts=base - timedelta(hours=23, minutes=59)))
    transport = _ScriptedTransport([json.dumps(_FLAG_EMISSION)])
    result = await run_cycle(
        bundle, storage, registry, executor, actor=_ACTOR, transport=transport, now=base
    )
    assert result.notifications == []
    assert _stored_suppressed(storage) == [0, 1]


async def test_cap_window_frees_just_past_24h(tmp_path):
    # A delivery 24h01m back has left the window, so the rule's one slot is free again.
    bundle = _capped_bundle(flagged={"max_per_day": 1})
    storage, registry, executor = wire(tmp_path / "db", bundle)
    base = now_utc()  # a firing is stamped with the wall clock (safety.notify), so the cycle is too
    storage.write_notification(_delivered_row("flagged", ts=base - timedelta(hours=24, minutes=1)))
    transport = _ScriptedTransport([json.dumps(_FLAG_EMISSION)])
    result = await run_cycle(
        bundle, storage, registry, executor, actor=_ACTOR, transport=transport, now=base
    )
    assert [n.rule for n in result.notifications] == ["flagged"]
    assert _stored_suppressed(storage) == [0, 0]


async def test_held_firing_does_not_seed_cooldown(tmp_path):
    # ADR 0010 §1: only a kept firing starts a cooldown. A held one leaves the rule's time as it was.
    bundle = _capped_bundle(flagged={"max_per_day": 1})
    storage, registry, executor = wire(tmp_path / "db", bundle)
    base = now_utc()  # a firing is stamped with the wall clock (safety.notify), so the cycle is too
    earlier = base - timedelta(hours=1)
    storage.write_notification(_delivered_row("flagged", ts=earlier))
    transport = _ScriptedTransport([json.dumps(_FLAG_EMISSION)])
    result = await run_cycle(
        bundle, storage, registry, executor, actor=_ACTOR, transport=transport, now=base
    )
    assert result.notifications == []
    assert result.last_notified == {"flagged": earlier}

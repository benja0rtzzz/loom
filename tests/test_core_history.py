"""``loom.core.history`` — the shared read over stored cycles:
``list_cycles``/``cycle_detail`` off a read-only ``StorageBackend``, plus the
row -> wire-event assembly moved out of ``api/stream.py`` (``observation_event``/
``status_event``/``audit_event``). Exercised directly here, with no FastAPI in
the import graph at all — the module itself lives outside ``loom.api``
precisely so a host embedding Loom (iOS, ADR 0012) can use it; the dedicated
subprocess test at the bottom proves the store-backed read runs correctly
even with the server libraries genuinely blocked, not just importable.

Every test fabricates state through a *writing* `SqliteStorageBackend` —
never raw SQL, mirroring `tests/test_storage.py`'s own convention.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from datetime import datetime, timedelta, timezone
from functools import partial

import pytest

from loom.audit.ledger import AuditEntry, CheckpointStage, LedgerOutcome
from loom.contracts import (
    AdapterConfig,
    Aggregation,
    ApprovalMode,
    BehaviorSpec,
    Bundle,
    Capability,
    Envelope,
    InferenceConfig,
    Locality,
    MeasureSpec,
    NormalizeMode,
    NormalizeSpec,
    ObjectiveSpec,
    OnConflict,
    Principal,
    PrincipalKind,
    RiskTier,
    StructuredOutputMode,
    TriggerMode,
    TriggerSpec,
)
from loom.core import history
from loom.core.definition import definition_view
from loom.core.loop import run_cycle
from loom.inference import ChatTransport, Completion
from loom.safety.executor import Executor
from loom.safety.registry import Registry
from loom.storage import (
    ObjectiveStatus,
    SqliteStorageBackend,
    workspace_dir,
)
from loom.storage.records import MeasureSample, SkipRecord

from .support import envelope as _envelope, make_bundle, status
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
_ACTOR = Principal(id="scheduler", kind=PrincipalKind.schedule, roles=[], authenticated=True)


def _bundle(**overrides) -> Bundle:
    return make_bundle("history-test-agent", **overrides)


@pytest.fixture
def backend(tmp_path):
    b = SqliteStorageBackend(_bundle(), base_dir=tmp_path)
    yield b
    b.close()


# --- assembly: observation_event / status_event / audit_event -----------------------------


def test_obs_event_cycle_id_key():
    assert history.observation_event({"id": "o1", "cycle_id": "cycle-1"}) == {"id": "o1", "cycle": "cycle-1"}


def test_obs_event_outside_cycle_none():
    assert history.observation_event({"id": "o1", "cycle_id": None}) == {"id": "o1", "cycle": None}


def test_status_event_wire_shape(backend):
    record = status("goal-a", ObjectiveStatus.passed)
    record = record.model_copy(update={"cycle_id": "cycle-s1"})
    data = history.status_event(record)
    assert data["objective"] == "goal-a"
    assert data["status"] == "pass"
    assert data["lifecycle"] == "active"
    assert data["cycle"] == "cycle-s1"


def test_audit_model_call_transcript(backend):
    ledger_id = backend.write_audit(
        AuditEntry(proposal_id="call-t1", checkpoint_stage=CheckpointStage.inferred, outcome=LedgerOutcome.success)
    )
    backend.write_transcript(ledger_id, [{"role": "user", "content": "hi"}], "hello back")
    entry = backend.query_audit()[0]

    kind, data = history.audit_event(entry, backend)

    assert kind == history.MODEL_CALL_KIND == "model_call"
    assert data["prompt"] == [{"role": "user", "content": "hi"}]
    assert data["answer"] == "hello back"


def test_audit_model_call_token_counts(backend):
    # The three counts sit beside input and output tokens in a model_call event.
    backend.write_audit(
        AuditEntry(
            proposal_id="call-t2", checkpoint_stage=CheckpointStage.inferred, outcome=LedgerOutcome.success,
            gen_ai_usage_input_tokens=10, gen_ai_usage_output_tokens=5,
            gen_ai_usage_cache_read_input_tokens=4, gen_ai_usage_cache_creation_input_tokens=2,
            gen_ai_usage_reasoning_output_tokens=3,
        )
    )
    _, data = history.audit_event(backend.query_audit()[0], backend)

    assert (data["gen_ai.usage.input_tokens"], data["gen_ai.usage.output_tokens"]) == (10, 5)
    assert (
        data["gen_ai.usage.cache_read.input_tokens"],
        data["gen_ai.usage.cache_creation.input_tokens"],
        data["gen_ai.usage.reasoning.output_tokens"],
    ) == (4, 2, 3)


def test_audit_proposal_fields(backend):
    backend.write_audit(
        AuditEntry(
            proposal_id="prop-1",
            checkpoint_stage=CheckpointStage.proposed,
            cycle_id="cycle-a1",
            model_output={"method": "restart_host", "params": {"hostname": "h1"}, "rationale": "disk full"},
        )
    )
    [entry] = backend.query_audit(proposal_id="prop-1")
    kind, data = history.audit_event(entry, backend)
    assert kind == history.PROPOSAL_KIND == "proposal"
    assert data["method"] == "restart_host"
    assert data["cycle"] == "cycle-a1"


@pytest.mark.parametrize("stage", [CheckpointStage.validated, CheckpointStage.approved, CheckpointStage.executed])
def test_audit_stages_collapse_gate(backend, stage):
    backend.write_audit(AuditEntry(proposal_id="prop-2", checkpoint_stage=stage, cycle_id="cycle-b2"))
    [entry] = backend.query_audit(proposal_id="prop-2")
    kind, data = history.audit_event(entry, backend)
    assert kind == history.GATE_KIND == "gate"
    assert data["checkpoint_stage"] == stage.value


# --- list_cycles: summaries, newest first, keyset-paginated -------------------------------


def test_list_cycles_quiet_no_model_call(backend):
    backend.write_envelope(_envelope("o1"), OnConflict.update, cycle_id="cycle-q1")
    backend.write_status(status("has_x", ObjectiveStatus.passed), cycle_id="cycle-q1")

    page = history.list_cycles(backend, limit=10)

    assert page.next_cursor is None
    [summary] = page.cycles
    assert summary.cycle_id == "cycle-q1"
    assert summary.new_records == 1
    assert summary.objective_status == {"has_x": "pass"}
    assert summary.reasoned is False
    assert summary.proposals == []


# --- the cycle record joins the summary/detail --------------


def _cycle_record_bundle(**overrides) -> Bundle:
    """A bundle whose one objective is a bare `m.<name> OP literal`
    comparison -- the shape `storage.margin.compute_margin` recognizes --
    for a `write_cycle_record` call standing in for a real cycle's own."""
    kwargs = dict(
        goal=ObjectiveSpec(objectives={"has_x": "m.count_x > 0"}),
        measures={"count_x": MeasureSpec(aggregation=Aggregation.count, filter="type == 'x'")},
    )
    kwargs.update(overrides)
    return _bundle(**kwargs)


def test_list_cycles_no_record_fields(backend):
    # A cycle with no record reads as no record, never as an error -- a cycle
    # run before cycle records existed is exactly this shape (a
    # status/observation row, no `cycle_records` row).
    backend.write_status(status("has_x", ObjectiveStatus.passed), cycle_id="cycle-no-record")

    [summary] = history.list_cycles(backend, limit=10).cycles

    assert summary.measures is None
    assert summary.margins is None
    assert summary.revision is None
    assert summary.error is None


def test_list_cycles_joins_record_fields(backend):
    cycle = "cycle-with-record"
    bundle = _cycle_record_bundle()
    backend.write_status(status("has_x", ObjectiveStatus.failed), cycle_id=cycle)
    backend.write_cycle_record(
        bundle,
        cycle_id=cycle,
        started_at=_T0,
        ended_at=_T0,
        measures={"count_x": MeasureSample(value=0)},
        objective_status={"has_x": ObjectiveStatus.failed},
        definition=definition_view(bundle).model_dump(mode="json"),
        error="TransportError: host transport unreachable",
    )

    [summary] = history.list_cycles(backend, limit=10).cycles

    assert summary.measures == {"count_x": MeasureSample(value=0)}
    assert summary.margins == {"has_x": 0.0}  # threshold(0) - value(0)
    assert summary.revision == bundle.revision
    assert summary.error == "TransportError: host transport unreachable"


def test_list_cycles_reasoning_summary(backend):
    cycle = "cycle-r1"
    backend.write_status(status("has_x", ObjectiveStatus.failed), cycle_id=cycle)
    backend.write_audit(
        AuditEntry(
            proposal_id="call-1", checkpoint_stage=CheckpointStage.inferred, cycle_id=cycle,
            outcome=LedgerOutcome.success,
        )
    )
    backend.write_audit(
        AuditEntry(
            proposal_id="prop-1", checkpoint_stage=CheckpointStage.proposed, cycle_id=cycle,
            model_output={"method": "append_note", "params": {}, "rationale": "r"},
        )
    )
    for stage in (CheckpointStage.validated, CheckpointStage.approved, CheckpointStage.executed):
        backend.write_audit(
            AuditEntry(proposal_id="prop-1", checkpoint_stage=stage, cycle_id=cycle, outcome=LedgerOutcome.success)
        )

    [summary] = history.list_cycles(backend, limit=10).cycles

    assert summary.reasoned is True
    [proposal] = summary.proposals
    assert proposal.proposal_id == "prop-1"
    assert proposal.method == "append_note"
    assert proposal.checkpoint_stage == "executed"
    assert proposal.outcome == "success"


def test_list_cycles_parked_pending(backend):
    cycle = "cycle-parked"
    backend.write_status(status("has_x", ObjectiveStatus.failed), cycle_id=cycle)
    backend.write_audit(
        AuditEntry(
            proposal_id="prop-2", checkpoint_stage=CheckpointStage.proposed, cycle_id=cycle,
            model_output={"method": "restart_host", "params": {}, "rationale": "r"},
        )
    )
    backend.write_audit(
        AuditEntry(
            proposal_id="prop-2", checkpoint_stage=CheckpointStage.validated, cycle_id=cycle,
            outcome=LedgerOutcome.pending,
        )
    )
    [summary] = history.list_cycles(backend, limit=10).cycles
    [proposal] = summary.proposals
    assert proposal.checkpoint_stage == "validated"
    assert proposal.outcome == "pending"


def test_list_cycles_paging_no_gap_dup(backend):
    for i in range(5):
        backend.write_status(
            status("x", ObjectiveStatus.passed, ts=_T0 + timedelta(hours=i)), cycle_id=f"cycle-{i}"
        )

    collected: list[str] = []
    before = None
    for _ in range(10):  # bounded loop -- a broken cursor must not hang the suite
        page = history.list_cycles(backend, before=before, limit=2)
        collected.extend(c.cycle_id for c in page.cycles)
        if page.next_cursor is None:
            break
        before = page.next_cursor

    assert collected == [f"cycle-{i}" for i in (4, 3, 2, 1, 0)]  # newest first, exactly once each


def test_list_cycles_empty_store(backend):
    page = history.list_cycles(backend, limit=10)
    assert page.cycles == []
    assert page.next_cursor is None


# --- cycle_detail: one cycle's stages, in the order they ran -------------------------------


def test_cycle_detail_unknown_none(backend):
    assert history.cycle_detail(backend, "no-such-cycle") is None


def test_cycle_detail_quiet_stages(backend):
    cycle = "cycle-quiet"
    backend.write_envelope(_envelope("o1"), OnConflict.update, cycle_id=cycle)
    backend.write_status(status("has_x", ObjectiveStatus.passed), cycle_id=cycle)

    detail = history.cycle_detail(backend, cycle)

    assert detail is not None
    assert [s.kind for s in detail.stages] == ["observation", "status"]
    assert detail.stages[0].data["cycle"] == cycle
    assert detail.stages[1].data["cycle"] == cycle
    # No `cycle_records` row for this
    # cycle -- all four joined fields read as "no record", never an error.
    assert detail.measures is None
    assert detail.margins is None
    assert detail.revision is None
    assert detail.error is None


def test_cycle_detail_joins_record_fields(backend):
    cycle = "cycle-detail-with-record"
    bundle = _cycle_record_bundle()
    backend.write_status(status("has_x", ObjectiveStatus.failed), cycle_id=cycle)
    backend.write_cycle_record(
        bundle,
        cycle_id=cycle,
        started_at=_T0,
        ended_at=_T0,
        measures={"count_x": MeasureSample(value=0)},
        objective_status={"has_x": ObjectiveStatus.failed},
        definition=definition_view(bundle).model_dump(mode="json"),
        error="TransportError: host transport unreachable",
    )

    detail = history.cycle_detail(backend, cycle)

    assert detail is not None
    assert detail.measures == {"count_x": MeasureSample(value=0)}
    assert detail.margins == {"has_x": 0.0}
    assert detail.revision == bundle.revision
    assert detail.error == "TransportError: host transport unreachable"


def test_cycle_detail_skips(backend):
    # A skipped record (an undeclared stream) is stored, and the
    # cycle's detail returns it -- the read the API and viewer build on. Fails
    # if `cycle_detail` stops reading `query_skips` (its `skips` stay empty), or
    # reads another cycle's.
    cycle = "cycle-with-skips"
    bundle = _cycle_record_bundle()
    backend.write_status(status("has_x", ObjectiveStatus.passed), cycle_id=cycle)
    backend.write_status(status("has_x", ObjectiveStatus.passed), cycle_id="cycle-quiet")
    skips = [SkipRecord(adapter="anki", stream="leeches", count=4, first_record_id="r7")]
    for cycle_id, these in ((cycle, skips), ("cycle-quiet", [])):
        backend.write_cycle_record(
            bundle,
            cycle_id=cycle_id,
            started_at=_T0,
            ended_at=_T0,
            measures={"count_x": MeasureSample(value=1)},
            objective_status={"has_x": ObjectiveStatus.passed},
            definition=definition_view(bundle).model_dump(mode="json"),
            skips=these,
        )

    detail = history.cycle_detail(backend, cycle)
    quiet = history.cycle_detail(backend, "cycle-quiet")

    assert detail is not None and detail.skips == skips
    assert quiet is not None and quiet.skips == []  # skipped nothing: empty, never another cycle's


def test_cycle_detail_stage_order(backend):
    """Mirrors `core.loop.run_cycle`'s own write order (consume -> status ->
    `inferred` -> proposed/validated/approved/executed) -- the mechanism this
    unit decided for "the order they ran" (observations, then status, then audit-ledger rows in insertion order)."""
    cycle = "cycle-full"
    backend.write_envelope(_envelope("obs-1"), OnConflict.update, cycle_id=cycle)
    backend.write_status(status("has_x", ObjectiveStatus.failed), cycle_id=cycle)
    backend.write_audit(
        AuditEntry(
            proposal_id="call-9", checkpoint_stage=CheckpointStage.inferred, cycle_id=cycle,
            outcome=LedgerOutcome.success,
        )
    )
    backend.write_audit(
        AuditEntry(
            proposal_id="prop-9", checkpoint_stage=CheckpointStage.proposed, cycle_id=cycle,
            model_output={"method": "restart_host", "params": {}, "rationale": "r"},
        )
    )
    for stage in (CheckpointStage.validated, CheckpointStage.approved, CheckpointStage.executed):
        backend.write_audit(AuditEntry(proposal_id="prop-9", checkpoint_stage=stage, cycle_id=cycle))

    detail = history.cycle_detail(backend, cycle)

    assert [s.kind for s in detail.stages] == [
        "observation", "status", "model_call", "proposal", "gate", "gate", "gate",
    ]
    assert all(s.data["cycle"] == cycle for s in detail.stages)


def test_cycle_detail_no_cross_leak(backend):
    """The cross-cycle isolation `query_observations`/`query_status_history`/
    `query_audit`'s own `cycle_id` narrow exists for: a store holding many
    cycles' rows (the real, long-running shape) must never let one cycle's
    detail bleed into another's. Each primitive's `cycle_id` filter is
    exercised directly in `tests/test_storage.py`; this pins the same
    guarantee one layer up, through `cycle_detail` itself."""
    backend.write_envelope(_envelope("obs-other"), OnConflict.update, cycle_id="cycle-other")
    backend.write_status(status("has_x", ObjectiveStatus.passed), cycle_id="cycle-other")
    backend.write_audit(
        AuditEntry(proposal_id="call-other", checkpoint_stage=CheckpointStage.inferred, cycle_id="cycle-other")
    )

    backend.write_envelope(_envelope("obs-mine"), OnConflict.update, cycle_id="cycle-mine")
    backend.write_status(status("has_x", ObjectiveStatus.failed), cycle_id="cycle-mine")
    backend.write_audit(
        AuditEntry(proposal_id="call-mine", checkpoint_stage=CheckpointStage.inferred, cycle_id="cycle-mine")
    )

    detail = history.cycle_detail(backend, "cycle-mine")

    assert [s.kind for s in detail.stages] == ["observation", "status", "model_call"]
    assert all(s.data["cycle"] == "cycle-mine" for s in detail.stages)
    observation_stage = next(s for s in detail.stages if s.kind == "observation")
    assert observation_stage.data["id"] == "obs-mine"
    model_call_stage = next(s for s in detail.stages if s.kind == "model_call")
    assert model_call_stage.data["proposal_id"] == "call-mine"


# --- truncated: the _MAX_ROWS_PER_CYCLE cap now says so, never silently ----------------------------------


# At the cap nothing is cut; one row past it, `truncated` says so while the
# count stays capped at the same ceiling: an additional signal, not a new count.
_AT_AND_PAST_CAP = pytest.mark.parametrize(
    ("rows", "truncated"), [(3, False), (4, True)], ids=["at_cap", "past_cap"]
)


def _cycle_of(backend, rows: int) -> str:
    cycle = f"cycle-{rows}"
    for i in range(rows):
        backend.write_envelope(_envelope(f"o{i}"), OnConflict.update, cycle_id=cycle)
    backend.write_status(status("has_x", ObjectiveStatus.passed), cycle_id=cycle)
    return cycle


@_AT_AND_PAST_CAP
def test_summary_truncated_flag(backend, monkeypatch, rows, truncated):
    monkeypatch.setattr(history, "_MAX_ROWS_PER_CYCLE", 3)
    _cycle_of(backend, rows)

    [summary] = history.list_cycles(backend, limit=10).cycles

    assert summary.new_records == 3
    assert summary.truncated is truncated


@_AT_AND_PAST_CAP
def test_detail_truncated_flag(backend, monkeypatch, rows, truncated):
    monkeypatch.setattr(history, "_MAX_ROWS_PER_CYCLE", 3)
    cycle = _cycle_of(backend, rows)

    detail = history.cycle_detail(backend, cycle)

    assert sum(1 for s in detail.stages if s.kind == "observation") == 3
    assert detail.truncated is truncated


# --- the DoD, for real: a genuine `run_cycle` listed and read back ------------------------


class _OneShotAdapter:
    def __init__(self, envelope: Envelope) -> None:
        self._envelope = envelope
        self._sent = False
        self.config = AdapterConfig(
            name="fixture",
            trigger=TriggerSpec(mode=TriggerMode.poll),
            normalize=NormalizeSpec(mode=NormalizeMode.passthrough, type="note"),
            options={"path": "unused"},
        )

    async def fetch(self):
        if not self._sent:
            self._sent = True
            yield self._envelope


class _OneReplyTransport(ChatTransport):
    def __init__(self, reply: str) -> None:
        self._reply = reply

    async def complete(self, messages, *, temperature=None, max_tokens=None) -> Completion:
        return Completion(text=self._reply)


def _reasoning_bundle(**overrides) -> Bundle:
    kwargs = dict(
        name="history-cycle-dod-agent",
        schema_version="v1",
        goal=ObjectiveSpec(objectives={"has_x": "m.count_x > 0"}),
        measures={"count_x": {"aggregation": "count", "filter": "type == 'x'", "default": 0}},
        behavior=BehaviorSpec(directive="a test bundle"),
        inference=InferenceConfig(
            provider="local", model="m", endpoint="http://127.0.0.1:8080/v1", location=Locality.local,
            structured_output=StructuredOutputMode.prompt_fallback,
        ),
        capabilities=[
            Capability(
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
        ],
    )
    kwargs.update(overrides)
    return Bundle(**kwargs)


def test_real_cycle_listed_in_order(tmp_path):
    """The DoD, end to end through the real `run_cycle`: a genuine
    off-target, reasoning cycle is both summarized by `list_cycles` (new
    records, objective status, `reasoned=True`, its one proposal's outcome)
    and fully read back by `cycle_detail`, in the order `run_cycle` itself
    wrote it."""
    bundle = _reasoning_bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    registry = Registry(bundle)
    executor = Executor(
        registry, storage, workspace_for=partial(workspace_dir, bundle, base_dir=tmp_path)
    )
    adapter = _OneShotAdapter(_envelope("note-1", type="note"))
    reply = json.dumps(
        {
            "proposals": [
                {"method": "append_note", "params": {"patron_id": "patron-1", "note": "hello"}, "rationale": "t"}
            ],
            "output": {"recommendation": "flag", "rationale": "off target"},
        }
    )
    transport = _OneReplyTransport(reply)

    try:
        result = run_cycle(
            bundle, storage, registry, executor, actor=_ACTOR,
            transport=transport, adapters=[adapter], now=_T0,
        )
        import asyncio

        result = asyncio.run(result)

        page = history.list_cycles(storage, limit=10)
        assert len(page.cycles) == 1
        [summary] = page.cycles
        cycle_id = summary.cycle_id
        assert cycle_id.startswith("cycle-")
        assert summary.new_records == 1
        assert summary.objective_status == {"has_x": "fail"}
        assert summary.reasoned is True
        [proposal] = summary.proposals
        assert proposal.method == "append_note"
        assert proposal.checkpoint_stage == "executed"
        assert proposal.outcome == "success"

        detail = history.cycle_detail(storage, cycle_id)
        assert detail is not None
        assert [s.kind for s in detail.stages] == [
            "observation", "status", "model_call", "proposal", "gate", "gate", "gate",
        ]
        assert all(s.data["cycle"] == cycle_id for s in detail.stages)
        assert result.status.objectives[0].status == "fail"
    finally:
        storage.close()


# --- ADR 0012: the in-process read runs with the server libraries genuinely absent --------

_BLOCK_FASTAPI_AND_UVICORN = textwrap.dedent(
    """\
    import sys

    class _Blocker:
        def find_spec(self, fullname, path, target=None):
            if fullname in ("fastapi", "uvicorn") or fullname.startswith(("fastapi.", "uvicorn.")):
                raise ModuleNotFoundError(
                    f"No module named {fullname!r} (blocked for this test)", name=fullname,
                )
            return None

    sys.meta_path.insert(0, _Blocker())
    """
)


def test_list_detail_no_fastapi(tmp_path):
    """ADR 0012, proven, not just imported: a subprocess with fastapi/uvicorn
    blocked at the import-system level (the one way to simulate a host that
    never installed them, `tests/test_ios_optional_imports.py`'s own
    precedent) builds a real store, runs a real cycle, and drives
    `loom.core.history.list_cycles`/`cycle_detail` against it -- never
    touching `loom.api` at all."""
    db_dir = tmp_path / "store"
    db_dir.mkdir()
    script = _BLOCK_FASTAPI_AND_UVICORN + textwrap.dedent(
        f"""\
        import asyncio
        import json
        from datetime import datetime, timezone

        from loom.contracts import (
            ApprovalMode, BehaviorSpec, Bundle, Capability, Envelope, InferenceConfig,
            Locality, ObjectiveSpec, Principal, PrincipalKind, RiskTier, StructuredOutputMode,
        )
        from loom.core import history
        from loom.core.loop import run_cycle
        from loom.inference import ChatTransport, Completion
        from loom.safety.executor import Executor
        from loom.safety.registry import Registry
        from loom.storage import SqliteStorageBackend

        T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)

        class OneShotAdapter:
            def __init__(self, envelope):
                self._envelope = envelope
                self._sent = False
                from loom.contracts import AdapterConfig, NormalizeMode, NormalizeSpec, TriggerMode, TriggerSpec
                self.config = AdapterConfig(
                    name="fixture",
                    trigger=TriggerSpec(mode=TriggerMode.poll),
                    normalize=NormalizeSpec(mode=NormalizeMode.passthrough, type="note"),
                    options={{"path": "unused"}},
                )

            async def fetch(self):
                if not self._sent:
                    self._sent = True
                    yield self._envelope

        class OneReplyTransport(ChatTransport):
            def __init__(self, reply):
                self._reply = reply

            async def complete(self, messages, *, temperature=None, max_tokens=None):
                return Completion(text=self._reply)

        bundle = Bundle(
            name="ios-history-agent",
            schema_version="v1",
            goal=ObjectiveSpec(objectives={{"has_x": "m.count_x > 0"}}),
            measures={{"count_x": {{"aggregation": "count", "filter": "type == 'x'", "default": 0}}}},
            behavior=BehaviorSpec(directive="a test bundle"),
            inference=InferenceConfig(
                provider="local", model="m", endpoint="http://127.0.0.1:8080/v1", location=Locality.local,
                structured_output=StructuredOutputMode.prompt_fallback,
            ),
        )
        storage = SqliteStorageBackend(bundle, base_dir={str(db_dir)!r})
        registry = Registry(bundle)
        executor = Executor(registry, storage)
        adapter = OneShotAdapter(Envelope(id="n1", source="src", type="note", timestamp=T0, ingested_at=T0))
        reply = json.dumps({{"proposals": [], "output": {{"recommendation": "flag", "rationale": "r"}}}})
        transport = OneReplyTransport(reply)
        actor = Principal(id="scheduler", kind=PrincipalKind.schedule, roles=[], authenticated=True)

        asyncio.run(run_cycle(
            bundle, storage, registry, executor, actor=actor,
            transport=transport, adapters=[adapter], now=T0,
        ))

        page = history.list_cycles(storage, limit=10)
        assert len(page.cycles) == 1, page.cycles
        [summary] = page.cycles
        assert summary.new_records == 1
        assert summary.objective_status == {{"has_x": "fail"}}
        assert summary.reasoned is True

        detail = history.cycle_detail(storage, summary.cycle_id)
        assert detail is not None
        assert [s.kind for s in detail.stages] == ["observation", "status", "model_call"], detail.stages
        storage.close()
        """
    )
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr

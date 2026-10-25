"""Proofs for the record models of tests/proofs_records.py that no other test pins: the output
field types and the spellings they replaced, the memory counts and budget, the store path and
engine, and the export columns, stages and outcomes, read back through the real ledger."""

from __future__ import annotations

import enum
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from loom.audit import AuditEntry, CheckpointStage, LedgerOutcome
from loom.config import load_bundle
from loom.contracts import bundle as bundle_module
from loom.contracts import (
    ActionProposal,
    ApprovalMode,
    AuditConfig,
    Capability,
    ChildRef,
    EntityMemory,
    Envelope,
    ExportColumn,
    ExportProjection,
    ExportRow,
    ExportWhere,
    OnConflict,
    OutputField,
    OutputSchema,
    RetrievalMemory,
    RiskTier,
    RollingWindowMemory,
    StorageBackend,
    StorageConfig,
    SummaryBufferMemory,
    TieredMemory,
)
from loom.export import export_projection
from loom.inference import ChatTransport, Completion, EmissionInvalid, Message, Role, parse_emission, request_emission
from loom.inference.schema import output_json_schema
from loom.memory.policies import assemble
from loom.safety.executor import Executor
from loom.safety.gate import GateDecision
from loom.safety.registry import Registry
from loom.storage import SqliteStorageBackend
from loom.util.time import to_utc_iso

from .proofs_records import PROOFS
from .support import make_bundle

_T0 = datetime(2026, 10, 1, 12, 0, 0, tzinfo=timezone.utc)
_BUNDLES = Path(__file__).resolve().parent / "bundles"

# --- output field types -------------------------------------------------------------------

_OLD_NAMES = {"str": "string", "int": "integer", "float": "number", "bool": "boolean", "list": "array"}

# (type, the rest of the field, a value it takes, values it refuses)
_TYPES = [
    ("string", {}, "x", [3, None]),
    ("integer", {}, 3, ["3", 1.5, True]),
    ("number", {}, 1.5, ["1.5", False]),
    ("boolean", {}, True, ["true", 1]),
    ("date", {}, "2026-10-21", ["2026-10-21T10:00:00", "21/10/2026"]),
    ("enum", {"values": ["a", "b"]}, "a", ["c", 1]),
    ("array", {"item_type": "string"}, ["a", "b"], ["a", [1], [["a"]]]),
    ("array", {"item_type": "integer"}, [1, 2], [["a"], [1.5]]),
    ("array", {"item_type": "date"}, ["2026-10-21"], [["tomorrow"]]),
]


def _reply(value) -> str:
    return json.dumps({"proposals": [], "output": {"recommendation": "r", "rationale": "r", "f": value}})


@pytest.mark.parametrize(("type_", "rest", "good", "bad"), _TYPES, ids=[f"{t[0]}-{i}" for i, t in enumerate(_TYPES)])
def test_output_type_validates_its_values(type_, rest, good, bad):
    schema = OutputSchema.model_validate(
        {"fields": {"f": {"type": type_, "description": "d", "required": True, **rest}}}
    )
    assert parse_emission(_reply(good), schema).output["f"] == good
    for value in bad:
        with pytest.raises(ValueError, match="f"):
            parse_emission(_reply(value), schema)


@pytest.mark.parametrize("where", ["type", "item_type"])
@pytest.mark.parametrize("old", _OLD_NAMES)
def test_old_type_names_are_refused(old, where):
    field = {"type": "array", "item_type": "string", "description": "d", where: old}
    with pytest.raises(ValidationError) as refused:
        OutputField.model_validate(field)
    assert f"{where} {old!r} is spelled {_OLD_NAMES[old]!r}" in str(refused.value)


def test_new_type_names_load_from_a_file():
    schema = OutputSchema.model_validate(yaml.safe_load("""
fields:
  names: {type: array, item_type: string, description: d}
  count: {type: integer, description: d}
  ratio: {type: number, description: d}
  done: {type: boolean, description: d}
"""))
    assert [f.type.value for f in schema.fields.values()] == ["array", "integer", "number", "boolean"]


@pytest.mark.parametrize("item", ["array", "enum"])
def test_array_of_arrays_is_refused(item):
    with pytest.raises(ValidationError, match=f"'array' of '{item}' is not supported"):
        OutputField(type="array", item_type=item, description="d")


def test_output_field_description_is_sent():
    schema = OutputSchema.model_validate({"fields": {"f": {"type": "string", "description": "say it plain"}}})
    assert output_json_schema(schema)["properties"]["f"]["description"] == "say it plain"


def test_output_field_required_semantics():
    schema = OutputSchema.model_validate(
        {"fields": {"must": {"type": "string", "description": "d", "required": True},
                    "may": {"type": "string", "description": "d"}}}
    )
    ok = {"proposals": [], "output": {"recommendation": "r", "rationale": "r", "must": "x"}}
    assert parse_emission(json.dumps(ok), schema).output["must"] == "x"
    missing = {"proposals": [], "output": {"recommendation": "r", "rationale": "r", "may": "x"}}
    with pytest.raises(ValueError, match="must"):
        parse_emission(json.dumps(missing), schema)
    ok["output"]["may"] = None  # present, so it has to be a string
    with pytest.raises(ValueError, match="may"):
        parse_emission(json.dumps(ok), schema)


class _AlwaysInvalid(ChatTransport):
    def __init__(self) -> None:
        self.calls: list[list[Message]] = []

    async def complete(self, messages, *, temperature=None, max_tokens=None) -> Completion:
        self.calls.append(list(messages))
        return Completion(text=json.dumps({"proposals": [], "output": {}}))


@pytest.mark.parametrize("retries", [0, 1, 3])
async def test_max_retries_bounds_the_asks(retries):
    transport = _AlwaysInvalid()
    with pytest.raises(EmissionInvalid) as exc:
        await request_emission(transport, [Message(role=Role.user, content="hi")], OutputSchema(max_retries=retries))
    assert exc.value.attempts == len(transport.calls) == 1 + retries


def test_example_bundles_spell_types_anew():
    seen: set[str] = set()
    for path in sorted(_BUNDLES.glob("bundle.*.yaml")):
        declared = (yaml.safe_load(path.read_text()) or {}).get("output_schema")
        if declared is None:
            continue
        schema = OutputSchema.model_validate(declared)
        seen |= {f.type.value for f in schema.fields.values()}
        seen |= {f.item_type.value for f in schema.fields.values() if f.item_type is not None}
    assert {"string", "array", "enum"} <= seen
    assert not seen & set(_OLD_NAMES)


# --- memory counts and budget -------------------------------------------------------------


def _memory(policy, **knobs):
    return policy(**knobs) if policy is TieredMemory else policy(policy="rolling_window", **knobs)


def _observed(tmp_path: Path, memory) -> tuple[SqliteStorageBackend, object]:
    bundle = make_bundle("records-memory", memory=memory)
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    for n in range(4):
        at = _T0 + timedelta(minutes=n)
        storage.write_envelope(
            Envelope(id=f"o{n}", source="s", type="t", timestamp=at, ingested_at=at, fields={"n": n}),
            OnConflict.update,
        )
    return storage, bundle


_COUNTED = [(TieredMemory, "hot"), (RollingWindowMemory, "window")]


@pytest.mark.parametrize(("policy", "knob"), _COUNTED)
def test_memory_count_picks_the_newest(tmp_path, policy, knob):
    storage, bundle = _observed(tmp_path, _memory(policy, **{knob: 2}))
    lines = assemble(bundle, storage)
    assert len(lines) == 2 and "'n': 3" in lines[0] and "'n': 2" in lines[1]
    storage.close()


@pytest.mark.parametrize(("policy", "knob"), _COUNTED)
def test_memory_count_of_zero_shows_none(tmp_path, policy, knob):
    storage, bundle = _observed(tmp_path, _memory(policy, **{knob: 0}))
    assert assemble(bundle, storage) is None
    storage.close()


@pytest.mark.parametrize("policy", [TieredMemory, RollingWindowMemory])
def test_token_budget_cuts_the_memory_block(tmp_path, policy):
    storage, bundle = _observed(tmp_path, _memory(policy))
    one_line = max(1, len(assemble(bundle, storage)[0]) // 4)  # the estimate is characters / 4
    for budget, shown in ((one_line, 1), (0, None)):
        cut = make_bundle("records-memory", memory=_memory(policy, token_budget=budget))
        lines = assemble(cut, storage)
        assert (len(lines) if lines else None) == shown
    storage.close()


_NEGATIVE = {
    "hot": lambda: TieredMemory(hot=-1),
    "window": lambda: RollingWindowMemory(policy="rolling_window", window=-1),
    "tiered-budget": lambda: TieredMemory(token_budget=-1),
    "rolling-budget": lambda: RollingWindowMemory(policy="rolling_window", token_budget=-1),
    "summary-budget": lambda: SummaryBufferMemory(policy="summary_buffer", token_budget=-1),
    "retrieval-budget": lambda: RetrievalMemory(policy="retrieval", token_budget=-1),
    "entity-budget": lambda: EntityMemory(policy="entity", entity_key="k", token_budget=-1),
}


@pytest.mark.parametrize("make", _NEGATIVE.values(), ids=list(_NEGATIVE))
def test_negative_memory_numbers_are_refused(make):
    with pytest.raises(ValidationError, match="greater than or equal to 0"):
        make()


# --- the store: its engine and its path ---------------------------------------------------


def test_only_sqlite_backend_loads(tmp_path):
    assert [b.value for b in StorageBackend] == ["sqlite"]
    assert StorageConfig().backend is StorageBackend.sqlite
    with pytest.raises(ValidationError, match="backend"):
        StorageConfig(backend="postgres")
    SqliteStorageBackend(make_bundle("records-engine"), base_dir=tmp_path).close()
    assert (tmp_path / "records-engine.sqlite3").is_file()


def test_options_path_places_the_store(tmp_path):
    target = tmp_path / "chosen" / "mine.sqlite3"
    target.parent.mkdir()
    bundle = make_bundle("records-path", storage=StorageConfig(options={"path": str(target)}))
    SqliteStorageBackend(bundle, base_dir=tmp_path / "data").close()
    assert target.is_file() and not (tmp_path / "data").exists()
    with pytest.raises(ValidationError, match=r"storage\.options \['journal_mode'\]"):
        make_bundle("records-path", storage=StorageConfig(options={"journal_mode": "wal"}))


# --- export: columns, stages, outcomes, and the fleet example ------------------------------


def _all_columns() -> AuditEntry:
    return AuditEntry(
        proposal_id="p-1", timestamp=_T0, checkpoint_stage=CheckpointStage.inferred,
        context_ref="ctx-1", model_output={"m": 1}, validation_result={"v": 1},
        outcome=LedgerOutcome.success, token_usage={"t": 1},
        gen_ai_request_model="asked", gen_ai_response_model="answered",
        gen_ai_usage_input_tokens=7, gen_ai_usage_output_tokens=9,
    )


_STORED = {
    ExportColumn.timestamp: to_utc_iso(_T0),
    ExportColumn.proposal_id: "p-1",
    ExportColumn.checkpoint_stage: "inferred",
    ExportColumn.context_ref: "ctx-1",
    ExportColumn.model_output: {"m": 1},
    ExportColumn.validation_result: {"v": 1},
    ExportColumn.outcome: "success",
    ExportColumn.token_usage: {"t": 1},
    ExportColumn.gen_ai_request_model: "asked",
    ExportColumn.gen_ai_response_model: "answered",
    ExportColumn.gen_ai_usage_input_tokens: 7,
    ExportColumn.gen_ai_usage_output_tokens: 9,
}


@pytest.mark.parametrize("column", list(ExportColumn), ids=lambda c: c.name)
def test_every_export_column_is_read(tmp_path, column):
    projection = ExportProjection(row=ExportRow(prompt=column, completion=column, meta=[column]))
    bundle = make_bundle("records-export", export={"p": projection})
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    storage.write_audit(_all_columns())
    storage.close()
    [row] = export_projection(bundle, "p", base_dir=tmp_path)
    value = _STORED[column]
    assert row["meta"][column.value] == value  # typed
    assert row["prompt"] == row["completion"] == (json.dumps(value) if isinstance(value, dict) else value)  # stored text


def test_prompt_and_completion_stay_apart(tmp_path):
    forward = ExportProjection(row=ExportRow(prompt=ExportColumn.context_ref, completion=ExportColumn.outcome))
    backward = ExportProjection(row=ExportRow(prompt=ExportColumn.outcome, completion=ExportColumn.context_ref))
    bundle = make_bundle("records-apart", export={"forward": forward, "backward": backward})
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    storage.write_audit(_all_columns())
    storage.close()
    [row] = export_projection(bundle, "forward", base_dir=tmp_path)
    assert (row["prompt"], row["completion"]) == ("ctx-1", "success")
    [row] = export_projection(bundle, "backward", base_dir=tmp_path)
    assert (row["prompt"], row["completion"]) == ("success", "ctx-1")


def test_every_stage_and_outcome_filters(tmp_path):
    projections = {
        **{f"s-{s.value}": ExportProjection(
            where=ExportWhere(checkpoint_stage=[s]),
            row=ExportRow(prompt=ExportColumn.proposal_id, completion=ExportColumn.checkpoint_stage),
        ) for s in CheckpointStage},
        **{f"o-{o.value}": ExportProjection(
            where=ExportWhere(outcome=[o]),
            row=ExportRow(prompt=ExportColumn.proposal_id, completion=ExportColumn.outcome),
        ) for o in LedgerOutcome},
    }
    bundle = make_bundle("records-filter", export=projections)
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    for s in CheckpointStage:
        storage.write_audit(AuditEntry(proposal_id=f"s-{s.value}", timestamp=_T0, checkpoint_stage=s))
    for o in LedgerOutcome:
        storage.write_audit(
            AuditEntry(proposal_id=f"o-{o.value}", timestamp=_T0, checkpoint_stage=CheckpointStage.failed, outcome=o)
        )
    storage.close()
    for s in CheckpointStage:
        rows = list(export_projection(bundle, f"s-{s.value}", base_dir=tmp_path))
        assert {r["completion"] for r in rows} == {s.value} and f"s-{s.value}" in {r["prompt"] for r in rows}
    for o in LedgerOutcome:
        rows = list(export_projection(bundle, f"o-{o.value}", base_dir=tmp_path))
        assert [(r["prompt"], r["completion"]) for r in rows] == [(f"o-{o.value}", o.value)]


async def test_fleet_export_has_the_proposal(tmp_path):
    fleet = load_bundle(_BUNDLES / "bundle.fleet.yaml")
    echo = Capability(
        method="echo", risk=RiskTier.mutating, approval=ApprovalMode.auto,
        params_schema={"type": "object", "properties": {"msg": {"type": "string"}}},
        handler="tests.support:echo_handler",
    )
    bundle = make_bundle("records-fleet", capabilities=[echo], export=fleet.export, audit=AuditConfig())
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    executor = Executor(Registry(bundle), storage, audit=bundle.audit)
    await executor.run(
        ActionProposal(method="echo", params={"msg": "hi"}, rationale="r"), "p-1",
        GateDecision(mode=ApprovalMode.auto), context_ref="cycle-1", cycle_id="cycle-1",
    )
    storage.close()
    [row] = export_projection(bundle, "restart_decisions", base_dir=tmp_path)
    assert row["prompt"] == "cycle-1"  # the id of the cycle, not text
    assert json.loads(row["completion"])["method"] == "echo"  # the proposal itself
    assert row["meta"]["proposal_id"] == "p-1"


# --- children ------------------------------------------------------------------------------


def test_child_kind_has_one_value():
    assert ChildRef(bundle="child.yaml").kind == "bundle"
    with pytest.raises(ValidationError, match="kind"):
        ChildRef(bundle="child.yaml", kind="remote")


# --- descriptions ---------------------------------------------------------------------------


def test_record_models_are_described():
    models = {name.split(".")[0] for name in PROOFS}
    bare = []
    for name in sorted(models):
        model = getattr(bundle_module, name, None) or {"CheckpointStage": CheckpointStage, "LedgerOutcome": LedgerOutcome}[name]
        if not (model.__doc__ or "").strip():
            bare.append(name)
        if not issubclass(model, enum.Enum):
            bare += [f"{name}.{field}" for field, info in model.model_fields.items() if not (info.description or "").strip()]
    assert not bare

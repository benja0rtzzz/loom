"""End-to-end composition: `Registry.validate()` -> `evaluate_gate()` ->
`Executor.run()`, chained with a real `GateDecision` — every
`test_executor.py` case hand-builds a `GateDecision` inline; nothing chains
the three safety stages together against a real `Capability`.

Also proves the DoD literally: `loom_example.actions:append_note` (declared
by `tests/bundles/bundle.reference.yaml`) is genuinely importable and, run
through the full pipeline, a valid proposal actually writes its note, into the
workspace Loom makes for the capability and nowhere else (ADR 0008 §1); an
unregistered method and an invalid-params proposal are both rejected with a
structured error, never reaching the gate or the handler.

Regression: an unguarded `patron_id` let a path-traversal value escape the notes
folder. Guarded at both layers — the bundle's `params_schema` pattern (validation
boundary) and the handler's own `_safe_component` (defense in depth) — each covered below.
"""

from __future__ import annotations

import json

import pytest

from loom.audit import CheckpointStage
from loom.config import load_config
from loom.contracts import (
    ActionProposal,
    ApprovalMode,
    Bundle,
    Capability,
    Principal,
    PrincipalKind,
    RiskTier,
)
from loom.safety.executor import Executor
from loom.safety.gate import evaluate_gate
from loom.safety.registry import Registry
from loom.storage import workspace_dir

from loom_example.actions import append_note

from .support import make_bundle, wire
from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_BUNDLE_YAML = "tests/bundles/bundle.reference.yaml"

_ACTOR = Principal(id="tester", kind=PrincipalKind.human, roles=[], authenticated=True)


def _real_append_note_capability() -> Capability:
    """The `append_note` `Capability` exactly as declared in the real
    bundle, except `approval: auto` (routine decision, journaled: the real
    bundle declares `human`, but a human-approval activation loop is the core
    loop's job — explicitly out of this issue's scope — and the human/deny
    paths are already covered end-to-end by `test_executor.py`. `auto` is what
    demonstrates this handler actually running through the full chain)."""
    data = load_config(_BUNDLE_YAML)
    (raw,) = [c for c in data["capabilities"] if c["method"] == "append_note"]
    cap = Capability(**raw)
    return cap.model_copy(update={"approval": ApprovalMode.auto})


def _bundle(capabilities: list[Capability]) -> Bundle:
    return make_bundle("action-pipeline-test", capabilities=capabilities)


def _pipeline(tmp_path, capabilities: list[Capability]):
    storage, registry, executor = wire(tmp_path, _bundle(capabilities))
    return registry, executor, storage


def _notes_dir(tmp_path):
    """The folder Loom makes for `append_note`, beside the store `_pipeline` opens."""
    bundle = _bundle([_real_append_note_capability()])
    return workspace_dir(bundle, "append_note", base_dir=tmp_path)


def _notes_written(tmp_path):
    """Every note file anywhere under `tmp_path`: where a handler that wrote outside its
    workspace would leave one."""
    return sorted(tmp_path.rglob("*.jsonl"))


# --- the real bundle's handler string is genuinely importable -----------------


def test_append_note_resolves_real_bundle(tmp_path):
    cap = _real_append_note_capability()
    assert cap.handler == "loom_example.actions:append_note"
    registry = Registry(_bundle([cap]))  # Registry.__init__ resolves every handler eagerly
    assert registry.handler("append_note") is append_note
    # ... and, at build, checks that the handler accepts the `workspace=` keyword.
    assert registry.workspace_methods == {"append_note"}


def test_real_bundle_names_no_folder():
    # The bundle declares `workspace: true` and no folder param, so the model is
    # shown (and can fill) only what the note says.
    cap = _real_append_note_capability()

    assert cap.workspace is True
    assert set(cap.params_schema["properties"]) == {"patron_id", "note"}


# --- valid proposal: full chain, auto-executes, writes a real note ------------


def test_real_bundle_refuses_folder_param(tmp_path):
    registry, _executor, storage = _pipeline(tmp_path, [_real_append_note_capability()])
    proposal = ActionProposal(
        method="append_note",
        params={"patron_id": "patron-1", "note": "n", "note_dir": "/tmp"},
        rationale="r",
    )
    validation = registry.validate(proposal)
    assert not validation.ok and any("note_dir" in e for e in validation.errors)
    storage.close()


async def test_valid_proposal_writes_note(tmp_path):
    cap = _real_append_note_capability()
    registry, executor, storage = _pipeline(tmp_path, [cap])
    proposal = ActionProposal(
        method="append_note",
        params={"patron_id": "patron-1", "note": "overdue loan, book returned"},
        rationale="record the outcome",
    )

    validation = registry.validate(proposal)
    assert validation.ok, validation.errors

    decision = evaluate_gate(cap, _ACTOR, {}, proposal)
    assert decision.mode is ApprovalMode.auto  # no condition -> the capability's own approval

    result = await executor.run(proposal, "p-note", decision)

    assert result.checkpoint_stage is CheckpointStage.executed
    assert result.outcome == "success"
    assert result.result["patron_id"] == "patron-1"

    written = _notes_dir(tmp_path) / "patron-1.jsonl"
    assert _notes_written(tmp_path) == [written]  # the workspace, and nowhere else
    lines = written.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["patron_id"] == "patron-1"
    assert record["note"] == "overdue loan, book returned"

    rows = storage.query_audit(proposal_id="p-note")
    assert [r.checkpoint_stage for r in rows] == [
        CheckpointStage.proposed,
        CheckpointStage.validated,
        CheckpointStage.approved,
        CheckpointStage.executed,
    ]


# --- unregistered method: rejected with a structured error, never gated ------


async def test_unregistered_method_rejected(tmp_path):
    cap = _real_append_note_capability()
    registry, executor, storage = _pipeline(tmp_path, [cap])
    proposal = ActionProposal(method="delete_everything", params={}, rationale="r")

    validation = registry.validate(proposal)
    assert not validation.ok
    assert any("unknown capability method" in e for e in validation.errors)

    # No real Capability to gate against — an unregistered method never reaches
    # evaluate_gate() in a real caller; Executor.run() still needs *a* decision
    # argument, so a deny stand-in proves it's never consulted either.
    from loom.safety.gate import GateDecision

    result = await executor.run(proposal, "p-bad-method", GateDecision(mode=ApprovalMode.deny))

    assert result.checkpoint_stage is CheckpointStage.failed
    assert result.outcome == "invalid"
    assert any("unknown capability method" in e for e in result.errors)

    rows = storage.query_audit(proposal_id="p-bad-method")
    assert [r.checkpoint_stage for r in rows] == [
        CheckpointStage.proposed,
        CheckpointStage.failed,
    ]


# --- invalid params: rejected with a structured error, never gated -----------


async def test_invalid_params_rejected(tmp_path):
    cap = _real_append_note_capability()
    registry, executor, storage = _pipeline(tmp_path, [cap])
    # missing the required "note" -> fails params_schema, never invokes the handler
    proposal = ActionProposal(
        method="append_note", params={"patron_id": "patron-2"}, rationale="r"
    )

    validation = registry.validate(proposal)
    assert not validation.ok
    assert any("note" in e for e in validation.errors)

    decision = evaluate_gate(cap, _ACTOR, {}, proposal)
    result = await executor.run(proposal, "p-bad-params", decision)

    assert result.checkpoint_stage is CheckpointStage.failed
    assert result.outcome == "invalid"
    assert any("note" in e for e in result.errors)
    assert _notes_written(tmp_path) == []

    rows = storage.query_audit(proposal_id="p-bad-params")
    assert [r.checkpoint_stage for r in rows] == [
        CheckpointStage.proposed,
        CheckpointStage.failed,
    ]


# --- path traversal: rejected at both layers -----------------------------------


async def test_traversal_id_rejected_at_validate(tmp_path):
    cap = _real_append_note_capability()
    registry, executor, storage = _pipeline(tmp_path, [cap])
    proposal = ActionProposal(
        method="append_note",
        params={"patron_id": "../../escaped", "note": "should never land"},
        rationale="r",
    )

    # The validation boundary: the bundle's params_schema pattern, not the
    # handler's own guard -- registry.validate() never calls the handler.
    validation = registry.validate(proposal)
    assert not validation.ok
    assert any("patron_id" in e for e in validation.errors)

    decision = evaluate_gate(cap, _ACTOR, {}, proposal)
    result = await executor.run(proposal, "p-traversal", decision)

    assert result.checkpoint_stage is CheckpointStage.failed
    assert result.outcome == "invalid"
    assert any("patron_id" in e for e in result.errors)

    # Nothing written anywhere -- the handler never ran, so Loom never even made the
    # workspace; and no note landed at the escaped target two levels up from it.
    assert not _notes_dir(tmp_path).exists()
    assert _notes_written(tmp_path) == []
    assert not (_notes_dir(tmp_path).parent.parent / "escaped.jsonl").exists()

    rows = storage.query_audit(proposal_id="p-traversal")
    assert [r.checkpoint_stage for r in rows] == [
        CheckpointStage.proposed,
        CheckpointStage.failed,
    ]


def test_handler_traversal_id_raises(tmp_path):
    # Bypasses Registry.validate() entirely -- proves the handler's own
    # _safe_component guard holds even for a caller that skips the schema
    # boundary (defense in depth, not the primary control).
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    with pytest.raises(ValueError, match="patron_id"):
        append_note(patron_id="../../escaped", note="should never land", workspace=workspace)

    # No side effect at all -- the guard raises before anything is written, inside the
    # workspace or at the escaped target.
    assert list(workspace.iterdir()) == []
    assert _notes_written(tmp_path) == []


# --- the workspace is the only place the handler writes -------------------


def test_handler_writes_only_in_workspace(tmp_path, monkeypatch):
    # The cwd and HOME are where a handler that forgot its workspace would land (a
    # relative path, a home-directory default): both stay empty.
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cwd, home = tmp_path / "cwd", tmp_path / "home"
    cwd.mkdir()
    home.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("HOME", str(home))

    result = append_note(patron_id="patron-1", note="hello", workspace=workspace)

    assert result["path"] == str(workspace / "patron-1.jsonl")
    assert _notes_written(tmp_path) == [workspace / "patron-1.jsonl"]
    assert list(cwd.iterdir()) == []
    assert list(home.iterdir()) == []


def test_handler_ignores_env_folder(tmp_path, monkeypatch):
    # `LOOM_EXAMPLE_NOTE_DIR` named the folder before workspaces; an env var is per-process, so
    # the cycle process and the API (release) process could disagree. It is ignored now.
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    from_env = tmp_path / "from-env"
    monkeypatch.setenv("LOOM_EXAMPLE_NOTE_DIR", str(from_env))

    append_note(patron_id="patron-1", note="hello", workspace=workspace)

    assert not from_env.exists()
    assert _notes_written(tmp_path) == [workspace / "patron-1.jsonl"]


async def test_folder_never_reaches_handler(tmp_path):
    # The model has no folder to fill; a `note_dir` param it invents (this schema is
    # permissive, as any that forgot `additionalProperties: false`) is not a keyword the
    # handler takes, so the call fails loudly and nothing is written where it points.
    cap = _real_append_note_capability()
    permissive = {**cap.params_schema, "additionalProperties": True}
    cap = cap.model_copy(update={"params_schema": permissive})
    registry, executor, _storage = _pipeline(tmp_path, [cap])
    chosen = tmp_path / "chosen"
    proposal = ActionProposal(
        method="append_note",
        params={"patron_id": "patron-1", "note": "x", "note_dir": str(chosen)},
        rationale="r",
    )
    assert registry.validate(proposal).ok

    result = await executor.run(proposal, "p-folder", evaluate_gate(cap, _ACTOR, {}, proposal))

    assert result.checkpoint_stage is CheckpointStage.failed
    assert result.outcome == "handler_error"
    assert any("TypeError" in e and "note_dir" in e for e in result.errors)
    assert not chosen.exists()
    assert _notes_written(tmp_path) == []

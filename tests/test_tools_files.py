"""`loom.tools.files` — the demo's `draft_overspend_alert`
capability needs a real, importable `handler` so it reaches `validated`
instead of failing `Registry.validate()` before the human gate is ever
consulted. Covers the DoD: `handler:
"loom.tools.files:write_text_file"` resolves through `Registry` for real; a
proposal whose `filename` would escape the workspace is refused with a named
error (`PathEscapesDirectory`) — the load-bearing guard test, per the issue's
own Watch; a well-formed proposal writes exactly one file inside the
workspace Loom made for the capability (`workspace: true`, ADR 0008 §1), routed end
to end through `Executor.run()`; and the handler takes no folder from params
or anywhere else.
"""

from __future__ import annotations


import pytest

from loom.audit import CheckpointStage
from loom.contracts import (
    ActionProposal,
    ApprovalMode,
    Bundle,
    Capability,
    RiskTier,
)
from loom.safety import CapabilityRegistrationError
from loom.safety.executor import Executor
from loom.safety.gate import GateDecision
from loom.safety.registry import Registry
from loom.storage import workspace_dir
from loom.tools.files import FileAlreadyExists, PathEscapesDirectory, write_text_file

from .support import make_bundle, wire
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)


# --- unit tests: the function itself, no bundle/registry involved --------------


def test_writes_one_file_in_workspace(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    result = write_text_file(filename="alert.txt", content="over budget", workspace=workspace)

    assert sorted(tmp_path.rglob("*")) == [workspace, workspace / "alert.txt"]
    assert (workspace / "alert.txt").read_text() == "over budget"
    assert result == {
        "path": str(workspace / "alert.txt"),
        "bytes_written": len(b"over budget"),
    }


def test_writes_nowhere_but_the_workspace(tmp_path, monkeypatch):
    # The cwd and HOME are the places a handler that forgot its workspace would land
    # (a relative path, a home-directory default): both stay empty.
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cwd, home = tmp_path / "cwd", tmp_path / "home"
    cwd.mkdir()
    home.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("HOME", str(home))

    write_text_file(filename="a.txt", content="x", workspace=workspace)

    assert list(cwd.iterdir()) == []
    assert list(home.iterdir()) == []
    assert [p.name for p in workspace.iterdir()] == ["a.txt"]


def test_takes_no_directory_from_its_caller(tmp_path):
    # `directory` was the model's own folder, trusted to arrive const-pinned. It is
    # gone: a caller that still passes one gets a `TypeError`, and no file lands there.
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    chosen = tmp_path / "chosen"

    with pytest.raises(TypeError, match="directory"):
        write_text_file(  # type: ignore[call-arg]
            directory=str(chosen), filename="a.txt", content="x", workspace=workspace
        )

    assert not chosen.exists()
    assert list(workspace.iterdir()) == []


def test_refuses_overwrite_existing(tmp_path):
    write_text_file(filename="a.txt", content="first", workspace=tmp_path)

    with pytest.raises(FileAlreadyExists):
        write_text_file(filename="a.txt", content="second", workspace=tmp_path)

    assert (tmp_path / "a.txt").read_text() == "first"  # untouched


@pytest.mark.parametrize(
    "filename",
    [
        "../escape.txt",
        "..",
        ".",
        "",
        "sub/escape.txt",
        "sub\\escape.txt",
        "/etc/passwd",
    ],
)
def test_traversal_malformed_names_refused(tmp_path, filename):
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    with pytest.raises(PathEscapesDirectory):
        write_text_file(filename=filename, content="x", workspace=workspace)

    # The guard fires before any filesystem access: nothing lands in the workspace, and
    # nothing beside it.
    assert list(workspace.iterdir()) == []
    assert not (tmp_path / "escape.txt").exists()


# --- end-to-end: resolves through Registry, runs through Executor --------------


def _bundle(capabilities: list[Capability], **overrides) -> Bundle:
    return make_bundle("files-tool-test", capabilities=capabilities, **overrides)


def _alert_capability(**over) -> Capability:
    fields = dict(
        method="draft_overspend_alert",
        risk=RiskTier.mutating,
        approval=ApprovalMode.auto,
        params_schema={
            "type": "object",
            "properties": {"filename": {"type": "string"}, "content": {"type": "string"}},
            "required": ["filename", "content"],
            "additionalProperties": False,
        },
        handler="loom.tools.files:write_text_file",
        workspace=True,
    )
    fields.update(over)
    return Capability(**fields)


def _rig(tmp_path, capability: Capability):
    """Registry + executor wired the way production wires them, over a store whose folder
    is `tmp_path / "storage"`; the third value is the folder Loom makes for the handler."""
    bundle = _bundle([capability])
    _storage, registry, executor = wire(tmp_path / "storage", bundle)
    workspace = workspace_dir(bundle, capability.method, base_dir=tmp_path / "storage")
    return registry, executor, workspace


def _files_outside_the_store(tmp_path):
    """Every file under `tmp_path` except the SQLite store's own."""
    return sorted(p for p in tmp_path.rglob("*") if p.is_file() and "sqlite3" not in p.name)


def test_handler_no_workspace_flag_refused():
    # `write_text_file` requires `workspace=`: bound by a capability that does not
    # declare `workspace: true`, Loom would never pass it, so a human would approve a
    # proposal whose handler then dies with a TypeError. Refused at build instead.
    bundle = _bundle([_alert_capability(workspace=False)])

    with pytest.raises(
        CapabilityRegistrationError,
        match=r"draft_overspend_alert.*write_text_file.*requires `workspace`.*declare `workspace: true`",
    ):
        Registry(bundle)

    Registry(_bundle([_alert_capability()]))  # declared: the same handler builds


def test_handler_resolves_via_registry(tmp_path):
    registry, _executor, _workspace = _rig(tmp_path, _alert_capability())

    # `Registry` also checks, at build, that the handler accepts `workspace=`.
    assert registry.handler("draft_overspend_alert") is write_text_file
    assert registry.workspace_methods == {"draft_overspend_alert"}
    proposal = ActionProposal(
        method="draft_overspend_alert",
        params={"filename": "alert.txt", "content": "over budget"},
        rationale="r",
    )
    validation = registry.validate(proposal)
    assert validation.ok, validation.errors


async def test_proposal_writes_file_via_executor(tmp_path):
    _registry, executor, workspace = _rig(tmp_path, _alert_capability())
    assert not workspace.exists()  # Loom makes it right before the handler runs
    proposal = ActionProposal(
        method="draft_overspend_alert",
        params={"filename": "alert.txt", "content": "over budget"},
        rationale="r",
    )
    decision = GateDecision(mode=ApprovalMode.auto)

    result = await executor.run(proposal, "p-1", decision)

    assert result.checkpoint_stage is CheckpointStage.executed
    assert result.outcome == "success"
    assert list(workspace.iterdir()) == [workspace / "alert.txt"]
    assert _files_outside_the_store(tmp_path) == [workspace / "alert.txt"]


async def test_escaping_proposal_handler_error(tmp_path):
    _registry, executor, workspace = _rig(tmp_path, _alert_capability())
    proposal = ActionProposal(
        method="draft_overspend_alert",
        params={"filename": "../escape.txt", "content": "x"},
        rationale="r",
    )
    decision = GateDecision(mode=ApprovalMode.auto)

    result = await executor.run(proposal, "p-2", decision)

    assert result.checkpoint_stage is CheckpointStage.failed
    assert result.outcome == "handler_error"
    assert any("PathEscapesDirectory" in e for e in result.errors)
    assert _files_outside_the_store(tmp_path) == []
    assert list(workspace.iterdir()) == []


async def test_proposed_dir_never_picks_folder(tmp_path):
    # A bundle that forgot to pin `directory` with a `const` let the model choose
    # any folder. This schema forgets: validation lets a `directory` param through, as any
    # permissive schema would, and the handler still takes none, so it fails loudly and
    # nothing lands in the folder the model named.
    permissive = {
        "type": "object",
        "properties": {"filename": {"type": "string"}, "content": {"type": "string"}},
        "required": ["filename", "content"],
    }
    registry, executor, workspace = _rig(tmp_path, _alert_capability(params_schema=permissive))
    chosen = tmp_path / "chosen"
    proposal = ActionProposal(
        method="draft_overspend_alert",
        params={"directory": str(chosen), "filename": "alert.txt", "content": "x"},
        rationale="r",
    )
    assert registry.validate(proposal).ok

    result = await executor.run(proposal, "p-3", GateDecision(mode=ApprovalMode.auto))

    assert result.checkpoint_stage is CheckpointStage.failed
    assert result.outcome == "handler_error"
    assert any("TypeError" in e and "directory" in e for e in result.errors)
    assert not chosen.exists()
    assert _files_outside_the_store(tmp_path) == []

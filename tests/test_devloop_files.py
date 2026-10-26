"""A native worker's file tools (`loom_devloop.native.files`): the reference MCP file server's own, held to the worktree.

The shipped bundle (`tests/bundles/bundle.native-coder.yaml`) is built into a real `Registry` and each call goes through validate, approve and
execute against the real file server under Bun (skipped, with its reason, where `bun` or the server's program is not on PATH), the ledger read
back; each of the six tools is called there, which is the proof that the server offers it. Loom's own wall, `confine`, is the table of paths below, cheap and without a server; a server that hangs, dies, garbles or
is absent is the stdlib fixture `mcp_fixture_server.py` behind the same `Confined`. What the bridge does with them is `tests/test_tools_mcp.py`'s.
"""

from __future__ import annotations

import asyncio
import copy
import itertools
import json
import os
import shutil
import sys
import time
from functools import partial
from pathlib import Path

import pytest

from loom.audit import CheckpointStage
from loom.config import load_bundle
from loom.contracts import ActionProposal, ApprovalMode, Capability, Principal, PrincipalKind, RiskTier
from loom.safety.executor import Executor
from loom.safety.gate import evaluate_gate
from loom.safety.registry import Registry
from loom.storage import SqliteStorageBackend
from loom.tools.mcp import McpServer, McpServerDied, McpServerNotFound, McpTimeout, McpToolError, McpToolNotOffered
from loom_devloop import native
from loom_devloop.native import Confined, PathRefused, confine, reference_command
from loom_devloop.proc import DevloopError

from .support import make_bundle
from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

NATIVE = Path(__file__).resolve().parent / "bundles" / "bundle.native-coder.yaml"
FIXTURE = str(Path(__file__).with_name("mcp_fixture_server.py"))
ACTOR = Principal(id="tester", kind=PrincipalKind.human, roles=[], authenticated=True)
IDS = itertools.count()
BUN, SERVER = shutil.which("bun"), shutil.which(native.SERVER)
needs_server = pytest.mark.skipif(
    BUN is None or SERVER is None,
    reason="bun and mcp-server-filesystem are not both on PATH: the reference file server runs under Bun, never Node, on this Mac",
)

pytestmark = pytest.mark.filterwarnings("ignore::loom.contracts.UnusedMeasureWarning")  # (the bundle's `task` is read in the prompt)


def fixture_command() -> tuple[str, ...]:
    return (sys.executable, "-I", "-S", FIXTURE, "normal", "{workspace}")


FIX = Confined(fixture_command)
SLOW = Confined(fixture_command, timeout=1.0)


@pytest.fixture
def wt(tmp_path):
    """A worktree with a source file, a git folder and, beside it, a file the worker must never reach."""
    root = tmp_path / "wt"
    (root / "src" / "skip").mkdir(parents=True)
    (root / "src" / "demo.py").write_text("VALUE = 1\n")
    (root / "src" / "skip" / "gen.py").write_text("GEN = 1\n")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[core]\n")
    (tmp_path / "outside.txt").write_text("secret\n")
    return root


@pytest.fixture
def links(tmp_path, wt):
    """Symlinks of a worktree: out to a folder, out to a file that does not exist, in to folders, to git's folder; and one to the worktree."""
    (tmp_path / "away").mkdir()
    (tmp_path / "away" / "key.txt").write_text("key\n")
    (wt / "out").symlink_to(tmp_path / "away")
    (wt / "dangling").symlink_to(tmp_path / "not-yet.txt")
    (wt / "in").symlink_to(wt / "src")
    (wt / "deep").symlink_to(wt / "src" / "skip")
    (wt / "gitlink").symlink_to(wt / ".git")
    (tmp_path / "alias").symlink_to(wt)
    return tmp_path


# --- Loom's wall: a path that leaves the worktree is refused before any server is called -------------------------------------------------

OUTSIDE = [
    ("path", "../outside.txt", "outside the worktree"),
    ("path", "src/../../outside.txt", "outside the worktree"),
    ("path", "/etc/hosts", "outside the worktree"),
    ("path", "out/key.txt", "outside the worktree"),  # a symlink out
    ("path", "dangling", "outside the worktree"),  # a symlink out to a file a write would create
    ("path", "in/../../outside.txt", "outside the worktree"),
    ("path", "deep/../../outside.txt", "outside the worktree"),  # the `..` goes first, as the server's does: the link is two folders deep, the path leaves from the top
    ("source", "../outside.txt", "outside the worktree"),
    ("destination", "out/moved.txt", "outside the worktree"),
    ("paths", ["src/demo.py", "../outside.txt"], "outside the worktree"),  # one of a list is enough
    ("paths", "../outside.txt", "outside the worktree"),  # a text where a list belongs is one path, held to the same wall
    ("path", "~", "starts with ~"),
    ("path", "~/notes.txt", "starts with ~"),
    ("path", ".git/config", "git's own folder"),
    ("path", ".GIT/config", "git's own folder"),  # a volume that folds case reaches it so
    ("path", "src/../.git", "git's own folder"),
    ("path", "gitlink/config", "git's own folder"),  # a symlink to it
    ("path", ".git", "git's own folder"),  # a linked worktree's .git is a file that says where its git folder is
    ("path", "", "not a path"),
    ("path", 7, "not a path"),
    ("path", "src/de\0mo.py", "not a path"),
]


@pytest.mark.parametrize("name, value, why", OUTSIDE, ids=[f"{n}-{i}" for i, (n, _, _) in enumerate(OUTSIDE)])
def test_a_path_outside_is_refused(wt, links, name, value, why):
    with pytest.raises(PathRefused, match=why):
        confine(wt, {name: value, "content": "x"})


INSIDE = ["src/demo.py", "src/new.py", "src/deep/er/new.py", ".", "in/demo.py", ".github/ci.yml", ".gitignore", "src/../src/demo.py"]


@pytest.mark.parametrize("path", INSIDE)
def test_a_path_inside_is_let_through(wt, links, path):
    confine(wt, {"path": path})
    confine(wt, {"paths": [path, "src/demo.py"], "source": path, "destination": path})
    confine(wt, {"path": str(wt / path), "content": "../../etc/passwd is only text here"})  # (an absolute path in; a content is no path)
    confine(links / "alias", {"path": str(wt / path)})  # (the worktree reached through a link, as a temp folder is)
    confine(wt, {"path": str(links / "alias" / path)})


def test_a_call_with_no_path_is_let_through(wt):
    confine(wt, {})
    confine(wt, {"edits": [{"oldText": "../../x", "newText": "~/y"}], "pattern": "**/*.py", "excludePatterns": ["../*"]})


async def test_a_refusal_never_reaches_server(wt, monkeypatch):
    reached = []
    original = McpServer._call

    async def watched(self, tool, arguments, workspace):
        reached.append((tool, arguments))
        return await original(self, tool, arguments, workspace)

    monkeypatch.setattr(McpServer, "_call", watched)
    echo = FIX.echo
    with pytest.raises(PathRefused, match="outside the worktree"):
        await echo(workspace=wt, text="no", path="../outside.txt")
    assert reached == []
    assert (await echo(workspace=wt, text="yes", path="src/demo.py"))["text"] == "echo: yes"
    assert reached == [("echo", {"text": "yes", "path": "src/demo.py"})]


async def test_the_server_starts_in_the_worktree(wt):
    started = json.loads((await FIX.where(workspace=wt))["text"])
    assert started["argv"] == [str(wt.resolve())] and Path(started["cwd"]) == wt.resolve()  # only the worktree is handed it


# --- the reference file server under Bun, through the gate --------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def bundle():
    return load_bundle(NATIVE)


@pytest.fixture(scope="module")
def registry(bundle):
    if BUN is None or SERVER is None:
        pytest.skip("bun and mcp-server-filesystem are not both on PATH")
    with pytest.MonkeyPatch.context() as patch:  # the build asks the server for each tool a capability binds: a start of Bun for each of six, which the calls below make anyway
        patch.setattr(McpServer, "_require_offered", lambda self, tool: None)  # (a registry that asks fails for a tool not offered: `tests/test_tools_mcp.py`'s, and the reference server's one case)
        return Registry(bundle)


async def dispatch(registry, bundle, tmp_path, worktree, method, params):
    """One proposal as a cycle dispatches it: validate, the gate, the executor. The result and the ledger rows of the call."""
    proposal = ActionProposal(method=method, params=params, rationale="r")
    checked = registry.validate(proposal)
    assert checked.ok, checked.errors
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    try:
        executor = Executor(registry, storage, audit=bundle.audit, workspace_for=lambda _method: worktree)
        proposal_id = f"p-{next(IDS)}"
        result = await executor.run(proposal, proposal_id, evaluate_gate(registry.capability(method), ACTOR, {}, proposal))
        return result, storage.query_audit(proposal_id=proposal_id)
    finally:
        storage.close()


@needs_server
async def test_read_search_and_edit_in_worktree(tmp_path, bundle, registry, wt):
    run = partial(dispatch, registry, bundle, tmp_path, wt)
    listed, _ = await run("list_directory", {"path": "."})
    assert listed.outcome == "success" and "[DIR] src" in listed.result["text"]
    found, _ = await run("search_files", {"path": ".", "pattern": "**/*.py", "excludePatterns": ["**/skip/**"]})
    assert found.result["text"] == str(wt.resolve() / "src" / "demo.py")  # a search finds files by name; the exclusion drops a folder
    first, _ = await run("read_text_file", {"path": str(wt / "src" / "demo.py"), "head": 1})  # (an absolute path inside, as a search returns them)
    assert first.result == {"text": "VALUE = 1", "truncated": False}

    edits = [{"oldText": "VALUE = 1", "newText": "VALUE = 2"}]
    edited, rows = await run("edit_file", {"path": "src/demo.py", "edits": edits})
    assert edited.outcome == "success" and (wt / "src" / "demo.py").read_text() == "VALUE = 2\n"
    assert [r.checkpoint_stage for r in rows] == [CheckpointStage.proposed, CheckpointStage.validated, CheckpointStage.approved, CheckpointStage.executed]
    assert rows[0].model_output["params"]["edits"] == edits  # the call is in the log ...
    shown = rows[-1].validation_result["result"]["text"]
    assert "-VALUE = 1" in shown and "+VALUE = 2" in shown  # ... and its result


@needs_server
async def test_a_new_file_needs_its_folder_first(tmp_path, bundle, registry, wt):
    run = partial(dispatch, registry, bundle, tmp_path, wt)
    text = "def test_new():\n    assert True\n"
    lost, _ = await run("write_file", {"path": "tests/test_new.py", "content": text})
    assert lost.outcome == "handler_error" and "ENOENT" in lost.errors[0] and not (wt / "tests").exists()  # the model reads why
    assert (await run("create_directory", {"path": "tests"}))[0].outcome == "success"
    written, _ = await run("write_file", {"path": "tests/test_new.py", "content": text})
    assert written.outcome == "success" and (wt / "tests" / "test_new.py").read_text() == text


@needs_server
@pytest.mark.parametrize("method, params", [
    ("write_file", {"path": "../outside.txt", "content": "no"}),
    ("edit_file", {"path": "out/key.txt", "edits": [{"oldText": "key", "newText": "no"}]}),
    ("read_text_file", {"path": "/etc/hosts"}),
    ("create_directory", {"path": "../elsewhere"}),
    ("write_file", {"path": ".git/hooks-by-the-model", "content": "no"}),
], ids=["write-dotdot", "edit-symlink", "read-absolute", "mkdir-dotdot", "write-git"])
async def test_an_edit_aimed_outside_is_refused(tmp_path, bundle, registry, wt, links, method, params):
    result, rows = await dispatch(registry, bundle, tmp_path, wt, method, params)
    assert result.outcome == "handler_error" and result.errors[0].startswith("PathRefused: ")  # Loom's wall, not the server's: a handler error the model reads
    assert rows[-1].checkpoint_stage is CheckpointStage.failed and rows[-1].validation_result["error"] == result.errors[0]
    assert (tmp_path / "outside.txt").read_text() == "secret\n" and (tmp_path / "away" / "key.txt").read_text() == "key\n"
    assert not (tmp_path / "elsewhere").exists() and not (wt / ".git" / "hooks-by-the-model").exists()


@needs_server
async def test_the_server_itself_holds_the_wall(tmp_path, wt):
    """With Loom's wall out of the way, the server started with only the worktree still refuses what leaves it."""
    server = McpServer(reference_command())
    with pytest.raises(McpToolError, match="outside allowed directories"):
        await server.write_file(workspace=wt, path=str(tmp_path / "outside.txt"), content="no")
    assert (tmp_path / "outside.txt").read_text() == "secret\n"


# --- an outside tool that is absent, slow, dead or garbled ---------------------------------------------------------------------------------


def test_the_command_finds_the_server(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name, **_: f"/somewhere/bin/{name}")
    assert reference_command() == ("bun", "/somewhere/bin/mcp-server-filesystem", "{workspace}")
    monkeypatch.setattr(shutil, "which", lambda name, **_: None)
    with pytest.raises(DevloopError, match=r"mcp-server-filesystem.* is not on PATH: install it with Bun"):
        reference_command()
    with pytest.raises(DevloopError, match="is not on PATH"):  # a registry would fail to build, before any model call
        getattr(native.files, "read_text_file")


def test_bun_missing_fails_the_build(tmp_path, monkeypatch):
    program = tmp_path / "mcp-server-filesystem"
    program.write_text("#!/bin/sh\n")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(McpServerNotFound, match="'bun' is not on PATH"):
        getattr(native.files, "read_text_file")


def test_an_unoffered_tool_fails_the_build():
    with pytest.raises(McpToolNotOffered, match="does not offer tool 'no_such_tool'"):
        getattr(FIX, "no_such_tool")
    with pytest.raises(AttributeError):  # a private name is no tool, and starts no server
        getattr(FIX, "_listing")
    assert callable(FIX.echo) and callable(copy.copy(FIX).echo)  # (a copy looks for its state before it has any: no tool answers that)


def fixture_capabilities() -> list[Capability]:
    return [
        Capability(
            method=method, risk=RiskTier.mutating, approval=ApprovalMode.auto, workspace=True, params_schema={"type": "object"},
            handler=f"tests.test_devloop_files:{server}.{method}",
        )
        for method, server in (("hang", "SLOW"), ("die", "FIX"), ("garbage", "FIX"), ("fail", "FIX"))
    ]


async def gone(pid: int, seconds: float = 10.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        await asyncio.sleep(0.02)
    return False


@pytest.fixture(scope="module")
def failing():
    """The four ways a server fails, bound as capabilities: the registry asks the fixture server for each tool once, not once for each case."""
    bundle = make_bundle("files-fixture", capabilities=fixture_capabilities())
    return bundle, Registry(bundle)


@pytest.mark.parametrize("method, error", [
    ("hang", McpTimeout), ("die", McpServerDied), ("garbage", None), ("fail", McpToolError),
])
async def test_a_failing_server_is_handler_error(tmp_path, wt, failing, method, error):
    bundle, registry = failing
    result, rows = await dispatch(registry, bundle, tmp_path, wt, method, {})
    assert result.outcome == "handler_error" and rows[-1].checkpoint_stage is CheckpointStage.failed
    assert result.errors[0].startswith(f"{error.__name__ if error else 'McpProtocolError'}: ")
    if method == "hang":  # the server and what it started are ended with the call
        assert await gone(int((wt / "sleeper.pid").read_text()))

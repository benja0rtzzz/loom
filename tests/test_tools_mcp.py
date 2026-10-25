"""`loom.tools.mcp` -- an MCP tool runs as a Loom capability through the gate, its call and result in the audit log.

Every case drives a proposal through `Registry`, `evaluate_gate` and `Executor.run` against a real stdio server (the stdlib
fixture `mcp_fixture_server.py`, a tool for each way a server fails) and reads the ledger back: nothing calls a handler
directly. A server that cannot answer, or does not offer a bound tool, fails the registry build, before any model call. The
reference file server runs, under Bun, only where `bun` and `mcp-server-filesystem` are on PATH.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import os
import shutil
import signal
import sys
import time
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from loom.audit import CheckpointStage
from loom.contracts import ActionProposal, ApprovalMode, Capability, Principal, PrincipalKind, RiskTier
from loom.safety.executor import Executor
from loom.safety.gate import evaluate_gate
from loom.safety.registry import Registry
from loom.storage import SqliteStorageBackend, workspace_dir
from loom.tools.mcp import (
    MAX_MESSAGE_BYTES,
    MAX_RESULT_CHARS,
    McpError,
    McpProtocolError,
    McpServer,
    McpServerDied,
    McpServerNotFound,
    McpTimeout,
    McpToolNotOffered,
)

from .support import make_bundle
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_FIXTURE = str(Path(__file__).with_name("mcp_fixture_server.py"))
_MODULE = "tests.test_tools_mcp"
_ACTOR = Principal(id="tester", kind=PrincipalKind.human, roles=[], authenticated=True)
_PROPOSALS = itertools.count()


def _server(*args: str, **kwargs) -> McpServer:
    """The fixture server under the interpreter that runs the suite, isolated and without site-packages: a start is ~15 ms."""
    return McpServer((sys.executable, "-I", "-S", _FIXTURE, *args), **kwargs)


FIX = _server("normal", "{workspace}", env={"FIXTURE_FOLDER": "{workspace}"})
QUICK = _server("normal", timeout=1.0)
PAGED = _server("paged")
BROKEN = SimpleNamespace(**{mode: _server(mode, timeout=1.0) for mode in ("silent", "exit", "version", "notools")})
ABSENT = McpServer(("no-such-mcp-server-for-loom", "{workspace}"))
_BUN, _REFERENCE_BIN = shutil.which("bun"), shutil.which("mcp-server-filesystem")
REFERENCE = McpServer((_BUN or "bun", _REFERENCE_BIN or "mcp-server-filesystem", "{workspace}"))

_TEXT_RESULT = {
    "type": "object",
    "properties": {"text": {"type": "string"}, "truncated": {"type": "boolean"}},
    "required": ["text", "truncated"],
}


def _cap(method: str, server: str = "FIX", tool: str | None = None, **fields) -> Capability:
    """A capability binding `server`'s `tool` (default: the method's own name) by handler path, as a bundle does."""
    return Capability(**{
        "method": method, "risk": RiskTier.mutating, "approval": ApprovalMode.auto, "params_schema": {"type": "object"},
        "handler": f"{_MODULE}:{server}.{tool or method}", "workspace": True, **fields,
    })


_CAPS = [
    _cap("echo", params_schema={
        "type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"], "additionalProperties": False,
    }, returns=_TEXT_RESULT),
    *(_cap(name) for name in ("where", "fail", "die", "garbage", "shapeless", "wrongid", "rpcerror", "chatty", "image")),
    _cap("huge", params_schema={"type": "object", "properties": {"size": {"type": "integer"}}, "required": ["size"]}),
    _cap("hang", server="QUICK"),
]


@pytest.fixture(scope="module")
def bundle():
    return make_bundle("mcp-bridge", capabilities=_CAPS)


@pytest.fixture(scope="module")
def registry(bundle):
    return Registry(bundle)


async def _dispatch(tmp_path, bundle, registry, method, params=None):
    """One proposal as a cycle dispatches it, the gate and then the executor, and the ledger rows it left."""
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    try:
        executor = Executor(
            registry, storage, audit=bundle.audit, workspace_for=partial(workspace_dir, bundle, base_dir=tmp_path)
        )
        proposal = ActionProposal(method=method, params=params or {}, rationale="r")
        decision = evaluate_gate(registry.capability(method), _ACTOR, {}, proposal)
        proposal_id = f"p-{next(_PROPOSALS)}"
        result = await executor.run(proposal, proposal_id, decision)
        return result, storage.query_audit(proposal_id=proposal_id)
    finally:
        storage.close()


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _gone_within(pid: int, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.01)
    return not _alive(pid)


# --- the call and its result are in the ledger ---------------------------------------------------------------------


async def test_tool_call_and_result_in_ledger(tmp_path, bundle, registry):
    result, rows = await _dispatch(tmp_path, bundle, registry, "echo", {"text": "hi"})

    assert result.outcome == "success"
    assert result.result == {"text": "echo: hi", "truncated": False}
    assert [r.checkpoint_stage for r in rows] == [
        CheckpointStage.proposed, CheckpointStage.validated, CheckpointStage.approved, CheckpointStage.executed,
    ]
    assert rows[0].model_output["method"] == "echo"
    assert rows[0].model_output["params"] == {"text": "hi"}
    assert rows[-1].validation_result == {"result": {"text": "echo: hi", "truncated": False}}


async def test_server_is_confined_and_ended(tmp_path, bundle, registry, monkeypatch):
    monkeypatch.setenv("LOOM_TEST_SECRET", "kept-from-the-server")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    result, _ = await _dispatch(tmp_path, bundle, registry, "where")

    seen = json.loads(result.result["text"])
    workspace = workspace_dir(bundle, "where", base_dir=tmp_path).resolve()
    assert Path(seen["cwd"]).resolve() == workspace
    assert seen["argv"] == [str(workspace)]
    assert seen["env"]["FIXTURE_FOLDER"] == str(workspace)
    assert not {"HOME", "LOOM_TEST_SECRET"} & set(seen["env"])
    assert not _alive(seen["pid"]), "the server outlived its call"


async def test_server_requests_are_answered(tmp_path, bundle, registry):
    result, _ = await _dispatch(tmp_path, bundle, registry, "chatty")

    ping, roots = json.loads(result.result["text"])
    assert ping == {"jsonrpc": "2.0", "id": "p", "result": {}}
    assert roots["id"] == "r" and roots["error"]["code"] == -32601


# --- results: text, non-text, and too large ------------------------------------------------------------------------


async def test_non_text_content_is_named(tmp_path, bundle, registry):
    result, _ = await _dispatch(tmp_path, bundle, registry, "image")

    assert result.result == {"text": "see below\n[image content left out]", "truncated": False}


@pytest.mark.parametrize("size, cut", [(MAX_RESULT_CHARS, False), (MAX_RESULT_CHARS + 1, True)])
async def test_result_over_the_cap_is_cut(size, cut, tmp_path, bundle, registry):
    result, rows = await _dispatch(tmp_path, bundle, registry, "huge", {"size": size})

    text = result.result["text"]
    assert result.result["truncated"] is cut
    assert rows[-1].validation_result["result"]["truncated"] is cut
    if cut:
        assert text[:MAX_RESULT_CHARS] == "x" * MAX_RESULT_CHARS
        assert text[MAX_RESULT_CHARS:] == f"\n[cut: {size} characters in all, the first {MAX_RESULT_CHARS} kept]"
    else:
        assert text == "x" * size


async def test_oversize_message_is_loud(tmp_path, bundle, registry):
    result, _ = await _dispatch(tmp_path, bundle, registry, "huge", {"size": MAX_MESSAGE_BYTES})

    assert result.outcome == "handler_error"
    assert result.errors[0].startswith("McpProtocolError: ") and f"over {MAX_MESSAGE_BYTES} bytes" in result.errors[0]


# --- each failure is an error the executor records ----------------------------------------------------------------

_FAILURES = {
    "fail": ("McpToolError", ["disk on fire"]),
    "die": ("McpServerDied", ["exit code 7", "segfault in the tool", "fixture server running on stdio"]),
    "garbage": ("McpProtocolError", ["not JSON", "this is not json"]),
    "shapeless": ("McpProtocolError", ["malformed JSON-RPC"]),
    "wrongid": ("McpProtocolError", ["is the one asked"]),
    "rpcerror": ("McpRpcError", ["no such tool", "-32602"]),
}


@pytest.mark.parametrize("method", _FAILURES)
async def test_failure_is_a_handler_error(method, tmp_path, bundle, registry):
    result, rows = await _dispatch(tmp_path, bundle, registry, method)

    kind, fragments = _FAILURES[method]
    error = rows[-1].validation_result["error"]
    assert result.outcome == "handler_error" and rows[-1].outcome == "handler_error"
    assert [r.checkpoint_stage for r in rows][-2:] == [CheckpointStage.approved, CheckpointStage.failed]
    assert error.startswith(f"{kind}: ") and all(f in error for f in fragments)
    assert result.errors == [error]


async def test_hang_is_bounded_and_its_group_ended(tmp_path, bundle, registry):
    started = time.monotonic()
    result, rows = await asyncio.wait_for(_dispatch(tmp_path, bundle, registry, "hang"), 30)

    elapsed = time.monotonic() - started
    assert result.outcome == "handler_error"
    assert rows[-1].validation_result["error"].startswith("McpTimeout: ") and "within 1.0s" in result.errors[0]
    assert elapsed < 10
    sleeper = int((workspace_dir(bundle, "hang", base_dir=tmp_path) / "sleeper.pid").read_text())
    try:
        assert _gone_within(sleeper, 5), "the server's descendant outlived the call"
    finally:
        if _alive(sleeper):
            os.kill(sleeper, signal.SIGKILL)


# --- a tool that cannot run fails the build, before a model can propose it ----------------------------------------


async def test_unoffered_tool_fails_the_build():
    bundle = make_bundle("mcp-bridge-ghost", capabilities=[_cap("ghost", tool="no_such_tool")])

    with pytest.raises(McpToolNotOffered) as caught:
        Registry(bundle)

    assert "'no_such_tool'" in str(caught.value) and "echo" in str(caught.value)


def test_paged_listing_is_read_to_its_end():
    registry = Registry(make_bundle("mcp-bridge-paged", capabilities=[_cap("where", server="PAGED")]))

    assert registry.handler("where") is not None


@pytest.mark.parametrize("mode, error, fragment", [
    ("silent", McpTimeout, "within 1.0s"),
    ("exit", McpServerDied, "refusing to start"),
    ("version", McpProtocolError, "1999-01-01"),
    ("notools", McpToolNotOffered, "offers: nothing"),
])
def test_broken_server_fails_the_build(mode, error, fragment):
    bundle = make_bundle("mcp-bridge-broken", capabilities=[_cap("echo", server=f"BROKEN.{mode}")])

    with pytest.raises(error, match=fragment):
        Registry(bundle)


def test_missing_command_is_named():
    bundle = make_bundle("mcp-bridge-absent", capabilities=[_cap("read", server="ABSENT", tool="read_file")])

    with pytest.raises(McpServerNotFound, match="no-such-mcp-server-for-loom"):
        Registry(bundle)


@pytest.mark.parametrize("args, kwargs", [
    ((), {}), (("",), {}), (("prog", 3), {}), (("prog",), {"timeout": 0}), (("prog",), {"max_result": 0}),
])
def test_bad_declarations_are_refused(args, kwargs):
    with pytest.raises(McpError):
        McpServer(args, **kwargs)


def test_private_names_start_no_server():
    assert not hasattr(FIX, "__wrapped__")


# --- the reference file server --------------------------------------------------------------------------------------


@pytest.mark.skipif(
    _BUN is None or _REFERENCE_BIN is None,
    reason="bun and mcp-server-filesystem are not both on PATH: the reference server runs under Bun, never Node, on this Mac",
)
async def test_reference_file_server(tmp_path):
    bundle = make_bundle("mcp-reference", capabilities=[
        _cap("save", server="REFERENCE", tool="write_file", params_schema={
            "type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
        }),
    ])
    registry = Registry(bundle)
    folder = workspace_dir(bundle, "save", base_dir=tmp_path).resolve()

    saved, rows = await _dispatch(tmp_path, bundle, registry, "save", {"path": str(folder / "note.txt"), "content": "hi"})
    elsewhere, _ = await _dispatch(tmp_path, bundle, registry, "save", {"path": str(tmp_path / "outside.txt"), "content": "no"})

    assert saved.outcome == "success" and (folder / "note.txt").read_text() == "hi"
    assert rows[0].model_output["params"]["content"] == "hi"
    assert rows[-1].validation_result["result"]["text"].startswith("Successfully wrote")
    assert elsewhere.outcome == "handler_error" and elsewhere.errors[0].startswith("McpToolError: ")
    assert not (tmp_path / "outside.txt").exists()

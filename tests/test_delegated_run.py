"""A delegating capability is a real Loom action: validate, approve, execute, ledger (ADR 0016).

The built-in handler `loom.delegated.run:code` runs OpenCode's ``loom-code``; here a stand-in CLI on PATH
records the IR and its environment and prints the reply a run ends with. No network, no model. A tree
is a git worktree, as the harness requires. The end-to-end case goes through `create_app` and the approve
route, the way a parked proposal is released.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import uvicorn
import yaml
from fastapi.testclient import TestClient

from loom.api import create_app
from loom.api.__main__ import _serve
from loom.api.app import delegation_for_api
from loom.api.tokens import TokenCheck, issue, namespace_for
from loom.audit.ledger import CheckpointStage, LedgerOutcome
from loom.contracts.action import ActionProposal, ApprovalMode
from loom.contracts.bundle import Bundle
from loom.core.commands import Commands
from loom.delegated.context import Delegation, delegation_factory, run_dir_for, run_root_for
from loom.delegated.escalation import run_caller_id
from loom.delegated.run import (
    DONE_FILE, LEASE_TTL, LOCK_FILE, PROPOSAL_FILE, SESSION_FILE, WORKSPACE_FILE, RunNotRecorded, _command_line,
    _is_this_run, code, resume_runs,
)
from loom.harness import HarnessRunFailed
from loom.delegated.leases import LeaseStore, lease_state
from loom.harness.opencode import PID_FILE, REPLY_FILE, TASK_FILE
from loom.safety.executor import Executor
from loom.util.time import now_utc
from loom.safety.gate import GateDecision
from loom.safety.registry import CapabilityRegistrationError, Registry
from loom.storage.sqlite_backend import SqliteStorageBackend

from .support import MemorySecrets

_ROOT = Path(__file__).resolve().parent.parent
_CODER = _ROOT / "tests" / "bundles" / "bundle.coder-base.yaml"
_PUSH = {
    "name": "observations",
    "trigger": {"mode": "push"},
    "normalize": {"mode": "passthrough", "type_from": "$.type", "identity": {"strategy": "natural_key", "key": ["$.key"]}},
}
_PUBLIC_URL = "http://127.0.0.1:8765"
_MODEL_REF = "vault://delegated-coder/model-key"  # the bundle's inference.secret_ref in the key tests
CALLS: list[dict[str, Any]] = []
DELEGATION_CALLS: list[str] = []

FAKE_LOOM_CODE = """#!/usr/bin/env python3
import json, os, sys, time

args = sys.argv[1:]
ir = json.load(open(args[args.index("--ir") + 1]))
with open(os.environ["FAKE_LOG"], "w") as log:
    json.dump({
        "argv": args, "ir": ir, "token": os.environ.get("LOOM_CODE_TOKEN"),
        "model_key": os.environ.get("LOOM_MODEL_KEY"), "provider_key": os.environ.get("OPENROUTER_API_KEY"),
    }, log)
time.sleep(float(os.environ.get("FAKE_SLEEP", "0")))  # a run still going when its stop arrives
if os.environ.get("FAKE_FAIL"):
    print(json.dumps({"error": "budget exhausted", "session": "sess-9"}))
    sys.exit(1)
session = args[args.index("--session") + 1] if "--session" in args else "sess-1"  # a resumed run keeps its session
print(json.dumps({"session": session, "message": "done", "usage": {"input_tokens": 3, "output_tokens": 5, "total_tokens": 8}}))
"""


async def spy(task: str, **kwargs: Any) -> dict[str, Any]:
    """A handler of a non-delegating capability: records exactly the keywords the executor passed it."""
    CALLS.append({"task": task, **kwargs})
    return {"ok": True}


def _bundle(*, push: bool = True, secret_ref: str | None = None) -> Bundle:
    data = yaml.safe_load(_CODER.read_text())
    data["adapters"] = [_PUSH] if push else []
    if secret_ref is not None:
        data["inference"]["secret_ref"] = secret_ref
        data["secrets"] = {"namespaces": ["delegated-coder"]}
    data["capabilities"] = [
        {
            "method": "code", "risk": "mutating", "approval": "auto", "workspace": True,
            "tools": {}, "handler": "loom.delegated.run:code",
            "params_schema": {"type": "object", "properties": {"task": {"type": "string"}}, "required": ["task"]},
        },
        {
            "method": "note", "risk": "read_only", "approval": "auto", "workspace": True,
            "handler": "tests.test_delegated_run:spy",
            "params_schema": {"type": "object", "properties": {"task": {"type": "string"}}, "required": ["task"]},
        },
    ]
    return Bundle.model_validate(data)


def _ingest(bundle: Bundle, storage: SqliteStorageBackend):
    """The ingest `POST /observations` runs, over this store: a Commands with no transport, as the API serves it."""
    registry = Registry(bundle)
    executor = Executor(registry, storage, workspace_for=lambda _m: storage.path.parent)
    return Commands(bundle, storage, registry, executor).add_observations


def _delegation(bundle: Bundle, storage: SqliteStorageBackend, tmp_path: Path, secrets: MemorySecrets, ingest=None) -> Delegation:
    namespace = namespace_for(bundle.name)
    return Delegation(
        method="code",
        bundle=bundle,
        leases=LeaseStore(storage.path),
        loom_url=_PUBLIC_URL,
        push_adapter="observations",
        run_root=tmp_path / "runs",
        mint_token=lambda caller: issue(secrets, namespace, caller),
        revoke_token=lambda caller: secrets.remove(f"vault://{namespace}/{caller}"),
        secrets=secrets,
        ingest=ingest or _ingest(bundle, storage),
    )


def _run_records(storage: SqliteStorageBackend) -> list[dict[str, Any]]:
    """Every run record stored in the push adapter, as the ledger's observations read it."""
    fields = ["fields.key", "fields.outcome", "fields.session", "fields.error", "fields.method"]
    return storage.query_observations(select=fields, filter="source == 'observations'", limit=100).rows


def _executor(bundle, storage, delegation_for=None, workspace=None, secrets=None) -> Executor:
    return Executor(
        Registry(bundle), storage, workspace_for=lambda _m: workspace, secrets=secrets, delegation_for=delegation_for,
    )


def _rows(storage: SqliteStorageBackend, proposal_id: str):
    return storage.query_audit(proposal_id=proposal_id)


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "T")
    (root / "a.txt").write_text("one\n")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "init")
    return root


@pytest.fixture
def fake_cli(tmp_path, monkeypatch):
    """A `loom-code` on PATH that logs what it was given to `FAKE_LOG` and replies as a finished run."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "loom-code"
    script.write_text(FAKE_LOOM_CODE)
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "cli.json"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_LOG", str(log))
    return log


@pytest.fixture(autouse=True)
def _reset_calls():
    CALLS.clear()
    DELEGATION_CALLS.clear()
    yield


def test_registry_refuses_no_key_push():
    with pytest.raises(CapabilityRegistrationError, match=r"\$\.key"):
        Registry(_bundle(push=False))


@pytest.mark.parametrize("when", ['input.command.matches("^git")', r'input.command == "\q"'], ids=["method matches", "bad escape"])
def test_registry_refuses_engine_divergence(when):
    """A tool rule the two engines would read differently is refused at registration, not at the first call."""
    data = _bundle().model_dump(mode="json")
    data.pop("revision")  # system-derived: the reload derives it again
    data["capabilities"][0]["tools"] = {"bash": [{"when": when, "then": "deny", "reason": "no git"}]}
    with pytest.raises(CapabilityRegistrationError, match=r"capability 'code'"):
        Registry(Bundle.model_validate(data))


def test_no_normalize_gets_no_context(tmp_path):
    """An adapter with no normalize block keys nothing: the bundle gets no delegation context, and building it does not raise."""
    data = yaml.safe_load(_CODER.read_text())
    data["adapters"] = [{"name": "feed", "transport": "singer", "trigger": {"mode": "poll"}, "options": {"command": ["loom-tap-feed"]},
                         "streams": {"obs": {"normalize": _PUSH["normalize"]}}}]
    data["capabilities"] = [c for c in data["capabilities"] if c["method"] == "note"]
    bundle = Bundle.model_validate(data)
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    factory = delegation_factory(
        bundle, leases=LeaseStore(storage.path), loom_url=_PUBLIC_URL, run_root=tmp_path,
        mint_token=lambda caller: "", revoke_token=lambda caller: None, secrets=MemorySecrets(),
        ingest=_ingest(bundle, storage),
    )
    assert factory is None


def test_delegating_proposal_reaches_handler(tmp_path, repo, fake_cli):
    """The executor hands the built-in handler its `delegation` and the workspace; the handler's run is what the CLI records."""
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    secrets = MemorySecrets()

    def delegation_for(method: str) -> Delegation:
        DELEGATION_CALLS.append(method)
        return _delegation(bundle, storage, tmp_path, secrets)

    executor = _executor(bundle, storage, delegation_for=delegation_for, workspace=repo, secrets=secrets)
    result = asyncio.run(
        executor.run(ActionProposal(method="code", params={"task": "t"}, rationale="r"), "p-1", GateDecision(mode=ApprovalMode.auto))
    )
    assert result.outcome == "success"
    assert DELEGATION_CALLS == ["code"]
    recorded = json.loads(fake_cli.read_text())
    assert recorded["argv"][recorded["argv"].index("--workspace") + 1] == str(repo.resolve())
    assert recorded["ir"]["lease"]["id"] == result.result["lease_id"]


def test_no_delegation_context_fails_run(tmp_path, repo):
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    executor = _executor(bundle, storage, workspace=repo)
    result = asyncio.run(
        executor.run(ActionProposal(method="code", params={"task": "t"}, rationale="r"), "p-2", GateDecision(mode=ApprovalMode.auto))
    )
    assert result.outcome == LedgerOutcome.handler_error
    assert "needs Loom's API to run" in result.errors[0]
    assert [r.checkpoint_stage for r in _rows(storage, "p-2")][-1] is CheckpointStage.failed


def _run_code(bundle, storage, tmp_path, repo, secrets) -> Any:
    executor = _executor(
        bundle, storage,
        delegation_for=lambda method: _delegation(bundle, storage, tmp_path, secrets),
        workspace=repo, secrets=secrets,
    )
    return asyncio.run(
        executor.run(ActionProposal(method="code", params={"task": "t"}, rationale="r"), "p-key", GateDecision(mode=ApprovalMode.auto))
    )


def test_secret_ref_gives_model_key(tmp_path, repo, fake_cli, monkeypatch):
    """With `inference.secret_ref`, loom-code gets the stored key as LOOM_MODEL_KEY and no OPENROUTER_API_KEY."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "server-environment-key")
    bundle = _bundle(secret_ref=_MODEL_REF)
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    secrets = MemorySecrets()
    secrets.put(_MODEL_REF, "stored-model-key")

    result = _run_code(bundle, storage, tmp_path, repo, secrets)

    assert result.outcome == "success"
    recorded = json.loads(fake_cli.read_text())
    assert recorded["model_key"] == "stored-model-key"
    assert recorded["provider_key"] is None


def test_no_secret_ref_keeps_the_environment(tmp_path, repo, fake_cli, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "server-environment-key")
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    secrets = MemorySecrets()

    result = _run_code(bundle, storage, tmp_path, repo, secrets)

    assert result.outcome == "success"
    recorded = json.loads(fake_cli.read_text())
    assert recorded["provider_key"] == "server-environment-key"
    assert recorded["model_key"] is None


def test_bad_model_key_fails_before_run(tmp_path, repo, fake_cli):
    """A `secret_ref` with no secret behind it is a handler_error naming the ref: no lease, no token, no loom-code."""
    bundle = _bundle(secret_ref=_MODEL_REF)
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    secrets = MemorySecrets()

    result = _run_code(bundle, storage, tmp_path, repo, secrets)

    assert result.outcome == LedgerOutcome.handler_error
    assert _MODEL_REF in result.errors[0]
    assert not fake_cli.exists()
    assert LeaseStore(storage.path).latest_change() == 0
    assert secrets.names(namespace_for(bundle.name)) == []


def test_non_delegating_gets_no_kwarg(tmp_path, repo):
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    secrets = MemorySecrets()

    def delegation_for(method: str) -> Delegation:
        DELEGATION_CALLS.append(method)
        return _delegation(bundle, storage, tmp_path, secrets)

    executor = _executor(bundle, storage, delegation_for=delegation_for, workspace=repo, secrets=secrets)
    result = asyncio.run(
        executor.run(ActionProposal(method="note", params={"task": "t"}, rationale="r"), "p-3", GateDecision(mode=ApprovalMode.auto))
    )
    assert result.outcome == "success"
    assert len(CALLS) == 1
    assert "delegation" not in CALLS[0]
    assert CALLS[0]["workspace"] == repo
    assert DELEGATION_CALLS == []  # never asked for a context it does not take


def test_failed_run_revokes_its_token(tmp_path, repo, fake_cli, monkeypatch):
    """A CLI that ends with an error reply fails the action as a `handler_error`, and the run's token is taken back anyway."""
    monkeypatch.setenv("FAKE_FAIL", "1")
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    secrets = MemorySecrets()

    def delegation_for(method: str) -> Delegation:
        return _delegation(bundle, storage, tmp_path, secrets)

    executor = _executor(bundle, storage, delegation_for=delegation_for, workspace=repo, secrets=secrets)
    result = asyncio.run(
        executor.run(ActionProposal(method="code", params={"task": "t"}, rationale="r"), "p-4", GateDecision(mode=ApprovalMode.auto))
    )
    assert result.outcome == LedgerOutcome.handler_error
    assert "budget exhausted" in result.errors[0]
    assert secrets.names(namespace_for(bundle.name)) == []
    assert _rows(storage, "p-4")[-1].outcome == LedgerOutcome.handler_error


def test_api_run_leases_and_records(tmp_path, repo, fake_cli):
    """Through `create_app`: a parked `code` proposal, released over the approve route, runs the CLI in the workspace
    under a real lease, hands it the app's URL and a run token, and lands in the ledger as executed."""
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path, shared_across_threads=True)
    secrets = MemorySecrets()
    namespace = namespace_for(bundle.name)
    caller_token = issue(secrets, namespace, "tester")
    check = TokenCheck(secrets, namespace)
    app = create_app(
        bundle, storage, signin=check, secrets=secrets, public_url=_PUBLIC_URL, workspace=repo,
    )
    client = TestClient(app, base_url="http://127.0.0.1", headers={"Authorization": f"Bearer {caller_token}"})
    try:
        # Park it the way the gate does for an approval that waits for a person.
        parked = _executor(bundle, storage, workspace=repo, secrets=secrets)
        asyncio.run(parked.run(ActionProposal(method="code", params={"task": "fix it"}, rationale="r"), "p-api", GateDecision(mode=ApprovalMode.human)))
        resp = client.post("/proposals/p-api/approve")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["checkpoint_stage"] == "executed"
        assert body["outcome"] == "success"
        assert body["result"]["message"] == "done"
        lease_id = body["result"]["lease_id"]
    finally:
        client.close()

    recorded = json.loads(fake_cli.read_text())
    assert recorded["ir"]["loom"] == {"url": _PUBLIC_URL, "adapter": "observations", "token_env": "LOOM_CODE_TOKEN"}
    assert recorded["ir"]["lease"]["id"] == lease_id
    lease = LeaseStore(storage.path).read(lease_id)
    assert lease is not None and lease.capability == "code" and lease.revoked  # the lease ends with its run
    assert recorded["token"].startswith(f"run-{lease_id}.")
    assert recorded["argv"][recorded["argv"].index("--workspace") + 1] == str(repo.resolve())
    # The run's token is revoked when the run ends: it names no caller now.
    assert secrets.names(namespace) == ["tester"]
    rows = _rows(storage, "p-api")
    assert rows[-1].checkpoint_stage is CheckpointStage.executed
    assert rows[-1].outcome == "success"


def _wait_until(predicate, what: str) -> None:
    deadline = time.monotonic() + 20
    while not predicate():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.05)


def _stop_while_running(delegation: Delegation, repo: Path, tmp_path: Path) -> str:
    """Start `code`, wait until its CLI runs, then stop Loom as a shutdown does: the stop event is set and the call
    cancelled. Returns the lease id, which names the run dir."""

    async def stop() -> str:
        task = asyncio.create_task(code("t", workspace=repo, delegation=delegation))
        deadline = time.monotonic() + 20
        while not list((tmp_path / "runs").glob(f"*/{PID_FILE}")):
            assert time.monotonic() < deadline, "loom-code never started"
            await asyncio.sleep(0.05)
        (pid_file,) = (tmp_path / "runs").glob(f"*/{PID_FILE}")
        while True:  # the stand-in CLI has logged what it was given: it is running, not only spawned
            try:
                json.loads((tmp_path / "cli.json").read_text())
                break
            except (OSError, ValueError):
                assert time.monotonic() < deadline, "loom-code never logged its call"
                await asyncio.sleep(0.05)
        delegation.stopping.set()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return pid_file.parent.name

    return asyncio.run(stop())


def _resume(bundle: Bundle, storage: SqliteStorageBackend, tmp_path: Path, secrets: MemorySecrets, *,
            ingest=None, close=None, stopping: bool = False) -> Delegation:
    """A new Loom's start: every run dir the resume finds is resumed and its tasks awaited. Returns the delegation it used."""
    delegation = _delegation(bundle, storage, tmp_path, secrets, ingest=ingest)
    if stopping:
        delegation.stopping.set()

    async def start() -> None:
        tasks = resume_runs(lambda _method: delegation, LeaseStore(storage.path), tmp_path / "runs", close_proposal=close)
        await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(start())
    return delegation


def test_stopped_run_is_left_for_resume(tmp_path, repo, fake_cli, monkeypatch):
    """A stop ends the run's process unrecorded (ADR 0016 rule 5): no record and no done marker, its lease and token
    stand, and its run dir keeps the session the next start resumes."""
    monkeypatch.setenv("FAKE_SLEEP", "30")
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    secrets = MemorySecrets()

    lease_id = _stop_while_running(_delegation(bundle, storage, tmp_path, secrets), repo, tmp_path)

    run_dir = tmp_path / "runs" / lease_id
    assert _pid_gone(int((run_dir / PID_FILE).read_text())), "the stop left the run's process going"
    lease = LeaseStore(storage.path).read(lease_id)
    assert lease is not None and not lease.revoked
    assert secrets.names(namespace_for(bundle.name)) == [run_caller_id(lease_id)]
    assert _run_records(storage) == []
    assert not (run_dir / DONE_FILE).exists()
    assert (run_dir / SESSION_FILE).read_text().startswith("ses_")


def test_stopped_run_resumes_its_session(tmp_path, repo, fake_cli, monkeypatch):
    """The next start continues the stopped run: the same session, under the same lease at its next epoch, and its one
    record under the lease's key."""
    monkeypatch.setenv("FAKE_SLEEP", "30")
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    secrets = MemorySecrets()
    lease_id = _stop_while_running(_delegation(bundle, storage, tmp_path, secrets), repo, tmp_path)
    session = (tmp_path / "runs" / lease_id / SESSION_FILE).read_text()
    assert flag_value(json.loads(fake_cli.read_text())["argv"], "--session") == session  # minted and passed at the first start

    monkeypatch.setenv("FAKE_SLEEP", "0")
    _resume(bundle, storage, tmp_path, secrets)

    resumed = json.loads(fake_cli.read_text())
    assert flag_value(resumed["argv"], "--session") == session
    assert resumed["ir"]["lease"]["id"] == lease_id and resumed["ir"]["lease"]["epoch"] == 2
    assert _run_records(storage) == [{
        "fields.key": f"run:{lease_id}", "fields.outcome": "success", "fields.session": session,
        "fields.error": None, "fields.method": "code",
    }]
    assert (tmp_path / "runs" / lease_id / DONE_FILE).exists()
    assert LeaseStore(storage.path).read(lease_id).revoked
    assert secrets.names(namespace_for(bundle.name)) == []


def flag_value(argv: list[str], flag: str) -> str:
    return argv[argv.index(flag) + 1]


FAKE_HANGING_LOOM_CODE = """#!/usr/bin/env python3
import json, os, subprocess, sys, time

child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
with open(os.environ["FAKE_PID"], "w") as f:
    json.dump({"pid": child.pid}, f)
time.sleep(600)
"""


def _pid_gone(pid: int) -> bool:
    for _ in range(100):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def _hanging_cli(tmp_path: Path, monkeypatch) -> Path:
    """A `loom-code` that starts a child and hangs; its child's pid lands in the returned file."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "loom-code"
    script.write_text(FAKE_HANGING_LOOM_CODE)
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    pid_file = tmp_path / "child.json"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_PID", str(pid_file))
    return pid_file


def test_cancel_kills_and_records(tmp_path, repo, monkeypatch):
    """A cancel Loom makes itself (no shutdown) ends the run and its child, revokes the lease and token, and records a failure."""
    pid_file = _hanging_cli(tmp_path, monkeypatch)
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    secrets = MemorySecrets()
    delegation = _delegation(bundle, storage, tmp_path, secrets)

    async def cancel_once_running() -> None:
        task = asyncio.create_task(code("t", workspace=repo, delegation=delegation))
        deadline = time.monotonic() + 20
        while not pid_file.exists():
            assert time.monotonic() < deadline, "loom-code never started"
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel_once_running())

    started = json.loads(pid_file.read_text())
    assert _pid_gone(started["pid"]), "the child loom-code started outlived the cancel"
    (row,) = _run_records(storage)
    lease = LeaseStore(storage.path).read(row["fields.key"].removeprefix("run:"))
    assert lease is not None and lease.revoked  # the lease is taken back with the failure
    assert secrets.names(namespace_for(bundle.name)) == []
    assert row["fields.outcome"] == "failure" and "cancelled" in row["fields.error"]


def test_handler_timeout_kills_the_run(tmp_path, repo, monkeypatch):
    """The executor's own handler bound cancels `code`: the run is killed, its failure recorded, and the proposal
    gets one `handler_error` row."""
    pid_file = _hanging_cli(tmp_path, monkeypatch)
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    secrets = MemorySecrets()
    executor = _executor(bundle, storage, delegation_for=lambda _m: _delegation(bundle, storage, tmp_path, secrets),
                         workspace=repo, secrets=secrets)
    result = asyncio.run(executor.run(
        ActionProposal(method="code", params={"task": "t"}, rationale="r"), "p-timeout",
        GateDecision(mode=ApprovalMode.auto), handler_timeout=3.0,
    ))

    assert result.outcome == LedgerOutcome.handler_error and "did not return within" in result.errors[0]
    started = json.loads(pid_file.read_text())
    assert _pid_gone(started["pid"]), "the child loom-code outlived the handler's bound"
    assert secrets.names(namespace_for(bundle.name)) == []
    (row,) = _run_records(storage)
    assert row["fields.outcome"] == "failure"
    terminal = [r for r in _rows(storage, "p-timeout") if r.checkpoint_stage in (CheckpointStage.executed, CheckpointStage.failed)]
    assert len(terminal) == 1 and terminal[0].outcome == LedgerOutcome.handler_error


def _dead_pid() -> int:
    """The pid of a process that has exited and been reaped, so no process holds it."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def _orphan(bundle: Bundle, storage: SqliteStorageBackend, secrets: MemorySecrets, run_root: Path, *,
            pid: int, reply: str | None, workspace: Path, proposal: str | None = None, ttl: timedelta = LEASE_TTL) -> str:
    """A lease and run dir an earlier Loom left behind: its run's pid, task, session, workspace and proposal, its token
    still held, and its reply if its process wrote one."""
    lease_id = LeaseStore(storage.path).issue_lease("code", ttl).id
    issue(secrets, namespace_for(bundle.name), run_caller_id(lease_id))
    run_dir = run_dir_for(run_root, lease_id)
    run_dir.mkdir(parents=True)
    (run_dir / PID_FILE).write_text(str(pid))
    (run_dir / TASK_FILE).write_text("fix it")
    (run_dir / SESSION_FILE).write_text("ses_orphan")
    (run_dir / WORKSPACE_FILE).write_text(str(workspace))
    if proposal is not None:
        (run_dir / PROPOSAL_FILE).write_text(proposal)
    if reply is not None:
        (run_dir / REPLY_FILE).write_text(reply)
    return lease_id


_FINISHED = json.dumps({"session": "sess-a", "message": "done", "usage": None}) + "\n"


def test_startup_records_a_reply_left(tmp_path, repo, fake_cli):
    """A restarted Loom, through `create_app`, records the run a dead one left a reply for: the reply is read from the run
    dir and recorded once, the CLI does not run again, and the lease and token are taken back."""
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path, shared_across_threads=True)
    secrets = MemorySecrets()
    lease_id = _orphan(bundle, storage, secrets, run_root_for(storage.path, bundle.name), pid=_dead_pid(), reply=_FINISHED,
                       workspace=repo, proposal="p-orphan")
    app = create_app(bundle, storage, signin=TokenCheck(secrets, namespace_for(bundle.name)), secrets=secrets,
                     public_url=_PUBLIC_URL, workspace=repo)
    with TestClient(app, base_url="http://127.0.0.1"):
        _wait_until(lambda: _run_records(storage) != [], "the resumed run's record")

    assert not fake_cli.exists()  # the run ended: nothing runs again
    assert _run_records(storage) == [{
        "fields.key": f"run:{lease_id}", "fields.outcome": "success", "fields.session": "sess-a",
        "fields.error": None, "fields.method": "code",
    }]
    lease = LeaseStore(storage.path).read(lease_id)
    assert lease is not None and lease.revoked
    assert secrets.names(namespace_for(bundle.name)) == []
    executed = [row for row in _rows(storage, "p-orphan") if row.checkpoint_stage is CheckpointStage.executed]
    assert len(executed) == 1 and executed[0].outcome == LedgerOutcome.success  # the proposal's one terminal row


def test_resume_reruns_a_run_with_no_reply(tmp_path, repo, fake_cli):
    """A run its process left no reply for is run again in its own session, under its renewed lease, and recorded once;
    its proposal is closed with that record."""
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    secrets = MemorySecrets()
    lease_id = _orphan(bundle, storage, secrets, tmp_path / "runs", pid=_dead_pid(), reply=None, workspace=repo,
                       proposal="p-silent")
    closed: list[tuple] = []

    _resume(bundle, storage, tmp_path, secrets, close=lambda *args: closed.append(args))

    recorded = json.loads(fake_cli.read_text())
    assert flag_value(recorded["argv"], "--session") == "ses_orphan"
    assert recorded["ir"]["lease"]["epoch"] == 2
    assert _run_records(storage) == [{
        "fields.key": f"run:{lease_id}", "fields.outcome": "success", "fields.session": "ses_orphan",
        "fields.error": None, "fields.method": "code",
    }]
    assert closed == [("p-silent", "code", {"session": "ses_orphan", "message": "done", "usage": {"input_tokens": 3, "output_tokens": 5, "total_tokens": 8}, "lease_id": lease_id}, None)]
    assert secrets.names(namespace_for(bundle.name)) == []


def test_expired_lease_resumes(tmp_path, repo, fake_cli):
    """An expired lease is renewed (a new expiry, epoch 2) and the run resumes under it: the stop, not the expiry, is
    what ended the run."""
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    secrets = MemorySecrets()
    lease_id = _orphan(bundle, storage, secrets, tmp_path / "runs", pid=_dead_pid(), reply=None, workspace=repo,
                       ttl=timedelta(milliseconds=1))
    time.sleep(0.05)
    assert lease_state(LeaseStore(storage.path).read(lease_id), now_utc()) == "expired"

    _resume(bundle, storage, tmp_path, secrets)

    assert json.loads(fake_cli.read_text())["ir"]["lease"]["epoch"] == 2
    (row,) = _run_records(storage)
    assert row["fields.key"] == f"run:{lease_id}" and row["fields.outcome"] == "success"
    assert row["fields.session"] == "ses_orphan"


def test_revoked_lease_records_a_failure(tmp_path, repo, fake_cli):
    """A lease revoked on purpose ends its run: the run is not resumed, and its record says why."""
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    secrets = MemorySecrets()
    lease_id = _orphan(bundle, storage, secrets, tmp_path / "runs", pid=_dead_pid(), reply=None, workspace=repo,
                       proposal="p-revoked")
    LeaseStore(storage.path).revoke(lease_id)
    closed: list[tuple] = []

    _resume(bundle, storage, tmp_path, secrets, close=lambda *args: closed.append(args))

    assert not fake_cli.exists()
    (row,) = _run_records(storage)
    assert row["fields.key"] == f"run:{lease_id}" and row["fields.outcome"] == "failure"
    assert row["fields.error"] == "the lease was revoked before the run ended after Loom restarted"
    assert secrets.names(namespace_for(bundle.name)) == []
    assert closed == [("p-revoked", "code", None, row["fields.error"])]


def test_refused_record_retried_next_start(tmp_path, repo, fake_cli):
    """A record the push adapter refuses keeps the run: its lease and token stand and it has no done marker. The next
    start records the run from the reply it has, without running the CLI again."""
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    secrets = MemorySecrets()

    async def refuse(adapter: str, records: list[dict[str, Any]]):
        return type("Result", (), {"records": [type("Outcome", (), {"status": "refused", "reason": "no"})()]})()

    delegation = _delegation(bundle, storage, tmp_path, secrets, ingest=refuse)
    with pytest.raises(RunNotRecorded):
        asyncio.run(code("t", workspace=repo, delegation=delegation))
    (run_dir,) = (tmp_path / "runs").iterdir()
    lease = LeaseStore(storage.path).read(run_dir.name)
    assert lease is not None and not lease.revoked
    assert secrets.names(namespace_for(bundle.name)) == [run_caller_id(run_dir.name)]
    assert not (run_dir / DONE_FILE).exists()

    fake_cli.unlink()
    _resume(bundle, storage, tmp_path, secrets)

    assert not fake_cli.exists()
    (row,) = _run_records(storage)
    assert row["fields.key"] == f"run:{run_dir.name}" and row["fields.outcome"] == "success"
    assert (run_dir / DONE_FILE).exists()
    assert secrets.names(namespace_for(bundle.name)) == []


def test_held_run_dir_is_not_taken_over(tmp_path, repo, fake_cli):
    """A run dir another live Loom holds the lock of is left to it: nothing runs, nothing is recorded, its lease stands.
    Once that Loom lets go, the next start resumes it."""
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    secrets = MemorySecrets()
    lease_id = _orphan(bundle, storage, secrets, tmp_path / "runs", pid=_dead_pid(), reply=None, workspace=repo)
    run_dir = tmp_path / "runs" / lease_id

    with open(run_dir / LOCK_FILE, "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        _resume(bundle, storage, tmp_path, secrets)
        assert not fake_cli.exists() and _run_records(storage) == []
        assert not LeaseStore(storage.path).read(lease_id).revoked

    _resume(bundle, storage, tmp_path, secrets)
    assert fake_cli.exists()
    assert [r["fields.outcome"] for r in _run_records(storage)] == ["success"]


def test_leftover_of_this_run_is_killed(tmp_path, repo, fake_cli):
    """A process a crashed Loom left in this run dir (its command line names the dir) is killed before the run resumes."""
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    secrets = MemorySecrets()
    lease_id = _orphan(bundle, storage, secrets, tmp_path / "runs", pid=_dead_pid(), reply=None, workspace=repo)
    run_dir = tmp_path / "runs" / lease_id
    leftover = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(600)", str(run_dir.resolve())], start_new_session=True,
    )
    threading.Thread(target=leftover.wait, daemon=True).start()  # reaps it once it is killed, as init would
    (run_dir / PID_FILE).write_text(str(leftover.pid))
    try:
        _resume(bundle, storage, tmp_path, secrets)
        assert _pid_gone(leftover.pid), "the leftover of this run was not killed"
    finally:
        leftover.kill()

    assert [r["fields.outcome"] for r in _run_records(storage)] == ["success"]


def test_unreadable_command_line_is_no_run(tmp_path):
    """A pid with no readable command line (the process is gone, or the kernel refuses to say) names no run dir, so it
    is never taken for a leftover of one."""
    gone = _dead_pid()
    assert _command_line(gone) == ""
    assert not _is_this_run(gone, tmp_path / "runs" / "some-lease")


def test_other_process_is_not_signalled(tmp_path, repo, fake_cli):
    """A pid whose process does not name this run dir is another process the pid was reused for: it is never signalled,
    and a reply already in the run dir still records a success."""
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    secrets = MemorySecrets()
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"], start_new_session=True)
    try:
        _orphan(bundle, storage, secrets, tmp_path / "runs", pid=other.pid, reply=_FINISHED, workspace=repo)
        _resume(bundle, storage, tmp_path, secrets)
        assert other.poll() is None, "a process that is not the run's was signalled"
    finally:
        other.kill()
        other.wait()

    assert [r["fields.outcome"] for r in _run_records(storage)] == ["success"]


def test_second_stop_leaves_the_run_pending(tmp_path, repo, fake_cli):
    """A resume a second shutdown cuts short records nothing: the run keeps its lease, its token and its run dir."""
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    secrets = MemorySecrets()
    lease_id = _orphan(bundle, storage, secrets, tmp_path / "runs", pid=_dead_pid(), reply=None, workspace=repo)

    _resume(bundle, storage, tmp_path, secrets, stopping=True)

    assert _run_records(storage) == []
    assert not LeaseStore(storage.path).read(lease_id).revoked
    assert not (tmp_path / "runs" / lease_id / DONE_FILE).exists()


def test_factories_share_the_stop_event(tmp_path):
    """Every delegation the API serves, the executor's and the commands' alike, is built with the one stop event
    `python -m loom.api` sets on a signal."""
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    stop = threading.Event()
    make = delegation_for_api(bundle, storage=storage, store_path=storage.path, public_url=_PUBLIC_URL,
                              secrets=MemorySecrets(), stopping=stop)
    assert make("code").stopping is stop


def test_signal_sets_stop_before_drain(monkeypatch, tmp_path):
    """The server's own SIGINT/SIGTERM handler sets the stop event at once, then lets uvicorn exit as it does."""
    stop = threading.Event()
    seen: dict[str, object] = {}

    def run_then_signal(server):  # stands in for uvicorn's serve loop: the signal arrives while it runs
        server.started = True
        seen["stopped_before"] = stop.is_set()
        server.handle_exit(signal.SIGTERM, None)
        seen["stopped_after"] = stop.is_set()
        seen["should_exit"] = server.should_exit

    monkeypatch.setattr(uvicorn.Server, "run", run_then_signal)
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    app = create_app(bundle, storage, signin=TokenCheck(MemorySecrets(), namespace_for(bundle.name)), stopping=stop)
    _serve(app, host="127.0.0.1", port=8765, stopping=stop)
    assert seen == {"stopped_before": False, "stopped_after": True, "should_exit": True}


def _captured(bundle: Bundle, storage: SqliteStorageBackend):
    """An ingest that keeps the records it was handed, then stores them as `POST /observations` would."""
    sent: list[list[dict[str, Any]]] = []
    stored = _ingest(bundle, storage)

    async def ingest(adapter: str, records: list[dict[str, Any]]):
        sent.append(records)
        return await stored(adapter, records)

    return ingest, sent


def test_success_writes_one_run_record(tmp_path, repo, fake_cli):
    """A finished run writes one `action` record keyed by its lease, naming its method, session and outcome."""
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    secrets = MemorySecrets()
    result = asyncio.run(code("t", workspace=repo, delegation=_delegation(bundle, storage, tmp_path, secrets)))

    assert _run_records(storage) == [{
        "fields.key": f"run:{result['lease_id']}", "fields.outcome": "success", "fields.session": result["session"],
        "fields.error": None, "fields.method": "code",
    }]
    assert result["session"].startswith("ses_")  # the session Loom minted, which the CLI resumed and named


def test_failure_writes_one_run_record(tmp_path, repo, fake_cli, monkeypatch):
    """A run that raises writes one failure record carrying the message, and the failure is still raised."""
    monkeypatch.setenv("FAKE_FAIL", "1")
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    secrets = MemorySecrets()

    with pytest.raises(HarnessRunFailed, match="budget exhausted"):
        asyncio.run(code("t", workspace=repo, delegation=_delegation(bundle, storage, tmp_path, secrets)))

    (row,) = _run_records(storage)
    assert row["fields.outcome"] == "failure" and row["fields.session"] == "sess-9"
    assert "budget exhausted" in row["fields.error"]


def test_resent_run_record_stores_once(tmp_path, repo, fake_cli):
    """The record is keyed by its lease, so a resend of the same record lands on the one row it already made."""
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    ingest, sent = _captured(bundle, storage)
    delegation = _delegation(bundle, storage, tmp_path, MemorySecrets(), ingest=ingest)
    asyncio.run(code("t", workspace=repo, delegation=delegation))

    resend = asyncio.run(ingest("observations", sent[-1]))

    assert [r.status for r in resend.records] == ["stored"]
    assert len(_run_records(storage)) == 1


def test_refused_run_record_raises(tmp_path, repo, fake_cli):
    """A record the push adapter refuses is no kept run: the run raises `RunNotRecorded` rather than pass unrecorded."""
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)

    async def refuse(adapter: str, records: list[dict[str, Any]]):
        return type("Result", (), {"records": [type("Outcome", (), {"status": "refused", "reason": "no"})()]})()

    delegation = _delegation(bundle, storage, tmp_path, MemorySecrets(), ingest=refuse)
    with pytest.raises(RunNotRecorded, match="refused"):
        asyncio.run(code("t", workspace=repo, delegation=delegation))

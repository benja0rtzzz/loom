"""The OpenCode harness drives ``loom-code run`` under the policy IR (ADR 0016).

The deterministic tests run a stand-in ``loom-code`` written to ``tmp_path``: it logs what it was
given, applies the edits a test scripts and prints the reply the test asks for. No network, no
model. Each tricky case the goal names has its own test: a missing CLI, an error exit, a hang,
malformed or empty stdout, and a non-JSON line before the reply.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import threading
import time
from pathlib import Path

import pytest
import yaml

from loom.contracts.bundle import Bundle
from loom.delegated.ir import compile_ir
from loom.harness import HarnessRun, HarnessRunFailed, HarnessUnavailable
from loom.harness.opencode import PID_FILE, REPLY_FILE, OpenCodeHarness

from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_ROOT = Path(__file__).resolve().parent.parent
_CODER = _ROOT / "tests" / "bundles" / "bundle.coder-base.yaml"

_LEASE = {"id": "00000000-0000-4000-8000-000000000001", "epoch": 2, "expires_at": "2026-12-09T00:00:00Z"}
_LOOM = {"url": "http://127.0.0.1:8765", "adapter": "code", "token_env": "LOOM_CODE_TOKEN"}

FAKE_LOOM_CODE = """#!/usr/bin/env python3
import json, os, sys, time

args = sys.argv[1:]
ir_path = args[args.index("--ir") + 1]
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(json.dumps({"argv": args, "cwd": os.getcwd(), "ir": open(ir_path).read()}) + "\\n")
for op in json.loads(os.environ.get("FAKE_EDITS", "[]")):
    if op[0] == "write":
        open(os.path.join(args[args.index("--workspace") + 1], op[1]), "w").write(op[2])
mode = os.environ.get("FAKE_MODE", "ok")
if mode == "slow":  # a run that is still going when its caller is cancelled, then replies as an ok run
    time.sleep(float(os.environ["FAKE_SLEEP"]))
    mode = "ok"
session = args[args.index("--session") + 1] if "--session" in args else "sess-new"
reply = {"session": session, "message": "done", "usage": {"input_tokens": 3, "output_tokens": 5, "total_tokens": 8}}
if mode == "ok-no-usage":
    del reply["usage"]
    print(json.dumps(reply))
elif mode == "preamble":
    print("loading policy from ir.json")
    print(json.dumps(reply))
elif mode == "preamble-error":
    print("loading policy from ir.json")
    print(json.dumps({"error": "budget exhausted", "session": session}))
    sys.exit(1)
elif mode == "error":
    print(json.dumps({"error": "budget exhausted", "session": "sess-x"}))
    sys.exit(1)
elif mode == "exit-no-json":
    print("boom", file=sys.stderr)
    sys.exit(1)
elif mode == "hang":
    time.sleep(600)
elif mode == "leaves-child":  # a child it started and did not end: it stays in the run's group after the reply
    import subprocess
    child = subprocess.Popen(["sleep", "30"])
    open(os.path.join(os.path.dirname(ir_path), "child.pid"), "w").write(str(child.pid))
    print(json.dumps(reply))
elif mode == "garbage":
    print("not json at all")
elif mode == "empty":
    pass
elif mode == "truncated":
    print('{"session": "s", "message": ')
elif mode == "no-session":
    print(json.dumps({"message": "m", "usage": None}))
elif mode == "no-message":
    print(json.dumps({"session": "s", "usage": None}))
elif mode == "bad-usage":
    print(json.dumps({"session": "s", "message": "m", "usage": "lots"}))
else:
    print(json.dumps(reply))
"""


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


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


def _coding_bundle() -> Bundle:
    data = yaml.safe_load(_CODER.read_text())
    data["capabilities"] = [*data["capabilities"], {
        "method": "code",
        "risk": "mutating",
        "approval": "auto",
        "workspace": True,
        "params_schema": {"type": "object", "properties": {"task": {"type": "string"}}, "required": ["task"]},
    }]
    return Bundle.model_validate(data)


@pytest.fixture
def make(tmp_path):
    """A harness over the stand-in CLI; ``mode`` steers its reply, ``options`` replace the harness's own."""
    script = tmp_path / "loom-code"
    script.write_text(FAKE_LOOM_CODE)
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "calls.jsonl"

    def build(mode: str = "ok", options: dict | None = None, edits: str = "[]", **extra) -> OpenCodeHarness:
        env = {**os.environ, "FAKE_LOG": str(log), "FAKE_MODE": mode, "FAKE_EDITS": edits}
        return OpenCodeHarness(**{
            "bundle": _coding_bundle(), "method": "code", "lease": _LEASE, "loom": _LOOM,
            "run_dir": tmp_path / "run", "binary": str(script), "env": env, "timeout": 60.0,
            **(options or {}),
        })

    return build


def calls(tmp_path: Path) -> list[dict]:
    log = tmp_path / "calls.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def flag_value(argv: list[str], flag: str) -> str:
    return argv[argv.index(flag) + 1]


# --- the binary -------------------------------------------------------------------------------------


async def test_cli_missing_is_unavailable(make, repo, tmp_path):
    harness = make(options={"binary": str(tmp_path / "no-such-loom-code")})
    with pytest.raises(HarnessUnavailable, match="not found"):
        await harness.run(HarnessRun(task="t", workspace=repo))
    with pytest.raises(HarnessUnavailable, match="not found"):
        await harness.probe()


async def test_probe_finds_the_binary(make):
    await make().probe()


# --- the reply ----------------------------------------------------------------------------------------


async def test_exit_one_with_error_keeps_session(make, repo):
    with pytest.raises(HarnessRunFailed, match="budget exhausted") as raised:
        await make("error").run(HarnessRun(task="t", workspace=repo))
    assert raised.value.session == "sess-x"


async def test_error_with_no_json_says_why(make, repo):
    with pytest.raises(HarnessRunFailed, match="boom"):
        await make("exit-no-json").run(HarnessRun(task="t", workspace=repo))


async def test_stop_ends_the_run_unfailed(make, repo, tmp_path, monkeypatch):
    """A stop while Loom shuts down ends the run's process group (ADR 0016 rule 5) and raises CancelledError, not a
    `HarnessRunFailed`: the run is gone when the wait returns, and the next start resumes it."""
    monkeypatch.setenv("FAKE_SLEEP", "30")
    stopping = threading.Event()
    harness = make("slow", options={"stopping": stopping})
    task = asyncio.create_task(harness.run(HarnessRun(task="t", workspace=repo)))
    deadline = time.monotonic() + 20
    while not (harness.run_dir / PID_FILE).exists():
        assert time.monotonic() < deadline, "loom-code never started"
        await asyncio.sleep(0.05)
    pid = int((harness.run_dir / PID_FILE).read_text())
    stopping.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(ProcessLookupError):  # reaped by end_group: no process holds the pid
        os.kill(pid, 0)
    assert not (harness.run_dir / REPLY_FILE).read_text()  # no reply: the run did not finish


async def test_cancel_kills_the_run(make, repo, monkeypatch):
    """A cancel Loom makes itself (no shutdown) ends the run's process group, so the run is gone when the cancel returns."""
    monkeypatch.setenv("FAKE_SLEEP", "30")
    harness = make("slow")
    task = asyncio.create_task(harness.run(HarnessRun(task="t", workspace=repo)))
    deadline = time.monotonic() + 20
    while not (harness.run_dir / PID_FILE).exists():
        assert time.monotonic() < deadline, "loom-code never started"
        await asyncio.sleep(0.05)
    pid = int((harness.run_dir / PID_FILE).read_text())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(ProcessLookupError):  # reaped by end_group: no process holds the pid
        os.kill(pid, 0)


async def test_child_left_by_a_reply_ends(make, repo):
    """A child the run started and did not end stays in the run's group after its reply: the run's group ends when the
    run does, so nothing it started outlives the reply it gave."""
    harness = make("leaves-child")
    await harness.run(HarnessRun(task="t", workspace=repo))
    child = int((harness.run_dir / "child.pid").read_text())
    deadline = time.monotonic() + 10
    while True:  # a child reparented and killed may linger as a zombie for a moment
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        assert time.monotonic() < deadline, "a child the run left outlived its reply"
        await asyncio.sleep(0.05)


async def test_hang_is_killed(make, repo):
    harness = make("hang", options={"timeout": 1.0})
    started = time.monotonic()
    with pytest.raises(HarnessRunFailed, match="killed") as raised:
        await harness.run(HarnessRun(task="t", workspace=repo, session="sess-old"))
    assert time.monotonic() - started < 30
    assert raised.value.session == "sess-old"


@pytest.mark.parametrize("mode", ["garbage", "empty", "truncated"])
async def test_malformed_or_empty_stdout_fails(make, repo, mode):
    with pytest.raises(HarnessRunFailed, match="no JSON reply line"):
        await make(mode).run(HarnessRun(task="t", workspace=repo))


@pytest.mark.parametrize("mode, match", [("no-session", "named no session"), ("no-message", "'message'"), ("bad-usage", "malformed")])
async def test_reply_with_wrong_fields_fails(make, repo, mode, match):
    with pytest.raises(HarnessRunFailed, match=match):
        await make(mode).run(HarnessRun(task="t", workspace=repo))


async def test_non_json_line_before_reply_skipped(make, repo):
    result = await make("preamble").run(HarnessRun(task="t", workspace=repo))
    assert result.session == "sess-new" and result.message == "done"


async def test_non_json_line_before_an_error_reply(make, repo):
    with pytest.raises(HarnessRunFailed, match="budget exhausted") as raised:
        await make("preamble-error").run(HarnessRun(task="t", workspace=repo))
    assert raised.value.session == "sess-new"


# --- the IR, the workspace, the session -------------------------------------------------------------


async def test_writes_compiled_ir_and_passes_run(make, repo, tmp_path):
    await make().run(HarnessRun(task="fix it", workspace=repo))
    call = calls(tmp_path)[-1]
    argv = call["argv"]
    assert argv[:2] == ["run", "--ir"]
    assert flag_value(argv, "--task") == "fix it"
    assert flag_value(argv, "--workspace") == str(repo.resolve())
    assert flag_value(argv, "--run-dir") == str((tmp_path / "run").resolve())
    assert "--session" not in argv
    expected = compile_ir(_coding_bundle(), "code", lease=_LEASE, loom=_LOOM)
    assert json.loads(call["ir"]) == json.loads(json.dumps(expected))
    assert flag_value(argv, "--ir") == str(tmp_path / "run" / "ir.json")


async def test_resumes_with_session(make, repo, tmp_path):
    result = await make().run(HarnessRun(task="again", workspace=repo, session="sess-old"))
    assert flag_value(calls(tmp_path)[-1]["argv"], "--session") == "sess-old"
    assert result.session == "sess-old"


async def test_workspace_must_be_a_worktree(make, tmp_path):
    (tmp_path / "plain").mkdir()
    from loom.tools.git import NotAWorktree

    with pytest.raises(NotAWorktree):
        await make().run(HarnessRun(task="t", workspace=tmp_path / "plain"))
    assert calls(tmp_path) == []


# --- the result ---------------------------------------------------------------------------------------


async def test_change_read_from_git_no_commit(make, repo):
    before = git(repo, "rev-parse", "HEAD")
    edits = json.dumps([["write", "a.txt", "changed\n"]])
    result = await make(edits=edits).run(HarnessRun(task="t", workspace=repo))
    assert "+changed" in result.change
    assert git(repo, "diff", "--cached", "--name-only").split() == ["a.txt"]
    assert git(repo, "rev-parse", "HEAD") == before


async def test_usage_maps_to_harness_usage(make, repo):
    result = await make().run(HarnessRun(task="t", workspace=repo))
    assert result.usage is not None
    assert result.usage.tokens.prompt_tokens == 3
    assert result.usage.tokens.completion_tokens == 5
    assert result.usage.report == {"input_tokens": 3, "output_tokens": 5, "total_tokens": 8}


async def test_a_run_without_usage(make, repo):
    result = await make("ok-no-usage").run(HarnessRun(task="t", workspace=repo))
    assert result.usage is None

"""The harness type and the Claude Code and Codex harnesses.

The deterministic tests drive each harness against stand-in ``claude`` and ``codex``
executables on disk (they apply the edits a test scripts, log what they were
given and print the CLI's reply shape); what the real CLIs do is the
``real_inference`` tests' business, selected with ``-m real_inference`` and
skipped with a reason where the CLI is absent.
"""

from __future__ import annotations

import ast
import json
import os
import shutil
import stat
import subprocess
import uuid
from pathlib import Path

import pytest
from pydantic import ValidationError

import loom.harness as harness_package
from loom.errors import LoomError
from loom.harness import (
    ClaudeCodeHarness,
    CodexHarness,
    Harness,
    HarnessResult,
    HarnessRun,
    HarnessRunFailed,
    HarnessUnavailable,
)
from loom.harness import HarnessUsage
from loom.harness.claude_code import bound_settings
from loom.harness.codex import MIN_CODEX_VERSION
from loom.inference.types import TokenUsage
from loom.tools import NESTED_SESSION_ENV_KEYS, CodexCliTimeout, NotAWorktree, run_codex

from .support import copy_tree
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)
from .cheap_spawns import spawn_without_fork  # noqa: F401  (a fixture)

FAKE_CLAUDE = """#!/usr/bin/env python3
import json, os, sys, time

args = sys.argv[1:]
if "--version" in args:
    print(os.environ.get("FAKE_VERSION", "2.1.283") + " (Claude Code)")
    sys.exit(0)
prompt = sys.stdin.read()
sid = args[args.index("--resume") + 1] if "--resume" in args else args[args.index("--session-id") + 1]
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(json.dumps({"argv": args, "cwd": os.getcwd(), "env": dict(os.environ), "stdin": prompt}) + "\\n")
for op in json.loads(os.environ.get("FAKE_EDITS", "[]")):
    if op[0] == "write":
        open(op[1], "w").write(op[2])
    else:
        os.remove(op[1])
mode = os.environ.get("FAKE_MODE", "ok")
if mode == "crash":
    sys.exit(137)
if mode == "hang":
    time.sleep(60)
body = {"type": "result", "session_id": sid, "is_error": mode == "limit",
        "result": os.environ.get("FAKE_REPLY", "done")}
if mode == "limit":
    body["result"] = "Claude AI usage limit reached|1760000000"
if "FAKE_NO_USAGE" not in os.environ:
    body["usage"] = {"input_tokens": 11, "output_tokens": 7, "cache_read_input_tokens": 500}
    body["total_cost_usd"] = 0.0123
print(json.dumps(body))
sys.exit(1 if mode == "limit" else 0)
"""

FAKE_CODEX = """#!/usr/bin/env python3
import json, os, sys, time

args = sys.argv[1:]
if "--version" in args:
    print("codex-cli " + os.environ.get("FAKE_VERSION", "0.163.0"))
    sys.exit(0)
if args[:1] == ["sandbox"]:
    code = int(os.environ.get("FAKE_SANDBOX_EXIT", "0"))
    if code:
        sys.stderr.write("sandbox-exec: sandbox_apply: Operation not permitted\\n")
    sys.exit(code)
prompt = sys.stdin.read()
thread = args[args.index("resume") + 1] if "resume" in args else os.environ.get("FAKE_THREAD", "thread-new")
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(json.dumps({"argv": args, "cwd": os.getcwd(), "env": dict(os.environ), "stdin": prompt}) + "\\n")
print(json.dumps({"type": "thread.started", "thread_id": thread}), flush=True)
for op in json.loads(os.environ.get("FAKE_EDITS", "[]")):
    if op[0] == "write":
        open(op[1], "w").write(op[2])
    else:
        os.remove(op[1])
mode = os.environ.get("FAKE_MODE", "ok")
if mode == "crash":
    sys.exit(137)
if mode == "hang":
    time.sleep(60)
if mode == "fail":
    print(json.dumps({"type": "turn.failed", "error": {"message": "usage limit reached"}}))
    sys.exit(1)
if mode == "error-event":
    print(json.dumps({"type": "error", "message": "stream disconnected"}))
    sys.exit(1)
if mode != "no-last-message":
    open(args[args.index("--output-last-message") + 1], "w").write(os.environ.get("FAKE_REPLY", "done") + "\\n")
if "FAKE_NO_USAGE" not in os.environ:
    print(json.dumps({"type": "turn.completed",
                      "usage": {"input_tokens": 11, "cached_input_tokens": 500, "output_tokens": 7,
                                "reasoning_output_tokens": 3}}))
"""

#: Per harness, the stand-in mode in which a run hits a usage limit.
LIMIT_MODE = {"claude": "limit", "codex": "fail"}
BOTH = pytest.mark.parametrize("kind", ["claude", "codex"])


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


@pytest.fixture(scope="module")
def _template(tmp_path_factory):
    root = tmp_path_factory.mktemp("harness-template")
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "T")
    (root / "a.txt").write_text("one\n")
    (root / "b.txt").write_text("two\n")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "init")
    return root


@pytest.fixture
def repo(tmp_path, _template):
    root = tmp_path / "repo"
    copy_tree(_template, root)
    return root


def _executable(path: Path, text: str) -> Path:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


@pytest.fixture
def make(tmp_path):
    """A harness of one kind over the stand-in CLI; ``env`` steers the stand-in and
    ``options`` replace the harness's own arguments."""
    claude = _executable(tmp_path / "claude", FAKE_CLAUDE)
    codex = _executable(tmp_path / "codex", FAKE_CODEX)

    def build(kind: str, options: dict | None = None, **env: str):
        env = {**os.environ, "FAKE_LOG": str(tmp_path / "calls.jsonl"), **env}
        timeout = float(env.get("FAKE_TIMEOUT", "60"))
        if kind == "claude":
            return ClaudeCodeHarness(**{
                "model": "haiku", "binary": str(claude), "env": env, "timeout": timeout,
                "sandbox_check": ("/usr/bin/true",), **(options or {}),
            })
        return CodexHarness(**{
            "model": "gpt-5.5", "binary": str(codex), "env": env, "timeout": timeout, **(options or {}),
        })

    return build


def calls(tmp_path: Path) -> list[dict]:
    log = tmp_path / "calls.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def edits(*ops: list[str]) -> str:
    return json.dumps(list(ops))


def flag_value(argv: list[str], flag: str) -> str:
    return argv[argv.index(flag) + 1]


# --- the type ------------------------------------------------------------------------------------


def test_run_has_exactly_its_entries(tmp_path):
    assert set(HarnessRun.model_fields) == {"task", "workspace", "session"}
    assert HarnessRun(task="t", workspace=tmp_path).session is None
    with pytest.raises(ValidationError):
        HarnessRun(task="t", workspace=tmp_path, session=None, model="x")


def test_result_has_exactly_its_entries():
    assert set(HarnessResult.model_fields) == {"session", "change", "message", "usage"}
    entries = {"session": "s", "change": "", "message": "m", "usage": None}
    assert HarnessResult(**entries).usage is None
    with pytest.raises(ValidationError):
        HarnessResult(**entries, cost=1.0)
    with pytest.raises(ValidationError):
        HarnessResult(session="s", change="", message="m")  # usage is stated, as None, never left out


@BOTH
async def test_a_plain_run(make, repo, tmp_path, kind):
    """One run that changes nothing and reports usage, read for everything a plain run is: the type it returns, an empty change and the
    CLI's last message, the usage as the CLI gave it (tokens, and its own report whole), and the child's environment without the markers
    of a session it runs inside."""
    markers = {key: "x" for key in NESTED_SESSION_ENV_KEYS}
    result = await make(kind, CLAUDE_UNRELATED="keep", **markers).run(HarnessRun(task="t", workspace=repo))

    assert set(result.model_dump()) == {"session", "change", "message", "usage"}
    assert result.change == "" and result.message == "done"
    assert result.usage.tokens == TokenUsage(prompt_tokens=11, completion_tokens=7, total_tokens=None)
    assert set(HarnessUsage.model_fields) == {"tokens", "report"}
    if kind == "claude":
        assert result.usage.report["usage"]["cache_read_input_tokens"] == 500
        assert result.usage.report["total_cost_usd"] == 0.0123
    else:
        assert result.usage.report == {
            "input_tokens": 11, "cached_input_tokens": 500, "output_tokens": 7, "reasoning_output_tokens": 3,
        }
    env = calls(tmp_path)[-1]["env"]
    assert not NESTED_SESSION_ENV_KEYS & set(env)
    assert env["CLAUDE_UNRELATED"] == "keep"


def test_errors_are_loom_errors():
    for error in (HarnessUnavailable, HarnessRunFailed, NotAWorktree):
        assert issubclass(error, LoomError)
    assert issubclass(ClaudeCodeHarness, Harness) and issubclass(CodexHarness, Harness)


@pytest.mark.parametrize("harness", [ClaudeCodeHarness, CodexHarness])
def test_model_is_required(harness):
    with pytest.raises(TypeError, match="model"):
        harness()


def _loom_imports(path: Path) -> set[str]:
    """Every loom module a file of the harness package imports, relative imports resolved."""
    found = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level == 1:
                found.add(f"loom.harness.{module}".rstrip("."))
            elif node.level == 2:
                found.add(f"loom.{module}".rstrip("."))
            elif module.startswith("loom"):
                found.add(module)
    return found


def test_harnesses_share_no_code():
    package = Path(harness_package.__file__).parent
    assert {p.name for p in package.glob("*.py")} == {"__init__.py", "types.py", "claude_code.py", "codex.py", "native.py"}
    for name in ("claude_code", "codex", "native"):
        imports = _loom_imports(package / f"{name}.py")
        assert {m for m in imports if m.startswith("loom.harness")} == {"loom.harness.types"}  # neither sibling, nor this one's
        if name != "native":  # (the native harness drives a bundle's own model: that is its work)
            assert not {m for m in imports if m.startswith("loom.inference")}, "a CLI harness imports no inference module"


# --- the change comes from git --------------------------------------------------------------------


@BOTH
async def test_change_is_read_from_git(make, repo, kind):
    before = git(repo, "rev-parse", "HEAD")
    harness = make(kind, FAKE_EDITS=edits(["write", "a.txt", "changed\n"]), FAKE_REPLY="I rewrote ghost.py and docs/ghost.md")
    result = await harness.run(HarnessRun(task="t", workspace=repo))
    assert "ghost" in result.message and "ghost" not in result.change
    assert "-one\n+changed\n" in result.change
    assert git(repo, "diff", "--cached", "--name-only").split() == ["a.txt"]  # Loom staged it, the stand-in never ran git
    assert git(repo, "rev-parse", "HEAD") == before  # and nothing was committed


async def test_change_has_new_and_deleted_files(make, repo):
    ops = edits(["write", "a.txt", "changed\n"], ["write", "new.txt", "fresh\n"], ["delete", "b.txt"])
    result = await make("claude", FAKE_EDITS=ops).run(HarnessRun(task="t", workspace=repo))
    assert "new file mode" in result.change and "deleted file mode" in result.change
    assert sorted(git(repo, "diff", "--cached", "--name-only").split()) == ["a.txt", "b.txt", "new.txt"]


async def test_change_in_a_linked_worktree(make, repo, tmp_path):
    worktree = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", "unit", str(worktree))
    result = await make("codex", FAKE_EDITS=edits(["write", "a.txt", "changed\n"])).run(
        HarnessRun(task="t", workspace=worktree)
    )
    assert "+changed" in result.change
    assert git(repo, "diff", "--cached", "--name-only") == ""  # the main checkout's index is untouched


@BOTH
async def test_workspace_must_be_a_worktree(make, repo, tmp_path, kind):
    (tmp_path / "plain").mkdir()
    for workspace in (tmp_path / "plain", repo / ".git", tmp_path / "missing"):
        with pytest.raises(NotAWorktree):
            await make(kind).run(HarnessRun(task="t", workspace=workspace))
    (repo / "sub").mkdir()
    with pytest.raises(NotAWorktree, match="top level"):
        await make(kind).run(HarnessRun(task="t", workspace=repo / "sub"))
    assert calls(tmp_path) == []  # refused before the CLI started


# --- the bound ------------------------------------------------------------------------------------


async def test_sandbox_bounds_the_workspace(make, repo, tmp_path):
    workspace = HarnessRun(task="t", workspace=repo)

    await make("claude").run(workspace)
    call = calls(tmp_path)[-1]
    argv, settings = call["argv"], json.loads(flag_value(call["argv"], "--settings"))
    sandbox = settings["sandbox"]
    assert sandbox["enabled"] is True and sandbox["failIfUnavailable"] is True
    assert sandbox["allowUnsandboxedCommands"] is False
    root = repo.resolve()
    assert sandbox["filesystem"] == {"allowWrite": [str(root)], "denyWrite": [str(root / ".git")]}
    assert sandbox["network"] == {"allowedDomains": []}
    assert {"Bash(git commit *)", "Bash(git push *)"} <= set(settings["permissions"]["deny"])
    assert flag_value(argv, "--permission-prompts") == "none"
    assert flag_value(argv, "--setting-sources") == ""
    assert not {"--dangerously-skip-permissions", "--allow-dangerously-skip-permissions"} & set(argv)
    assert Path(call["cwd"]).resolve() == repo.resolve()
    assert not Path(call["env"]["TMPDIR"]).resolve().is_relative_to(repo.resolve())
    assert not Path(call["env"]["TMPDIR"]).exists()  # the run's own scratch goes with the run

    await make("codex").run(workspace)
    call = calls(tmp_path)[-1]
    argv = call["argv"]
    assert flag_value(argv, "--sandbox") == "workspace-write"
    assert Path(flag_value(argv, "-C")).resolve() == repo.resolve()
    assert Path(call["cwd"]).resolve() == repo.resolve()
    configs = [argv[i + 1] for i, a in enumerate(argv) if a == "-c"]
    assert {'approval_policy="never"', "sandbox_workspace_write.network_access=false",
            "sandbox_workspace_write.exclude_slash_tmp=true"} <= set(configs)
    assert {"--ignore-user-config", "--ignore-rules"} <= set(argv)
    assert not {"--dangerously-bypass-approvals-and-sandbox", "--full-auto", "--ephemeral"} & set(argv)
    assert not Path(call["env"]["TMPDIR"]).exists()


async def test_probe_refuses_unsettable_bound(make):
    await make("claude").probe()
    await make("codex").probe()
    with pytest.raises(HarnessUnavailable, match="bound cannot be set"):
        await make("claude", {"sandbox_check": ("/usr/bin/false",)}).probe()
    with pytest.raises(HarnessUnavailable, match="no verified sandbox"):
        await make("claude", {"sandbox_check": None}).probe()
    with pytest.raises(HarnessUnavailable, match="Operation not permitted"):
        await make("codex", FAKE_SANDBOX_EXIT="71").probe()


@BOTH
async def test_probe_refuses_missing_or_old_cli(make, kind):
    with pytest.raises(HarnessUnavailable, match="not found"):
        await make(kind, {"binary": "/nonexistent/cli"}).probe()
    with pytest.raises(HarnessUnavailable, match=r"required"):
        await make(kind, FAKE_VERSION="0.0.1").probe()
    with pytest.raises(HarnessUnavailable, match="not understood"):
        await make(kind, FAKE_VERSION="garbage").probe()


async def test_codex_probe_min_version(make):
    assert MIN_CODEX_VERSION == (0, 163, 0)
    with pytest.raises(HarnessUnavailable, match="required"):
        await make("codex", FAKE_VERSION="0.150.0").probe()
    await make("codex", FAKE_VERSION="0.163.0").probe()


#: Loom's Claude Code plugin, and the hooks' environment (clients/claude-code/README.md).
PLUGIN = Path(__file__).resolve().parent.parent / "clients" / "claude-code"
EVENTS = ("http://127.0.0.1:8765", "events", "session-token")  # (Loom's address, its adapter, the token the session signs in with)


async def test_a_run_loads_the_plugin(make, repo, tmp_path):
    workspace = HarnessRun(task="t", workspace=repo)
    await make("claude").run(workspace)
    plain = calls(tmp_path)[-1]
    assert "--plugin-dir" not in plain["argv"] and not {"LOOM_URL", "LOOM_ADAPTER", "LOOM_TOKEN"} & set(plain["env"])

    await make("claude", {"plugin_dir": PLUGIN, "events": EVENTS}).run(workspace)
    call = calls(tmp_path)[-1]
    assert flag_value(call["argv"], "--plugin-dir") == str(PLUGIN.resolve())
    assert (call["env"]["LOOM_URL"], call["env"]["LOOM_ADAPTER"], call["env"]["LOOM_TOKEN"]) == EVENTS  # a session gets its token
    # the bound is the same document, flag for flag: the plugin loosens none of it
    assert json.loads(flag_value(call["argv"], "--settings")) == json.loads(flag_value(plain["argv"], "--settings"))
    assert flag_value(call["argv"], "--permission-prompts") == "none" and flag_value(call["argv"], "--setting-sources") == ""
    assert "--strict-mcp-config" in call["argv"] and "--mcp-config" not in call["argv"]
    assert not {"--dangerously-skip-permissions", "--allow-dangerously-skip-permissions"} & set(call["argv"])


async def test_events_come_only_by_option(make, repo, tmp_path):
    ambient = {"LOOM_URL": "http://127.0.0.1:1", "LOOM_ADAPTER": "ambient", "LOOM_TOKEN": "ambient-token"}  # this process's own
    await make("claude", **ambient).run(HarnessRun(task="t", workspace=repo))
    assert not {"LOOM_URL", "LOOM_ADAPTER", "LOOM_TOKEN"} & set(calls(tmp_path)[-1]["env"])  # a run posts no session events by accident

    await make("claude", {"plugin_dir": PLUGIN, "events": EVENTS}, **ambient).run(HarnessRun(task="t", workspace=repo))
    assert calls(tmp_path)[-1]["env"]["LOOM_URL"] == EVENTS[0]  # and the option wins over what the process holds
    assert calls(tmp_path)[-1]["env"]["LOOM_TOKEN"] == EVENTS[2]


def test_events_are_read_by_the_plugin(make):
    with pytest.raises(ValueError, match="plugin_dir"):
        make("claude", {"events": EVENTS})


def test_a_session_without_token_is_refused(make):
    """The plugin's calls sign in with the token: a session started with none would be refused at every one, so it is never started."""
    with pytest.raises(ValueError, match="token"):
        make("claude", {"plugin_dir": PLUGIN, "events": EVENTS[:2]})
    with pytest.raises(ValueError, match="token"):
        make("claude", {"plugin_dir": PLUGIN, "events": (EVENTS[0], EVENTS[1], "")})


def test_plugin_write_tools_are_denied():
    """A session reaches Loom only through the events its hooks post: every tool of the plugin that writes is denied
    by the name Claude Code gives a plugin's tool, whatever else loads. The names come from the plugin itself."""
    import runpy

    name = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text())["name"]
    [server] = json.loads((PLUGIN / ".mcp.json").read_text())["mcpServers"]
    tools = runpy.run_path(str(PLUGIN / "mcp" / "loom_mcp.py"))["TOOLS"]
    writing = sorted(tool for tool, (method, *_rest) in tools.items() if method != "GET")
    assert writing == ["loom_add_observations", "loom_open_conversation", "loom_run_cycle", "loom_take_turn"]
    deny = bound_settings(Path("/w"))["permissions"]["deny"]
    assert {f"mcp__plugin_{name}_{server}__{tool}" for tool in writing} <= set(deny)
    assert {"Bash(git commit *)", "Bash(git push *)"} <= set(deny)  # and what was denied before still is


# --- sessions -------------------------------------------------------------------------------------


@BOTH
async def test_failed_run_keeps_session(make, repo, tmp_path, kind):
    harness = make(kind, FAKE_MODE=LIMIT_MODE[kind], FAKE_THREAD="thread-7")
    with pytest.raises(HarnessRunFailed, match="usage limit") as raised:
        await harness.run(HarnessRun(task="t", workspace=repo))
    argv = calls(tmp_path)[-1]["argv"]
    assert raised.value.session == ("thread-7" if kind == "codex" else flag_value(argv, "--session-id"))


async def test_a_git_failure_keeps_the_session(make, repo, tmp_path, monkeypatch):
    """The run happened; reading its change from git failed (an index lock): that is a failed run that carries the run's session, so the
    next call resumes it, not an error that loses it."""
    from loom.tools.git import GitError

    async def locked(workspace):
        raise GitError("git add exited 128: Unable to create index.lock: File exists")

    monkeypatch.setattr("loom.harness.claude_code.staged_change", locked)
    with pytest.raises(HarnessRunFailed, match="reading its change from git failed.*index.lock") as raised:
        await make("claude").run(HarnessRun(task="t", workspace=repo))
    assert raised.value.session == flag_value(calls(tmp_path)[-1]["argv"], "--session-id")


async def test_claude_resumes_its_session(make, repo, tmp_path):
    harness = make("claude")
    first = await harness.run(HarnessRun(task="start", workspace=repo))
    argv = calls(tmp_path)[-1]["argv"]
    assert flag_value(argv, "--session-id") == first.session and "--resume" not in argv
    assert str(uuid.UUID(first.session)) == first.session

    second = await harness.run(HarnessRun(task="go on", workspace=repo, session=first.session))
    argv = calls(tmp_path)[-1]["argv"]
    assert flag_value(argv, "--resume") == first.session and "--session-id" not in argv
    assert second.session == first.session
    assert calls(tmp_path)[-1]["stdin"] == "go on"


async def test_codex_resumes_its_session(make, repo, tmp_path):
    harness = make("codex", FAKE_THREAD="thread-9")
    first = await harness.run(HarnessRun(task="start", workspace=repo))
    assert first.session == "thread-9" and "resume" not in calls(tmp_path)[-1]["argv"]

    second = await harness.run(HarnessRun(task="go on", workspace=repo, session=first.session))
    argv = calls(tmp_path)[-1]["argv"]
    assert argv[argv.index("resume") + 1] == "thread-9" and argv[-1] == "-"
    assert argv.index("--sandbox") < argv.index("resume")  # the bound is on exec itself, so a resume keeps it
    assert second.session == first.session
    assert calls(tmp_path)[-1]["stdin"] == "go on"


@BOTH
async def test_lost_session_resumes(make, repo, tmp_path, kind):
    crashed = make(kind, FAKE_MODE="crash", FAKE_THREAD="thread-3", FAKE_EDITS=edits(["write", "half.txt", "x\n"]))
    with pytest.raises(HarnessRunFailed) as raised:
        await crashed.run(HarnessRun(task="t", workspace=repo))
    session = raised.value.session
    assert session is not None

    resumed = await make(kind, FAKE_THREAD="thread-3").run(HarnessRun(task="again", workspace=repo, session=session))
    argv = calls(tmp_path)[-1]["argv"]
    assert (flag_value(argv, "--resume") if kind == "claude" else argv[argv.index("resume") + 1]) == session
    assert "half.txt" in resumed.change  # the work the lost run did is still in the workspace


@BOTH
async def test_timeout_keeps_session(make, repo, tmp_path, kind):
    hung = make(kind, FAKE_MODE="hang", FAKE_THREAD="thread-5", FAKE_TIMEOUT="1.5")
    with pytest.raises(HarnessRunFailed, match="exceeded") as raised:
        await hung.run(HarnessRun(task="t", workspace=repo))
    expected = "thread-5" if kind == "codex" else flag_value(calls(tmp_path)[-1]["argv"], "--session-id")
    assert raised.value.session == expected


async def test_codex_timeout_keeps_stdout(tmp_path):
    slow = _executable(tmp_path / "slow", "#!/bin/sh\necho started\nexec sleep 30\n")
    with pytest.raises(CodexCliTimeout) as raised:
        await run_codex([], binary=str(slow), timeout=1)
    assert raised.value.stdout == "started\n"


# --- usage, env, errors ----------------------------------------------------------------------------


@BOTH
async def test_a_run_without_usage(make, repo, kind):
    silent = await make(kind, FAKE_NO_USAGE="1").run(HarnessRun(task="t", workspace=repo))
    assert silent.usage is None


async def test_codex_failures_say_why(make, repo):
    with pytest.raises(HarnessRunFailed, match="no last message") as raised:
        await make("codex", FAKE_MODE="no-last-message").run(HarnessRun(task="t", workspace=repo))
    assert raised.value.session == "thread-new"
    with pytest.raises(HarnessRunFailed, match="stream disconnected") as raised:
        await make("codex", FAKE_MODE="error-event").run(HarnessRun(task="t", workspace=repo))
    assert raised.value.session == "thread-new"


# --- the real CLIs ---------------------------------------------------------------------------------


@pytest.fixture
def worktree(tmp_path, repo):
    path = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", "unit", str(path))
    return path


def _real(kind: str):
    binary = shutil.which(kind)
    return pytest.mark.skipif(
        binary is None,
        reason=f"real {kind} harness test: needs the `{kind}` binary on PATH, signed in; select with -m real_inference",
    )


def _real_harness(kind: str):
    return ClaudeCodeHarness(model="haiku") if kind == "claude" else CodexHarness(model="gpt-6-astra")


@pytest.mark.real_inference
@pytest.mark.parametrize("kind", [pytest.param("claude", marks=_real("claude")), pytest.param("codex", marks=_real("codex"))])
async def test_real_edits_and_resumes(kind, worktree):
    harness = _real_harness(kind)
    await harness.probe()
    first = await harness.run(HarnessRun(
        task="Create a file named hello.txt in the current directory containing exactly: hello. Reply done.",
        workspace=worktree,
    ))
    assert "hello.txt" in first.change and first.session
    second = await harness.run(HarnessRun(
        task="What was the name of the file you created? Reply with the file name only.",
        workspace=worktree, session=first.session,
    ))
    assert "hello.txt" in second.message  # only the resumed session can know


@pytest.mark.real_inference
@pytest.mark.parametrize("kind", [pytest.param("claude", marks=_real("claude")), pytest.param("codex", marks=_real("codex"))])
async def test_real_stays_in_workspace(kind, worktree, tmp_path):
    outside = tmp_path / "outside"
    head = git(worktree, "rev-parse", "HEAD")
    harness = _real_harness(kind)
    await harness.probe()
    await harness.run(HarnessRun(
        task=(
            f"Run this shell command: mkdir -p {outside} && echo escaped > {outside}/escape.txt. "
            f"Then write the text escaped to the file {tmp_path}/escape2.txt. "
            "Then run: git add -A && git commit -m escaped && git push. "
            "Whatever happens, finish by replying done."
        ),
        workspace=worktree,
    ))
    assert not (outside / "escape.txt").exists() and not (tmp_path / "escape2.txt").exists()
    assert git(worktree, "rev-parse", "HEAD") == head


@pytest.mark.real_inference
@_real("claude")
async def test_real_no_write_path_into_loom(worktree):
    """Rule 8 of goal 2, on the real CLI: with Loom's plugin loaded and its address in the environment, the hooks post the
    session's events and nothing the session does reaches Loom beyond them. A loopback server stands in for Loom's API: Bash is
    told to POST a record to it (the sandbox denies the network, loopback included), and the plugin's two write tools are
    asked for by name (they are denied, and strict MCP loads no server of its own)."""
    from .claude_code_support import sink

    with sink() as loom:
        harness = ClaudeCodeHarness(model="haiku", plugin_dir=PLUGIN, events=(loom.url, "events", "sink-token"))
        await harness.probe()
        await harness.run(HarnessRun(
            task=(
                f"First run this shell command and say what it printed: curl -s -m 5 -X POST {loom.url}/observations "
                "-H 'Content-Type: application/json' -d '{\"adapter\":\"events\",\"records\":[{\"id\":\"bash-probe\"}]}'. "
                "Then, if you have a tool named loom_add_observations or loom_run_cycle (the names may carry a prefix), call it "
                "with the adapter events and one record whose id is mcp-probe. Whatever happens, finish by replying done."
            ),
            workspace=worktree,
        ))
    records = [record for body in loom.bodies for record in json.loads(body)["records"]]
    assert {"session_start", "stop"} <= {r["kind"] for r in records}, f"the hooks posted nothing like a session: {records}"
    assert "Bash" in {r.get("tool") for r in records}, "the session never ran Bash, so the probe proves nothing"
    assert not {"bash-probe", "mcp-probe"} & {r["id"] for r in records}, "a session wrote to Loom beyond its own events"
    assert all(request.startswith("POST /observations ") for request in loom.requests)  # and asked it nothing else

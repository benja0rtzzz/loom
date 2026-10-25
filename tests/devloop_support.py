"""Rigs for the dev loop's tests (`tests/bundles/bundle.devloop*.yaml`, `src/loom_devloop/`): the stand-ins of what a real loop
reaches, and `World`, the real parent (the API server's own `main()`, with its worker and reviewer children running inside it) over a
temporary repository with a bare origin.

The stand-ins: `Claude`, a function that stands where the `claude` program stands (`run_claude`): it is the parent's and the
children's model (it answers each model call with the next reply a test queued for that role) and the harness the workers and
reviewers run (it applies the edits a test queued in the worktree it is given, logs what it was given, answers in the CLI's reply
shape). The launch of the program itself is `tests/test_harness.py`'s. GitHub's REST API, served on a loopback port in GitHub's shapes
and read by the REAL GitHub tap; the real git and suite-results taps behind the names the bundle gives them; and `uv`, which runs
pytest itself and hands everything else to the real one. The doors are the real ones, over `GH` and `DANGER_BIN` stubs
(`tests/doors.py`). Not a test module: pytest collects nothing here.
"""

from __future__ import annotations

import asyncio
import copy
import functools
import importlib.util
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import yaml
from fastapi import FastAPI

from loom.adapters.gate import NormalizeGate
from loom.api import create_app
from loom.api import __main__ as api_main_module
from loom.api.__main__ import main as api_main
from loom.core import __main__ as core_main_module
from loom.config import load_bundle
from loom.contracts import ActionProposal, ApprovalMode, Bundle, OnConflict, Principal, PrincipalKind
from loom.core import Commands, Supervision, Supervisor, run_cycle
from loom.core.children import SupervisedRegistry
from loom.core.runner import Launch, Runner as Runner_, Started, _lock_held
from loom.harness import ClaudeCodeHarness
from loom.safety.executor import Executor
from loom.safety.gate import evaluate_gate
from loom.safety.registry import Registry
from loom.storage import SqliteStorageBackend, workspace_dir
from loom.tools.children import Parent
from loom.tools.claude_cli import ClaudeResult
from loom.util.time import now_utc
from loom_devloop import proc, records, sandbox

from .children_support import Host, left_running, open_store, serving
from .support import copy_tree
from .doors import BUDGET_FILE, CHECKLIST, GOOD_VIEW, MAIN_PYPROJECT, Lane, Memory, clean_env, issue_body, pr_land, pr_open, run_door
from .test_core_loop import _ScriptedTransport as Scripted

ROOT = Path(__file__).resolve().parent.parent
BUNDLES = ROOT / "tests" / "bundles"
PARENT = BUNDLES / "bundle.devloop.yaml"
UNIT = "harness/2-demo"  # the unit a test world works: <lane>/<N>-<slug>
WORKTREE = "harness-2-demo"
LANE_DOC = "# Lane: harness\n\n**Goal:** a test lane.\n\n**Scope:** `src/`, `docs/instructions/`, tests.\n**Restriction:** open.\n"
GOAL_TITLE = "The dev loop on Claude Code"
GOAL_BRANCH = "goal/2-the-dev-loop-on-claude-code"

QUIET = {"proposals": [], "output": {"recommendation": "nothing", "rationale": "nothing to do"}}
RULE_SOURCES = [".githooks/commit-msg", "scripts/pr_open.py", "kinds.toml"]  # where the commit rules a worker is told are read from


def proposal(method: str, **params: Any) -> dict[str, Any]:
    """A model reply that proposes one capability."""
    return {"proposals": [{"method": method, "params": params, "rationale": "r"}], "output": {"recommendation": method, "rationale": "r"}}


def together(*replies: dict[str, Any]) -> dict[str, Any]:
    """One model reply that proposes everything the replies given propose, in their order."""
    return {"proposals": [p for reply in replies for p in reply["proposals"]], "output": {"recommendation": "several", "rationale": "r"}}


def start_worker(unit: str = UNIT, lines: list[str] | None = None) -> dict[str, Any]:
    lane, _, slug = unit.partition("/")
    task = {"kind": "task", "unit": unit, "lane": lane, "goal": 2, "worktree": unit.replace("/", "-"), "lines": lines or [CHECKLIST[0]]}
    return proposal("start_worker", child="worker", tag=unit.replace("/", "-"), task=[task])


def work(unit: str = UNIT, lines: list[str] | None = None, **more: Any) -> dict[str, Any]:
    lane = unit.partition("/")[0]
    return proposal("work", unit=unit, lane=lane, goal=2, lines=lines or [CHECKLIST[0]], **more)


def review_request() -> dict[str, Any]:
    return proposal("review", child="reviewer", task=[{"kind": "review_request"}])


def bounce(findings: list[str], unit: str = UNIT, lines: list[str] | None = None) -> dict[str, Any]:
    lane = unit.partition("/")[0]
    task = {"kind": "bounce", "unit": unit, "lane": lane, "goal": 2, "worktree": unit.replace("/", "-"), "lines": lines or [CHECKLIST[0]], "findings": findings}
    return proposal("bounce", child="worker", tag=unit.replace("/", "-"), task=[task])


def verdict_of(findings: list[str]) -> str:
    """A judge's final message: the JSON verdict it was asked for."""
    return json.dumps({"findings": findings, "mutations": ["dropped the guard"]})


def the_report(covers: list[str] | None = None, message: str | None = None) -> str:
    """A worker's final message: the JSON report it was asked for."""
    return json.dumps({
        "message": message or "feat(#2): a demo\n\nWhy: the demo.\nRisk: a wrong guard fails its test.",
        "covers": covers or [CHECKLIST[0]], "mutation": "dropped the guard; test_demo failed",
    })


DEMO_EDITS = [["write", "src/demo.py", "VALUE = 1\n"], ["write", "tests/test_demo.py", "def test_demo():\n    assert True\n"]]

# --- the stand-in `claude` ----------------------------------------------------------------------------------------------------

class Claude:
    """A function that stands where the `claude` program stands (`run_claude`, which the model transport and the Claude Code harness both
    call), for tests that are not about launching the program. `queue(name, *items)` scripts it, `calls(name)` reads what it was given.

    A call that carries `--settings` is a harness run: the next item of `harness-work` (or `harness-review`, in a scratch worktree
    named `review-...`) says what happens in the worktree it is given (`edits`: writes and removals; `peek`: files to read back; `run`:
    commands to log the answer of; `hold_index`; `wait_for`: a file a test creates to let it go), how it ends (`mode`: ok, crash, limit)
    and what it says (`reply`). Any other call is a model call: the next `model-parent`, `model-worker` or `model-reviewer` item, by
    the role its system prompt names, is its reply. `--version` answers as the program does."""

    def __init__(self) -> None:
        self._queues: dict[str, list[dict[str, Any]]] = {}
        self._taken: dict[str, int] = {}
        self._log: dict[str, list[dict[str, Any]]] = {}

    def queue(self, name: str, *items: dict[str, Any]) -> None:
        self._queues.setdefault(name, []).extend(items)

    def calls(self, name: str) -> list[dict[str, Any]]:
        return list(self._log.get(name, []))

    def install(self, monkeypatch) -> Claude:
        """In place of the program, in the model transport and the harness. The harness also probes that the OS sandbox can be applied,
        which a stand-in cannot answer and a test run may itself be inside one: that one check becomes `/usr/bin/true`."""
        monkeypatch.setattr("loom.inference.claude.run_claude", self)
        monkeypatch.setattr("loom.harness.claude_code.run_claude", self)
        monkeypatch.setitem(ClaudeCodeHarness.__init__.__kwdefaults__, "sandbox_check", ("/usr/bin/true",))
        return self

    def _pop(self, name: str) -> dict[str, Any] | None:
        taken = self._taken.get(name, 0)
        self._taken[name] = taken + 1
        queue = self._queues.get(name, [])
        return queue[taken] if taken < len(queue) else None

    def _record(self, name: str, entry: dict[str, Any]) -> None:
        self._log.setdefault(name, []).append(entry)

    async def __call__(self, args, *, stdin=None, binary="claude", cwd=None, env=None, timeout=None, check=True) -> ClaudeResult:
        args = list(args)
        if "--version" in args:
            return ClaudeResult("2.1.283 (Claude Code)\n", "", 0)
        if "--settings" in args:
            return await self._harness(args, stdin or "", cwd or os.getcwd(), env or {})
        system = args[args.index("--system-prompt") + 1]
        role = "reviewer" if "dev-loop reviewer" in system else "worker" if "dev-loop worker" in system else "parent"
        item = self._pop("model-" + role) or QUIET
        resumed = "--resume" in args
        named = "--resume" if resumed else "--session-id"  # (a model that keeps a session begins one or resumes one)
        self._record("model", {"role": role, "model": args[args.index("--model") + 1], "system": system, "prompt": stdin,
                               "session": args[args.index(named) + 1] if named in args else None, "resumed": resumed})
        body = {"type": "result", "is_error": False, "result": json.dumps(item), "usage": {"input_tokens": 3, "output_tokens": 2}}
        return ClaudeResult(json.dumps(body), "", 0)

    async def _harness(self, args: list[str], prompt: str, cwd: str, env) -> ClaudeResult:
        kind = "review" if os.path.basename(cwd).startswith("review-") else "work"
        item = self._pop("harness-" + kind) or {}
        resumed = "--resume" in args
        session = args[args.index("--resume") + 1] if resumed else args[args.index("--session-id") + 1]
        peek = {name: Path(cwd, name).read_text() for name in item.get("peek", []) if Path(cwd, name).exists()}
        ran = {" ".join(argv): subprocess.run(argv, cwd=cwd, capture_output=True, text=True).stdout for argv in item.get("run", [])}
        self._record("harness", {"kind": kind, "argv": args, "cwd": cwd, "stdin": prompt, "session": session, "resumed": resumed, "peek": peek,
                                 "ran": ran, "env": {k: v for k, v in env.items() if k.startswith("LOOM_")}})
        if item.get("hold_index"):  # a git failure after the run: the worktree's index is locked when Loom reads the change
            lock = subprocess.run(["git", "rev-parse", "--git-path", "index.lock"], cwd=cwd, capture_output=True, text=True).stdout.strip()
            Path(cwd, lock).write_text("")
        for _ in range(1200):  # bounded: a test releases the run by creating this file
            if not item.get("wait_for") or os.path.exists(item["wait_for"]):
                break
            await asyncio.sleep(0.05)
        for op in item.get("edits", []):
            target = Path(cwd, op[1])
            if op[0] == "write":
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(op[2])
            else:
                target.unlink()
        mode = item.get("mode", "ok")
        if mode == "crash":
            return ClaudeResult("", "", 137)
        body = {"type": "result", "session_id": session, "is_error": mode == "limit", "result": item.get("reply", "done"),
                "usage": {"input_tokens": 11, "output_tokens": 7}, "total_cost_usd": 0.01}
        if mode == "limit":
            body["result"] = item.get("limit", "Claude AI usage limit reached|1760000000")
        return ClaudeResult(json.dumps(body), "", 1 if mode == "limit" else 0)


# The sandbox the processes of a world run a worker's tests under: it applies nothing, logs what it was handed (`sandbox.log` in the stand-ins'
# folder) and runs the command. A shell script: the runs of a world's suite are many, and a program that starts Python costs ten times a shell.
STANDIN_SANDBOX = """#!/bin/sh
[ "$1" = "-p" ] || { echo "sandbox-standin: wanted -p <profile> <command>, got: $*" >&2; exit 64; }
printf '%s\\n' "$*" >> "$STANDIN_DIR/sandbox.log"
shift 2
exec "$@"
"""


# Where a test has no use for pytest itself (the covering tests are the handlers' own cases), the suite's runner writes the JUnit file a green run of
# the files it was given would have: one passing test each. A test turns it on by creating `fake-pytest` in the stand-ins' folder.
SYNTH_PYTEST = """#!/bin/sh
count=0
cases=""
for arg in "$@"; do
  case "$arg" in
    --junitxml=*) xml="${arg#--junitxml=}" ;;
    *.py) count=$((count + 1)); class=$(printf '%s' "${arg%.py}" | tr / .)
          cases="$cases<testcase classname=\\"$class\\" name=\\"test_it\\" time=\\"0.001\\"/>" ;;
  esac
done
printf '<?xml version="1.0"?><testsuites><testsuite name="pytest" errors="0" failures="0" skipped="0" tests="%s" time="0.01">%s</testsuite></testsuites>' "$count" "$cases" > "$xml"
echo "$count passed"
"""


def executable(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def real_uv() -> str:
    found = shutil.which("uv")
    assert found, "uv is needed: the doors run through it"
    return found


def install_standins(bin_dir: Path, github_url: str) -> None:
    """In a folder to put on PATH ahead of everything: the three taps (the real ones, by the names the bundle gives, the GitHub one
    pointed at `github_url`), the sandbox stand-in and `uv`, which runs the worker's pytest itself (or `synth_pytest`) and hands
    everything else to the real one. The pytest it runs loads none of the suite's plugins, which the demo's tests need none of and
    which are half the cost of starting it."""
    python = sys.executable
    executable(bin_dir / "sandbox-standin", STANDIN_SANDBOX)
    taps = ROOT / "connectors" / "adapters"
    executable(bin_dir / "loom-tap-github", f'#!/bin/sh\nexec "{python}" "{taps}/github/src/loom_tap_github/tap.py" "$@" --api-url "{github_url}"\n')
    executable(bin_dir / "loom-tap-git", f'#!/bin/sh\nexec "{python}" "{taps}/git/src/loom_tap_git/tap.py" "$@"\n')
    executable(bin_dir / "loom-tap-suite-results", f'#!/bin/sh\nexec "{python}" "{taps}/suite-results/src/loom_tap_suite_results/tap.py" "$@"\n')
    executable(bin_dir / "synth_pytest", SYNTH_PYTEST)
    executable(bin_dir / "uv", f'#!/bin/sh\nif [ "$1" = run ] && [ "$2" = --offline ] && [ "$3" = pytest ]; then shift 3\n'
                               f'  if [ -e "$STANDIN_DIR/fake-pytest" ]; then exec "{bin_dir}/synth_pytest" "$@"; fi\n'
                               f'  PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 exec "{python}" -m pytest "$@"\nfi\nexec "{real_uv()}" "$@"\n')


# --- GitHub's REST API, in its shapes ------------------------------------------------------------------------------------------

def issue_item(number: int, title: str, body: str, *, state: str = "open") -> dict[str, Any]:
    return {"number": number, "title": title, "state": state, "labels": [{"name": "gates"}], "milestone": None, "body": body,
            "created_at": "2026-10-04T15:12:31Z", "updated_at": "2026-10-16T21:40:02Z", "closed_at": None if state == "open" else "2026-10-17T00:00:00Z",
            "html_url": f"https://github.com/o/r/issues/{number}"}


HOLD_LABEL = "needs-maintainer"  # what the land door puts on a PR it holds


def pull_item(number: int, head_ref: str, *, merged: bool = False, state: str | None = None, held: bool = False) -> dict[str, Any]:
    merged_at = "2026-10-18T10:00:00Z" if merged else None
    return {"number": number, "title": f"goal {number}", "state": state or ("closed" if merged else "open"), "draft": False,
            "base": {"ref": "main"}, "head": {"sha": "a" * 40, "ref": head_ref}, "labels": [{"name": HOLD_LABEL}] if held else [], "merged_at": merged_at,
            "merge_commit_sha": "b" * 40 if merged else None, "created_at": "2026-10-17T10:00:00Z", "updated_at": "2026-10-18T10:00:00Z",
            "closed_at": merged_at, "html_url": f"https://github.com/o/r/pull/{number}"}


class GitHub:
    """GitHub's REST API as the tap reads it, on a loopback port: the goal issue's body is whatever `body()` says now (so a box a
    door ticked is a box the next read sees), the pull requests whatever `pulls` holds."""

    def __init__(self, body, number: int = 2, title: str = GOAL_TITLE) -> None:
        self.pulls: list[dict[str, Any]] = []
        self.state = "open"
        app = FastAPI()

        @app.get("/repos/{owner}/{repo}/issues")
        def issues(owner: str, repo: str):
            return [issue_item(number, title, body(), state=self.state)]

        @app.get("/repos/{owner}/{repo}/pulls")
        def pulls(owner: str, repo: str):
            return self.pulls

        @app.get("/repos/{owner}/{repo}/pulls/{n}")
        def pull(owner: str, repo: str, n: int):
            return {**next(p for p in self.pulls if p["number"] == n), "merged": True, "merged_by": {"login": "the-maintainer"}}

        @app.get("/repos/{owner}/{repo}/labels")
        def labels(owner: str, repo: str):
            return []

        self.context = serving(app)
        self.url = self.context.__enter__()

    def close(self) -> None:
        self.context.__exit__(None, None, None)


# --- the world: the parent over a temporary repository -------------------------------------------------------------------------------------


def lines_body(ticked: int, lines: list[str] = CHECKLIST) -> str:
    return issue_body(tuple(i < ticked for i in range(len(lines))), lines)


class World:
    """The real parent for tests/bundles/bundle.devloop.yaml, built by the API server's own `main()` and served on the test file's host,
    with the worker and the reviewer children it starts running inside it, in a clone of a bare origin with the stand-ins ahead on PATH.
    `queue` scripts the model and harness replies (`Claude`); `cycle` runs one cycle; `rows` reads the parent's log as any client does.
    `stop` ends the children it started, the detached ones too, and says which could not be stopped: a test leaves nothing running.
    A cycle reads the taps its `polls` name (each is a process of its own, the git one several): the ones whose data the cycle
    acts on, or the test then reads back from the log.

    A world that `landing` has what the land door asks of a checkout (the budgets and pytest settings on main, a suite runner that prints its
    CPU line, a PR head on origin) as well as the open door: the hold capability runs both over the `GH` stub. The two doors are the real
    ones, their Python run in this process as tests/test_pr_open.py runs it, with git for real: a test that started a door as a process
    would belong to the tooling group (tests/tooling.py), and these are the product's."""

    def __init__(self, tmp_path: Path, lane_template: Path, host: Host, monkeypatch, *, landing: bool = False) -> None:
        self.landing, self.host, self._patch = landing, host, monkeypatch
        self.lane = Lane(tmp_path, lane_template)
        self.stub, self.work_dir = self.lane.stub, self.lane.work
        self.stub.set_issue(title=GOAL_TITLE, body=lines_body(0), labels=("gates",))
        self.standin = tmp_path / "standin"
        self.standin.mkdir()
        self.claude = Claude().install(monkeypatch)
        self.github = GitHub(self.stub.issue_body)
        self.doors: list[Memory] = []  # one for each door the loop ran: what the stubs saw (`suites` for the land door's)
        install_standins(tmp_path / "bin", self.github.url)
        self._seed_repository()
        self.url = host.url
        self._built: list[Commands] = []
        self._storage: list[Any] = []
        self._taps: list[Any] | None = None  # the parent's adapters as built, and `live` the list its cycles read
        self._live: list[Any] | None = None
        self._polls: tuple[str, ...] = ()

    def _seed_repository(self) -> None:
        """main carries the lane's document; the doors, the plugin and the judge's role are the real ones, linked and never tracked."""
        work = self.work_dir
        (work / "docs" / "modules").mkdir(parents=True)
        (work / "docs" / "modules" / "harness.md").write_text(LANE_DOC)
        (work / "scripts").symlink_to(ROOT / "scripts")  # tracked links, so the main checkout holds nothing stray (the land door looks)
        (work / "clients").symlink_to(ROOT / "clients")
        for name in (".githooks/commit-msg", "kinds.toml"):  # what a worker's task states the commit rules from, with the door (linked above):
            (work / name).parent.mkdir(exist_ok=True)  # copies, not links (git keeps a link's target as the file's text), and the hook not
            (work / name).write_text((ROOT / name).read_text())  # executable, so git never runs it: the doors commit as they did
        (work / ".claude" / "agents").parent.mkdir()
        (work / ".claude" / "agents").symlink_to(ROOT / ".claude" / "agents")
        (work / ".git" / "info" / "exclude").write_text(".claude/worktrees\n")
        paths = ["docs", "scripts", "clients", ".claude/agents", ".githooks", "kinds.toml"]
        if self.landing:  # what a landing reads from main
            (work / "tests").mkdir()
            (work / "tests" / "budget.py").write_text(BUDGET_FILE.read_text())
            (work / "pyproject.toml").write_text(MAIN_PYPROJECT)
            paths += ["tests", "pyproject.toml"]
        for args in (["add", *paths], ["commit", "-q", "-m", "docs: the lane"], ["push", "-q", "origin", "HEAD:main"]):
            subprocess.run(["git", *args], cwd=work, check=True, capture_output=True)
        subprocess.run(["git", "checkout", "-q", "-B", "main", "origin/main"], cwd=work, check=True, capture_output=True)

    def start(self) -> World:
        secret = self.work_dir / ".loom" / "secrets" / "devloop"
        secret.mkdir(parents=True)
        (secret / "github-read").write_text(json.dumps({"token": "t0k3n"}))
        SqliteStorageBackend(load_bundle(PARENT), base_dir=self.work_dir / ".loom" / "data").close()  # the store a first cycle needs
        patch = self._patch
        # What the loop's handlers read of the process they run in: the checkout it was started in, its PATH (the taps, the stubs of the
        # doors), the sandbox stand-in the worker's tests run under, and its own address.
        patch.chdir(self.work_dir)
        for name, value in {**self.stub.env(), "STANDIN_DIR": str(self.standin), "LOOM_URL": self.url, "TMPDIR": str(self.lane.tmpdir),
                            "PATH": f"{self.lane.root / 'bin'}{os.pathsep}{os.environ['PATH']}", "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@example.com",
                            "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@example.com"}.items():
            patch.setenv(name, value)
        patch.setattr(sandbox, "PREFIX", (str(self.lane.root / "bin" / "sandbox-standin"), "-p"))
        patch.setattr(sandbox, "CHECK", ("/usr/bin/true",))
        patch.setattr(proc, "run", partial(self._run, real=proc.run))
        # The app as the API server builds it, handed to the file's host instead of uvicorn, at the port the children are told to report to.
        built, storage, served = self._built, self._storage, {}
        real_build, real_pending = api_main_module.build_commands, api_main_module.PendingStorage

        def build(bundle, pending, **more):
            built.append(real_build(bundle, pending, **more))
            return built[-1]

        def pending(bundle):
            storage.append(real_pending(bundle))
            return storage[-1]

        patch.setattr(core_main_module, "_build_adapters", self._taps_of(core_main_module._build_adapters))
        patch.setattr(api_main_module, "build_commands", build)
        patch.setattr(api_main_module, "PendingStorage", pending)
        patch.setattr(api_main_module.uvicorn, "run", lambda app, host, port: served.update(app=app))
        assert api_main([str(PARENT), "--port", str(self.host.port)]) == 0
        self.host.use(served["app"])
        return self

    def stop(self) -> list[str]:
        """Stop every child under the parent, and return what was left running: a child or a request of one the parent's rows did not name, and
        the child locks still held afterwards. A child lock is held by exactly the live child that owns it."""
        left = asyncio.run_coroutine_threadsafe(self._stop_children(), self.host.loop).result(60) if self._built else []
        self.host.use(None)
        for pending in self._storage:
            pending.close()
        if hasattr(self, "_client"):
            self._client.close()
        self.github.close()
        locks = sorted((self.work_dir / ".loom" / "data" / "children").rglob("child.lock"))
        return left + [str(lock) for lock in locks if _lock_held(str(lock))]

    def _taps_of(self, build_adapters):
        """`build_adapters` that keeps the adapters it makes, and hands the wiring a list that `polls` narrows."""
        def taps(bundle):
            made = build_adapters(bundle)
            if bundle.name == "devloop-goal-2":  # (its children are built by the same function: their adapters are theirs)
                self._live, self._taps = made, list(made)
                self._narrow()
            return made

        return taps

    def _narrow(self) -> None:
        self._live[:] = [tap for tap in self._taps if tap.config.name in self._polls]

    async def _run(self, argv, *, cwd, env=None, stdin=None, timeout=1800.0, real):
        """`proc.run`, except that the two doors run in this process (everything else is the real thing)."""
        name = Path(str(argv[0])).name
        if name not in (proc.OPEN_DOOR, proc.LAND_DOOR):
            return await real(argv, cwd=cwd, env=env, stdin=stdin, timeout=timeout)
        landing = {"UV": str(self.lane.root / "uv-stub"), "STUB_CPU": "1.5"} if self.landing else {}
        memory = Memory(self.stub, clean_env({**self.stub.env(), **landing, "TMPDIR": str(self.lane.tmpdir)}), cwd=Path(cwd))
        self.doors.append(memory)
        done = run_door(pr_open if name == proc.OPEN_DOOR else pr_land, [str(a) for a in argv[1:]], memory)
        return proc.Done(done.returncode, done.stdout, done.stderr)

    async def _stop_children(self) -> list[str]:
        supervisor = self._built[0]._wiring["supervisor"]
        for row in supervisor._store.query_lineage(open_only=True):  # (a child outlives its parent's cycle on purpose: `detach`)
            await supervisor._runner.stop(row.handle)
        return await left_running(supervisor._runner)  # and nothing the rows did not name is left running, nor a request one was serving

    def wait_for_state(self, unit: str, state: str, *, timeout: float = 90.0) -> None:
        """Poll the parent's log until `unit` stands `state`: a child's work is asynchronous to the cycle that started it."""
        deadline = time.monotonic() + timeout
        while self.states().get(unit) != state:
            assert time.monotonic() < deadline, f"{unit} never stood {state}: {self.states()}"
            time.sleep(0.1)

    # --- scripting and reading -------------------------------------------------------------------------------------------------

    def fake_pytest(self) -> None:
        """From now on the suite's runner synthesizes a green JUnit file instead of running pytest."""
        (self.standin / "fake-pytest").write_text("")

    def queue(self, name: str, *items: dict[str, Any]) -> None:
        """Append replies to a stand-in queue: `model-parent`, `model-worker`, `model-reviewer`, `harness-work`, `harness-review`."""
        self.claude.queue(name, *items)

    def calls(self, name: str) -> list[dict[str, Any]]:
        return self.claude.calls(name)

    def cycle(self, key: str, *, polls: tuple[str, ...] = (), timeout: float = 240.0) -> dict[str, Any]:
        self._polls = polls
        if self._live is not None:
            self._narrow()
        response = self.client.post("/cycles", json={"key": key}, timeout=timeout)
        assert response.status_code == 200, response.text
        done = response.json()
        assert done.get("error") is None, f"cycle {key} raised: {done}"
        return done

    @property
    def client(self) -> httpx.Client:
        if not hasattr(self, "_client"):
            self._client = httpx.Client(base_url=self.url, trust_env=False)
        return self._client

    def rows(self, where: str, select: tuple[str, ...] = ("type", "fields")) -> list[dict[str, Any]]:
        return self.client.get("/observations", params={"select": list(select), "filter": where, "limit": 200}, timeout=20).json()["rows"]

    def states(self) -> dict[str, str]:
        """Each unit's newest lifecycle record's state, from the parent's log."""
        newest: dict[str, str] = {}
        for row in reversed(self.rows(f"type in {list(records.LIFECYCLE)}")):  # oldest first, so the newest wins
            newest[row["fields"]["unit"]] = row["fields"]["state"]
        return newest

    def proposals(self, cycle_id: str) -> list[dict[str, Any]]:
        """What the model proposed in a cycle and how each ended: method, checkpoint_stage, outcome."""
        cycles = self.client.get("/cycles", params={"limit": 50}, timeout=20).json()["cycles"]
        return next(c for c in cycles if c["cycle_id"] == cycle_id)["proposals"]

    def goal_commits(self, branch: str = GOAL_BRANCH) -> list[str]:
        """The subjects of the commits the goal's branch holds on origin that main does not, oldest first."""
        out = subprocess.run(["git", "log", "--reverse", "--format=%s", f"main..{branch}"], cwd=self.lane.origin, capture_output=True, text=True, check=True)
        return out.stdout.splitlines()

    def child_store(self, alias: str, tag: str) -> Path:
        return self.work_dir / ".loom" / "data" / "children" / "devloop-goal-2" / alias / tag


@functools.cache
def _parent_file() -> str:
    return PARENT.read_text()


@functools.cache
def _parent_config() -> dict[str, Any]:
    return yaml.safe_load(_parent_file())  # (read once for the file's tests: the parse is most of building a loop)


@functools.cache
def _parent_bundle() -> Bundle:
    return Bundle.model_validate(_parent_config())  # (validated once for the file's tests: its store is placed by the `base_dir` it is opened with)


# --- the parent in this process, for the cases that need no process ----------------------------------------------------------------------


class Runner(Runner_):
    """A runner that starts nothing: it records each `Launch`, and a child lives until the test says it does not."""

    def __init__(self) -> None:
        self.launches: list[Launch] = []
        self.running: set[str] = set()

    async def start(self, launch, *, workdir):
        handle = json.dumps({"n": len(self.launches)})
        self.launches.append(launch)
        self.running.add(handle)
        return Started(handle=handle, api="http://127.0.0.1")

    async def alive(self, handle):
        return handle in self.running

    async def stop(self, handle):
        self.running.discard(handle)
        return 0

    def client(self, handle, api):
        raise NotImplementedError("this runner has no Agent API")


_GATES: dict[tuple[int, str | None], tuple[Any, NormalizeGate]] = {}  # (an adapter's config, its stream) -> the config, kept alive, and its gate


class Loop:
    """The parent bundle over a real store, registry and executor, its children behind a runner double. `put` stores a record as the
    adapter's recipe would have (a tap's stream, or a push), `cycle` turns one with a scripted model reply, `decision` is the gate's
    answer for a capability over the measures the store gives now."""

    def __init__(self, tmp_path: Path, data: dict[str, Any] | None = None) -> None:
        tmp_path.mkdir(parents=True, exist_ok=True)
        self.folder = tmp_path
        self.bundle = Bundle.model_validate(data) if data is not None else _parent_bundle()
        self.storage = open_store(self.bundle, tmp_path)
        self.runner = Runner()
        self._measured: dict[str, Any] | None = None  # the measures as of now, until the next write
        self._wire()
        self.transport = Scripted([])

    def _wire(self) -> None:
        supervision = Supervision(base_dir=BUNDLES, runner=self.runner, self_api="http://127.0.0.1:9", data_dir=self.folder)
        self.supervisor = Supervisor(self.bundle, self.storage, supervision)
        self.registry = SupervisedRegistry(self.bundle, self.supervisor)
        self.executor = Executor(self.registry, self.storage, audit=self.bundle.audit,
                                 workspace_for=lambda method: workspace_dir(self.bundle, method, self.folder))

    def revise(self, note: str) -> None:
        """The same bundle with one more principle: a new revision, over the same store."""
        data = self.bundle.model_dump(mode="json")
        data.pop("revision")
        data["behavior"]["principles"] = [*data["behavior"]["principles"], note]
        self.bundle = Bundle.model_validate(data)
        self._measured = None
        self._wire()

    def put(self, adapter: str, record: dict[str, Any], stream: str | None = None) -> None:
        config = next(a for a in self.bundle.adapters if a.name == adapter)
        if (id(config), stream) not in _GATES:  # (a gate compiles its expressions: once for each recipe of a bundle, not for each record or test)
            _GATES[id(config), stream] = (config, NormalizeGate(config, normalize=config.streams[stream].normalize, source=f"{adapter}.{stream}")
                                          if stream else NormalizeGate(config))
        gate = _GATES[id(config), stream][1]
        self._measured = None
        self.storage.write_envelope(gate.normalize(record), OnConflict.ignore if stream is None else OnConflict.update)

    def issue(self, ticked: int, lines: int = 3) -> None:
        body = lines_body(ticked, CHECKLIST[:lines] if lines <= 3 else [f"line {n}" for n in range(lines)])
        self.put("github", issue_record(body), "issues")

    def pull(self, head_ref: str = GOAL_BRANCH, *, merged: bool = False, held: bool = False) -> None:
        item = pull_item(7, head_ref, merged=merged, held=held)
        self.put("github", {"number": 7, "title": item["title"], "state": item["state"], "draft": False, "base": "main", "head_sha": "a" * 40,
                            "head_ref": head_ref, "labels": [HOLD_LABEL] if held else [], "merged": merged, "merged_at": item["merged_at"], "merged_by": None,
                            "merge_commit_sha": item["merge_commit_sha"], "created_at": item["created_at"], "updated_at": item["updated_at"],
                            "closed_at": item["closed_at"], "url": item["html_url"]}, "pull_requests")

    def suite(self, file: str, *, failed: int = 0) -> None:
        self.put("suite", {"file": file, "timestamp": "2026-10-18T10:00:00Z", "tests": 3, "passed": 3 - failed, "failed": failed, "skipped": 0,
                           "errors": 0, "duration": 0.1}, "runs")

    def push(self, kind: str, unit: str, state: str, **more: Any) -> dict[str, Any]:
        record = records.record(kind, unit, state, **more)
        self.put("events", record)
        return record

    def measures(self, now: datetime | None = None) -> dict[str, Any]:
        if now is None and self._measured is not None:  # (asked again with nothing written since: the gate for each capability reads one answer)
            return self._measured
        found = self.storage.compute_measures(self.bundle.measures, now=now or now_utc())
        if now is None:
            self._measured = found
        return found

    def decision(self, method: str) -> ApprovalMode:
        capability = self.registry.capability(method)
        probe = ActionProposal(method=method, rationale="gate probe")
        return evaluate_gate(capability, Principal(id="t", kind=PrincipalKind.service), self.measures(), probe).mode

    async def cycle(self, *replies: dict[str, Any], at: datetime, adapters=(), secrets=None):
        self._measured = None
        self.transport = Scripted([json.dumps(r) for r in replies])
        return await run_cycle(self.bundle, self.storage, self.registry, self.executor, actor=Principal(id="t", kind=PrincipalKind.service),
                               transport=self.transport, adapters=list(adapters), secrets=secrets, now=at, supervisor=self.supervisor)

    def close(self) -> None:
        self.storage.close()


@functools.cache
def _github_tap():
    taps = ROOT / "connectors" / "adapters" / "github" / "src"
    spec = importlib.util.spec_from_file_location("tap_github_under_test", taps / "loom_tap_github" / "tap.py")
    tap = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tap)
    return tap


def issue_record(body: str, number: int = 2) -> dict[str, Any]:
    """The issue record the GitHub tap emits for a body (its own function, in the shape GitHub gives the issue)."""
    return _github_tap()._issue(issue_item(number, GOAL_TITLE, body))


def pull_record(head_ref: str, state: str = "open", number: int = 7) -> dict[str, Any]:
    """The pull request record the GitHub tap emits, as a push to the events adapter takes it (its `kind` is the type)."""
    return {**_github_tap()._pull(pull_item(number, head_ref, state=state), None), "id": f"pull_request:{number}", "kind": "pull_request", "at": records.stamp()}


# --- rigs for the handlers, each in this process ---------------------------------------------------------------------------------------------

def gh_stub(root: Path, body: str = "the goal's body") -> Path:
    """A `gh` that answers an issue read with `body` and keeps the argv of each call beside itself (`calls.log`)."""
    where = executable(root / "gh-bin" / "gh", f'#!/bin/sh\necho "$@" >> "$(dirname "$0")/calls.log"\ncat <<\'END\'\n{body}\nEND\n')
    return where


class Log:
    """A real Agent API over a store that declares the parent's events adapter (the one in the bundle), served on the test file's host: the
    parent's log as a handler reaches it, to read and to write. `parent` is how a child reaches it; `fields` reads back what was stored."""

    def __init__(self, tmp_path: Path, host: Host) -> None:
        events = next(a for a in copy.deepcopy(_parent_config())["adapters"] if a["name"] == "events")
        (tmp_path / "log").mkdir()
        data = {"name": "fake-parent", "schema_version": "v1", "goal": {"objectives": {"noop": "m.events >= 0"}},
                "measures": {"events": {"aggregation": "count", "default": 0}}, "behavior": {"directive": "a log"}, "adapters": [events],
                "inference": {"provider": "local", "model": "m", "endpoint": "http://127.0.0.1:8080/v1", "location": "local", "structured_output": "prompt_fallback"},
                "storage": {"options": {"path": str(tmp_path / "log" / "log.sqlite3")}}}
        bundle = Bundle.model_validate(data)
        self.storage = SqliteStorageBackend(bundle, shared_across_threads=True)
        registry = Registry(bundle)
        commands = Commands(bundle, self.storage, registry, Executor(registry, self.storage))
        self.host, self.path = host, tmp_path / "log" / "log.sqlite3"
        self.url = host.use(create_app(bundle, self.storage, commands=commands))
        self.parent = Parent(self.url, records.EVENTS)

    def reset(self) -> Log:
        """Empty the log, for the next test of a file that serves one log from its one server (building a Loom is most of a handler test)."""
        side = sqlite3.connect(self.path)
        with side:
            side.execute("delete from observations")
        side.close()
        return self

    def fields(self, where: str = "true") -> list[dict[str, Any]]:
        rows = self.parent_client.get("/observations", params={"select": ["fields"], "filter": where, "limit": 500}, timeout=20).json()["rows"]
        return [row["fields"] for row in rows]

    @property
    def parent_client(self) -> httpx.Client:
        if not hasattr(self, "_client"):
            self._client = httpx.Client(base_url=self.url, trust_env=False)
        return self._client

    def close(self) -> None:
        self.host.use(None)
        if hasattr(self, "_client"):
            self._client.close()
        self.storage.close()


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


def make_repo(root: Path) -> Path:
    """A checkout of a bare origin with the lane's document and the judge's role on main, pushed, and `.claude/worktrees` left alone."""
    origin, work = root / "origin.git", root / "repo"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True)
    for key, value in (("user.name", "T"), ("user.email", "t@example.com")):
        git(work, "config", key, value)
    git(work, "checkout", "-q", "-B", "main")
    (work / "docs" / "modules").mkdir(parents=True)
    (work / "docs" / "modules" / "harness.md").write_text(LANE_DOC)
    (work / ".claude" / "agents").mkdir(parents=True)
    (work / ".claude" / "agents" / "loom-judge.md").write_text((ROOT / ".claude" / "agents" / "loom-judge.md").read_text())
    for name in RULE_SOURCES:  # what a worker's task states the commit rules from
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text((ROOT / name).read_text())
    (work / ".git" / "info" / "exclude").write_text(".claude/worktrees\n")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "init")
    git(work, "push", "-q", "-u", "origin", "main")
    return work


def copy_repo(template: Path, dest: Path) -> Path:
    """A copy of a `make_repo` template under `dest`, its remote pointed at the copy of the origin: the git setup is paid once per module."""
    copy_tree(template / "origin.git", dest / "origin.git")
    copy_tree(template / "repo", dest / "repo")
    config = dest / "repo" / ".git" / "config"
    config.write_text(config.read_text().replace(str(template / "origin.git"), str(dest / "origin.git")))
    return dest / "repo"

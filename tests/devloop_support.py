"""Rigs for the dev loop's tests (`tests/bundles/bundle.devloop*.yaml`, `src/loom_devloop/`): the stand-ins of what a real loop
reaches, and `World`, a real parent as a `python -m loom.api` process over a temporary repository with a bare origin.

The stand-ins: a `claude` on PATH that is the parent's and the children's model (it answers each model call with the next reply a
test queued for that role) and the harness the workers and reviewers run (it applies the edits a test queued, logs what it was
given, prints the CLI's reply shape); GitHub's REST API, served on a loopback port in GitHub's shapes and read by the REAL GitHub
tap; the real git and suite-results taps behind the names the bundle gives them; and `uv`, which runs pytest itself and hands
everything else to the real one. The doors are the real ones, over `GH` and `DANGER_BIN` stubs (`tests/doors.py`). Not a test
module: pytest collects nothing here.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shutil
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
from loom.config import load_bundle
from loom.contracts import ApprovalMode, Bundle, OnConflict, Principal, PrincipalKind
from loom.api import create_app
from loom.core import Commands, Supervision, Supervisor, run_cycle
from loom.core.children import SupervisedRegistry
from loom.core.runner import Launch, ProcessRunner, Runner as Runner_, Started, _lock_held
from loom.safety.executor import Executor
from loom.safety.gate import evaluate_gate
from loom.safety.registry import Registry
from loom.storage import SqliteStorageBackend, workspace_dir
from loom.util.time import now_utc
from loom_devloop import records

from .children_support import free_port, serving
from .support import copy_tree
from .doors import BUDGET_FILE, CHECKLIST, GOOD_VIEW, MAIN_PYPROJECT, UV_STUB, Lane, issue_body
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

STANDIN_CLAUDE = r'''#!/usr/bin/env python3
import json, os, subprocess, sys, time

args = sys.argv[1:]
if "--version" in args:
    print("2.1.283 (Claude Code)")
    sys.exit(0)
home = os.environ["STANDIN_DIR"]
prompt = sys.stdin.read()


def pop(queue):
    path = os.path.join(home, queue + ".jsonl")
    lines = open(path).read().splitlines() if os.path.exists(path) else []
    seen = int(open(path + ".n").read()) if os.path.exists(path + ".n") else 0
    open(path + ".n", "w").write(str(seen + 1))
    return json.loads(lines[seen]) if seen < len(lines) else None


def log(name, entry):
    with open(os.path.join(home, name + ".jsonl"), "a") as handle:
        handle.write(json.dumps(entry) + "\n")


if "--settings" in args:
    kind = "review" if os.path.basename(os.getcwd()).startswith("review-") else "work"
    item = pop("harness-" + kind) or {}
    resumed = "--resume" in args
    session = args[args.index("--resume") + 1] if resumed else args[args.index("--session-id") + 1]
    peek = {name: open(name).read() for name in item.get("peek", []) if os.path.exists(name)}
    ran = {" ".join(argv): subprocess.run(argv, capture_output=True, text=True).stdout for argv in item.get("run", [])}
    log("harness", {"kind": kind, "argv": args, "cwd": os.getcwd(), "stdin": prompt, "session": session, "resumed": resumed, "peek": peek,
                    "ran": ran, "env": {k: v for k, v in os.environ.items() if k.startswith("LOOM_")}})
    if item.get("hold_index"):  # a git failure after the run: the worktree's index is locked when Loom reads the change
        lock = subprocess.run(["git", "rev-parse", "--git-path", "index.lock"], capture_output=True, text=True).stdout.strip()
        open(os.path.abspath(lock), "w").write("")
    deadline = time.time() + 60  # bounded: a test releases the run by creating this file
    while item.get("wait_for") and not os.path.exists(item["wait_for"]) and time.time() < deadline:
        time.sleep(0.1)
    for op in item.get("edits", []):
        if op[0] == "write":
            os.makedirs(os.path.dirname(op[1]) or ".", exist_ok=True)
            open(op[1], "w").write(op[2])
        else:
            os.remove(op[1])
    mode = item.get("mode", "ok")
    if mode == "crash":
        sys.exit(137)
    body = {"type": "result", "session_id": session, "is_error": mode == "limit", "result": item.get("reply", "done"),
            "usage": {"input_tokens": 11, "output_tokens": 7}, "total_cost_usd": 0.01}
    if mode == "limit":
        body["result"] = item.get("limit", "Claude AI usage limit reached|1760000000")
    print(json.dumps(body))
    sys.exit(1 if mode == "limit" else 0)

system = args[args.index("--system-prompt") + 1]
role = "reviewer" if "dev-loop reviewer" in system else "worker" if "dev-loop worker" in system else "parent"
item = pop("model-" + role) or {"proposals": [], "output": {"recommendation": "nothing", "rationale": "nothing to do"}}
log("model", {"role": role, "model": args[args.index("--model") + 1], "system": system, "prompt": prompt})
print(json.dumps({"type": "result", "is_error": False, "result": json.dumps(item), "usage": {"input_tokens": 3, "output_tokens": 2}}))
'''


# The harness probes that the OS sandbox can be applied (`/usr/bin/sandbox-exec`), which no stand-in can answer, and a test run may itself be
# inside a sandbox, where nothing can; the publish handler runs a worker's tests under the same sandbox. The processes a world starts get this
# `sitecustomize` ahead of everything on PYTHONPATH: when (and only when) one of them imports the Claude Code harness, that one check becomes
# `/usr/bin/true` (the argument the harness tests pass), and when it imports `loom_devloop.sandbox`, its program becomes the stand-in beside
# (`bin/sandbox-standin`: it applies nothing and logs the profile it was handed) and its check the same `/usr/bin/true`. No flag of the
# bound itself is touched. It imports nothing at start, so a process that never meets either pays nothing.
SITECUSTOMIZE = """import importlib.abc
import importlib.util
import os
import sys


def harness(module):
    module.ClaudeCodeHarness.__init__.__kwdefaults__["sandbox_check"] = ("/usr/bin/true",)


def sandbox(module):
    module.PREFIX = (os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bin", "sandbox-standin"), "-p")
    module.CHECK = ("/usr/bin/true",)


PATCHES = {"loom.harness.claude_code": harness, "loom_devloop.sandbox": sandbox}


class Finder(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path, target=None):
        if name not in PATCHES:
            return None
        sys.meta_path.remove(self)
        spec = importlib.util.find_spec(name)
        sys.meta_path.insert(0, self)
        execute = spec.loader.exec_module

        def exec_module(module):
            execute(module)
            PATCHES[name](module)

        spec.loader.exec_module = exec_module
        return spec


sys.meta_path.insert(0, Finder())
"""

# The sandbox the processes of a world run a worker's tests under: it applies nothing, logs the profile and the environment it was handed
# (`sandbox.jsonl` in the stand-ins' folder), and runs the command.
STANDIN_SANDBOX = r'''#!/usr/bin/env python3
import json, os, sys

args = sys.argv[1:]
assert args[0] == "-p", args
with open(os.path.join(os.environ["STANDIN_DIR"], "sandbox.jsonl"), "a") as handle:
    handle.write(json.dumps({"profile": args[1], "argv": args[2:], "cwd": os.getcwd(), "env": dict(os.environ)}) + "\n")
os.execvp(args[2], args[2:])
'''


# Where a test has no use for pytest itself (the covering tests are the handlers' own cases), the suite's runner writes the JUnit file a green run of
# the files it was given would have: one passing test each. A test turns it on by creating `fake-pytest` in the stand-ins' folder.
SYNTH_PYTEST = """#!/usr/bin/env python3
import sys

files = [a for a in sys.argv[1:] if a.endswith(".py")]
xml = next(a.split("=", 1)[1] for a in sys.argv[1:] if a.startswith("--junitxml="))
cases = "".join(f'<testcase classname="{name[:-3].replace("/", ".")}" name="test_it" time="0.001"/>' for name in files)
open(xml, "w").write(f'<?xml version="1.0"?><testsuites><testsuite name="pytest" errors="0" failures="0" skipped="0" tests="{len(files)}" time="0.01">{cases}</testsuite></testsuites>')
print(f"{len(files)} passed")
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
    """On PATH ahead of everything: `claude`, the three taps (the real ones, by the names the bundle gives) and `uv`."""
    python = sys.executable
    (bin_dir.parent / "site").mkdir(parents=True, exist_ok=True)
    (bin_dir.parent / "site" / "sitecustomize.py").write_text(SITECUSTOMIZE)
    executable(bin_dir / "claude", STANDIN_CLAUDE)
    executable(bin_dir / "sandbox-standin", STANDIN_SANDBOX)
    taps = ROOT / "connectors" / "adapters"
    executable(bin_dir / "loom-tap-github", f'#!/bin/sh\nexec "{python}" "{taps}/github/src/loom_tap_github/tap.py" "$@" --api-url "{github_url}"\n')
    executable(bin_dir / "loom-tap-git", f'#!/bin/sh\nexec "{python}" "{taps}/git/src/loom_tap_git/tap.py" "$@"\n')
    executable(bin_dir / "loom-tap-suite-results", f'#!/bin/sh\nexec "{python}" "{taps}/suite-results/src/loom_tap_suite_results/tap.py" "$@"\n')
    executable(bin_dir / "synth_pytest.py", SYNTH_PYTEST)
    executable(bin_dir / "uv", f'#!/bin/sh\nif [ "$1" = run ] && [ "$2" = --offline ] && [ "$3" = pytest ]; then shift 3\n'
                               f'  if [ -e "$STANDIN_DIR/fake-pytest" ]; then exec "{python}" "{bin_dir}/synth_pytest.py" "$@"; fi\n'
                               f'  exec "{python}" -m pytest "$@"\nfi\nexec "{real_uv()}" "$@"\n')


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


# --- the world: a parent process over a temporary repository ---------------------------------------------------------------------------


def lines_body(ticked: int, lines: list[str] = CHECKLIST) -> str:
    return issue_body(tuple(i < ticked for i in range(len(lines))), lines)


class World:
    """A real `python -m loom.api tests/bundles/bundle.devloop.yaml` in a clone of a bare origin, with the stand-ins ahead on PATH.
    `queue` scripts the model and harness replies; `cycle` runs one cycle; `rows` reads the parent's log as any client does. `stop` ends the
    parent and every child it started, the detached ones too, and says which could not be stopped: a test never leaves a process behind.

    A world that `landing` has what the land door asks of a checkout (the budgets and pytest settings on main, a suite runner that prints its
    CPU line, a PR head on origin) as well as the open door: the hold capability runs both for real, over the `GH` stub."""

    def __init__(self, tmp_path: Path, lane_template: Path, *, landing: bool = False) -> None:
        self.landing = landing
        self.lane = Lane(tmp_path, lane_template)
        self.stub, self.work_dir = self.lane.stub, self.lane.work
        self.stub.set_issue(title=GOAL_TITLE, body=lines_body(0), labels=("gates",))
        self.standin = tmp_path / "standin"
        self.standin.mkdir()
        self.github = GitHub(self.stub.issue_body)
        self.suite_runner = executable(tmp_path / "uv-stub", UV_STUB)  # the land door's suite, which prints its CPU line
        (tmp_path / "uv.log").write_text("")
        install_standins(tmp_path / "bin", self.github.url)
        self._seed_repository()
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.log = tmp_path / "parent.log"
        self.proc: subprocess.Popen | None = None

    def _seed_repository(self) -> None:
        """main carries the lane's document; the doors, the plugin and the judge's role are the real ones, linked and never tracked."""
        work = self.work_dir
        (work / "docs" / "modules").mkdir(parents=True)
        (work / "docs" / "modules" / "harness.md").write_text(LANE_DOC)
        (work / "scripts").symlink_to(ROOT / "scripts")  # tracked links, so the main checkout holds nothing stray (the land door looks)
        (work / "clients").symlink_to(ROOT / "clients")
        (work / ".claude" / "agents").parent.mkdir()
        (work / ".claude" / "agents").symlink_to(ROOT / ".claude" / "agents")
        (work / ".git" / "info" / "exclude").write_text(".claude/worktrees\n")
        paths = ["docs", "scripts", "clients", ".claude/agents"]
        if self.landing:  # what a landing reads from main
            (work / "tests").mkdir()
            (work / "tests" / "budget.py").write_text(BUDGET_FILE.read_text())
            (work / "pyproject.toml").write_text(MAIN_PYPROJECT)
            paths += ["tests", "pyproject.toml"]
        for args in (["add", *paths], ["commit", "-q", "-m", "docs: the lane"], ["push", "-q", "origin", "HEAD:main"]):
            subprocess.run(["git", *args], cwd=work, check=True, capture_output=True)
        subprocess.run(["git", "checkout", "-q", "-B", "main", "origin/main"], cwd=work, check=True, capture_output=True)

    def env(self) -> dict[str, str]:
        base = {k: v for k, v in os.environ.items() if not k.startswith("LOOM_")}
        path = f"{self.lane.root / 'bin'}{os.pathsep}{base.get('PATH', '')}"
        site = os.pathsep.join(filter(None, [str(self.lane.root / "site"), base.get("PYTHONPATH", "")]))
        landing = {"UV": str(self.suite_runner), "UV_LOG": str(self.lane.root / "uv.log"), "STUB_CPU": "1.5"} if self.landing else {}
        return {**base, **self.stub.env(), **landing, "PATH": path, "PYTHONPATH": site, "STANDIN_DIR": str(self.standin), "LOOM_URL": self.url,
                "TMPDIR": str(self.lane.tmpdir), "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@example.com",
                "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@example.com"}

    def start(self) -> World:
        secret = self.work_dir / ".loom" / "secrets" / "devloop"
        secret.mkdir(parents=True)
        (secret / "github-read").write_text(json.dumps({"token": "t0k3n"}))
        SqliteStorageBackend(load_bundle(PARENT), base_dir=self.work_dir / ".loom" / "data").close()  # the store a first cycle needs
        with open(self.log, "wb") as log:
            self.proc = subprocess.Popen([sys.executable, "-m", "loom.api", str(PARENT), "--port", str(self.port)],
                                         cwd=self.work_dir, env=self.env(), stdout=log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            assert self.proc.poll() is None, f"the parent exited with {self.proc.returncode}:\n{self.log.read_text()}"
            try:
                if httpx.get(f"{self.url}/health", timeout=1).status_code == 200:
                    return self
            except httpx.TransportError:
                time.sleep(0.1)
        raise AssertionError(f"the parent never answered:\n{self.log.read_text()}")

    def stop(self) -> list[str]:
        """End the parent and every child under it (their process groups: the harness stand-ins go too), and return the child locks still
        held afterwards. A child lock is held by exactly the live child that owns it, so this is the list of processes left behind."""
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        locks = sorted((self.work_dir / ".loom" / "data" / "children").rglob("child.lock"))
        runner = ProcessRunner(grace=3.0)
        for lock in locks:  # (a child outlives its parent on purpose: `detach`)
            asyncio.run(runner.stop(json.dumps({"lock": str(lock)})))
        self.github.close()
        return [str(lock) for lock in locks if _lock_held(str(lock))]

    def wait_for_state(self, unit: str, state: str, *, timeout: float = 90.0) -> None:
        """Poll the parent's log until `unit` stands `state`: a child's work is asynchronous to the cycle that started it."""
        deadline = time.monotonic() + timeout
        while self.states().get(unit) != state:
            assert time.monotonic() < deadline, f"{unit} never stood {state}: {self.states()}\n{self.log.read_text()[-1500:]}"
            time.sleep(0.3)

    # --- scripting and reading -------------------------------------------------------------------------------------------------

    def fake_pytest(self) -> None:
        """From now on the suite's runner synthesizes a green JUnit file instead of running pytest."""
        (self.standin / "fake-pytest").write_text("")

    def queue(self, name: str, *items: dict[str, Any]) -> None:
        """Append replies to a stand-in queue: `model-parent`, `model-worker`, `model-reviewer`, `harness-work`, `harness-review`."""
        with open(self.standin / f"{name}.jsonl", "a") as handle:
            handle.writelines(json.dumps(item) + "\n" for item in items)

    def calls(self, name: str) -> list[dict[str, Any]]:
        path = self.standin / f"{name}.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def cycle(self, key: str, *, timeout: float = 240.0) -> dict[str, Any]:
        response = httpx.post(f"{self.url}/cycles", json={"key": key}, timeout=timeout)
        assert response.status_code == 200, response.text
        done = response.json()
        assert done.get("error") is None, f"cycle {key} raised: {done}\n{self.log.read_text()[-2000:]}"
        return done

    def rows(self, where: str, select: tuple[str, ...] = ("type", "fields")) -> list[dict[str, Any]]:
        return httpx.get(f"{self.url}/observations", params={"select": list(select), "filter": where, "limit": 200}, timeout=20).json()["rows"]

    def states(self) -> dict[str, str]:
        """Each unit's newest lifecycle record's state, from the parent's log."""
        newest: dict[str, str] = {}
        for row in reversed(self.rows(f"type in {list(records.LIFECYCLE)}")):  # oldest first, so the newest wins
            newest[row["fields"]["unit"]] = row["fields"]["state"]
        return newest

    def proposals(self, cycle_id: str) -> list[dict[str, Any]]:
        """What the model proposed in a cycle and how each ended: method, checkpoint_stage, outcome."""
        cycles = httpx.get(f"{self.url}/cycles", params={"limit": 50}, timeout=20).json()["cycles"]
        return next(c for c in cycles if c["cycle_id"] == cycle_id)["proposals"]

    def goal_commits(self, branch: str = GOAL_BRANCH) -> list[str]:
        """The subjects of the commits the goal's branch holds on origin that main does not, oldest first."""
        out = subprocess.run(["git", "log", "--reverse", "--format=%s", f"main..{branch}"], cwd=self.lane.origin, capture_output=True, text=True, check=True)
        return out.stdout.splitlines()

    def child_store(self, alias: str, tag: str) -> Path:
        return self.work_dir / ".loom" / "data" / "children" / "devloop-goal-2" / alias / tag



def load_parent_config(store: Path) -> dict[str, Any]:
    """The parent bundle's file as a mapping, its store moved into `store`."""
    data = yaml.safe_load(PARENT.read_text())
    data["storage"] = {"options": {"path": str(store / "devloop.sqlite3")}}
    return data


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


class Loop:
    """The parent bundle over a real store, registry and executor, its children behind a runner double. `put` stores a record as the
    adapter's recipe would have (a tap's stream, or a push), `cycle` turns one with a scripted model reply, `decision` is the gate's
    answer for a capability over the measures the store gives now."""

    def __init__(self, tmp_path: Path, data: dict[str, Any] | None = None) -> None:
        tmp_path.mkdir(parents=True, exist_ok=True)
        self.bundle = Bundle.model_validate(data or load_parent_config(tmp_path))
        self.storage = SqliteStorageBackend(self.bundle)
        self.runner = Runner()
        self._wire()
        self.transport = Scripted([])

    def _wire(self) -> None:
        supervision = Supervision(base_dir=BUNDLES, runner=self.runner, self_api="http://127.0.0.1:9")
        self.supervisor = Supervisor(self.bundle, self.storage, supervision)
        self.registry = SupervisedRegistry(self.bundle, self.supervisor)
        self.executor = Executor(self.registry, self.storage, audit=self.bundle.audit, workspace_for=partial(workspace_dir, self.bundle))

    def revise(self, note: str) -> None:
        """The same bundle with one more principle: a new revision, over the same store."""
        data = self.bundle.model_dump(mode="json")
        data.pop("revision")
        data["behavior"]["principles"] = [*data["behavior"]["principles"], note]
        self.bundle = Bundle.model_validate(data)
        self._wire()

    def put(self, adapter: str, record: dict[str, Any], stream: str | None = None) -> None:
        config = next(a for a in self.bundle.adapters if a.name == adapter)
        gate = NormalizeGate(config, normalize=config.streams[stream].normalize, source=f"{adapter}.{stream}") if stream else NormalizeGate(config)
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
        return self.storage.compute_measures(self.bundle.measures, now=now or now_utc())

    def decision(self, method: str) -> ApprovalMode:
        capability = self.registry.capability(method)
        return evaluate_gate(capability, Principal(id="t", kind=PrincipalKind.service), self.measures()).mode

    async def cycle(self, *replies: dict[str, Any], at: datetime, adapters=(), secrets=None):
        self.transport = Scripted([json.dumps(r) for r in replies])
        return await run_cycle(self.bundle, self.storage, self.registry, self.executor, actor=Principal(id="t", kind=PrincipalKind.service),
                               transport=self.transport, adapters=list(adapters), secrets=secrets, now=at, supervisor=self.supervisor)

    def close(self) -> None:
        self.storage.close()


def issue_record(body: str, number: int = 2) -> dict[str, Any]:
    """The issue record the GitHub tap emits for a body (its own function, in the shape GitHub gives the issue)."""
    taps = ROOT / "connectors" / "adapters" / "github" / "src"
    spec = importlib.util.spec_from_file_location("tap_github_under_test", taps / "loom_tap_github" / "tap.py")
    tap = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tap)
    return tap._issue(issue_item(number, GOAL_TITLE, body))


# --- rigs for the handlers, each in this process ---------------------------------------------------------------------------------------------


class Standins:
    """The stand-in `claude` and its queues for a test that runs a handler in this process: `install` puts it ahead on PATH and relaxes the
    harness's probe of the OS sandbox (a stand-in cannot answer it, and a test run may itself be inside one)."""

    def __init__(self, root: Path) -> None:
        self.dir = root / "standin"
        self.dir.mkdir()
        self.bin = root / "claude-bin"
        executable(self.bin / "claude", STANDIN_CLAUDE)

    def install(self, monkeypatch) -> Standins:
        from loom.harness import ClaudeCodeHarness

        monkeypatch.setenv("PATH", f"{self.bin}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("STANDIN_DIR", str(self.dir))
        monkeypatch.setitem(ClaudeCodeHarness.__init__.__kwdefaults__, "sandbox_check", ("/usr/bin/true",))
        return self

    def queue(self, name: str, *items: dict[str, Any]) -> None:
        with open(self.dir / f"{name}.jsonl", "a") as handle:
            handle.writelines(json.dumps(item) + "\n" for item in items)

    def calls(self, name: str) -> list[dict[str, Any]]:
        path = self.dir / f"{name}.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def gh_stub(root: Path, body: str = "the goal's body") -> Path:
    """A `gh` that answers an issue read with `body` and keeps the argv of each call beside itself (`calls.log`)."""
    where = executable(root / "gh-bin" / "gh", f'#!/bin/sh\necho "$@" >> "$(dirname "$0")/calls.log"\ncat <<\'END\'\n{body}\nEND\n')
    return where


class Log:
    """A real Agent API over a store that declares the parent's events adapter (the one in the bundle): the parent's log as a handler
    reaches it, to read and to write. `fields` reads back what was stored."""

    def __init__(self, tmp_path: Path) -> None:
        events = next(a for a in yaml.safe_load(PARENT.read_text())["adapters"] if a["name"] == "events")
        (tmp_path / "log").mkdir()
        data = {"name": "fake-parent", "schema_version": "v1", "goal": {"objectives": {"noop": "m.events >= 0"}},
                "measures": {"events": {"aggregation": "count", "default": 0}}, "behavior": {"directive": "a log"}, "adapters": [events],
                "inference": {"provider": "local", "model": "m", "location": "local", "structured_output": "prompt_fallback"},
                "storage": {"options": {"path": str(tmp_path / "log" / "log.sqlite3")}}}
        bundle = Bundle.model_validate(data)
        self.storage = SqliteStorageBackend(bundle, shared_across_threads=True)
        registry = Registry(bundle)
        commands = Commands(bundle, self.storage, registry, Executor(registry, self.storage))
        self.context = serving(create_app(bundle, self.storage, commands=commands))
        self.url = self.context.__enter__()

    def fields(self, where: str = "true") -> list[dict[str, Any]]:
        rows = httpx.get(f"{self.url}/observations", params={"select": ["fields"], "filter": where, "limit": 500}, timeout=20).json()["rows"]
        return [row["fields"] for row in rows]

    def close(self) -> None:
        self.context.__exit__(None, None, None)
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

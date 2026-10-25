"""The dev loop's handlers (`src/loom_devloop/`), one at a time, each in this process.

The worker and the reviewer run the real handler over a real repository with a bare origin, real git and a stand-in `claude` (the model of a
harness, no more); what they report is read back from a real Agent API over a store that declares the parent's events adapter. Publish and hold
run over a double of the one place the package starts a process, so the argv of every call is seen exactly; what the real doors and the real
tap answer is `tests/test_devloop_e2e.py`'s. The tricky cases of goal 2 live here where a handler decides them: a session lost mid-task, a
change outside the lane, a usage limit, a unit the door refused.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from loom_devloop import hold, log, proc, publish, records, reviewer, sandbox, worker
from loom_devloop.proc import DevloopError, Done

from loom.tools.children import Parent, ParentUnreachable

from .children_support import Host
from .devloop_support import DEMO_EDITS, UNIT, WORKTREE, Claude, Log, copy_repo, gh_stub, git, make_repo, pull_record, the_report, verdict_of
from .doors import CHECKLIST, GOAL, ISSUE_TITLE, Lane, Memory, clean_env, issue_body, lane_template_for, pr_open, run_door
from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)
from .one_certificate import one_certificate  # noqa: F401  (a fixture)
from .cheap_spawns import spawn_without_fork  # noqa: F401  (a fixture)

LANE = "harness"


@dataclass
class Rig:
    repo: Path
    standins: Claude
    log: Log
    workspace: Path

    @property
    def worktree(self) -> Path:
        return self.repo / ".claude" / "worktrees" / WORKTREE

    def reports(self) -> list[dict]:
        return self.log.fields("type == 'report'")


@pytest.fixture(scope="module")
def repo_template(tmp_path_factory):
    root = tmp_path_factory.mktemp("repo-template")
    make_repo(root)
    return root


@pytest.fixture(scope="module")
def lane_template(tmp_path_factory):
    return lane_template_for(tmp_path_factory)


@pytest.fixture(scope="module")
def host():
    with Host() as served:  # the file's one Loom server: each test serves its own log from it
        yield served


@pytest.fixture(scope="module")
def served_log(host, tmp_path_factory):
    made = Log(tmp_path_factory.mktemp("log"), host)  # the parent's log, built once: each test empties it
    yield made
    made.close()


@pytest.fixture
def rig(tmp_path, monkeypatch, repo_template, served_log):
    repo = copy_repo(repo_template, tmp_path)
    monkeypatch.chdir(repo)
    standins = Claude().install(monkeypatch)
    parent = served_log.reset()
    monkeypatch.setenv("GH", str(gh_stub(tmp_path)))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    yield Rig(repo, standins, parent, workspace)


async def run_work(rig: Rig, *, unit: str = UNIT, findings: list[str] | None = None, lines: list[str] | None = None):
    return await worker.work(unit, unit.partition("/")[0], 2, lines or [CHECKLIST[0]], findings=findings, workspace=rig.workspace, parent=rig.log.parent)


# --- the worker ------------------------------------------------------------------------------------------------------------------------


async def test_a_unit_runs_in_its_own_worktree(rig):
    rig.standins.queue("harness-work", {"edits": DEMO_EDITS, "reply": the_report()})

    result = await run_work(rig, lines=[CHECKLIST[1], CHECKLIST[2]])

    assert git(rig.worktree, "symbolic-ref", "--short", "HEAD").strip() == UNIT  # the unit's branch, cut from origin's main
    assert git(rig.worktree, "rev-parse", "HEAD") == git(rig.repo, "rev-parse", "origin/main")
    [call] = rig.standins.calls("harness")
    assert Path(call["cwd"]).resolve() == rig.worktree.resolve() and not call["resumed"]
    argv = call["argv"]
    assert argv[argv.index("--model") + 1] == "sonnet" and argv[argv.index("--plugin-dir") + 1].endswith("clients/claude-code")
    assert {k: v for k, v in call["env"].items() if k in ("LOOM_URL", "LOOM_ADAPTER")} == {"LOOM_URL": rig.log.url, "LOOM_ADAPTER": "events"}  # the hooks' target only
    [report] = rig.reports()
    assert (report["state"], report["unit"], report["goal"], report["lane"], report["worktree"]) == ("reported", UNIT, 2, LANE, WORKTREE)
    assert report["paths"] == ["src/demo.py", "tests/test_demo.py"] and report["outside"] == []  # read from git, staged by Loom
    assert report["covers"] == [CHECKLIST[0]] and report["mutation"].startswith("dropped the guard") and report["commit_message"].startswith("feat(#2)")
    assert report["session"] == call["session"] and report["usage"]["tokens"]["prompt_tokens"] == 11
    for text in (f"branch {UNIT}", "goal #2, lane harness", f"- {CHECKLIST[1]}", f"- {CHECKLIST[2]}", "Never commit or push", "ONE JSON object"):
        assert text in call["stdin"]  # the task names the unit and the lines it finishes, and no others
    assert CHECKLIST[0] not in call["stdin"]
    assert result == {"unit": UNIT, "state": "reported", "session": call["session"], "paths": 2}
    assert git(rig.worktree, "rev-parse", "HEAD") == git(rig.repo, "rev-parse", "origin/main")  # nothing was committed


async def test_a_lost_session_is_resumed(rig):
    """The run dies mid-task (a crash, a timeout): the report says so with the session's id, which the next call resumes."""
    rig.standins.queue("harness-work", {"mode": "crash", "edits": [["write", "src/half.py", "X = 1\n"]]}, {"edits": DEMO_EDITS, "reply": the_report()})

    await run_work(rig)
    [lost] = rig.reports()
    first = rig.standins.calls("harness")[0]
    assert lost["state"] == "failed" and lost["session"] == first["session"] and "exited 137" in lost["reason"]

    await run_work(rig)  # told nothing new: it goes on where it stopped
    second = rig.standins.calls("harness")[1]
    assert second["resumed"] and second["session"] == first["session"] and "ended before you reported" in second["stdin"]
    done = next(r for r in rig.reports() if r["state"] == "reported")
    assert "src/half.py" in done["paths"]  # the work the lost run did is still in the worktree
    assert (rig.workspace / f"{WORKTREE}.session").read_text() == first["session"]


# The commit rules a task states are read from their sources when it is written. These readers are the test's own (a pattern over the
# file's text, not the worker's parse), and `unstated` is what a task leaves out of what a worker must be told.


def number_in(text: str, name: str) -> int:
    return int(re.search(rf"^{name}\s*=\s*(\d+)", text, re.MULTILINE).group(1))


def sources(root: Path, *, hook: int, door: int, suite: int, mutation: int, names: int) -> None:
    """The rules' sources with the numbers given, in the files they are read from."""
    for file, text in {
        ".githooks/commit-msg": f"_MAX_BODY_WORDS = {hook}\n",
        "scripts/pr_open.py": f"MAX_COMMIT_WORDS = {door}\nMAX_SUITE = {suite}\nMAX_MUTATION = {mutation}\n",
        "kinds.toml": f"[kind.test]\ntest_name_max = {names}\n",
    }.items():
        (root / file).parent.mkdir(parents=True, exist_ok=True)
        (root / file).write_text(text)


def stated(task: str, n: int) -> bool:
    return re.search(rf"(?<![\d.]){n}(?![\d.])", task) is not None


def unstated(task: str, *, goal: int, cap: int, suite: int, mutation: int, names: int, budget: int) -> list[str]:
    """What the task leaves out: the header shape, the Why and Risk lines and what a Risk line is not, each number from its source, the
    closing keywords."""
    found = {
        "the header shape": f"type(#{goal}): title" in task,
        "a Why line": "`Why:`" in task, "a Risk line": "`Risk:`" in task, "a Risk line is no grade": "never a grade" in task,
        "the body cap": stated(task, cap), "the suite line's limit": stated(task, suite), "the mutation line's limit": stated(task, mutation),
        "the test name limit": stated(task, names), "the worker's budget": stated(task, budget),
        "the closing keywords": "close" in task and f"`Refs #{goal}`" in task,
    }
    return [what for what, ok in found.items() if not ok]


POINTER = (  # the pointer a task once held: where the rules live, none of them
    "Your change must pass the commit rules, and the publish door refuses a change that breaks them. They live in `.githooks/commit-msg`\n"
    "(the message: header shape, body word cap, the Risk line) and `kinds.toml` (test names, size budgets): read both before you stage."
)


@pytest.mark.parametrize("resumed, findings", [(False, []), (False, ["no test"]), (True, ["no test"]), (True, [])], ids=["first", "first-again", "bounce", "continue"])
def test_a_task_states_the_commit_rules(tmp_path, resumed, findings):
    """Every task states the rules, each number from its source (here a checkout whose sources hold numbers no rule has, so that none
    can be restated): the budget is the cap less the lines the door adds, at the characters a word the worker's task names."""
    sources(tmp_path, hook=111, door=109, suite=77, mutation=133, names=31)
    task = worker.prompt_for(UNIT, LANE, 2, [CHECKLIST[0]], findings, resumed=resumed, root=tmp_path)
    lines = 2 + 1 + 20 + 1 + 34  # Unit: <branch>; Suite: at most 77 characters; Mutation: at most 133, at 4 characters a word
    assert unstated(task, goal=2, cap=109, suite=77, mutation=133, names=31, budget=109 - lines) == []  # (the lower of hook and door)
    assert not stated(task, 111) and not stated(task, 120) and not stated(task, 40)  # none of the real numbers, nor the ones it once had


def test_the_real_rules_are_stated():
    root = Path(worker.__file__).resolve().parents[2]
    door_text = (root / "scripts/pr_open.py").read_text()
    hook, door = number_in((root / ".githooks/commit-msg").read_text(), "_MAX_BODY_WORDS"), number_in(door_text, "MAX_COMMIT_WORDS")
    suite, mutation = number_in(door_text, "MAX_SUITE"), number_in(door_text, "MAX_MUTATION")
    names = number_in(next(t for t in (root / "kinds.toml").read_text().split("\n[") if t.startswith("kind.test]")), "test_name_max")
    task = worker.prompt_for(UNIT, LANE, 2, [CHECKLIST[0]], [], resumed=False, root=root)
    cap = min(hook, door)
    assert unstated(task, goal=2, cap=cap, suite=suite, mutation=mutation, names=names, budget=cap - (2 + 1 + -(-suite // 4) + 1 + -(-mutation // 4))) == []


def test_a_pointer_states_no_rule():
    left = unstated(POINTER, goal=2, cap=120, suite=120, mutation=200, names=40, budget=36)
    assert left == ["the header shape", "a Why line", "a Risk line", "a Risk line is no grade", "the body cap", "the suite line's limit",
                    "the mutation line's limit", "the test name limit", "the worker's budget", "the closing keywords"]  # (the check bites)


@pytest.mark.parametrize("broken, why", [
    ({".githooks/commit-msg": "_MAX_BODY_WORDS = 'many'\n"}, "_MAX_BODY_WORDS"),
    ({".githooks/commit-msg": "NOT_THE_NAME = 5\n"}, "_MAX_BODY_WORDS"),
    ({"scripts/pr_open.py": "def broken(:\n"}, "not Python"),
    ({"kinds.toml": "[kind.test]\n"}, "test_name_max"),
    ({"kinds.toml": "not toml ="}, "test_name_max"),
], ids=["not a number", "absent", "not python", "no limit", "not toml"])
def test_unreadable_rules_stop_the_task(tmp_path, broken, why):
    sources(tmp_path, hook=120, door=120, suite=120, mutation=200, names=40)
    for file, text in broken.items():
        (tmp_path / file).write_text(text)
    with pytest.raises(DevloopError, match=why):
        worker.prompt_for(UNIT, LANE, 2, [CHECKLIST[0]], [], resumed=False, root=tmp_path)


def test_missing_rules_stop_the_task(tmp_path):
    with pytest.raises(DevloopError, match=r"\.githooks/commit-msg"):
        worker.prompt_for(UNIT, LANE, 2, [CHECKLIST[0]], [], resumed=False, root=tmp_path)


async def test_a_unit_without_the_rules_fails(rig):
    (rig.repo / "kinds.toml").unlink()  # the checkout has lost one of the sources
    rig.standins.queue("harness-work", {"edits": DEMO_EDITS, "reply": the_report()})
    await run_work(rig)
    [report] = rig.reports()
    assert report["state"] == "failed" and "kinds.toml" in report["reason"] and rig.standins.calls("harness") == []  # never run without them


async def test_a_usage_limit_is_reported_as_one(rig):
    rig.standins.queue("harness-work", {"mode": "limit"})
    await run_work(rig)
    [report] = rig.reports()
    assert report["state"] == "limit" and "usage limit" in report["reason"] and report["paths"] == []
    assert "commit_message" not in report and "covers" not in report  # there is nothing here to publish


async def test_a_change_outside_the_lane(rig):
    rig.standins.queue("harness-work", {"edits": [*DEMO_EDITS, ["write", "docs/protocols/x.md", "x\n"], ["write", "kinds.toml", "y\n"]], "reply": the_report()})
    await run_work(rig)
    [report] = rig.reports()
    assert report["state"] == "outside" and report["outside"] == ["docs/protocols/x.md", "kinds.toml"]
    assert "commit_message" not in report and "docs/protocols/x.md" in report["reason"]  # the reason names what strayed


@pytest.mark.parametrize("edits, reply, reason", [
    (DEMO_EDITS, "all done", "not the JSON report"),  # (the shapes of a report that is not one: test_a_report_is_the_whole_final_message)
    ([], the_report(), "staged no change"),
], ids=["prose", "no-change"])
async def test_a_run_without_a_report_failed(rig, edits, reply, reason):
    rig.standins.queue("harness-work", {"edits": edits, "reply": reply})
    await run_work(rig)
    [report] = rig.reports()
    assert report["state"] == "failed" and reason in report["reason"]


async def test_a_bounce_resumes_with_the_findings(rig):
    rig.standins.queue("harness-work", {"edits": DEMO_EDITS, "reply": the_report()}, {"edits": [["write", "src/demo.py", "VALUE = 2\n"]], "reply": the_report()})
    await run_work(rig)
    await run_work(rig, findings=["no test of the refusal", "the mutation is not named"])
    first, second = rig.standins.calls("harness")
    assert second["resumed"] and second["session"] == first["session"]
    assert "- no test of the refusal" in second["stdin"] and "- the mutation is not named" in second["stdin"]
    assert [r["state"] for r in rig.reports()] == ["reported", "reported"]
    assert git(rig.worktree, "diff", "--cached", "--name-only").split() == ["src/demo.py", "tests/test_demo.py"]  # the worktree is the one unit's


async def test_a_unit_must_fit_its_lane_and_goal(rig):
    for unit, lane, goal, name in [(UNIT, "core", 2, None), (UNIT, LANE, 3, None), (UNIT, LANE, 2, "other-worktree"), ("not a unit", LANE, 2, None)]:
        with pytest.raises((DevloopError, ValueError)):
            await worker.work(unit, lane, goal, [CHECKLIST[0]], worktree=name, workspace=rig.workspace, parent=rig.log.parent)
    assert rig.standins.calls("harness") == [] and rig.reports() == [] and not rig.worktree.exists()  # nothing ran, nothing was reported


async def test_a_lane_needs_its_document(rig):
    await worker.work("ghost/2-demo", "ghost", 2, [CHECKLIST[0]], workspace=rig.workspace, parent=rig.log.parent)
    [report] = rig.reports()
    assert report["state"] == "failed" and "docs/modules/ghost.md" in report["reason"] and rig.standins.calls("harness") == []


async def test_a_foreign_worktree_is_refused(rig):
    other = rig.repo / ".claude" / "worktrees" / WORKTREE
    git(rig.repo, "worktree", "add", "-q", "-b", "elsewhere", str(other))
    await run_work(rig)
    [report] = rig.reports()
    assert report["state"] == "failed" and "not the unit's worktree" in report["reason"] and rig.standins.calls("harness") == []


def goal_tip(rig: Rig, name: str = "goal/2-demo") -> str:
    """Someone else's unit lands on the goal's branch on origin; returns its tip."""
    git(rig.repo, "checkout", "-q", "-b", "scratch", "main")
    (rig.repo / "other.txt").write_text("someone else's unit\n")
    git(rig.repo, "add", "other.txt")
    git(rig.repo, "commit", "-q", "-m", "feat(#2): other")
    git(rig.repo, "push", "-q", "origin", f"scratch:refs/heads/{name}")
    tip = git(rig.repo, "rev-parse", "HEAD").strip()
    git(rig.repo, "checkout", "-q", "main")
    git(rig.repo, "fetch", "-q", "origin")
    return tip


async def test_a_refused_unit_is_restacked(rig):
    rig.standins.queue("harness-work", {"edits": DEMO_EDITS, "reply": the_report()}, {"peek": ["src/demo.py", "other.txt"], "reply": the_report()})
    await run_work(rig)
    tip = goal_tip(rig)
    await log.post(rig.log.parent, records.record(records.VERDICT, UNIT, records.REFUSED, pushed=False, reason="does not apply cleanly"))

    await run_work(rig, findings=["does not apply cleanly"])

    seen = rig.standins.calls("harness")[1]["peek"]
    assert seen == {"src/demo.py": "VALUE = 1\n", "other.txt": "someone else's unit\n"}  # on the tip, its own change still on top
    assert git(rig.worktree, "rev-parse", "HEAD").strip() == tip


async def test_a_pushed_unit_is_not_restacked(rig):
    rig.standins.queue("harness-work", {"edits": DEMO_EDITS, "reply": the_report()}, {"reply": the_report()})
    await run_work(rig)
    before = git(rig.worktree, "rev-parse", "HEAD").strip()
    goal_tip(rig)
    await log.post(rig.log.parent, records.record(records.VERDICT, UNIT, records.NEEDS_REVIEW, pushed=True))

    await run_work(rig, findings=["a finding"])

    assert git(rig.worktree, "rev-parse", "HEAD").strip() == before  # the door folds a fix into the unit's commit wherever it sits


async def test_a_unit_is_claimed_first(rig, monkeypatch):
    """Work in flight is state: the unit stands `working` from the moment the worker is handed its task, before a worktree is made."""
    seen = {}
    real = worker.ensure_worktree

    async def spy(*args):
        seen[len(seen)] = (rig.log.fields("type == 'claim'"), rig.reports())
        return await real(*args)

    monkeypatch.setattr(worker, "ensure_worktree", spy)
    rig.standins.queue("harness-work", {"edits": DEMO_EDITS, "reply": the_report()}, {"reply": the_report()})
    await run_work(rig)
    [claim], reports = seen[0]
    assert (claim["state"], claim["unit"], claim["lines"], claim["bounce"], claim["worktree"]) == ("working", UNIT, [CHECKLIST[0]], False, WORKTREE) and reports == []
    assert (await log.states(rig.log.parent))[UNIT]["state"] == "reported"  # its report is the newest record, so the unit stands reported

    await run_work(rig, findings=["a finding"])
    claims, _ = seen[1]
    assert [c["bounce"] for c in reversed(claims)] == [False, True]  # (newest first) the second claim is a bounce


async def test_a_crash_leaves_no_unit_working(rig, monkeypatch):
    async def boom(*args):
        raise RuntimeError("the disk is gone")

    monkeypatch.setattr(worker, "ensure_worktree", boom)
    with pytest.raises(RuntimeError, match="the disk is gone"):
        await run_work(rig)
    [report] = rig.reports()
    assert report["state"] == "failed" and "RuntimeError" in report["reason"] and "the disk is gone" in report["reason"]
    assert (await log.states(rig.log.parent))[UNIT]["state"] == "failed"  # bounced to the worker, never left in flight


async def test_a_usage_limit_leaves_a_wait(rig):
    reset = int((datetime.now(timezone.utc) + timedelta(hours=2)).timestamp())
    rig.standins.queue("harness-work", {"mode": "limit", "limit": f"Claude AI usage limit reached|{reset}"})
    await run_work(rig)
    [report] = rig.reports()
    until = datetime.fromtimestamp(reset, timezone.utc).isoformat()
    assert report["state"] == "limit" and report["resets_at"] == until
    [wait] = rig.log.fields("type == 'wait'")
    assert (wait["unit"], wait["until"]) == (UNIT, until)
    assert datetime.strptime(wait["at"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc) < datetime.now(timezone.utc)  # (see records.wait)

    rig.standins.queue("harness-work", {"mode": "limit", "limit": "Claude AI usage limit reached"})  # a wording with no reset: nothing to wait for
    await run_work(rig)
    assert len(rig.log.fields("type == 'wait'")) == 1 and "resets_at" not in rig.reports()[0]


async def test_a_moved_referee_file_is_outside(rig):
    """A file moved into the lane's scope is also a deletion outside it: the staged paths are read without rename detection (as the
    door reads them), so the source of a rename counts."""
    (rig.repo / "scripts").mkdir(exist_ok=True)
    (rig.repo / "scripts" / "referee.py").write_text("".join(f"RULE_{n} = {n}\n" for n in range(30)))
    git(rig.repo, "add", "scripts/referee.py")
    git(rig.repo, "commit", "-q", "-m", "a referee file")
    git(rig.repo, "push", "-q", "origin", "main")
    moved = "".join(f"RULE_{n} = {n}\n" for n in range(30))
    rig.standins.queue("harness-work", {"edits": [["remove", "scripts/referee.py"], ["write", "src/referee.py", moved], *DEMO_EDITS[1:]], "reply": the_report()})

    await run_work(rig)

    [report] = rig.reports()
    assert git(rig.worktree, "diff", "--cached", "--name-status", "-M").split()[:2] == ["R100", "scripts/referee.py"]  # (git itself calls it a rename)
    assert report["state"] == "outside" and report["outside"] == ["scripts/referee.py"] and report["paths"] == ["scripts/referee.py", "src/referee.py", "tests/test_demo.py"]


async def test_git_failure_keeps_the_session(rig):
    """The run happened and left its session; reading its change failed (an index lock): the report says so with the id, and the
    next call resumes that session."""
    rig.standins.queue("harness-work", {"edits": DEMO_EDITS, "reply": the_report(), "hold_index": True})
    await run_work(rig)
    [lost] = rig.reports()
    first = rig.standins.calls("harness")[0]
    assert lost["state"] == "failed" and "reading its change from git failed" in lost["reason"] and lost["session"] == first["session"]
    assert (rig.workspace / f"{WORKTREE}.session").read_text() == first["session"]

    (Path(rig.worktree) / git(rig.worktree, "rev-parse", "--git-path", "index.lock").strip()).unlink()  # the lock was the stand-in's
    rig.standins.queue("harness-work", {"reply": the_report()})
    await run_work(rig)
    second = rig.standins.calls("harness")[1]
    assert second["resumed"] and second["session"] == first["session"]
    assert [r["state"] for r in rig.reports()] == ["reported", "failed"]  # (newest first)


@pytest.mark.parametrize("end", ["cancel", "timeout"])
async def test_a_stopped_handler_leaves_no_process(tmp_path, end):
    """A child runs inside its parent now, and stopping it cancels what it is doing: the command it started goes with it, and
    what that command started (uv to pytest) holding its pipes too, so the stop cannot stall on them."""
    script = f'sleep 60 & echo $! > {tmp_path}/inner; echo $$ > {tmp_path}/outer; wait'
    running = asyncio.ensure_future(proc.run(["sh", "-c", script], cwd=tmp_path, timeout=90.0 if end == "cancel" else 1.0))
    for _ in range(200):
        if (tmp_path / "outer").exists() and (tmp_path / "outer").read_text().strip():
            break
        await asyncio.sleep(0.02)
    pids = [int((tmp_path / name).read_text()) for name in ("outer", "inner")]
    try:
        for pid in pids:
            os.kill(pid, 0)  # both run

        if end == "cancel":
            running.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(running, 20)  # (bounded: a stalled stop fails here)
        else:
            with pytest.raises(DevloopError, match="ran over"):
                await asyncio.wait_for(running, 20)

        for pid in pids:
            for _ in range(100):  # (a descendant is reaped by init, a moment after it ends)
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                await asyncio.sleep(0.05)
            else:
                pytest.fail(f"process {pid} is still running after the handler was stopped")
    finally:
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_a_lane_scope_is_its_document_s_line(tmp_path):
    doc = tmp_path / "docs" / "modules"
    doc.mkdir(parents=True)
    (doc / "a.md").write_text("# Lane: a\n\n**Goal:** g.\n\n**Scope:** `src/loom/core/`, `README.md`,\n`docs/instructions/`, tests.\n**Restriction:** open.\n")
    (doc / "b.md").write_text("# Lane: b\n\n**Scope:** `src/x/`\n")
    (doc / "c.md").write_text("# Lane: c\n\nno scope here\n")
    assert worker.lane_scope(tmp_path, "a") == ["src/loom/core/", "README.md", "docs/instructions/", "tests/"]
    assert worker.lane_scope(tmp_path, "b") == ["src/x/"]
    for lane in ("c", "missing"):
        with pytest.raises(DevloopError):
            worker.lane_scope(tmp_path, lane)
    scope = worker.lane_scope(tmp_path, "a")
    assert worker.outside(["src/loom/core/x.py", "README.md", "tests/test_x.py", "docs/instructions/a.md"], scope) == []
    assert worker.outside(["src/loom/coreish.py", "README.md.bak", "src/loom/harness/x.py", "docs/other.md"], scope) == [
        "src/loom/coreish.py", "README.md.bak", "src/loom/harness/x.py", "docs/other.md"]  # a folder is a folder and a file is that file


def test_a_linked_worktree_is_no_checkout(tmp_path, monkeypatch, repo_template):
    """The loop works in the checkout it was started in, whose `.git` is a folder; started from a linked worktree (whose `.git` is a file)
    it would make its unit worktrees under that one, so it refuses."""
    repo = copy_repo(repo_template, tmp_path)
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", "-b", "elsewhere", str(linked))
    monkeypatch.chdir(repo)
    assert proc.checkout() == repo.resolve() or proc.checkout() == repo
    monkeypatch.chdir(linked)
    assert (linked / ".git").is_file()
    with pytest.raises(DevloopError, match="is not one"):
        proc.checkout()
    monkeypatch.chdir(tmp_path)
    with pytest.raises(DevloopError, match="is not one"):
        proc.checkout()


async def test_a_silent_log_is_a_loop_error():
    """So a worker that cannot read the parent's log says so in its report, instead of ending without one."""
    nobody = Parent("http://127.0.0.1:9", "events")
    for call in (log.history(nobody), log.post(nobody, {"kind": "report"})):
        with pytest.raises(DevloopError, match="did not answer"):
            await call


def test_a_report_is_the_whole_final_message():
    good = {"message": "feat(#2): a\n\nWhy: a.", "covers": ["a line"], "mutation": "m"}
    assert worker.parse_report(json.dumps(good)) == {"commit_message": good["message"], "covers": ["a line"], "mutation": "m"}
    assert worker.parse_report("```json\n" + json.dumps(good) + "\n```")["covers"] == ["a line"]
    for bad in ("done", "", "[]", json.dumps({**good, "covers": "a line"}), json.dumps({**good, "covers": [1]}), "Here it is: " + json.dumps(good)):
        assert worker.parse_report(bad) is None


# --- the reviewer ----------------------------------------------------------------------------------------------------------------------------


def commit_unit(rig: Rig, unit: str = UNIT, ruling: str = "Ruling: the fixture may be broad") -> str:
    """A unit's commit in the repository, on a branch of its own cut from main (nothing checked out), its message as the publish door writes
    one: the worker's words, then the trailers. One `fast-import` in place of a checkout, an add, a commit and a checkout back."""
    branch = unit.replace("/", "-")
    message = f"feat(#2): a thing\n\nWhy: the worker's reason.\nRisk: the worker's risk.\n\nUnit: {unit}\nSuite: 3 passed\nMutation: the worker's mutation\n{ruling}\n"
    stream = (f"commit refs/heads/{branch}\ncommitter T <t@example.com> {int(time.time())} +0000\ndata {len(message.encode())}\n{message}"
              "from refs/heads/main\nM 100644 inline src/thing.py\ndata 11\nVALUE = 41\n\n")
    subprocess.run(["git", "-C", str(rig.repo), "fast-import", "--quiet"], input=stream.encode(), check=True)
    return git(rig.repo, "rev-parse", f"refs/heads/{branch}").strip()


async def verdict(rig: Rig, unit: str, state: str, **more):
    await log.post(rig.log.parent, records.record(records.VERDICT, unit, state, pushed=True, **more))


async def test_the_oldest_needed_review_goes(rig):
    first, second = commit_unit(rig), commit_unit(rig, "harness/2-later")
    await verdict(rig, UNIT, records.NEEDS_REVIEW, sha=first, reasons=["a referee file changed"], branch="goal/2-demo")
    await verdict(rig, "harness/2-later", records.NEEDS_REVIEW, sha=second, reasons=["another"])
    await verdict(rig, "harness/2-clean", records.CLEAN, sha=first)
    rig.standins.queue("harness-review", {"reply": verdict_of(["no test of the refusal"]), "peek": ["unit.diff", "src/thing.py"],
                                          "run": [["git", "log", "-1", "--format=%B"], ["git", "status", "--porcelain"]]})

    result = await reviewer.judge(parent=rig.log.parent)

    [call] = rig.standins.calls("harness")
    assert call["kind"] == "review" and Path(call["cwd"]).name == f"review-{WORKTREE}"
    for text in ("a referee file changed", "Ruling: the fixture may be broad", "blind judge", "ONE JSON object", "unit.diff", "the goal's body"):
        assert text in call["stdin"]
    for blind in ("the worker's reason", "the worker's risk", "the worker's mutation", "Suite: 3 passed", "another", first, second, "goal/2-demo"):
        assert blind not in call["stdin"]  # the judge reads the diff and the rulings, never how the work was made (nor the commit that has it)
    assert "VALUE = 41" in call["peek"]["unit.diff"] and call["peek"]["src/thing.py"] == "VALUE = 41\n"  # the diff is a file, whole; the tree has the change
    assert call["ran"]["git status --porcelain"].splitlines() == ["A  src/thing.py", "?? unit.diff"]  # the change staged on the commit before the unit
    assert call["ran"]["git log -1 --format=%B"].strip() == "init"  # and a log that holds nothing the worker wrote of it
    assert not (rig.repo / ".claude" / "worktrees" / f"review-{WORKTREE}").exists() and rig.worktree.exists() is False
    [review] = rig.log.fields("type == 'review'")
    assert (review["unit"], review["state"], review["sha"], review["findings"]) == (UNIT, "reviewed_findings", first, ["no test of the refusal"])
    assert review["parsed"] and review["mutations"] == ["dropped the guard"] and result == {"unit": UNIT, "state": "reviewed_findings", "findings": 1}
    assert [(c["state"], c["unit"]) for c in rig.log.fields("type == 'claim'")] == [("reviewing", UNIT)]  # in flight while it ran


async def test_the_whole_diff_goes_to_the_judge(rig):
    """A diff of any size is the judge's to read whole: it is a file, never cut to fit a prompt."""
    sha = commit_unit(rig)
    git(rig.repo, "checkout", "-q", "harness-2-demo")
    (rig.repo / "src" / "big.py").write_text("".join(f"LINE_{n} = {n}\n" for n in range(40_000)))  # ~600 kB of diff
    git(rig.repo, "add", "src/big.py")
    git(rig.repo, "commit", "-q", "--amend", "--no-edit")
    sha = git(rig.repo, "rev-parse", "HEAD").strip()
    git(rig.repo, "checkout", "-q", "main")
    await verdict(rig, UNIT, records.NEEDS_REVIEW, sha=sha)
    rig.standins.queue("harness-review", {"reply": verdict_of([]), "peek": ["unit.diff"]})
    await reviewer.judge(parent=rig.log.parent)
    [call] = rig.standins.calls("harness")
    assert "+LINE_39999 = 39999" in call["peek"]["unit.diff"] and len(call["peek"]["unit.diff"]) > 500_000
    assert "LINE_39999" not in call["stdin"]


async def test_a_unit_gets_one_review(rig):
    """A verdict that says `needed` again after the fix (the door reads the same triggers) offers no second review."""
    sha = commit_unit(rig)
    await verdict(rig, UNIT, records.NEEDS_REVIEW, sha=sha)
    await log.post(rig.log.parent, records.record(records.REVIEW, UNIT, records.REVIEWED_FINDINGS, sha=sha, findings=["a"]))
    await verdict(rig, UNIT, records.NEEDS_REVIEW, sha=sha)  # (however it got recorded: the handler reads the reviews, not the verdict alone)
    with pytest.raises(DevloopError, match="nothing to judge"):
        await reviewer.judge(parent=rig.log.parent)
    assert rig.standins.calls("harness") == []


async def test_no_finding_is_a_clean_review(rig):
    sha = commit_unit(rig)
    await verdict(rig, UNIT, records.NEEDS_REVIEW, sha=sha)
    rig.standins.queue("harness-review", {"reply": verdict_of([])})
    assert (await reviewer.judge(parent=rig.log.parent))["state"] == "reviewed_clean"
    assert [r["state"] for r in rig.log.fields("type == 'review'")] == ["reviewed_clean"]


@pytest.mark.parametrize("states", [[], [records.CLEAN], [records.REPORTED], [records.NEEDS_REVIEW, records.REVIEWED_CLEAN]], ids=["none", "clean", "reported", "reviewed"])
async def test_no_review_without_a_verdict(rig, states):
    sha = commit_unit(rig)
    for state in states:
        kind = records.REPORT if state == records.REPORTED else records.REVIEW if state.startswith("reviewed") else records.VERDICT
        await log.post(rig.log.parent, records.record(kind, UNIT, state, sha=sha, pushed=True))
    before = rig.log.fields("type == 'review'")
    with pytest.raises(DevloopError, match="nothing to judge"):
        await reviewer.judge(parent=rig.log.parent)
    assert rig.standins.calls("harness") == [] and rig.log.fields("type == 'review'") == before  # nothing ran, nothing was reported


async def test_a_verdict_needs_its_commit(rig):
    await verdict(rig, UNIT, records.NEEDS_REVIEW, sha=None)
    with pytest.raises(DevloopError, match="names no commit"):
        await reviewer.judge(parent=rig.log.parent)


async def test_an_unfinished_judge_is_silent(rig):
    sha = commit_unit(rig)
    await verdict(rig, UNIT, records.NEEDS_REVIEW, sha=sha)
    rig.standins.queue("harness-review", {"mode": "limit"})
    with pytest.raises(DevloopError, match="did not finish"):
        await reviewer.judge(parent=rig.log.parent)  # not a clean review and not a finding: the verdict stays unreviewed
    assert rig.log.fields("type == 'review'") == [] and not (rig.repo / ".claude" / "worktrees" / f"review-{WORKTREE}").exists()
    assert (await log.states(rig.log.parent))[UNIT]["state"] == "needs_review"  # given back, not left reviewing: a review may be asked for again
    rig.standins.queue("harness-review", {"reply": verdict_of([])})
    assert (await reviewer.judge(parent=rig.log.parent))["state"] == "reviewed_clean"


def test_unreadable_verdict_is_a_finding():
    assert reviewer.parse_findings(verdict_of(["a"])) == (["a"], ["dropped the guard"], True)
    assert reviewer.parse_findings("```json\n" + verdict_of([]) + "\n```") == ([], ["dropped the guard"], True)
    for bad in ("looks fine to me", "", json.dumps({"findings": "none"}), json.dumps({"findings": [1]}), "[]"):
        findings, mutations, parsed = reviewer.parse_findings(bad)
        assert len(findings) == 1 and "not the JSON verdict" in findings[0] and mutations == [] and not parsed  # never read as a clean one


def test_the_role_is_the_definitions_body():
    text = (Path(__file__).resolve().parent.parent / ".claude" / "agents" / "loom-judge.md").read_text()
    role = reviewer.role_of(text)
    assert role.startswith("You are the blind judge") and "name:" not in role.splitlines()[0] and "---" not in role.splitlines()[0]


# --- publish ---------------------------------------------------------------------------------------------------------------------------------


JUNIT = '<?xml version="1.0"?><testsuites><testsuite name="pytest" errors="{e}" failures="{f}" skipped="{s}" tests="{t}" time="0.1"></testsuite></testsuites>'
DOOR_CLEAN = f"pr-open: published unit '{UNIT}' as abc1234 on goal/2-demo.\nreview: none\n"
DOOR_NEEDED = f"pr-open: published unit '{UNIT}' as abc1234 on goal/2-demo.\nreview: needed — a referee file changed; a gate was taken out\nHold b: it changes how we work.\n"
FULL = "abc1234" + "0" * 33


def tap(*commits: tuple[str, list[str]]) -> str:
    return "".join(json.dumps({"type": "RECORD", "stream": "commits", "record": {"sha": sha, "trailers": {"Unit": units}}}) + "\n" for sha, units in commits)


SANDBOX = "/stand-in/sandbox"  # what the tests put in `sandbox.PREFIX`: it applies nothing, and Fake sees the profile it was handed


class Fake:
    """`proc.run` for publish and hold: every call is kept (argv, cwd), the answers are the test's. A call the sandbox wrapped is kept
    unwrapped, its profile apart (`profiles`) and its environment (`envs`). A test run writes the JUnit file the caller named, and
    exits `code` (0 or 1 by what it wrote, unless a test says); the door answers with `door`; the git tap with `tap`."""

    def __init__(self, repo: Path, *, junit=(3, 0, 0, 0), door=Done(0, DOOR_CLEAN, ""), commits=None, land=Done(0, "", ""), opened=Done(0, "https://github.com/o/r/pull/7\n", ""), code=None,
                 branches=Done(0, "refs/remotes/origin/goal/2-demo\n", ""), folded=Done(0, f"{FULL} {UNIT}\n", "")):
        self.repo, self.junit, self.door, self.land, self.opened, self.code = repo, junit, door, land, opened, code
        self.branches, self.folded = branches, folded  # what git says of origin's goal branches, and of the commits on the one it names
        self.commits = tap((FULL, [UNIT])) if commits is None else commits
        self.calls: list[tuple[list[str], Path]] = []
        self.profiles: list[str] = []
        self.envs: list[dict[str, str]] = []
        self.messages: list[str] = []
        self.decisions: list[str] = []

    async def __call__(self, argv, *, cwd, env=None, stdin=None, timeout=1800.0):
        argv = [str(a) for a in argv]
        if argv[:2] == [SANDBOX, "-p"]:
            self.profiles.append(argv[2])
            self.envs.append(dict(env or {}))
            argv = argv[3:]
        self.calls.append((argv, Path(cwd)))
        program = Path(argv[0]).name
        if program == "uv":
            if self.junit is not None:
                total, failed, errors, skipped = self.junit
                xml = Path(next(a for a in argv if a.startswith("--junitxml="))[len("--junitxml="):])
                xml.write_text(JUNIT.format(t=total, f=failed, e=errors, s=skipped))
            failing = self.junit and (self.junit[1] or self.junit[2])
            return Done(self.code if self.code is not None else 1 if failing else 0, "1 failed\n" if self.junit and self.junit[1] else "ok\n", "")
        if program == proc.OPEN_DOOR:
            if "--msg-file" in argv:
                self.messages.append(Path(argv[argv.index("--msg-file") + 1]).read_text())
                return self.door
            return self.opened
        if program == proc.LAND_DOOR:
            self.decisions.append(Path(argv[argv.index("--decision-file") + 1]).read_text())
            return self.land
        if program == "loom-tap-git":
            return Done(0, self.commits, "")
        if program == "git" and argv[1] == "for-each-ref":
            return self.branches
        if program == "git" and argv[1] == "log":
            return self.folded
        raise AssertionError(f"unexpected call {argv}")

    def of(self, program: str) -> list[list[str]]:
        return [argv for argv, _ in self.calls if Path(argv[0]).name == program]


@pytest.fixture
def parent(tmp_path, monkeypatch, served_log):
    """A checkout holding the unit's worktree with a test file, and the parent's log with the unit's worker report in it."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.chdir(repo)
    wt = repo / ".claude" / "worktrees" / WORKTREE
    (wt / "tests").mkdir(parents=True)
    (wt / "tests" / "test_demo.py").write_text("def test_demo():\n    pass\n")
    (wt / "src").mkdir()
    (wt / "src" / "demo.py").write_text("VALUE = 1\n")
    made = served_log.reset()
    monkeypatch.setenv("LOOM_URL", made.url)
    monkeypatch.setattr(sandbox, "PREFIX", (SANDBOX, "-p"))  # (the OS sandbox cannot be applied inside a test run that is in one: tests of it below)
    monkeypatch.setattr(sandbox, "CHECK", ("/usr/bin/true",))
    yield made, repo


async def reported(parent_log, unit=UNIT, *, paths=("src/demo.py", "tests/test_demo.py"), **more):
    fields = {"paths": list(paths), "commit_message": "feat(#2): a demo\n\nWhy: the demo.\nRisk: a guard.", "covers": [CHECKLIST[0]],
              "mutation": "dropped the guard; test_demo failed", "outside": [], **more}
    await log.post(parent_log.parent, records.record(records.REPORT, unit, records.REPORTED, **fields))


def verdicts(parent_log):
    return parent_log.fields("type == 'verdict'")


async def test_publish_tests_then_the_door(parent, monkeypatch):
    made, repo = parent
    await reported(made)
    fake = Fake(repo)
    monkeypatch.setattr(proc, "run", fake)

    result = await publish.publish(2)

    uv, door = fake.of("uv")[0], fake.of(proc.OPEN_DOOR)[0]
    assert [Path(argv[0]).name for argv, _ in fake.calls] == ["uv", proc.OPEN_DOOR, "loom-tap-git"]  # tests, then the door, then the tap
    assert uv[:5] == ["uv", "run", "--offline", "pytest", "-q"] and "tests/test_demo.py" in uv and fake.calls[0][1] == repo / ".claude" / "worktrees" / WORKTREE
    [xml] = [Path(a[len("--junitxml="):]) for a in uv if a.startswith("--junitxml=")]
    results = repo / ".loom" / "devloop" / "results" / f"{WORKTREE}.xml"  # the folder the suite-results tap reads: Loom's copy of what pytest wrote
    assert results.is_file() and results.read_text() == JUNIT.format(t=3, f=0, e=0, s=0) and xml != results and not xml.is_relative_to(repo)  # (pytest wrote in a folder of the run)
    assert fake.calls[1][1] == repo / ".claude" / "worktrees" / WORKTREE  # the door runs from the unit's worktree
    assert Path(door[0]) == repo / "scripts" / proc.OPEN_DOOR and door[1] == "2"
    flags = dict(zip(door[2::2], door[3::2]))
    assert flags["--suite"] == "3 passed in 1 covering file(s)" and flags["--mutation"] == "dropped the guard; test_demo failed" and flags["--covers"] == CHECKLIST[0]
    assert "--amend" not in door
    assert fake.messages == ["feat(#2): a demo\n\nWhy: the demo.\nRisk: a guard.\n"]  # the worker's words, in a file the door read
    assert not Path(flags["--msg-file"]).exists() and not Path(flags["--msg-file"]).is_relative_to(repo)  # outside the worktree, gone after
    assert result == {"unit": UNIT, "state": "clean", "review": "none", "sha": FULL, "questions": [], "amended": False}


async def test_the_verdict_is_tied_to_its_commit(parent, monkeypatch):
    """The door's answer is a record the parent can query; its commit is the one the git tap's stream shows with the unit's trailer,
    among a unit's other commits, the one the door's short sha begins."""
    made, repo = parent
    await reported(made)
    elsewhere = "def4567" + "1" * 33  # the same unit's commit on its own branch: same trailer, another sha
    monkeypatch.setattr(proc, "run", Fake(repo, door=Done(0, DOOR_NEEDED, ""), commits=tap(("abc1234" + "9" * 33, ["harness/2-other"]), (elsewhere, [UNIT]), (FULL, [UNIT]))))

    result = await publish.publish(2)

    [stored] = verdicts(made)
    assert (stored["unit"], stored["state"], stored["review"], stored["pushed"], stored["tied"]) == (UNIT, "needs_review", "needed", True, True)
    assert stored["sha"] == FULL == result["sha"] and stored["door_sha"] == "abc1234" and stored["branch"] == "goal/2-demo"
    assert stored["reasons"] == ["a referee file changed", "a gate was taken out"] and stored["questions"] == ["Hold b: it changes how we work."]
    assert stored["suite"] == "3 passed in 1 covering file(s)" and stored["tests"] == ["tests/test_demo.py"] and stored["amended"] is False
    assert (await log.states(made.parent))[UNIT]["state"] == "needs_review"  # and it is where the unit now stands


async def test_an_unseen_commit_is_untied(parent, monkeypatch):
    made, repo = parent
    await reported(made)
    monkeypatch.setattr(proc, "run", Fake(repo, commits=tap(("fff0000" + "2" * 33, [UNIT]), (FULL, ["harness/2-other"]))))
    await publish.publish(2)
    [stored] = verdicts(made)
    assert stored["sha"] is None and stored["tied"] is False and stored["state"] == "clean" and stored["door_sha"] == "abc1234"


async def test_failing_tests_publish_nothing(parent, monkeypatch):
    made, repo = parent
    await reported(made)
    fake = Fake(repo, junit=(3, 1, 0, 0))
    monkeypatch.setattr(proc, "run", fake)

    result = await publish.publish(2)

    assert fake.of(proc.OPEN_DOOR) == [] and fake.of("loom-tap-git") == []  # no door, so nothing pushed
    [stored] = verdicts(made)
    assert (stored["state"], stored["pushed"]) == ("refused", False) and "did not pass" in stored["reason"] and result["state"] == "refused"
    assert (await log.states(made.parent))[UNIT]["state"] == "refused"  # which the parent bounces


async def test_no_junit_is_no_pass(parent, monkeypatch):
    made, repo = parent
    await reported(made)
    results = repo / ".loom" / "devloop" / "results"
    results.mkdir(parents=True)
    (results / f"{WORKTREE}.xml").write_text(JUNIT.format(t=3, f=0, e=0, s=0))  # a green file from an earlier run
    fake = Fake(repo, junit=None)
    monkeypatch.setattr(proc, "run", fake)
    await publish.publish(2)
    assert fake.of(proc.OPEN_DOOR) == [] and verdicts(made)[0]["state"] == "refused"  # never read as this run's result


async def test_a_door_refusal_is_recorded(parent, monkeypatch):
    made, repo = parent
    await reported(made)
    refusal = "pr-open: unit 'harness/2-demo' does not apply cleanly onto origin/goal/2-demo: the worker restages.\n"
    fake = Fake(repo, door=Done(1, "", refusal))
    monkeypatch.setattr(proc, "run", fake)
    await publish.publish(2)
    [stored] = verdicts(made)
    assert stored["state"] == "refused" and stored["pushed"] is False and "does not apply cleanly" in stored["reason"]
    assert fake.of("loom-tap-git") == [] and stored["suite"] == "3 passed in 1 covering file(s)"


async def test_no_covering_test_is_refused(parent, monkeypatch):
    made, repo = parent
    await reported(made, paths=("docs/instructions/a.md",))
    fake = Fake(repo)
    monkeypatch.setattr(proc, "run", fake)
    await publish.publish(2)
    assert fake.calls == [] and "no test file covers" in verdicts(made)[0]["reason"]


async def test_a_pushed_unit_is_amended(parent, monkeypatch):
    made, repo = parent
    await log.post(made.parent, records.record(records.VERDICT, UNIT, records.NEEDS_REVIEW, pushed=True))
    await reported(made)
    fake = Fake(repo, door=Done(0, DOOR_CLEAN.replace("published", "amended"), ""))
    monkeypatch.setattr(proc, "run", fake)
    result = await publish.publish(2)
    assert "--amend" in fake.of(proc.OPEN_DOOR)[0] and result["amended"] is True


async def test_a_refused_unit_is_published_as_new(parent, monkeypatch):
    made, repo = parent
    await log.post(made.parent, records.record(records.VERDICT, UNIT, records.REFUSED, pushed=False))  # the door refused it before any push
    await reported(made)
    fake = Fake(repo)
    monkeypatch.setattr(proc, "run", fake)
    result = await publish.publish(2)
    assert "--amend" not in fake.of(proc.OPEN_DOOR)[0] and result["amended"] is False


@pytest.mark.parametrize("head_ref, state, amends", [
    ("goal/2-demo", "open", True), ("goal/2-demo", "closed", False), ("goal/20-big", "open", False), ("goal/3-other", "open", False),
], ids=["open", "finished", "number prefix", "another goal"])
async def test_a_fix_amends_once_the_pr_is_open(parent, monkeypatch, head_ref, state, amends):
    """Once the goal's PR is open the door takes a fix only as `--amend` (ADR 0015 rule 1), so a unit built after that is published as one;
    the log's pull request observations say it is open, and only a PR of this goal's branch (`goal/2-`, not `goal/20-`) counts."""
    made, repo = parent
    await reported(made)
    await log.post(made.parent, pull_record(head_ref, state))
    fake = Fake(repo, door=Done(0, DOOR_CLEAN.replace("published", "amended" if amends else "published"), ""))
    monkeypatch.setattr(proc, "run", fake)

    result = await publish.publish(2)

    [door] = fake.of(proc.OPEN_DOOR)
    assert ("--amend" in door) is amends and result["amended"] is amends and door[door.index("--covers") + 1] == CHECKLIST[0]


async def test_no_door_when_the_pr_is_unread(parent, monkeypatch):
    """A log that cannot say whether the PR is open is no `not open`: nothing runs, so nothing is pushed on a guess."""
    made, repo = parent
    await reported(made)
    fake = Fake(repo)
    monkeypatch.setattr(proc, "run", fake)

    async def silent(*args):
        raise DevloopError("the log did not answer")
    monkeypatch.setattr(log, "pr_open", silent)

    with pytest.raises(DevloopError, match="did not answer"):
        await publish.publish(2)
    assert fake.calls == [] and verdicts(made) == []


@pytest.mark.parametrize("answer, why", [
    (httpx.Response(500, text="boom"), "refused the read: 500"),
    (httpx.Response(403, text="the token was revoked"), "refused the read: 403 the token was revoked"),
    (httpx.ReadTimeout("slow"), "did not answer: ReadTimeout"),
    (httpx.ConnectError("down"), "did not answer: ConnectError"),
    (httpx.Response(200, text="<html>not json</html>"), "not a page of rows"),
    (httpx.Response(200, json={"rows": [{"unit": "x"}], "next_cursor": None}), "not a page of rows"),
], ids=["error", "revoked", "timeout", "down", "malformed", "no fields"])
async def test_the_pr_read_says_why_it_failed(answer, why):
    """The read goes to the parent's Agent API: its refusal, a timeout, a revoked credential and an answer that is no page of rows are each
    a loop error, never a quiet `no PR`."""
    def serve(request: httpx.Request) -> httpx.Response:
        if isinstance(answer, Exception):
            raise answer
        return answer
    asking = Parent("http://log", "events", client=lambda: httpx.AsyncClient(transport=httpx.MockTransport(serve), base_url="http://log"))
    with pytest.raises(DevloopError, match=re.escape(why)):
        await log.pr_open(asking, 2)


async def test_tests_run_confined_and_blind(parent, monkeypatch):
    """The covering tests are the worker's code: they run under the OS sandbox, in an environment without Loom's address, and the
    file Loom trusts is its own copy, made where they cannot write."""
    made, repo = parent
    for name, value in (("LOOM_ADAPTER", "events"), ("GH_TOKEN", "t0k3n"),
                        ("LOOM_SUITE_LOCK", "/somewhere/pytest-suite.lock"), ("VIRTUAL_ENV", "/caller/.venv")):
        monkeypatch.setenv(name, value)
    await reported(made)
    fake = Fake(repo)
    monkeypatch.setattr(proc, "run", fake)

    await publish.publish(2)

    [profile], [env] = fake.profiles, fake.envs
    assert fake.of("uv") and len(fake.of(proc.OPEN_DOOR)) == 1  # (the door is Loom's own: it runs unconfined)
    assert not {"LOOM_URL", "LOOM_ADAPTER", "GH_TOKEN", "VIRTUAL_ENV"} & set(env)  # no address, no login
    assert env["LOOM_SUITE_LOCK"] == "/somewhere/pytest-suite.lock"  # the suite's own lock stays
    [xml] = [Path(a[len("--junitxml="):]) for a in fake.of("uv")[0] if a.startswith("--junitxml=")]
    writable = re.findall(r'\(subpath "([^"]+)"\)', profile)
    assert str((repo / ".claude" / "worktrees" / WORKTREE).resolve()) in writable and Path(env["TMPDIR"]).resolve().as_posix() in writable
    assert all(not Path(place).is_relative_to(repo.resolve() / ".loom") for place in writable)  # nothing of the loop's own data: not the results Loom trusts
    assert xml.parent.resolve().as_posix() in writable and "(deny network*)" in profile and "(deny file-write*)" in profile


@pytest.mark.parametrize("junit, code", [
    ((3, 0, 0, 0), 1),  # pytest exited non-zero: no pass, whatever the file says
    ((3, 0, 0, 0), 5),
    ((3, 0, 0, 3), 0),  # skips alone: pytest exits 0, and nothing was proved
    ((0, 0, 0, 0), 0),  # nothing collected
], ids=["exit-1-green-file", "exit-5-green-file", "skips-only", "no-tests"])
async def test_a_weak_result_is_no_pass(parent, monkeypatch, junit, code):
    made, repo = parent
    await reported(made)
    fake = Fake(repo, junit=junit, code=code)
    monkeypatch.setattr(proc, "run", fake)
    result = await publish.publish(2)
    assert fake.of(proc.OPEN_DOOR) == [] and result["state"] == "refused"  # nothing pushed
    [stored] = verdicts(made)
    assert (stored["state"], stored["pushed"]) == ("refused", False) and "did not pass" in stored["reason"]


async def test_a_door_that_failed_is_never_clean(parent, monkeypatch):
    """The door prints its verdict, then ticks the boxes: it can exit non-zero after it pushed. That is no clean verdict: the unit is
    refused (so it goes back), the commit is on the branch (so the retry amends and ticks), and nothing is tied to a commit."""
    made, repo = parent
    await reported(made)
    ticks = "pr-open: unit 'harness/2-demo' is on goal/2-demo, but ticking its boxes on #2 failed: rerun with --amend.\n"
    fake = Fake(repo, door=Done(1, DOOR_CLEAN, ticks))
    monkeypatch.setattr(proc, "run", fake)

    result = await publish.publish(2)

    [stored] = verdicts(made)
    assert result["state"] == "refused" and (stored["state"], stored["pushed"]) == ("refused", True) and "exited 1" in stored["reason"] and "ticking its boxes" in stored["reason"]
    assert "sha" not in stored and fake.of("loom-tap-git") == []
    assert (await log.states(made.parent))[UNIT]["state"] == "refused"

    await reported(made)  # the worker reports again (a bounce); this time the door amends
    fake = Fake(repo, door=Done(0, DOOR_CLEAN.replace("published", "amended"), ""))
    monkeypatch.setattr(proc, "run", fake)
    assert (await publish.publish(2))["amended"] is True and "--amend" in fake.of(proc.OPEN_DOOR)[0]


async def test_a_reviewed_unit_is_fixed(parent, monkeypatch):
    """A unit gets one review (ADR 0015 rule 2). Its amended publish gets the door's `review: needed` again, since the same
    triggers fire, and that offers nothing: the unit stands fixed, closed."""
    made, repo = parent
    await log.post(made.parent, records.record(records.VERDICT, UNIT, records.NEEDS_REVIEW, pushed=True))
    await log.post(made.parent, records.record(records.REVIEW, UNIT, records.REVIEWED_FINDINGS, findings=["no test of the refusal"]))
    await reported(made)
    monkeypatch.setattr(proc, "run", Fake(repo, door=Done(0, DOOR_NEEDED.replace("published", "amended"), "")))

    result = await publish.publish(2)

    [amended, _] = verdicts(made)
    assert (result["state"], result["review"]) == ("fixed", "needed") and (amended["state"], amended["review"], amended["reviewed"]) == ("fixed", "needed", True)
    assert (await log.states(made.parent))[UNIT]["state"] == "fixed" and amended["reasons"] == ["a referee file changed", "a gate was taken out"]


async def test_an_unreviewed_unit_is_asked(parent, monkeypatch):
    made, repo = parent
    await reported(made)
    monkeypatch.setattr(proc, "run", Fake(repo, door=Done(0, DOOR_NEEDED, "")))
    assert (await publish.publish(2))["state"] == "needs_review"  # no review finished yet: it is asked for


async def test_a_member_unit_runs_its_suite(parent, monkeypatch):
    """A unit that touches a connectors member publishes: its covering tests are the member's suite, run through `--package` (the root
    suite never collects a member), and the suite line says so. On the GitHub tap's own files."""
    made, repo = parent
    tap_files = ("connectors/adapters/github/src/loom_tap_github/tap.py", "connectors/adapters/github/tests/test_github_tap.py")
    for path in (*tap_files, "connectors/adapters/github/pyproject.toml"):
        target = repo / ".claude" / "worktrees" / WORKTREE / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text((Path(__file__).resolve().parent.parent / path).read_text())
    await reported(made, paths=("src/demo.py", *tap_files))
    fake = Fake(repo)
    monkeypatch.setattr(proc, "run", fake)

    await publish.publish(2)

    root, member = fake.of("uv")
    assert root[:6] == ["uv", "run", "--offline", "pytest", "-q", "-p"] and "tests/test_demo.py" in root and "connectors/adapters/github/tests" not in root
    assert member[:8] == ["uv", "run", "--offline", "--package", "loom-tap-github", "pytest", "-q", "-p"]
    assert "connectors/adapters/github/tests" in member and not any(a.endswith("test_github_tap.py") for a in member)  # the member's folder, as connectors/CLAUDE.md says
    flags = dict(zip(fake.of(proc.OPEN_DOOR)[0][2::2], fake.of(proc.OPEN_DOOR)[0][3::2]))
    assert flags["--suite"] == "6 passed in 2 covering file(s) and member suite(s) loom-tap-github"
    results = repo / ".loom" / "devloop" / "results"
    assert sorted(p.name for p in results.iterdir()) == [f"{WORKTREE}--loom-tap-github.xml", f"{WORKTREE}.xml"]  # a file each, for the suite-results tap
    assert verdicts(made)[0]["state"] == "clean"

    fake.junit = (3, 1, 0, 0)  # a member suite that fails refuses the unit like any other
    await reported(made, paths=tap_files)
    assert (await publish.publish(2))["state"] == "refused" and "member suite loom-tap-github did not pass" in verdicts(made)[0]["reason"]


def test_member_suites_of_the_real_tree():
    root = Path(__file__).resolve().parent.parent
    github = ("loom-tap-github", "connectors/adapters/github/tests")
    assert publish.member_suites(root, ["connectors/adapters/github/src/loom_tap_github/tap.py"]) == [github]
    assert publish.member_suites(root, ["connectors/adapters/github/tests/test_github_tap.py", "connectors/adapters/git/README.md", "src/loom/x.py"]) == [
        ("loom-tap-git", "connectors/adapters/git/tests"), github]
    assert publish.member_suites(root, ["connectors/adapters/CHARTER.md", "connectors/CLAUDE.md", "connectors/adapters/nothing/x.py", "tests/test_x.py"]) == []
    assert publish.covering_tests(root, ["connectors/adapters/github/src/loom_tap_github/tap.py"]) == []  # never the root suite's stem match


async def test_the_longest_waiting_goes_first(parent, monkeypatch):
    made, repo = parent
    for unit in ("harness/2-b", UNIT, "harness/2-c"):
        (repo / ".claude" / "worktrees" / unit.replace("/", "-") / "tests").mkdir(parents=True, exist_ok=True)
        (repo / ".claude" / "worktrees" / unit.replace("/", "-") / "tests" / "test_demo.py").write_text("def test_x():\n    pass\n")
        await reported(made, unit)
    await log.post(made.parent, records.record(records.REVIEW, "harness/2-c", records.REVIEWED_CLEAN))  # c stands elsewhere now
    fake = Fake(repo, door=Done(0, DOOR_CLEAN.replace(UNIT, "harness/2-b"), ""), commits=tap((FULL, ["harness/2-b"])))
    monkeypatch.setattr(proc, "run", fake)
    assert (await publish.publish(2))["unit"] == "harness/2-b"  # b reported first; c is not reported any more
    assert (await log.states(made.parent))["harness/2-b"]["state"] == "clean" and (await log.states(made.parent))[UNIT]["state"] == "reported"


@pytest.mark.parametrize("goal, units", [(2, []), (3, [UNIT])], ids=["nothing-reported", "another-goal"])
async def test_nothing_reported_nothing_sent(parent, monkeypatch, goal, units):
    made, repo = parent
    for unit in units:
        await reported(made, unit)
    fake = Fake(repo)
    monkeypatch.setattr(proc, "run", fake)
    with pytest.raises(DevloopError, match="nothing to publish"):
        await publish.publish(goal)
    assert fake.calls == []


async def test_publish_needs_its_log(parent, monkeypatch):
    made, repo = parent
    monkeypatch.delenv("LOOM_URL")
    with pytest.raises(DevloopError, match="LOOM_URL"):
        await publish.publish(2)


def test_the_door_s_answer_is_read():
    said = publish.read_door(DOOR_NEEDED)
    assert said == {"amended": False, "door_sha": "abc1234", "branch": "goal/2-demo", "review": "needed",
                    "reasons": ["a referee file changed", "a gate was taken out"], "questions": ["Hold b: it changes how we work."]}
    assert publish.read_door(DOOR_CLEAN)["review"] == "none" and publish.read_door(DOOR_CLEAN)["reasons"] == []
    odd = publish.read_door(f"pr-open: amended unit '{UNIT}' as 1234abc on goal/2-demo.\n")
    assert odd["amended"] and odd["review"] == "unreadable" and odd["reasons"] == ["the door printed no review line"]  # reviewed, never clean
    assert publish.read_door("pr-open: nothing staged — stage the change first (git add).\n") is None


def test_the_covering_tests_of_a_change(tmp_path):
    for name in ("tests/test_core.py", "tests/test_core_loop.py", "tests/test_other.py", "tests/helper.py", "src/loom/core.py", "src/loom/core/run.py"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("")
    cover = lambda *paths: publish.covering_tests(tmp_path, list(paths))  # noqa: E731
    assert cover("src/loom/core.py") == ["tests/test_core.py", "tests/test_core_loop.py"]  # the tests of a module and of its family
    assert cover("tests/test_other.py", "tests/test_gone.py", "tests/helper.py") == ["tests/test_other.py"]  # a test it touches, if it is there
    assert cover("src/loom/core/run.py", "README.md", "docs/a.md") == [] and cover("tests/test_core.py", "src/loom/core.py") == ["tests/test_core.py", "tests/test_core_loop.py"]


def test_a_suite_is_the_junit_file_s(tmp_path):
    xml = tmp_path / "a.xml"
    xml.write_text(JUNIT.format(t=10, f=1, e=2, s=3))
    assert publish.read_suite(xml) == (4, 3, 3)  # passed, failed (errors too), skipped
    xml.write_text(JUNIT.format(t=0, f=0, e=0, s=0))
    assert publish.read_suite(xml) == (0, 0, 0)
    for bad in ("", "<testsuites></testsuites>", "<not-closed"):
        xml.write_text(bad)
        assert publish.read_suite(xml) is None
    assert publish.read_suite(tmp_path / "missing.xml") is None


# --- hold ------------------------------------------------------------------------------------------------------------------------------------


OUTCOME = re.compile(r"Outcome: findings=[0-9]+ bounces=[0-9]+ mutation=(killed|survived|none) fixes=([0-9]+|-) minutes=[0-9]+")


async def test_hold_opens_records_and_merges_none(parent, monkeypatch):
    made, repo = parent
    await reported(made)
    await reported(made)  # a second report of the unit: one bounce
    await log.post(made.parent, records.record(records.REVIEW, UNIT, records.REVIEWED_FINDINGS, findings=["a", "b"]))
    await log.post(made.parent, records.record(records.VERDICT, UNIT, records.FIXED, pushed=True))  # (the unit is closed: a PR is held when every unit is)
    fake = Fake(repo)
    monkeypatch.setattr(proc, "run", fake)

    result = await hold.hold(2)

    [opened, land] = [argv for argv, _ in fake.calls if Path(argv[0]).name != "git"]
    assert Path(opened[0]) == repo / "scripts" / proc.OPEN_DOOR and opened[1:] == ["2", "--open"]
    assert Path(land[0]) == repo / "scripts" / proc.LAND_DOOR and land[1] == "7"  # the PR the first door opened
    outcome = land[land.index("--outcome") + 1]
    assert OUTCOME.fullmatch(outcome) and "findings=2 bounces=1 mutation=none" in outcome and "--record" in land
    decision = fake.decisions[0]
    assert re.findall(r"^(Question|Context|Options|Recommendation): ", decision, re.MULTILINE) == ["Question", "Context", "Options", "Recommendation"]
    assert "the maintainer merges it squashed" in decision.lower() and "PR #7" in decision
    assert not Path(land[land.index("--decision-file") + 1]).exists()  # a file of the call, gone with it
    assert result["pr"] == 7 and result["held"] is True and result["outcome"] == outcome
    argv = [a for call, _ in fake.calls for a in call]
    assert not {"merge", "push", "approve", "--merge", "--squash", "--rebase", "edit", "label"} & set(argv)


@pytest.mark.parametrize("kind, state", [
    (records.REPORT, records.REPORTED), (records.VERDICT, records.REFUSED), (records.VERDICT, records.NEEDS_REVIEW),
    (records.REVIEW, records.REVIEWED_FINDINGS), (records.REPORT, records.FAILED), (records.REPORT, records.OUTSIDE), (records.REPORT, records.LIMIT),
    (records.CLAIM, records.WORKING), (records.CLAIM, records.REVIEWING),
])
async def test_no_hold_over_an_unclosed_unit(parent, monkeypatch, kind, state):
    """The proposal to hold may have waited for the maintainer: what it runs on is read again. Neither door runs."""
    made, repo = parent
    await log.post(made.parent, records.record(records.VERDICT, "harness/2-done", records.CLEAN))
    await log.post(made.parent, records.record(kind, UNIT, state))
    fake = Fake(repo)
    monkeypatch.setattr(proc, "run", fake)
    with pytest.raises(DevloopError, match=rf"not ready to hold: {UNIT} stands {state}"):
        await hold.hold(2)
    assert fake.calls == []


async def test_an_open_pr_is_held_not_reopened(parent, monkeypatch):
    made, repo = parent
    fake = Fake(repo, opened=Done(1, "", "pr-open: goal #2's PR is already open: #9 (open) https://github.com/o/r/pull/9\n"))
    monkeypatch.setattr(proc, "run", fake)
    assert (await hold.hold(2))["pr"] == 9
    assert fake.of(proc.LAND_DOOR)[0][1] == "9"


async def test_a_closed_door_stops_the_hold(parent, monkeypatch):
    made, repo = parent
    fake = Fake(repo, opened=Done(1, "", "pr-open: 2 of the 3 checklist lines of goal #2 are not ticked yet\n"))
    monkeypatch.setattr(proc, "run", fake)
    with pytest.raises(DevloopError, match="not ticked yet"):
        await hold.hold(2)
    assert fake.of(proc.LAND_DOOR) == []  # nothing to record when nothing opened


async def test_hold_reads_units_from_the_commit(parent, monkeypatch):
    """After the open door folded the branch, the units come from the PR's one commit: origin's goal branch over main, the `Unit:` lines of
    its commit. The land door runs after the read and not before."""
    made, repo = parent
    await log.post(made.parent, records.record(records.VERDICT, UNIT, records.CLEAN))
    fake = Fake(repo)
    monkeypatch.setattr(proc, "run", fake)
    await hold.hold(2)
    assert [Path(a[0]).name if Path(a[0]).name != "git" else a[1] for a, _ in fake.calls] == [proc.OPEN_DOOR, "for-each-ref", "log", proc.LAND_DOOR]
    [(branches, _), (commits, where)] = [call for call in fake.calls if Path(call[0][0]).name == "git"]
    assert branches[2:] == ["--format=%(refname)", "refs/remotes/origin/goal/2-*"] and where == repo
    assert commits[2:] == ["--format=%H %(trailers:key=Unit,valueonly,separator=%x20)", "origin/main..refs/remotes/origin/goal/2-demo"]


async def test_hold_names_only_this_goals_units(parent, monkeypatch):
    """The loop's log may hold the units of other goals, a goal whose number starts with this one's, and a name with no lane in it (`2-bare`):
    the PR's commit need not name them, and the hold goes on. Only a unit `<lane>/2-...` of goal 2 must be named."""
    made, repo = parent
    for unit in (UNIT, "harness/3-other", "harness/20-big", "2-bare"):
        await log.post(made.parent, records.record(records.VERDICT, unit, records.CLEAN))
    fake = Fake(repo)
    monkeypatch.setattr(proc, "run", fake)
    assert (await hold.hold(2))["held"] is True
    assert len(fake.of(proc.LAND_DOOR)) == 1


@pytest.mark.parametrize("folded, why", [
    (Done(0, f"{FULL} harness/2-other\n", ""), "does not name harness/2-demo, which the loop closed"),
    (Done(0, f"{FULL}\n", ""), "does not name harness/2-demo, which the loop closed"),
    (Done(0, "garbage with no commit in it\n", ""), "does not name harness/2-demo"),
    (Done(0, f"{FULL} {UNIT}\n{'1' * 40} {UNIT}\n", ""), "shows 2 commits, not one"),
    (Done(0, "", ""), "shows 0 commits, not one"),
], ids=["another unit", "no unit", "malformed", "two commits", "no commit"])
async def test_no_hold_if_the_commit_lacks_a_unit(parent, monkeypatch, folded, why):
    """The PR is read before it is recorded: a unit the loop closed that its one commit does not name, or a branch of any other number
    of commits, is no PR to hold. The land door never runs."""
    made, repo = parent
    await log.post(made.parent, records.record(records.VERDICT, UNIT, records.CLEAN))
    fake = Fake(repo, folded=folded)
    monkeypatch.setattr(proc, "run", fake)
    with pytest.raises(DevloopError, match=re.escape(why)):
        await hold.hold(2)
    assert fake.of(proc.LAND_DOOR) == []


@pytest.mark.parametrize("branches, why", [
    (Done(0, "", ""), "origin holds 0 branches for goal #2"),
    (Done(0, "refs/remotes/origin/goal/2-a\nrefs/remotes/origin/goal/2-b\n", ""), "origin holds 2 branches for goal #2"),
    (Done(128, "", "fatal: not a git repository"), "git for-each-ref failed"),
], ids=["no branch", "two branches", "git fails"])
async def test_no_hold_without_one_goal_branch(parent, monkeypatch, branches, why):
    made, repo = parent
    fake = Fake(repo, branches=branches)
    monkeypatch.setattr(proc, "run", fake)
    with pytest.raises(DevloopError, match=why):
        await hold.hold(2)
    assert fake.of(proc.LAND_DOOR) == []


async def test_no_hold_when_git_never_answers(parent, monkeypatch):
    """`proc.run` kills a command that runs over its bound and raises: the hold passes that on and records nothing."""
    made, repo = parent
    fake = Fake(repo)

    async def stalled(argv, **more):
        if argv[:2] == ["git", "log"]:
            raise DevloopError("git log ... ran over 300s and was killed")
        return await fake(argv, **more)
    monkeypatch.setattr(proc, "run", stalled)
    with pytest.raises(DevloopError, match="ran over 300s"):
        await hold.hold(2)
    assert fake.of(proc.LAND_DOOR) == []


async def test_an_unrecorded_pr_says_it_is_open(parent, monkeypatch):
    made, repo = parent
    monkeypatch.setattr(proc, "run", Fake(repo, land=Done(1, "", "pr-land: main moved during the run; re-run pr-land.\n")))
    with pytest.raises(DevloopError, match=r"PR #7 is open but .* not record it as held"):
        await hold.hold(2)


def test_outcome_counts_come_from_the_log():
    from datetime import datetime, timezone

    def rec(kind, unit, at, **more):
        return {"kind": kind, "unit": unit, "at": at, **more}

    history = [rec("report", "a", "2026-03-01T09:00:00.000000Z"), rec("report", "b", "2026-03-01T09:10:00.000000Z"),
               rec("review", "a", "2026-03-01T09:20:00.000000Z", findings=["x", "y", "z"]), rec("report", "a", "2026-03-01T10:00:00.000000Z"),
               rec("verdict", "a", "2026-03-01T10:05:00.000000Z")]
    now = datetime(2026, 3, 1, 11, 30, tzinfo=timezone.utc)
    assert hold.outcome_line(history, now) == "Outcome: findings=3 bounces=1 mutation=none fixes=- minutes=150"
    assert hold.outcome_line([], now) == "Outcome: findings=0 bounces=0 mutation=none fixes=- minutes=0"


LATE = "harness/38-late"


class Doors(Fake):
    """`Fake` over a `Lane` (tests/doors.py): the open door is the real one, in this process over the lane's `gh` stub, and git is real;
    the git tap shows the late unit on the goal branch's tip, and the tests and the land door are `Fake`'s."""

    def __init__(self, lane: Lane) -> None:
        super().__init__(lane.work, land=Done(0, "", ""))
        self.lane, self.real = lane, proc.run

    async def __call__(self, argv, *, cwd, env=None, stdin=None, timeout=1800.0):
        program = Path(str(argv[0])).name
        if program == "git":
            return await self.real(argv, cwd=cwd, env=env, stdin=stdin, timeout=timeout)
        if program == "loom-tap-git":
            return Done(0, tap((self.lane.remote(GOAL), [LATE])), "")
        if program != proc.OPEN_DOOR:
            return await super().__call__(argv, cwd=cwd, env=env, stdin=stdin, timeout=timeout)
        self.calls.append(([str(a) for a in argv], Path(cwd)))
        door = Memory(self.lane.stub, clean_env({**self.lane.stub.env(), "TMPDIR": str(self.lane.tmpdir)}), cwd=Path(cwd))
        done = run_door(pr_open, [str(a) for a in argv[1:]], door)
        return Done(done.returncode, done.stdout, done.stderr)


async def test_a_late_line_joins_the_one_commit(parent, monkeypatch, lane_template, tmp_path):
    """The loop's unit for a line added after the goal's PR opened, over the real open door: it is published as a fix, which keeps the PR one
    commit with the unit named in it and ticks the line, and the hold then reads that commit's units."""
    made, _ = parent
    (tmp_path / "lane").mkdir()
    lane = Lane(tmp_path / "lane", lane_template, inproc=True)
    lane.stub.set_issue(body=issue_body(lines=CHECKLIST[:1]))
    lane.start("harness/38-first")
    lane.stage("first.txt")
    assert lane.publish("--covers", CHECKLIST[0]).returncode == 0
    assert lane.run("38", "--open").returncode == 0  # every line ticked: the PR is open
    lane.stub.set_issue(body=issue_body((True, False), [CHECKLIST[0], "a late line"]))  # and the demo wants one more
    worktree = lane.work / ".claude" / "worktrees" / LATE.replace("/", "-")
    git(lane.work, "fetch", "-q", "origin")
    git(lane.work, "worktree", "add", "-q", "-b", LATE, str(worktree), f"origin/{GOAL}")
    (worktree / "tests").mkdir()
    (worktree / "tests" / "test_demo.py").write_text("def test_demo():\n    pass\n")
    git(worktree, "add", "tests")
    monkeypatch.chdir(lane.work)
    await reported(made, LATE, paths=("tests/test_demo.py",), covers=["a late line"], commit_message="feat(#38): a late line\n\nWhy: the demo.\nRisk: a guard.")
    await log.post(made.parent, pull_record(GOAL))
    fake = Doors(lane)
    monkeypatch.setattr(proc, "run", fake)

    result = await publish.publish(38)

    [door] = fake.of(proc.OPEN_DOOR)
    assert result["state"] == "clean" and result["amended"] is True and "--amend" in door and door[door.index("--covers") + 1] == "a late line"
    assert lane.goal_log() == [f"goal(#38): {ISSUE_TITLE}"] and "tests/test_demo.py" in lane.goal_files()  # still one commit, with the fix in it
    assert f"Unit: {LATE}" in lane.goal_log("%B")[0] and lane.stub.boxes() == [True, True]
    assert lane.stub.verbs().count(("pr", "create")) == 1 and ("pr", "edit") not in lane.stub.verbs()
    assert (await hold.hold(38))["held"] is True and fake.of(proc.LAND_DOOR)[0][1] == "1"  # the PR the first door opened, held as it is


# --- a handler that is stopped (its child reaped) gives its unit back ------------------------------------------------------------------


async def _until_called(rig: Rig, name: str = "harness") -> None:
    for _ in range(400):
        if rig.standins.calls(name):
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"the stand-in {name} was never called")


async def test_a_stopped_worker_frees_its_unit(rig):
    rig.standins.queue("harness-work", {"wait_for": str(rig.repo / "never")})  # the run is in flight until the test says otherwise
    running = asyncio.ensure_future(run_work(rig))
    await _until_called(rig)
    assert (await log.states(rig.log.parent))[UNIT]["state"] == "working"

    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running

    assert (await log.states(rig.log.parent))[UNIT]["state"] == "failed"  # bounced to the worker, never left in flight
    [report] = rig.reports()
    assert "CancelledError" in report["reason"]


async def test_a_stopped_judge_frees_its_review(rig):
    sha = commit_unit(rig)
    await verdict(rig, UNIT, records.NEEDS_REVIEW, sha=sha)
    rig.standins.queue("harness-review", {"wait_for": str(rig.repo / "never")})
    running = asyncio.ensure_future(reviewer.judge(parent=rig.log.parent))
    await _until_called(rig)
    assert (await log.states(rig.log.parent))[UNIT]["state"] == "reviewing"

    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running

    assert (await log.states(rig.log.parent))[UNIT]["state"] == "needs_review"  # offered again, not left reviewing
    assert not (rig.repo / ".claude" / "worktrees" / f"review-{WORKTREE}").exists()


class _ClaimInFlight:
    """The log as the real one answers, except that the answer to the first record posted is held back: the claim has landed
    there and its sender has not heard yet, which is when a reap can cancel it."""

    def __init__(self, log: Log) -> None:
        self.landed = asyncio.Event()
        self.parent = Parent(log.url, log.parent.adapter, client=self._client)
        self._base = log.url

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=_HoldFirstPost(self), base_url=self._base, trust_env=False)


class _HoldFirstPost(httpx.AsyncBaseTransport):
    def __init__(self, held: _ClaimInFlight) -> None:
        self._real, self._held = httpx.AsyncHTTPTransport(), held

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self._real.handle_async_request(request)
        if request.method == "POST" and not self._held.landed.is_set():
            self._held.landed.set()
            try:
                await asyncio.sleep(60)
            finally:
                await response.aclose()
        return response

    async def aclose(self) -> None:
        await self._real.aclose()


async def test_a_claim_in_flight_is_given_back_too(rig):
    """A stop can come while the claim is being sent, after the log took it: the unit must not stay `working`."""
    held = _ClaimInFlight(rig.log)
    running = asyncio.ensure_future(worker.work(UNIT, "harness", 2, [CHECKLIST[0]], workspace=rig.workspace, parent=held.parent))
    await asyncio.wait_for(held.landed.wait(), 20)
    assert (await log.states(rig.log.parent))[UNIT]["state"] == "working"  # (the claim landed)

    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running

    assert (await log.states(rig.log.parent))[UNIT]["state"] == "failed"
    assert rig.standins.calls("harness") == []  # the run never began


async def test_a_review_claim_in_flight_is_freed(rig):
    sha = commit_unit(rig)
    await verdict(rig, UNIT, records.NEEDS_REVIEW, sha=sha)
    held = _ClaimInFlight(rig.log)
    running = asyncio.ensure_future(reviewer.judge(parent=held.parent))
    await asyncio.wait_for(held.landed.wait(), 20)
    assert (await log.states(rig.log.parent))[UNIT]["state"] == "reviewing"

    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running

    assert (await log.states(rig.log.parent))[UNIT]["state"] == "needs_review"
    assert rig.standins.calls("harness") == []


# --- an agent spawned with no parent has nothing to report to ----------------------------------------------------------------------------


async def test_a_parentless_worker_does_nothing(rig):
    with pytest.raises(ParentUnreachable, match="no parent to report to"):  # refused at its first claim, before a worktree or a run
        await worker.work(UNIT, "harness", 2, [CHECKLIST[0]], workspace=rig.workspace, parent=None)
    assert rig.standins.calls("harness") == [] and not rig.worktree.exists()
    assert rig.log.fields("type == 'claim' || type == 'report'") == []


async def test_a_parentless_judge_reads_nothing(rig):
    sha = commit_unit(rig)
    await verdict(rig, UNIT, records.NEEDS_REVIEW, sha=sha)
    with pytest.raises(DevloopError, match="no parent to read"):
        await reviewer.judge(parent=None)
    assert rig.standins.calls("harness") == [] and [c["state"] for c in rig.log.fields("type == 'claim'")] == []


async def test_the_judge_s_hooks_report_to_the_log(rig):
    """The run's session events go to the parent's log, through the address and adapter the engine passed: the only Loom its env names."""
    sha = commit_unit(rig)
    await verdict(rig, UNIT, records.NEEDS_REVIEW, sha=sha)
    rig.standins.queue("harness-review", {"reply": verdict_of([])})
    await reviewer.judge(parent=rig.log.parent)
    [call] = rig.standins.calls("harness")
    assert {k: v for k, v in call["env"].items() if k in ("LOOM_URL", "LOOM_ADAPTER")} == {"LOOM_URL": rig.log.url, "LOOM_ADAPTER": "events"}

"""The goal-stop hook: a governor run is kept going, and nothing else is.

`agent_hooks.goal_stop` reads the log `scripts/govlog.py` writes, so each case builds the
board through govlog's CLI (in this process, under `tmp_path`), points GOVLOG_DB at it and
calls the hook on a Stop event. The last cases run the command `.claude/settings.json`
holds, as the harness would. docs/protocols/goal-loop.md says what each decision means.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

from .test_agent_hooks import hook_command, spawn
from .test_govlog import Log
from .test_govloop import BODIES, _gh, finished, goal_repo, land_goal, origin_has, ready, unit

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
import agent_hooks  # noqa: E402
import govloop  # noqa: E402
import kinds  # noqa: E402

pytestmark = pytest.mark.tooling

_M = kinds.load_manifest(kinds.default_manifest_path())
_LONG_AGO = "2020-01-01T00:00:00Z"


@pytest.fixture
def board(tmp_path, monkeypatch):
    """A governor run for a goal, session s1, board verified, GOVLOG_DB pointing at it, and the project a real checkout
    (`log.repo`): the hook reads the goal's landing from its git, never from the test runner's checkout."""
    log = Log(tmp_path)
    ready(log)
    log.repo = goal_repo(tmp_path / "repo")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(log.repo))
    monkeypatch.setenv("GOVLOG_DB", str(log.db))
    monkeypatch.setenv("GH", _gh(tmp_path / "no-gh")["GH"])  # a gh with no answer, unless a case gives one (`gh_says`)
    return log


def gh_says(tmp_path, monkeypatch, **answers) -> Path:
    """Give the hook a gh that answers `<noun>_<verb>[_<number>]` with `answers`; returns the folder holding its `gh-calls` log."""
    folder = tmp_path / "gh-says"
    monkeypatch.setenv("GH", _gh(folder, **answers)["GH"])
    return folder


def stop(session: str = "s1", active: bool = False, **more) -> dict | None:
    return agent_hooks.goal_stop({"session_id": session, "stop_hook_active": active, **more}, _M)


# --- who is held, and when ---------------------------------------------------------------------------


def test_only_the_marked_session_is_held(board):
    unit(board, "U1", *_NONE)
    assert stop()["decision"] == "block"
    assert stop(session="the-maintainers-own") is None
    assert stop(session="") is None
    assert stop(agent_id="a-worker") is None  # a subagent ends as it would


def test_no_log_no_hold(tmp_path, monkeypatch):
    monkeypatch.setenv("GOVLOG_DB", str(tmp_path / "none" / "log.sqlite"))
    assert stop() is None
    assert not (tmp_path / "none").exists()  # asking made nothing


def test_an_older_log_is_left_alone(tmp_path, monkeypatch):
    old = tmp_path / "old.sqlite"
    with closing(sqlite3.connect(old)) as conn:
        conn.execute("PRAGMA user_version = 2")
    monkeypatch.setenv("GOVLOG_DB", str(old))
    assert stop() is None
    with closing(sqlite3.connect(old)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2  # a hook never migrates


# A published unit as the governor records it from the door's output: its commit on the goal branch, and the verdict.
_PUB = ("--status", "published", "--head-sha", "abc1234def")
_NONE, _NEEDED = (*_PUB, "--review", "none"), (*_PUB, "--review", "needed")


@pytest.mark.parametrize(("name", "rows", "says"), [
    ("nothing open", [], None),
    ("a worker is running", [("U1", ())], None),
    ("only the maintainer left", [("U1", ("--status", "waiting-maintainer", "--blocked-on", "the merge"))], None),
    ("workers and the maintainer", [("U1", ()), ("U2", ("--status", "waiting-maintainer", "--blocked-on", "x"))], None),
    ("a review waits for the goal's end", [("U1", _NEEDED)], None),
    ("no review is owed", [("U1", _NONE)],
     "continue: unit U1: its commit abc1234 is on the goal branch and no review is owed: close it with `scripts/govlog.py unit close U1`"),
    ("a blocked unit", [("U1", ("--status", "blocked", "--blocked-on", "unit U2 landing"))],
     "continue: unit U1 is blocked on unit U2 landing"),
    ("a silent worker", [("U1", ("--next", "run the suite"))],
     "continue: unit U1 has not checkpointed for"),
    ("the next action is named", [("U1", (*_NONE, "--next", "close it"))], "(its next action: close it)"),
    ("another goal's unit", [("U1", ("--status", "blocked", "--blocked-on", "x"))], None),
])
def test_what_keeps_a_run_going(board, name, rows, says):
    for unit_name, extra in rows:
        unit(board, unit_name, *extra, issue="300" if name == "another goal's unit" else "214")
    if name == "a silent worker":
        board.sql("UPDATE units SET updated_at = ?", (_LONG_AGO,))
    out = stop()
    assert (out is None) if says is None else (out["decision"] == "block" and says in out["reason"])


# --- the flow: review, bounce, the landing, the demo (ADR 0015) ------------------------------------------------------


def test_a_clean_review_lets_a_unit_close(board, tmp_path, monkeypatch):
    unit(board, "A1", *_NEEDED)
    assert stop() is None  # published, its review owed at the goal's end: no gh answer, nothing to say yet
    gh_says(tmp_path, monkeypatch, issue_view=_TICKED)
    assert "one blind review reads the critical parts, unit A1 (its commit abc1234)" in stop()["reason"]
    board.ok("unit", "set", "A1", "--review", "clean")
    assert "no review is owed: close it with `scripts/govlog.py unit close A1`" in stop(active=False)["reason"]
    board.ok("unit", "close", "A1")
    assert stop(active=False)["reason"].startswith(_REVIEW)  # all closed: the goal's own review and landing, as before


def test_a_bounced_unit_is_respawned(board):
    unit(board, "A1", *_NEEDED)
    board.ok("unit", "set", "A1", "--review", "bounced", "--status", "bounced")
    why = stop()["reason"]
    assert why.startswith("continue: unit A1 was bounced by its review: respawn its worker with the findings")
    assert "unit set A1 --status running" in why and "`scripts/unit.sh 214 --amend`, then `unit set A1 --status published --head-sha <the fix>`" in why
    unit(board, "A1", "--status", "running", "--next", "fix the findings")  # respawned: a fresh worker is the worker's to finish
    assert stop() is None
    unit(board, "A1", "--status", "published", "--head-sha", "def5678abc")  # the fix is on the branch
    why = stop()["reason"]
    assert "no review is owed: close it" in why  # the fix is checked by the governor, not reviewed again
    board.ok("unit", "close", "A1")
    assert stop() is None


# The reviewer: a unit of its own, running, naming the commit it reads.
def judge(board, name: str, sha: str = "abc1234def", *extra: str, issue: str = "214") -> None:
    unit(board, name, "--status", "running", "--head-sha", sha, "--next", "reviewing", *extra, issue=issue)


def test_a_running_reviewer_is_waited_for(board, tmp_path, monkeypatch):
    unit(board, "A1", *_NEEDED)
    gh_says(tmp_path, monkeypatch, issue_view=_TICKED)
    judge(board, "judge-A1")
    assert stop() is None  # its judge is reading the commit: an open unit of the goal holds the review until the report
    assert next(u for u in board.units() if u["unit"] == "judge-A1")["pr"] is None  # the reviewer needs no PR to be seen
    board.ok("unit", "drop", "judge-A1")
    assert "one blind review reads the critical parts, unit A1" in stop()["reason"]  # the report is in: record the outcome


def test_two_reviewers_one_finished(board, tmp_path, monkeypatch):
    unit(board, "A1", *_NEEDED)
    gh_says(tmp_path, monkeypatch, issue_view=_TICKED)
    judge(board, "judge-1")
    judge(board, "judge-2")
    board.ok("unit", "drop", "judge-1")
    assert stop() is None, "the second reviewer is still running"
    board.ok("unit", "drop", "judge-2")
    assert "one blind review reads the critical parts, unit A1" in stop()["reason"]


@pytest.mark.parametrize(("how", "sha", "issue"), [("another commit", "def5678", "214"), ("a silent reviewer", "abc1234def", "214"),
                                                   ("another goal's reviewer", "abc1234def", "300")])
def test_only_a_live_reviewer_counts(board, tmp_path, monkeypatch, how, sha, issue):
    unit(board, "A1", *_NEEDED)
    gh_says(tmp_path, monkeypatch, issue_view=_TICKED)
    judge(board, "judge-A1", sha, issue=issue)
    if how == "a silent reviewer":
        board.sql("UPDATE units SET updated_at = ? WHERE unit = 'judge-A1'", (_LONG_AGO,))
    if how == "a silent reviewer":
        assert stop()["reason"].startswith("continue: unit judge-A1 has not checkpointed")
    elif how == "another commit":
        assert stop() is None  # a running unit of the goal holds its review
    else:
        assert "one blind review reads the critical parts, unit A1" in stop()["reason"]  # another goal's judge is not this goal's


@pytest.mark.parametrize(("unit_sha", "judge_sha"), [("abc1234def56789012345678901234567890abcd", "abc1234"),
                                                     ("abc1234", "abc1234def56789012345678901234567890abcd")], ids=["short", "long"])
def test_a_reviewer_names_a_commit(board, unit_sha, judge_sha):
    unit(board, "A1", "--status", "published", "--head-sha", unit_sha, "--review", "needed")
    judge(board, "judge-A1", judge_sha)
    assert stop() is None


_TICKED = {"state": "OPEN", "body": "## Checklist\n- [x] a\n- [x] b\n"}
_REVIEW = ("continue: every checklist line of #214 is ticked and every unit is closed, and goal #214 is not landed: pick the critical "
           "parts with `scripts/danger.py outcome --base main --head goal/214-the-board`")


def test_the_review_is_owed_once_ready(board, tmp_path, monkeypatch):
    unit(board, "A1", *_NONE)
    board.ok("unit", "close", "A1")
    folder = gh_says(tmp_path, monkeypatch, issue_view=_TICKED)
    why = stop()["reason"]
    assert why.startswith(_REVIEW)
    assert "run one review, publish each confirmed fix as a unit, then land with `scripts/land.sh 214 --outcome" in why
    assert (folder / "gh-calls").read_text().splitlines() == ["issue view 214 --json state,body"]


@pytest.mark.parametrize(("how", "issue"), [("a line is unticked", {"state": "OPEN", "body": "## Checklist\n- [x] a\n- [ ] b\n"}),
                                            ("the issue is closed", {"state": "CLOSED", "body": "## Checklist\n- [x] a\n"}),
                                            ("gh has no answer", None)])
def test_the_review_waits_for_a_line(board, tmp_path, monkeypatch, how, issue):
    unit(board, "A1", *_NONE)
    board.ok("unit", "close", "A1")
    gh_says(tmp_path, monkeypatch, **({"issue_view": issue} if issue else {}))
    assert stop() is None  # the governor plans the next unit, or has nothing more to do


@pytest.mark.parametrize(("body", "count"), BODIES.values(), ids=list(BODIES))
def test_review_reads_boxes_as_doors_do(board, monkeypatch, body, count):
    """The landing door refuses while it reads an unticked line, so the hook says to review exactly when it reads none."""
    unit(board, "A1", *_NONE)
    board.ok("unit", "close", "A1")
    monkeypatch.setattr(govloop, "gh_json", lambda args, repo: {"state": "OPEN", "body": body})
    out = stop()
    assert (out is None) if count else out["reason"].startswith(_REVIEW)


def test_a_running_unit_holds_the_review(board, tmp_path, monkeypatch):
    unit(board, "A1", *_NONE)
    board.ok("unit", "close", "A1")
    unit(board, "B1", "--next", "still working")
    folder = gh_says(tmp_path, monkeypatch, issue_view=_TICKED)
    assert stop() is None  # a worker is running: the review waits for it
    assert not (folder / "gh-calls").exists(), "the issue is read only once no unit of the goal is open"
    board.sql("UPDATE units SET updated_at = ? WHERE unit = 'B1'", (_LONG_AGO,))
    why = stop()["reason"]
    assert why.startswith("continue: unit B1 has not checkpointed") and "pick the critical parts" not in why


def test_no_unit_asks_gh_nothing(board, tmp_path, monkeypatch):
    folder = gh_says(tmp_path, monkeypatch, issue_view=_TICKED)
    assert stop() is None and not (folder / "gh-calls").exists()


def test_a_landed_goal_is_the_demo(board, tmp_path, monkeypatch):
    unit(board, "A1", *_NONE)
    board.ok("unit", "close", "A1")
    gh_says(tmp_path, monkeypatch, issue_view=_TICKED)
    assert stop()["reason"].startswith(_REVIEW)
    sha = land_goal(board.repo)
    why = stop(active=True)["reason"]  # the landing moved the phase: the chain goes on to the demo
    assert why == (f"continue: goal #214 is landed locally as {sha[:7]}: lead the maintainer's demo; they push. Record the run first "
                   "with `scripts/govlog.py run stop --goal 214 --reason demo-ready`")
    board.ok("run", "stop", "--goal", "214", "--reason", "demo-ready", "--repo", str(board.repo))
    assert stop() is None  # the run is stopped: the maintainer's demo is not the governor's loop


def test_a_pushed_goal_owes_nothing(board, tmp_path, monkeypatch):
    unit(board, "A1", *_NONE)
    board.ok("unit", "close", "A1")
    folder = gh_says(tmp_path, monkeypatch, issue_view=_TICKED)
    origin_has(board.repo, land_goal(board.repo))
    assert stop() is None  # origin holds the landing: nothing is owed, and gh is not asked
    assert not (folder / "gh-calls").exists()


def test_a_review_nudge_never_loops(board, tmp_path, monkeypatch):
    unit(board, "A1", *_NONE)
    board.ok("unit", "close", "A1")
    gh_says(tmp_path, monkeypatch, issue_view=_TICKED)
    assert stop() and stop(active=True) is None  # the governor did nothing: the turn ends


def test_the_rest_are_counted(board):
    for name in ("U1", "U2", "U3"):
        unit(board, name, *_NONE)
    assert "(+2 more: `scripts/govlog.py unit list`)" in stop()["reason"]


def test_a_paused_or_ended_run_may_stop(board):
    unit(board, "U1", *_NONE)
    board.sql("UPDATE runs SET state = 'paused', reason = 'x', resume_at = ?, prompt_sha = 'h'", (_LONG_AGO,))
    assert stop() is None
    board.sql("UPDATE runs SET state = 'stopped', reason = 'demo-ready', resume_at = NULL, prompt_sha = NULL")
    assert stop() is None


# --- it never loops ----------------------------------------------------------------------------------------


def test_a_stalled_chain_ends(board):
    unit(board, "U1", *_NONE)
    assert stop()["decision"] == "block"
    assert stop(active=True) is None  # the governor did nothing: the hook never loops


def test_progress_keeps_the_chain_going(board):
    unit(board, "U1", *_NONE)
    assert stop()
    unit(board, "U1", "--next", "close it")  # progress
    assert stop(active=True)["reason"].startswith("continue: unit U1")
    assert stop(active=True) is None


def test_a_touch_is_no_progress(board):
    unit(board, "U1", *_NONE)
    assert stop()
    unit(board, "U1")  # a bare set only touches the row
    assert stop(active=True) is None


def test_a_new_turn_is_held_again(board):
    unit(board, "U1", *_NONE)
    assert stop() and stop(active=True) is None
    assert stop()  # the governor woke and tried to stop again: not a continuation


def test_a_chain_is_capped(board):
    unit(board, "U1", *_NONE)
    blocks = 0
    for i in range(8):  # a board that keeps changing is still cut off: goal-loop.md says after 5
        unit(board, "U1", "--next", f"step {i}")
        blocks += bool(stop(active=i > 0))
    assert blocks == 5


# --- the efficiency check ------------------------------------------------------------------------------------


def test_a_tripped_check_says_escalate(board):
    unit(board, "U1")
    finished(board, "U1", "failed", signature="same")
    finished(board, "U1", "failed", signature="same")
    why = stop()["reason"]
    assert why.startswith("continue: the efficiency check tripped (failure signature 'same' seen 2 times)")
    assert "`scripts/govlog.py run stop --reason tripped`" in why
    board.ok("run", "stop", "--goal", "214", "--reason", "tripped")  # the escalation is out: stopping is allowed
    assert stop() is None


# --- the goal-end memory pass ------------------------------------------------------------------------------------


@pytest.fixture
def closing_goal(board, tmp_path, monkeypatch):
    """A goal whose run is `consolidating`, in a repo whose memory directory the hook reads."""
    repo = board.repo
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    memory = tmp_path / "cfg" / "projects" / "".join(c if c.isalnum() else "-" for c in str(repo)) / "memory"
    memory.mkdir(parents=True)
    board.sql("UPDATE runs SET state = 'consolidating', reason = 'done'")
    return repo, memory


def test_closing_a_goal_runs_one_pass(closing_goal):
    repo, memory = closing_goal
    (memory / "a.md").write_text("---\nname: a\ndescription: d\nmetadata:\n  type: x\n---\nsee `docs/gone.md`\n")
    first = stop(cwd=str(repo))
    assert "goal 214 is closed: run the memory consolidation pass" in first["reason"]
    assert "a.md: `docs/gone.md` is not in the checkout" in first["reason"]  # the pass is told what is stale
    assert stop(cwd=str(repo), active=True) is None  # stale references are flagged, never enforced


def test_the_pass_leaves_memory_within_caps(closing_goal):
    repo, memory = closing_goal
    (memory / "big.md").write_text("---\nname: b\ndescription: d\nmetadata:\n  type: x\n---\n" + "word " * 400)
    assert stop(cwd=str(repo))
    again = stop(cwd=str(repo))  # a new turn, the memory still over its cap
    assert "memory is over its caps (kinds.toml [memory]): big.md: the memory would be" in again["reason"]
    (memory / "big.md").write_text("---\nname: b\ndescription: d\nmetadata:\n  type: x\n---\nshort\n")
    assert stop(cwd=str(repo)) is None


# --- the command the harness runs ---------------------------------------------------------------------------------


def test_the_goal_stop_command_blocks_once(board, tmp_path):
    unit(board, "U1", *_NONE)
    command = hook_command("Stop", "goal-stop")
    event = {"session_id": "s1", "stop_hook_active": False}
    env = {"GOVLOG_DB": str(board.db)}
    first = spawn(command, event, project=tmp_path, here=True, env=env)
    assert first.returncode == 0, first.stderr
    assert json.loads(first.stdout)["reason"].startswith("continue: unit U1")
    again = spawn(command, {**event, "stop_hook_active": True}, project=tmp_path, here=True, env=env)
    assert again.returncode == 0 and again.stdout == ""  # the harness's second ask: the turn ends


def test_a_run_ends_with_its_log_gone(tmp_path):
    done = spawn(hook_command("Stop", "goal-stop"), {"session_id": "s1"}, project=tmp_path, here=True,
                 env={"GOVLOG_DB": str(tmp_path / "missing.sqlite")})
    assert done.returncode == 0 and done.stdout == ""


def test_settings_hold_the_run_on_stop():
    commands = [h["command"] for entry in json.loads((_ROOT / ".claude" / "settings.json").read_text())["hooks"]["Stop"]
                for h in entry["hooks"]]
    assert sum('agent_hooks.py" goal-stop || exit 1' in c for c in commands) == 1

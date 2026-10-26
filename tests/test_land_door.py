"""scripts/land_door.py in-process, on real git: the landing door folds a goal's local branch into one commit on local main, and pushes nothing.

The door runs against a `Fake` shell (tests/doors.py's repository, `landing_repo`): gh serves the goal issue, danger.py answers the
signals, the suite's pytest is a fake that fails on a FAIL file, and govlog.py is recorded (the cite). git and kinds.py run for
real. The suite's groups, the CPU figures and the connector members are in tests/test_land_suite.py; the wrapper as a process
is in tests/test_door_wrappers.py.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from .doors import (CHECKLIST, GOAL, ISSUE_TITLE, OUTCOME, TOOLING_MARK, add_unit, clean_env, commit_file, goal_issue, git as _git, issue_body,
                    landing_repo, outcome_text)

pytestmark = pytest.mark.tooling

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT / "scripts"))
import door  # noqa: E402
import land_door  # noqa: E402
import unit_door  # noqa: E402
import worktrees as lifecycle  # noqa: E402


class Fake(door.Shell):
    """A shell whose gh, danger.py, suite and govlog answers come from the test; every git call and kinds.py run for real."""

    def __init__(self, root: Path, work: Path, issue: dict | None = None, outcome: str | None = None):
        (root / "tmp").mkdir(exist_ok=True)
        super().__init__(env=clean_env({"TMPDIR": str(root / "tmp"), "GOVLOG_DB": str(root / "govlog" / "govlog.sqlite")}), cwd=work)
        self.issue = issue or goal_issue()
        self.outcome = outcome or outcome_text()
        self.suites: list[dict] = []
        self.cites: list[dict] = []
        self.danger_calls: list[list[str]] = []
        self.during_suite = None  # a callable the first suite run calls: a commit on main mid-run

    def run(self, argv, *, cwd=None, env=None, merge=False):
        argv = [str(a) for a in argv]
        if argv[0] == self.gh_bin:
            if argv[1:3] == ["issue", "view"]:
                return door.Proc(0, json.dumps(self.issue))
            return door.Proc(1, "", "gh stub: not served\n")
        if any(a.endswith("danger.py") for a in argv):
            self.danger_calls.append(argv)
            return door.Proc(0, self.outcome)
        if any(a.endswith("govlog.py") for a in argv):
            texts = [Path(argv[i + 1]).read_text(encoding="utf-8") for i, a in enumerate(argv) if a == "--file"]
            self.cites.append({"argv": argv, "texts": texts})
            return door.Proc(0, "govlog: cited\n")
        if "pytest" in argv:
            where = Path(cwd)
            group = "tooling" if TOOLING_MARK in argv else "product"
            package = argv[argv.index("--package") + 1] if "--package" in argv else ""
            config = Path(argv[argv.index("-c") + 1]).read_text(encoding="utf-8")
            self.suites.append({"argv": argv, "cwd": where, "group": group, "package": package, "config": config})
            if self.during_suite:
                hook, self.during_suite = self.during_suite, None
                hook()
            if (where / "FAIL").exists():
                return door.Proc(1, "FAILED tests/test_x.py::test_boom\n1 failed\n")
            return door.Proc(0, f"suite: {group} 1.5s CPU of an 80s budget\n3 passed\n")
        return super().run(argv, cwd=cwd, env=env, merge=merge)


@pytest.fixture
def repo(tmp_path):
    origin, work = landing_repo(tmp_path)
    return tmp_path, origin, work


@pytest.fixture
def fake(repo):
    root, _, work = repo
    return Fake(root, work)


def land(fake: Fake, capsys, *extra: str, outcome: str | None = OUTCOME) -> tuple[int, str, str]:
    argv = ["38", *([] if outcome is None else ["--outcome", outcome]), *extra]
    code = land_door.main(argv, shell=fake)
    seen = capsys.readouterr()
    return code, seen.out, seen.err


def main_tip(work: Path) -> str:
    return _git(["rev-parse", "main"], work)


def goal_tip(work: Path) -> str:
    return _git(["rev-parse", GOAL], work)


def worktrees(work: Path) -> list[str]:
    return [line for line in _git(["worktree", "list", "--porcelain"], work).splitlines() if line.startswith("worktree ")]


def cpu_file(root: Path) -> Path:
    return root / "govlog" / land_door.CPU_FILE


def unit_tree(work: Path, name: str) -> Path:
    """A unit's worktree on a new branch `name`, out from the goal branch's tip (a unit starts from the goal branch)."""
    path = work / ".claude" / "worktrees" / name.replace("/", "-")
    _git(["worktree", "add", "-q", "-b", name, str(path), GOAL], work)
    return path


def branches(work: Path) -> list[str]:
    return _git(["branch", "--format=%(refname:short)"], work).split()


# --- the landing, through its refusals and its green path ---------------------------------------------------------------


def test_lands_one_commit_with_goal_message(fake, capsys, repo):
    root, origin, work = repo
    base, tip = main_tip(work), goal_tip(work)
    origin_before = _git(["for-each-ref", "--format=%(refname) %(objectname)"], origin)
    code, out, err = land(fake, capsys)
    assert code == 0, err
    landed = main_tip(work)
    assert _git(["rev-parse", "main^"], work) == base, "the goal's commit sits on the goal's base"
    assert _git(["rev-parse", "main^{tree}"], work) == _git(["rev-parse", f"{tip}^{{tree}}"], work), "main gets the goal branch's tree"
    message = _git(["log", "-1", "--format=%B"], work)
    lines = message.split("\n")
    assert lines[0] == f"goal(#38): {ISSUE_TITLE}" and "Refs #38" in lines
    assert door.closing(message) is None, "the goal closes at demo acceptance, never by a closing keyword"
    assert lines[lines.index("## What Loom now does") + 1:][:len(CHECKLIST)] == [f"- {text}" for text in CHECKLIST]
    assert lines[lines.index("## Decision") + 1] == "none"
    verified = lines[lines.index("## Verified") + 1:lines.index("## Verified") + 3]
    assert verified[0].startswith("suite green (") and verified[1] == f"{OUTCOME} tooling=- product=1.5"
    assert lines[-2:] == ["Unit: first", "Goal: 38"]
    assert origin_before == _git(["for-each-ref", "--format=%(refname) %(objectname)"], origin), "origin is not touched"
    assert f"land: landed goal #38 as {landed[:7]} on local main; nothing pushed." in out
    assert "after the demo, the maintainer pushes: git push origin main" in out
    assert "gh pr" not in out and "pull request" not in out.lower()


def test_dry_run_moves_nothing(fake, capsys, repo):
    root, _, work = repo
    before = main_tip(work)
    code, out, err = land(fake, capsys, "--dry-run")
    assert code == 0, err
    assert main_tip(work) == before and not fake.cites and not cpu_file(root).exists()
    assert fake.suites, "the suite ran"
    assert "dry run" in out and "Would land" in out and "nothing moves" in out


def test_cpu_figure_beside_governor_log(fake, capsys, repo):
    root, _, work = repo
    code, _, err = land(fake, capsys)
    assert code == 0, err
    (entry,) = [json.loads(line) for line in cpu_file(root).read_text().splitlines()]
    assert (entry["goal"], entry["product"], entry["tooling"], entry["head"]) == (38, 1.5, None, main_tip(work))


def test_a_red_suite_moves_nothing(fake, capsys, repo):
    root, _, work = repo
    add_unit(work, "broken", "FAIL", text="x\n")
    before = main_tip(work)
    code, _, err = land(fake, capsys)
    assert code == 1 and "the suite fails on goal #38" in err
    assert main_tip(work) == before and worktrees(work) == [f"worktree {work}"]
    assert list((root / "tmp").iterdir()) == [], "the throwaway worktree and its temp dir are gone"


def test_re_landing_replaces_unpushed_commit(fake, capsys, repo):
    root, _, work = repo
    base = _git(["rev-parse", "main"], work)
    assert land(fake, capsys)[0] == 0
    first = main_tip(work)
    add_unit(work, "second", "src/b.py", "y\n")
    code, _, err = land(fake, capsys)
    assert code == 0, err
    second = main_tip(work)
    assert second != first and _git(["rev-parse", "main^"], work) == base, "the replaced commit leaves main's parent the goal's base"
    assert _git(["rev-list", "--count", f"{base}..main"], work) == "1", "one commit above the base"
    assert _git(["log", "-1", "--format=%B"], work).split("\n")[-3:] == ["Unit: first", "Unit: second", "Goal: 38"]


def test_a_pushed_goal_is_refused(fake, capsys, repo):
    root, _, work = repo
    assert land(fake, capsys)[0] == 0
    _git(["push", "-q", "origin", "main"], work)
    before = main_tip(work)
    code, _, err = land(fake, capsys)
    assert code == 1 and "is pushed" in err and "follow-up is a new goal" in err
    assert main_tip(work) == before


def test_a_cited_finding_is_closed_by_cite(fake, capsys, repo):
    root, _, work = repo
    add_unit(work, "fix", "src/c.py", "y\n", why="Why: closes the finding govlog 7 named.")
    code, _, err = land(fake, capsys)
    assert code == 0, err
    (cite,) = fake.cites
    argv = cite["argv"]
    landed = main_tip(work)
    assert argv[argv.index("cite") + 1:argv.index("cite") + 3] == ["--commit", landed], "the goal commit's sha names what it closes"
    assert Path(argv[argv.index("--repo") + 1]).resolve() == work.resolve(), "the main checkout"
    assert any("govlog 7" in text for text in cite["texts"]), "a unit commit's citation is read"


def test_no_cite_runs_when_nothing_is_cited(fake, capsys, repo):
    assert land(fake, capsys)[0] == 0
    assert fake.cites == []


# --- the refusals: each says what to do, and moves nothing -------------------------------------------------------------


def _unticked(fake: Fake, work: Path) -> None:
    fake.issue = goal_issue(boxes=(True, False, True))


def _tracked(fake: Fake, work: Path) -> None:
    (work / "README.md").write_text("changed\n")


def _off_main(fake: Fake, work: Path) -> None:
    _git(["checkout", "-q", "-b", "lane"], work)


def _stray(fake: Fake, work: Path) -> None:
    (work / "stray.txt").write_text("x\n")


def _no_goal(fake: Fake, work: Path) -> None:
    _git(["branch", "-D", GOAL], work)


def _not_a_unit(fake: Fake, work: Path) -> None:
    _git(["checkout", "-q", GOAL], work)
    commit_file(work, "junk.txt", "x\n", "feat(#38): by hand\n")
    _git(["checkout", "-q", "main"], work)


def _main_moved(fake: Fake, work: Path) -> None:
    commit_file(work, "other.txt", "y\n", "chore: something else on main")


@pytest.mark.parametrize(("setup", "needle"), [
    (_unticked, "checklist lines not ticked"),
    (_tracked, "has tracked changes"),
    (_off_main, "is on 'lane', not main"),
    (_stray, "holds untracked or ignored paths outside the allowlist"),
    (_no_goal, "no local branch holds goal #38"),
    (_not_a_unit, "carries no Unit, Suite and Mutation lines"),
    (_main_moved, "moved past goal #38's base"),
], ids=["unticked", "tracked", "off_main", "stray", "no_goal", "not_a_unit", "main_moved"])
def test_a_refusal_moves_nothing(fake, capsys, repo, setup, needle):
    root, _, work = repo
    setup(fake, work)
    before = main_tip(work)
    code, _, err = land(fake, capsys)
    assert code == 1 and needle in err, err
    assert main_tip(work) == before and worktrees(work) == [f"worktree {work}"]
    assert list((root / "tmp").iterdir()) == []
    assert not fake.suites, "a refusal before the suite runs no suite"


def test_main_moves_mid_run_refused(fake, capsys, repo):
    root, _, work = repo
    fake.during_suite = lambda: commit_file(work, "other.txt", "y\n", "chore: something else on main")
    code, _, err = land(fake, capsys)
    assert code == 1 and "local main moved during the run" in err, err
    assert _git(["log", "-1", "--format=%s"], work) == "chore: something else on main"
    assert main_tip(work) == _git(["rev-parse", "main"], work) and "goal(#38)" not in _git(["log", "-1", "--format=%B"], work)
    assert worktrees(work) == [f"worktree {work}"] and list((root / "tmp").iterdir()) == []


def test_main_past_another_goal_refused(fake, capsys, repo):
    root, _, work = repo
    commit_file(work, "other.txt", "y\n", "goal(#7): another goal\n\nRefs #7\n\nGoal: 7\n")
    before = main_tip(work)
    code, _, err = land(fake, capsys)
    assert code == 1 and "local main moved past goal #38's base" in err, err
    assert main_tip(work) == before and list((root / "tmp").iterdir()) == [] and not fake.suites


def test_closing_keyword_refuses(fake, capsys, repo):
    root, _, work = repo
    fake.issue = {"title": ISSUE_TITLE, "body": issue_body(boxes=(True, True, True), lines=[CHECKLIST[0], "this fixes #5", CHECKLIST[2]]),
                  "labels": []}
    before = main_tip(work)
    code, _, err = land(fake, capsys)
    assert code == 1 and "closing keyword 'fixes #5'" in err and "Refs #38" in err, err
    assert main_tip(work) == before and not fake.suites and list((root / "tmp").iterdir()) == []


def test_no_outcome_refused_before_any_run(fake, capsys, repo):
    _, _, work = repo
    code, _, err = land(fake, capsys, outcome=None)
    assert code == 1 and '--outcome "<line>" is required' in err
    assert not fake.suites and not fake.danger_calls


def test_a_malformed_outcome_is_refused(fake, capsys, repo):
    code, _, err = land(fake, capsys, outcome="Outcome: all green")
    assert code == 1 and "--outcome is malformed" in err


def test_decided_question_in_decision(fake, capsys, repo):
    root, _, work = repo
    fake.outcome = outcome_text(holds=[("b", "raises the tooling budget from 170 s to 200 s")])
    code, out, err = land(fake, capsys)
    assert code == 0, err
    assert "  Hold b: it raises the tooling budget from 170 s to 200 s." in out
    lines = _git(["log", "-1", "--format=%B"], work).split("\n")
    assert lines[lines.index("## Decision") + 1] == "Hold b: it raises the tooling budget from 170 s to 200 s."


# --- the cleanup after a landing, and --finish: the units the goal commit names, by the sweep's own rule -----------------


def test_a_landing_removes_clean_units(fake, capsys, repo):
    root, _, work = repo
    add_unit(work, "lane/38-clean", "src/clean.py")
    add_unit(work, "lane/38-dirty", "src/dirty.py")
    clean, dirty = unit_tree(work, "lane/38-clean"), unit_tree(work, "lane/38-dirty")
    (dirty / "src" / "dirty.py").write_text("changed\n")
    code, out, err = land(fake, capsys)
    assert code == 0, err
    assert not clean.exists() and dirty.is_dir()
    assert "lane/38-clean" not in branches(work) and "lane/38-dirty" in branches(work) and GOAL in branches(work), "the goal branch stays"
    assert f"land: cleanup: removed worktree {clean.name} and branch lane/38-clean" in out
    assert f"land: cleanup: kept worktree {dirty.name} {lifecycle.DIRTY}" in out
    assert f"land: cleanup: kept branch {GOAL} {lifecycle.GOAL_UNPUSHED}" in out


def test_a_cleanup_refusal_keeps_landing(fake, capsys, repo):
    _, _, work = repo
    add_unit(work, "lane/38-locked", "src/locked.py")
    locked = unit_tree(work, "lane/38-locked")
    _git(["worktree", "lock", str(locked)], work)
    before = main_tip(work)
    code, out, err = land(fake, capsys)
    assert code == 0, err
    assert main_tip(work) != before and locked.is_dir(), "the landing happened; git refused the removal"
    assert f"land: cleanup: refused worktree {locked.name} could not be removed" in out
    assert f"land: cleanup: $ git -C {work} worktree remove {locked}" in out


def test_a_cleanup_crash_keeps_landing(fake, capsys, repo, monkeypatch):
    _, _, work = repo

    def crash(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(lifecycle, "run_sweep", crash)
    before = main_tip(work)
    code, out, err = land(fake, capsys)
    assert code == 0, err
    assert main_tip(work) != before
    assert "land: cleanup: note: the cleanup did not run (RuntimeError: boom)" in out


def test_finish_refuses_an_unpushed_goal(fake, capsys, repo):
    _, _, work = repo
    assert land(fake, capsys)[0] == 0
    before = main_tip(work)
    code, _, err = land(fake, capsys, "--finish", outcome=None)
    assert code == 1 and "is not pushed" in err and "--finish" in err
    assert main_tip(work) == before and GOAL in branches(work), "nothing moved"


def test_finish_removes_a_pushed_goal(fake, capsys, repo):
    _, _, work = repo
    add_unit(work, "lane/38-dirty", "src/dirty.py")
    dirty = unit_tree(work, "lane/38-dirty")
    (dirty / "src" / "dirty.py").write_text("changed\n")
    assert land(fake, capsys)[0] == 0 and dirty.is_dir(), "the landing keeps a dirty unit"
    _git(["checkout", "--", "src/dirty.py"], dirty)
    _git(["push", "-q", "origin", "main"], work)
    code, out, err = land(fake, capsys, "--finish", outcome=None)
    assert code == 0, err
    assert not dirty.exists() and GOAL not in branches(work) and "lane/38-dirty" not in branches(work)
    assert worktrees(work) == [f"worktree {work}"], "the registrations are pruned"
    assert f"land: finish: removed branch {GOAL}" in out and "land: finish: removed worktree lane-38-dirty and branch lane/38-dirty" in out


@pytest.mark.parametrize("argv", [["38", "--finish", "--dry-run"], ["38", "--finish", "--outcome", "x"], ["38", "--dry-run", "--finish"]])
def test_finish_takes_no_other_flag(argv):
    with pytest.raises(door.Usage):
        land_door.parse(argv)
    assert land_door.parse(["38", "--finish"]) == land_door.Args("38", finish=True)


# --- the pure decisions ----------------------------------------------------------------------------------------------


def test_parse_takes_issue_outcome_dry_run():
    assert land_door.parse(["38", "--outcome", "x", "--dry-run"]) == land_door.Args("38", "x", True)
    with pytest.raises(door.Refusal):
        land_door.parse(["PR7"])
    with pytest.raises(door.Usage):
        land_door.parse([])


@pytest.mark.parametrize("argv", [["38", "--record"], ["38", "--decision-file", "d.md"], ["38", "--outcome", "x", "--resolve"]])
def test_the_pr_only_flags_are_gone(argv):
    with pytest.raises(door.Usage):
        land_door.parse(argv)


def test_no_pull_request_remains_in_the_door():
    text = Path(land_door.__file__).read_text(encoding="utf-8")
    for word in ("gh pr", "pr merge", "pr edit", "pr view", "--match-head-commit", "needs-maintainer", "--record", "--decision-file",
                 "check_view", "landed_body", "is_held", "MAX_BODY_EDITS"):
        assert word not in text, word


def test_goal_message_has_the_exact_shape():
    text = land_door.goal_message("38", "T", ["a"], [], ["none"], ["v1", "v2"], ["u1"])
    assert text == "goal(#38): T\n\nRefs #38\n\n## What Loom now does\n- a\n\n## Decision\nnone\n\n## Verified\nv1\nv2\n\nUnit: u1\nGoal: 38\n"
    decided = land_door.goal_message("38", "T", ["a"], ["- keeps it"], ["none"], ["v"], ["u1"])
    assert "## Decided\n- keeps it\n\n## Decision\n" in decided


def test_decision_lines_hold_or_none():
    assert land_door.decision_lines(door.Signals(holds=[("b", "raises a cap")])) == ["Hold b: it raises a cap."]
    assert land_door.decision_lines(door.Signals()) == ["none"]


def test_stray_and_dirty_name_their_paths():
    with pytest.raises(door.Refusal, match="stray.txt"):
        land_door.stray_refusal(1, "stray.txt\n", "", "/co")
    land_door.stray_refusal(0, "", "a hint on stderr\n", "/co")
    with pytest.raises(door.Refusal, match="has tracked changes"):
        land_door.dirty_refusal("/co", " M README.md\n")
    land_door.dirty_refusal("/co", "")


def test_the_unticked_lines_are_listed():
    tasks = unit_door.checklist("## Checklist\n- [x] done\n- [ ] open one\n")
    assert land_door.unticked(tasks) == ["open one"]
    assert land_door.unticked(unit_door.checklist(goal_issue()["body"])) == []

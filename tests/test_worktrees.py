"""The worktree and branch lifecycle (scripts/worktrees.py): each removal, and each keep.

Real git repositories under `tmp_path`, each with a bare origin. A goal lands as one commit (ADR 0015): its header `goal(#N): ...`,
a `Unit:` line per unit and the `Goal: N` trailer. A unit's worktree or branch goes only when no open unit holds it, its tree is clean
and a goal commit on local main or on origin's main names it in a `Unit:` line; a goal branch goes once origin's main holds its goal's
commit. Nothing is fetched and no pull request is read. Every other case (dirty, unlanded, held, in use) keeps it, and says so where
the test can read it, never on the log. Git is the slow part, so one repository carries every case of a kind and a single sweep
judges them all. The cases through `govlog.py unit verify` and the hook command run the tool as a process.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import types
import unicodedata
from pathlib import Path

import pytest

from .support import copy_tree
from .test_agent_hooks import git, hook_command, spawn
from .test_govlog import Log, _make_v5
from .test_govloop import _gh, rows

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
import agent_hooks  # noqa: E402
import govloop  # noqa: E402
import govrun  # noqa: E402
import kinds  # noqa: E402
import worktrees  # noqa: E402

pytestmark = pytest.mark.tooling

_M = kinds.load_manifest(kinds.default_manifest_path())
_ALLOW = _M.allow


@pytest.fixture(autouse=True)
def _scratch_root(tmp_path, monkeypatch):
    """The sweep's scratch is looked for under this test's own TMPDIR, never the machine's."""
    (tmp_path / "tmp").mkdir(exist_ok=True)
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))


@pytest.fixture(scope="module")
def _template(tmp_path_factory):
    root = tmp_path_factory.mktemp("lifecycle") / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "T")
    (root / ".gitignore").write_text(".venv\n__pycache__/\nnotes.log\n")
    (root / "README.md").write_text("hello\n")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "init")
    return root


@pytest.fixture
def repo(tmp_path, _template):
    """A checkout on main whose origin (a bare repository beside it) holds main, so refs/remotes/origin/main exists."""
    copy_tree(_template, tmp_path / "repo")
    bare = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    git(tmp_path / "repo", "remote", "add", "origin", str(bare))
    git(tmp_path / "repo", "push", "-q", "origin", "main")
    return tmp_path / "repo"


def tip(path: Path) -> str:
    return git(path, "rev-parse", "HEAD").strip()


def tree(repo: Path, name: str, branch: str | None = None) -> Path:
    """A worktree called `name` on a new branch (default `name`), at main's tip."""
    path = repo / ".claude" / "worktrees" / name
    git(repo, "worktree", "add", "-q", "-b", branch or name, str(path))
    return path


def commit(path: Path, name: str, text: str = "work\n", unit: str | None = None) -> None:
    """A commit adding `name.txt`; with `unit`, carrying the `Unit: <branch>` trailer the door writes on every commit it makes."""
    (path / f"{name}.txt").write_text(text)
    git(path, "add", ".")
    git(path, "commit", "-q", "-m", name + (f"\n\nUnit: {unit}" if unit else ""))


def land(repo: Path, goal: str, *units: str, local: bool = True) -> str:
    """Make goal N's commit on main's tip, as the landing door does: the goal's header, a `Unit:` line per unit and the `Goal: N`
    trailer. Local main moves onto it with `reset --keep` (`local`), the way the landing moves it; origin's main is not touched."""
    message = f"goal(#{goal}): the goal\n\n" + "".join(f"Unit: {unit}\n" for unit in units) + f"Goal: {goal}\n"
    sha = git(repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", message).strip()
    if local:
        git(repo, "reset", "-q", "--keep", sha)
    return sha


def pushed(repo: Path, sha: str) -> None:
    """Origin's main as this checkout holds it after the maintainer's push: the remote-tracking ref, moved, never fetched."""
    git(repo, "update-ref", "refs/remotes/origin/main", sha)


def sweep(repo: Path, here: Path | None = None, held=(), goal=None, owned=(), rowed=()) -> worktrees.Report:
    return worktrees.sweep(repo, here or repo, {str(h) for h in held}, _ALLOW, goal, set(owned), set(rowed))


def branches(repo: Path) -> set:
    return set(git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").split())


def why(name: str, reason: str, kind: str = "worktree") -> str:
    return f"{kind} {name} {reason}"


# --- what goes -----------------------------------------------------------------------------------------


def test_a_landed_unit_goes(repo):
    """The goal's one commit names each unit: the units' own patches are not on main, and the names are what keep them."""
    trees = {n: tree(repo, n, f"gates/214-{n}") for n in "ab"}
    for n, path in trees.items():
        commit(path, n, unit=f"gates/214-{n}")
    land(repo, "214", "gates/214-a", "gates/214-b")
    report = sweep(repo)
    assert sorted(report.removed) == ["worktree a and branch gates/214-a", "worktree b and branch gates/214-b"] and report.kept == []
    assert not any(p.exists() for p in trees.values()) and branches(repo) == {"main"}


def test_a_unit_landed_only_on_origin_goes(repo):
    """Origin's main names the unit and local main does not: the work is kept there, so the sweep may remove it here."""
    path = tree(repo, "a", "gates/214-a")
    commit(path, "a", unit="gates/214-a")
    pushed(repo, land(repo, "214", "gates/214-a", local=False))
    assert sweep(repo).removed == ["worktree a and branch gates/214-a"] and not path.exists()


def test_a_later_commit_goes_once_named(repo):
    """Landed, then given one more commit that no goal commit names: the name keeps the branch, so the sweep removes it."""
    path = tree(repo, "a", "gates/214-a")
    commit(path, "a", unit="gates/214-a")
    land(repo, "214", "gates/214-a")
    commit(path, "after", unit="gates/214-a")
    assert sweep(repo).removed == ["worktree a and branch gates/214-a"] and not path.exists()


@pytest.mark.parametrize("make", ["no goal header", "no Goal trailer"], ids=lambda s: s)
def test_a_plain_commit_names_nothing(repo, make):
    """Only a goal commit (its header and its `Goal: N` trailer) keeps a unit: a plain commit on main that names the unit does not."""
    path = tree(repo, "b", "gates/214-b")
    commit(path, "b", unit="gates/214-b")
    if make == "no goal header":
        message = "feat(#214): b\n\nUnit: gates/214-b\nGoal: 214\n"
    else:
        message = "goal(#214): the goal\n\nUnit: gates/214-b\n"
    sha = git(repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", message).strip()
    git(repo, "reset", "-q", "--keep", sha)
    report = sweep(repo)
    assert report.removed == [] and report.kept == [why("b", worktrees.UNLANDED)] and path.is_dir()


@pytest.mark.parametrize(("branch", "named"), [
    ("gates/214-b", "gates/214-a"), ("lane/4-sweep", "lane/4-sweep-cleanup"), ("gates/21-a", "gates/214-a")],
    ids=["another unit's name", "a longer name", "a goal number it is the start of"])
def test_the_name_must_be_the_branch(repo, branch, named):
    """A goal commit's `Unit:` line names exactly one branch: another unit's name, a name the branch is the start of, or a unit whose
    goal number it is the start of keeps nothing."""
    path = tree(repo, "u", branch)
    commit(path, "own", unit=branch)
    land(repo, "214", named)
    report = sweep(repo)
    assert report.removed == [] and report.kept == [why("u", worktrees.UNLANDED)] and path.is_dir()


def test_an_unlanded_unit_stays(repo):
    """A commit on no goal commit: the work is not landed, so nothing removes it."""
    path = tree(repo, "a", "gates/214-a")
    commit(path, "a", unit="gates/214-a")
    report = sweep(repo)
    assert report.removed == [] and report.kept == [why("a", worktrees.UNLANDED)] and path.is_dir()


def test_an_empty_unit_goes_once_clean(repo):
    """A unit branch with no commit of its own beyond its goal branch's fork holds no work: clean, it goes; dirty, it stays."""
    git(repo, "branch", "goal/214-x")
    clean, dirty = tree(repo, "clean", "gates/214-clean"), tree(repo, "dirty", "gates/214-dirty")
    (dirty / "stray.txt").write_text("x\n")
    report = sweep(repo)
    assert report.removed == ["worktree clean and branch gates/214-clean"] and not clean.exists()
    assert report.kept == [why("dirty", worktrees.DIRTY)] and dirty.is_dir() and "gates/214-dirty" in branches(repo)


def test_an_empty_branch_no_goal_goes(repo):
    """With no goal branch, the fork is local main: an empty unit branch still holds nothing and goes."""
    tree(repo, "bare", "gates/215-bare")
    assert sweep(repo).removed == ["worktree bare and branch gates/215-bare"] and branches(repo) == {"main"}


# --- goal branches ---------------------------------------------------------------------------------------


def test_a_goal_branch_goes_once_pushed(repo):
    """Landed on local main only, the goal branch is kept: a demo fix may still need it. Once origin's main holds the goal's commit,
    the branch is finished and goes."""
    git(repo, "branch", "goal/214-x")
    sha = land(repo, "214", "gates/214-a")
    report = sweep(repo, goal="214")
    assert report.removed == [] and report.kept == [why("goal/214-x", worktrees.GOAL_UNPUSHED, "branch")]
    pushed(repo, sha)
    assert sweep(repo, goal="214").removed == ["branch goal/214-x"] and "goal/214-x" not in branches(repo)


def test_fix_after_landing_keeps_goal(repo):
    """A fix unit published on the goal branch after its goal landed and was pushed: the branch holds work the pushed goal commit
    lacks, so the finish keeps it (and the fix's worktree with it)."""
    path = tree(repo, "a", "goal/214-x")
    commit(path, "a", unit="gates/214-a")
    message = "goal(#214): the goal\n\nUnit: gates/214-a\nGoal: 214\n"
    sha = git(repo, "commit-tree", "refs/heads/goal/214-x^{tree}", "-p", "HEAD", "-m", message).strip()
    git(repo, "reset", "-q", "--keep", sha)
    pushed(repo, sha)
    commit(path, "fix", unit="gates/214-fix")
    report = sweep(repo, goal="214")
    assert report.removed == [] and report.kept == [why("a", worktrees.GOAL_HOLDS)] and report.refused == []
    assert path.is_dir() and "goal/214-x" in branches(repo)


def test_a_plain_sweep_spares_goal_branches(repo):
    """A goal branch is a goal's own: the hooks' sweep leaves it, pushed or not, and says nothing of it."""
    git(repo, "branch", "goal/214-x")
    git(repo, "branch", "goal/215-y")
    pushed(repo, land(repo, "214", "gates/214-a"))
    report = sweep(repo)
    assert report.removed == [] and report.kept == [] and {"goal/214-x", "goal/215-y"} <= branches(repo)


# --- what stays -----------------------------------------------------------------------------------------


def test_what_is_not_theirs_stays(repo, tmp_path):
    names = ("dirty-tracked", "dirty-staged", "dirty-untracked", "dirty-ignored", "unlanded", "open", "held-branch", "held-path",
             "mine", "detached", "locked")
    trees = {n: tree(repo, n, "gates/214-detached" if n == "detached" else None) for n in names}
    gone = tree(repo, "gone")
    shutil.rmtree(gone)  # git still lists it, as prunable
    (trees["dirty-tracked"] / "README.md").write_text("edited\n")
    (trees["dirty-staged"] / "new.txt").write_text("x\n")
    git(trees["dirty-staged"], "add", "new.txt")
    (trees["dirty-untracked"] / "stray.txt").write_text("x\n")
    (trees["dirty-ignored"] / "notes.log").write_text("x\n")  # ignored by git, and not on kinds.toml's allowlist
    commit(trees["unlanded"], "after", unit="unlanded")  # named by no goal commit
    commit(trees["detached"], "before")
    git(trees["detached"], "checkout", "-q", "--detach")
    git(repo, "worktree", "lock", str(trees["locked"]))
    for branch in ("gates/214-loose", "my-new-idea"):  # the second is none of Loom's: left alone, and not even told
        git(repo, "branch", branch, git(repo, "commit-tree", "-p", "HEAD", "-m", branch, "HEAD^{tree}").strip())
    land(repo, "214", *[n for n in names if n not in ("unlanded", "detached")])
    (trees["mine"] / "sub").mkdir()
    report = sweep(repo, here=trees["mine"] / "sub", held={"held-branch", "open", trees["held-path"].resolve()})
    refused = [r for r in report.refused if r[1] == "locked"]
    assert report.removed == [] and len(refused) == 1 and "could not be removed" in refused[0][2]
    assert sorted(report.kept) == sorted([
        *(why(n, worktrees.DIRTY) for n in names[:4]), why("unlanded", worktrees.UNLANDED), why("detached", worktrees.DETACHED),
        why("gates/214-detached", worktrees.UNLANDED, "branch"), why("gates/214-loose", worktrees.UNLANDED, "branch")])
    assert all(p.is_dir() for n, p in trees.items() if n != "gone")
    assert branches(repo) == {"main", "gates/214-loose", "my-new-idea", "gone", "gates/214-detached", *names} - {"detached"}


def test_only_unit_branches_are_judged(repo, tmp_path):
    """Loom is a tenant: a branch it never made is left alone and not even told, whatever it holds; a unit's is judged, whether its
    name has the unit shape or a unit row names it."""
    log = Log(tmp_path)
    for branch in ("my-new-idea", "feature/idea", "gates/x-1", "odd-named", "gates/214-done"):
        git(repo, "branch", branch)
    _unit(log, "R", tmp_path / "odd-named")
    log.ok("unit", "drop", "R")
    land(repo, "214", "gates/214-done", "odd-named")
    report = worktrees.run_sweep(repo, repo, _ALLOW, log.db)
    assert sorted(report.removed) == ["branch gates/214-done", "branch odd-named"] and report.kept == [] and report.note == ""
    assert branches(repo) == {"main", "my-new-idea", "feature/idea", "gates/x-1"}


def test_a_tree_outside_the_units_stays(repo, tmp_path):
    """Loom touches only what it created: a linked worktree outside `.claude/worktrees/` (a reviewer's scratch, detached
    or on a branch, clean) is neither removed nor told, so it never reaches the session start as an open problem."""
    scratch, elsewhere, unit = tmp_path / "scratch", tmp_path / "elsewhere", tree(repo, "landed")
    git(repo, "worktree", "add", "-q", "--detach", str(scratch))
    git(repo, "worktree", "add", "-q", "-b", "elsewhere", str(elsewhere))
    land(repo, "214", "landed")
    log = Log(tmp_path)
    report = worktrees.run_sweep(repo, repo, _ALLOW, log.db)
    assert report.removed == ["worktree landed and branch landed"] and report.kept == [] and report.refused == []
    assert scratch.is_dir() and elsewhere.is_dir() and "elsewhere" in branches(repo) and not log.db.exists()


def test_the_board_holds_open_units(repo, tmp_path):
    """An open unit's row holds its worktree whatever git says, a closed one's does not, and the sweep only reads the log."""
    log = Log(tmp_path)
    held, free = tree(repo, "held"), tree(repo, "free")
    git(repo, "branch", "gates/214-loose")
    land(repo, "214", "held", "free", "gates/214-loose")
    _unit(log, "H", held)
    _unit(log, "F", free)
    log.ok("unit", "drop", "F")
    before = log.db.read_bytes()
    report = worktrees.run_sweep(repo, repo, _ALLOW, log.db)
    assert sorted(report.removed) == ["branch gates/214-loose", "worktree free and branch free"] and held.is_dir() and not free.exists()
    assert log.db.read_bytes() == before and log.entries() == [], "the sweep wrote nothing to the log"
    log.ok("unit", "drop", "H")
    assert worktrees.run_sweep(repo, repo, _ALLOW, log.db).removed == ["worktree held and branch held"]


# --- git, origin and the log --------------------------------------------------------------------------


def test_the_sweep_fetches_nothing(repo, tmp_path, monkeypatch):
    """No fetch, no network and no gh: the sweep reads the refs this checkout holds, so an origin that is gone still lets it judge."""
    path = tree(repo, "a", "gates/214-a")
    commit(path, "a", unit="gates/214-a")
    land(repo, "214", "gates/214-a")
    shutil.rmtree(tmp_path / "origin.git")
    calls: list = []
    real = worktrees._git

    def record(repo_dir, *args, timeout=None):
        calls.append(args)
        return real(repo_dir, *args, timeout=timeout)

    def no_gh(*args, **kwargs):
        raise AssertionError("the sweep asked gh")

    monkeypatch.setattr(worktrees, "_git", record)
    monkeypatch.setattr(govloop, "gh_json", no_gh)
    report = sweep(repo)
    assert report.removed == ["worktree a and branch gates/214-a"] and report.note == "" and not path.exists()
    assert not any(args and args[0] in ("fetch", "ls-remote") for args in calls)


def test_an_unreadable_log_removes_nothing(repo, tmp_path):
    """A hook never migrates: a log at another schema holds no rows the sweep can trust, so it keeps every tree and says why."""
    log = Log(tmp_path)
    _make_v5(log)
    path = tree(repo, "u1")
    report = worktrees.run_sweep(repo, repo, _ALLOW, log.db)
    assert report.removed == [] and path.is_dir() and "the governor log could not be read (it is schema 5" in report.note
    assert rows(log, "PRAGMA user_version") == [(5,)]


# --- a removal git or the sandbox refuses ---------------------------------------------------------------


def test_a_refused_removal_is_kept_and_told(repo, monkeypatch):
    """The sandbox refuses deletes under .git and .claude/worktrees: the work stays, and one command removes exactly it."""
    shown, hidden = tree(repo, "shown"), tree(repo, "hidden")
    git(repo, "branch", "gates/214-bare")
    done = tree(repo, "done")
    land(repo, "214", "shown", "hidden", "done", "gates/214-bare")
    real = worktrees._git

    def refuses(repo_dir, *args, timeout=None):
        if args[:3] == ("worktree", "remove", str(shown)) or args[:3] == ("branch", "-D", "gates/214-bare"):
            return subprocess.CompletedProcess(args, 255, "", "fatal: failed to delete: Operation not permitted\n")
        return real(repo_dir, *args, timeout=timeout)

    monkeypatch.setattr(worktrees, "_git", refuses)
    report = sweep(repo)
    assert sorted(report.removed) == ["worktree done and branch done", "worktree hidden and branch hidden"] and report.kept == []
    assert [(p and p.name, b) for p, b, _ in report.refused] == [("shown", "shown"), (None, "gates/214-bare")]
    assert all("could not be removed: fatal: failed to delete: Operation not permitted" in w for *_, w in report.refused)
    assert shown.is_dir() and not hidden.exists() and not done.exists()
    monkeypatch.undo()
    command = worktrees.discard(repo, report.refused)
    assert command == (f"git -C {repo} worktree remove {shown} && git -C {repo} branch -D shown gates/214-bare"), "no --force, and only what was refused"
    assert subprocess.run(command, shell=True, capture_output=True).returncode == 0
    assert not shown.exists() and branches(repo) == {"main"}


def test_the_command_prints_what_it_found(repo, capsys, tmp_path, monkeypatch):
    """`worktrees.py sweep`, as govrun runs it: removed, kept and refused lines, then the one command."""
    tree(repo, "gone")
    path = tree(repo, "locked")
    git(repo, "worktree", "lock", str(path))
    dirty = tree(repo, "dirty")
    (dirty / "stray.txt").write_text("x\n")
    land(repo, "214", "gone", "locked", "dirty")
    monkeypatch.chdir(tmp_path)
    assert worktrees.main(["--repo", str(repo), "sweep", "--db", str(tmp_path / "none.sqlite")]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "removed worktree gone and branch gone" and lines[1] == f"kept worktree dirty {worktrees.DIRTY}"
    assert lines[2].startswith("refused worktree locked could not be removed: ") and lines[3] == f"$ git -C {repo} worktree remove {path} && git -C {repo} branch -D locked"
    assert len(lines) == 4


# --- a goal's end: only that goal's own ------------------------------------------------------------------


def _unit(log: Log, name: str, path: Path, *extra: str, issue: str = "214") -> None:
    log.ok("unit", "set", name, "--master-issue", issue, "--worktree", str(path), "--branch", path.name, "--model", "m", *extra)


def test_a_goals_end_judges_only_its_own(repo, tmp_path):
    log = Log(tmp_path)
    own, branch_only = tree(repo, "own", "gates/214-own"), tree(repo, "by-row", "odd-name")
    other, dirty, open_unit = tree(repo, "other", "gates/215-other"), tree(repo, "dirty", "gates/214-dirty"), tree(repo, "open", "gates/214-open")
    git(repo, "branch", "gates/214-bare")
    git(repo, "branch", "goal/214-x")
    git(repo, "branch", "goal/215-y")
    (dirty / "stray.txt").write_text("x\n")
    _unit(log, "by-row", branch_only)
    log.ok("unit", "drop", "by-row")  # a closed row of goal 214 owns its branch, whatever it is called
    _unit(log, "open", open_unit)
    foreign = tree(repo, "foreign", "odd-other")
    _unit(log, "F", foreign, issue="215")
    log.ok("unit", "drop", "F")  # a closed row of another goal, with a branch name no pattern finds: not this goal's to remove
    pushed(repo, land(repo, "214", "gates/214-own", "odd-name", "gates/214-dirty", "gates/214-bare"))
    before = log.db.read_bytes()
    report = worktrees.run_sweep(repo, repo, _ALLOW, log.db, goal="214")
    assert sorted(report.removed) == sorted(["worktree own and branch gates/214-own", "worktree by-row and branch odd-name",
                                             "branch gates/214-bare", "branch goal/214-x"])
    assert report.kept == [why("dirty", worktrees.DIRTY)] and report.refused == []
    assert other.is_dir() and open_unit.is_dir() and dirty.is_dir() and foreign.is_dir()
    assert branches(repo) >= {"gates/215-other", "goal/215-y", "gates/214-open", "odd-other"}
    assert log.db.read_bytes() == before, "the sweep wrote nothing to the log"
    plain = worktrees.run_sweep(repo, repo, _ALLOW, log.db)
    assert "goal/215-y" in branches(repo) and not [r for r in plain.removed if "goal/" in r], "a plain sweep never touches a goal branch"


# --- through govlog, as processes ------------------------------------------------------------------------


def test_verify_reads_the_worktrees(repo, tmp_path):
    """A unit has no PR to reconcile (ADR 0015): the board is held to what git says of its worktree and branch."""
    log = Log(tmp_path)
    clean, published, moved, gone = tree(repo, "clean"), tree(repo, "published"), tree(repo, "moved"), tree(repo, "gone")
    _unit(log, "A", clean)
    _unit(log, "B", published, "--status", "published", "--head-sha", tip(published)[:12], "--review", "none")
    _unit(log, "C", moved)
    _unit(log, "D", gone)
    shutil.rmtree(gone)
    (moved / "stray.txt").write_text("x\n")
    git(moved, "checkout", "-q", "--detach")
    result = log.run("unit", "verify", "--repo", str(repo))
    lines = {line.split()[0]: line.split()[1:] for line in result.stdout.splitlines()}
    assert result.returncode == 3 and lines == {"A": ["ok"], "B": ["ok"], "C": ["branch-is-detached,", "dirty"], "D": ["worktree-missing"]}


def test_verify_asks_gh_nothing(repo, tmp_path):
    log, path = Log(tmp_path), tree(repo, "u1")
    _unit(log, "U1", path)
    log.ok("run", "start", "--goal", "214", "--session", "s")
    env = _gh(tmp_path)  # a gh with no answer, whose calls are logged
    ok = log.run("unit", "verify", "--repo", str(repo), env=env)
    assert ok.returncode == 0 and ok.stdout.split() == ["U1", "ok"], ok.stdout
    assert rows(log, "SELECT verified_at IS NOT NULL FROM runs") == [(1,)] and not (tmp_path / "gh-calls").exists()
    log.sql("UPDATE units SET updated_at = '2020-01-01T00:00:00Z'")
    assert "stale-running-" in log.run("unit", "verify", "--repo", str(repo), env=env).stdout  # a worker silent too long


# --- the hook --------------------------------------------------------------------------------------------


@pytest.fixture
def session(repo, tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.setenv("GOVLOG_DB", str(tmp_path / "state" / "log.sqlite"))
    return repo


def start(here: Path) -> dict | None:
    return agent_hooks.sweep({"cwd": str(here), "hook_event_name": "SessionStart"}, _M)


def test_a_session_start_sweeps_and_says_so(session, tmp_path):
    landed, other = tree(session, "u1"), tree(session, "u2")
    commit(other, "work")
    land(session, "214", "u1")
    said = start(session)["hookSpecificOutput"]
    assert said["hookEventName"] == "SessionStart"
    assert "removed worktree u1 and branch u1" in said["additionalContext"]
    assert f"kept: worktree u2 {worktrees.UNLANDED}" in said["additionalContext"] and not landed.exists() and other.is_dir()
    assert "none of this is logged" in said["additionalContext"]
    assert start(session)["hookSpecificOutput"]["additionalContext"].count("u2") == 1  # what stays is told again: nothing keeps count
    assert Log(tmp_path).entries() == [] if (tmp_path / "state" / "log.sqlite").exists() else True


def test_a_session_start_runs_no_main_audit(session, tmp_path, monkeypatch):
    """The main audit is gone: a commit on origin's main that no goal commit made is not looked for, and no marker is kept."""
    start(session)
    commit(session, "sneaked")
    git(session, "push", "-q", "origin", "main")  # a commit on origin's main that no landing made
    assert start(session) is None
    assert not (tmp_path / "state" / "last-main-sweep").exists() and not (tmp_path / "state" / "log.sqlite").exists()
    assert not hasattr(agent_hooks, "_audit_main")
    assert not (_ROOT / "scripts" / "mainaudit.py").exists()


def test_a_session_start_holds_back(session, tmp_path):
    path = tree(session, "u1")
    land(session, "214", "u1")
    assert start(path) is None and path.is_dir()  # a session inside the tree is never swept from under itself
    assert start(session) is not None and not path.exists()


def test_a_stop_sweeps_quietly_and_rarely(session, tmp_path):
    path = tree(session, "u1")
    land(session, "214", "u1")
    stop = {"cwd": str(session), "hook_event_name": "Stop"}
    assert agent_hooks.sweep(stop, _M) is None  # it works, and has nothing to tell a stopping agent
    assert not path.exists()
    assert agent_hooks.sweep(stop, _M) is None


def test_the_sweep_command_runs(session, tmp_path):
    path = tree(session, "u1")
    land(session, "214", "u1")
    assert hook_command("Stop", "sweep").endswith("sweep || exit 1")
    done = spawn(hook_command("SessionStart", "sweep"), {"hook_event_name": "SessionStart"}, project=session, here=True)
    assert done.returncode == 0, done.stderr
    assert "removed worktree u1" in json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"]
    assert not path.exists()


def test_the_context_is_clean_lines(session, tmp_path):
    """Worktree and branch names, and git's own words, reach the session's context: no escape, bidi or zero-width character may
    survive in it (agent_hooks.py states the rule for log text; this is the same text)."""
    hostile = "bad\x1b[31m‮​name"
    dirty, done = tree(session, hostile, "gates/214-dirty‮​x"), tree(session, "done", "gates/214-done‮​x")
    (dirty / "stray.txt").write_text("x\n")
    land(session, "214", "gates/214-dirty‮​x", "gates/214-done‮​x")
    context = start(session)["hookSpecificOutput"]["additionalContext"]
    assert "removed worktree done and branch gates/214-donex" in context
    assert f"kept: worktree bad [31mname {worktrees.DIRTY}" in context
    assert not [c for c in context if unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") and c != "\n"]


def test_a_refusal_reaches_the_context(session, monkeypatch):
    path, real = tree(session, "u1"), worktrees._git
    land(session, "214", "u1")

    def refuses(repo_dir, *args, timeout=None):
        if args[:2] == ("worktree", "remove"):
            return subprocess.CompletedProcess(args, 255, "", "fatal: Operation not permitted\n")
        return real(repo_dir, *args, timeout=timeout)

    monkeypatch.setattr(worktrees, "_git", refuses)
    context = start(session)["hookSpecificOutput"]["additionalContext"]
    assert "kept: worktree u1 could not be removed: fatal: Operation not permitted" in context and path.is_dir()


# --- the throwaway directories a killed run leaves, and the finish of a goal -----------------------------------------------


def aged(path: Path, hours: float = 2) -> None:
    """Make a directory's own mtime that many hours old: a run that began that long ago, and is not live."""
    stamp = time.time() - hours * 3600
    os.utime(path, (stamp, stamp))


def test_a_stale_scratch_dir_goes(repo, tmp_path):
    """A killed door left its `land.` directory and its throwaway worktree under TMPDIR: seven hours on, the sweep removes both."""
    tmp = tmp_path / "tmp"
    stale = tmp / "land.abcdefgh"
    stale.mkdir()
    git(repo, "worktree", "add", "-q", "--detach", str(stale / "head"), "HEAD")
    (stale / "head" / "left.txt").write_text("left behind\n")
    aged(stale, 7)
    report = worktrees.run_sweep(repo, repo, _ALLOW, tmp_path / "none.sqlite", tmp=str(tmp))
    assert "scratch land.abcdefgh" in report.removed and not stale.exists() and report.refused == []
    assert str(stale / "head") not in git(repo, "worktree", "list", "--porcelain"), "the registration went with it"


def test_young_and_foreign_scratch_stay(repo, tmp_path):
    """A younger `land.` directory may be a live run, and a directory without a door's prefix is not Loom's, however old."""
    tmp = tmp_path / "tmp"
    young, foreign = tmp / "land.live0001", tmp / "other.old"
    young.mkdir(parents=True)
    foreign.mkdir()
    aged(foreign, 7)
    report = worktrees.run_sweep(repo, repo, _ALLOW, tmp_path / "none.sqlite", tmp=str(tmp))
    assert young.is_dir() and foreign.is_dir()
    assert not [r for r in report.removed if "scratch" in r] and report.refused == []


def test_a_scratch_name_must_be_the_shape(repo, tmp_path):
    """A door's prefix alone is not scratch: `land.reports` (no eight-character suffix) and a longer suffix stay, however old."""
    tmp = tmp_path / "tmp"
    names = [tmp / "land.reports", tmp / "unit.abcdefghi"]
    for path in names:
        path.mkdir(parents=True)
        aged(path, 7)
    report = worktrees.Report()
    worktrees.scratch_sweep(repo, tmp, report)
    assert all(path.is_dir() for path in names) and report.removed == [] and report.refused == []


def test_another_users_scratch_stays(repo, tmp_path, monkeypatch):
    """A scratch directory another user owns is none of this sweep's, however old and well named."""
    theirs = tmp_path / "tmp" / "land.theirs00"
    theirs.mkdir(parents=True)
    aged(theirs, 7)
    uid = os.getuid()
    monkeypatch.setattr(worktrees.os, "getuid", lambda: uid + 1)
    report = worktrees.Report()
    worktrees.scratch_sweep(repo, tmp_path / "tmp", report)
    assert theirs.is_dir() and report.removed == [] and report.refused == []


def test_a_locked_scratch_tree_is_kept(repo, tmp_path):
    """A stale scratch directory whose registered worktree git will not remove (it is locked) stays, and the report names it refused."""
    tmp = tmp_path / "tmp"
    stale = tmp / "unit.lockedab"
    stale.mkdir(parents=True)
    git(repo, "worktree", "add", "-q", "--detach", str(stale / "head"), "HEAD")
    git(repo, "worktree", "lock", str(stale / "head"))
    aged(stale, 7)
    report = worktrees.Report()
    worktrees.scratch_sweep(repo, tmp, report)
    assert stale.is_dir() and (stale / "head").is_dir() and report.removed == []
    ((path, branch, why),) = report.refused
    assert path.resolve() == (stale / "head").resolve() and branch is None and "could not be removed" in why


def test_a_scratch_symlink_is_skipped(repo, tmp_path):
    """A symlink named like a scratch directory is none of the sweep's: it stays, and so does the directory it points at."""
    tmp = tmp_path / "tmp"
    target = tmp_path / "real"
    target.mkdir()
    (target / "keep.txt").write_text("x\n")
    aged(target, 7)
    link = tmp / "land.linkabcd"
    link.symlink_to(target, target_is_directory=True)
    report = worktrees.Report()
    worktrees.scratch_sweep(repo, tmp, report)
    assert link.is_symlink() and (target / "keep.txt").exists() and report.removed == [] and report.refused == []



def test_a_scratch_refusal_names_rm(repo, tmp_path):
    """A scratch directory the OS will not remove is kept and named, and its one command is the directory's removal."""
    stale = tmp_path / "tmp" / "unit.stuckabc"
    stale.mkdir(parents=True)
    aged(stale, 7)
    report = worktrees.Report()
    worktrees.scratch_sweep(repo, tmp_path / "tmp", report)
    assert report.removed == ["scratch unit.stuckabc"] and not stale.exists()
    kept = tmp_path / "tmp" / "land.kept0000"
    kept.mkdir()
    aged(kept, 7)
    refusal = worktrees.Report(refused=[(kept, None, "scratch land.kept could not be removed: busy")])
    assert worktrees.discard(repo, refusal.refused) == f"rm -rf {kept}"


def test_a_finish_removes_goal_units(repo, tmp_path, capsys):
    """`worktrees.py finish --goal N` on a pushed goal removes its units, its goal branch and the registrations left behind."""
    unit = tree(repo, "lane-214-u1", "lane/214-u1")
    commit(unit, "u1", unit="lane/214-u1")
    git(repo, "branch", "goal/214-x")
    land(repo, "214", "lane/214-u1")
    pushed(repo, tip(repo))
    shutil.rmtree(unit)  # the directory is gone: git's registration remains, and the finish prunes it
    code = worktrees.main(["--repo", str(repo), "finish", "--goal", "214", "--db", str(tmp_path / "none.sqlite")])
    out = capsys.readouterr().out
    assert code == 0 and "removed branch goal/214-x" in out and "removed branch lane/214-u1" in out
    assert branches(repo) == {"main"} and git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1, "only the main checkout"


def test_finish_removes_review_scratch(repo, tmp_path, capsys):
    """A killed review leaves `review-N` and `review-N.tar` under .claude/worktrees: a finish of goal N removes exactly those two, and
    says so; another goal's review is not this goal's."""
    scratch = repo / ".claude" / "worktrees"
    (scratch / "review-214" / ".git").mkdir(parents=True)  # the reviewer's own git init: a directory, not a worktree's file
    (scratch / "review-214.tar").write_text("archive\n")
    (scratch / "review-2140").mkdir()
    code = worktrees.main(["--repo", str(repo), "finish", "--goal", "214", "--db", str(tmp_path / "none.sqlite")])
    out = capsys.readouterr().out
    assert code == 0 and "removed scratch review-214" in out and "removed scratch review-214.tar" in out
    assert not (scratch / "review-214").exists() and not (scratch / "review-214.tar").exists() and (scratch / "review-2140").is_dir()


def test_a_goal_end_runs_the_finish_path(repo, tmp_path, monkeypatch):
    """`run stop --reason done` calls `worktrees.py finish`, the path `land.sh <N> --finish` shares, and no sweep of its own."""
    seen, real = [], subprocess.run

    def record(argv, **kwargs):
        seen.append(list(argv))
        return real(argv, **kwargs)

    monkeypatch.setattr(govrun.subprocess, "run", record)
    kit = types.SimpleNamespace(db_path=lambda args: tmp_path / "none.sqlite")
    govrun.goal_end_cleanup(argparse.Namespace(repo=str(repo)), kit, "214")
    (argv,) = seen
    assert argv[argv.index("finish"):argv.index("finish") + 3] == ["finish", "--goal", "214"] and "sweep" not in argv


def test_finish_shares_sweep_options(repo, tmp_path):
    """The two subcommands share --here and --db; `finish` needs its goal, a sweep does not."""
    with pytest.raises(SystemExit):
        worktrees.main(["--repo", str(repo), "finish"])
    assert worktrees.main(["--repo", str(repo), "sweep", "--db", str(tmp_path / "none.sqlite")]) == 0

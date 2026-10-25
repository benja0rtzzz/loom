"""The worktree and branch lifecycle (scripts/worktrees.py): each removal, and each keep.

Real git repositories under `tmp_path`, each with a bare origin, and a stub `gh` that lists PRs. A worktree or branch goes only when
no open unit holds it, its tree is clean and origin keeps its work: its patches are on origin's main or a goal branch there, it is the
`Unit:` trailer of a commit on its own goal's branch, or it is a merged or closed PR's head. Every other case (dirty, unpublished,
held, in use) keeps it, and says so where the test can read it, never on the log. Git is the slow part, so one repository carries
every case of a kind and a single sweep judges them all. The cases through `govlog.py unit close|verify` and the hook command run
the tool as a process.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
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
import kinds  # noqa: E402
import worktrees  # noqa: E402

pytestmark = pytest.mark.tooling

_M = kinds.load_manifest(kinds.default_manifest_path())
_ALLOW = _M.allow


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
def repo(tmp_path, _template, monkeypatch):
    """A checkout whose origin (a bare repository beside it) holds main, and a gh that lists no PR."""
    copy_tree(_template, tmp_path / "repo")
    bare = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    git(tmp_path / "repo", "remote", "add", "origin", str(bare))
    git(tmp_path / "repo", "push", "-q", "origin", "main")
    prs(tmp_path, monkeypatch)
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


def prs(tmp_path: Path, monkeypatch, *listed: tuple) -> Path:
    """`gh pr list` answers with (branch, state, head) rows."""
    answer = [{"state": state, "headRefName": branch, "headRefOid": head} for branch, state, head in listed]
    monkeypatch.setenv("GH", _gh(tmp_path / "ghdir", pr_list=answer)["GH"])
    return tmp_path / "ghdir" / "gh-calls"


def sweep(repo: Path, here: Path | None = None, held=(), goal=None, owned=(), rowed=()) -> worktrees.Report:
    return worktrees.sweep(repo, here or repo, {str(h) for h in held}, _ALLOW, goal, set(owned), set(rowed))


def branches(repo: Path) -> set:
    return set(git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").split())


def put_on(repo: Path, onto: str, *picks: str, unit: bool = True) -> None:
    """Each pick's commit goes onto origin's `onto` (made from main when it is new) as the door and a merge put it: rebased (another
    commit lands first, so the SHA differs, the patch does not), and with the `Unit: <branch>` trailer the door writes."""
    known = git(repo, "ls-remote", "--heads", "origin", onto).strip()
    git(repo, "checkout", "-q", "-B", "landing", f"origin/{onto}" if known else "origin/main")
    git(repo, "commit", "-q", "--allow-empty", "-m", "another unit")
    for pick in picks:
        git(repo, "cherry-pick", pick)
        if unit:
            git(repo, "commit", "-q", "--amend", "-m", f"feat(#214): {pick}\n\nUnit: {pick}")
    git(repo, "push", "-q", "origin", f"landing:{onto}")
    git(repo, "checkout", "-q", "main")
    git(repo, "branch", "-D", "landing")


def squash(repo: Path, goal: str = "goal/214-x") -> None:
    """The goal lands on origin's main as one commit holding every unit's change: its patch is no unit's own."""
    git(repo, "checkout", "-q", "-B", "landing", "origin/main")
    git(repo, "merge", "-q", "--squash", f"origin/{goal}")
    git(repo, "commit", "-q", "-m", "feat(#214): the goal")
    git(repo, "push", "-q", "origin", "landing:main")
    git(repo, "checkout", "-q", "main")
    git(repo, "branch", "-D", "landing")


def why(name: str, reason: str, kind: str = "worktree") -> str:
    return f"{kind} {name} {reason}"


# --- what goes -----------------------------------------------------------------------------------------


def test_what_origin_keeps_goes(repo, tmp_path, monkeypatch):
    names = ("at-main", "closed", "caches", "merged", "on-main")
    trees = {n: tree(repo, n) for n in names}
    git(repo, "branch", "gates/214-bare")
    (trees["caches"] / ".venv").mkdir()  # git ignores them and kinds.toml allows them: not work
    (trees["caches"] / ".venv" / "lib.py").write_text("x\n")
    (trees["caches"] / "pkg" / "__pycache__").mkdir(parents=True)
    (trees["caches"] / "pkg" / "__pycache__" / "m.pyc").write_text("x\n")
    for n in ("closed", "merged", "on-main"):
        commit(trees[n], n)
    put_on(repo, "main", "on-main", unit=False)  # its patch is on main, under another SHA
    heads = {n: tip(trees[n]) for n in ("closed", "merged")}  # a PR's head is work origin keeps, though main lacks its patch
    prs(tmp_path, monkeypatch, ("merged", "MERGED", heads["merged"]), ("closed", "CLOSED", heads["closed"]))
    report = sweep(repo)
    assert report.kept == [] and report.note == "" and sorted(report.removed) == sorted(
        [*(f"worktree {n} and branch {n}" for n in names), "branch gates/214-bare"])
    assert not any(p.exists() for p in trees.values()) and branches(repo) == {"main"}


def test_a_squash_merged_goal_goes(repo):
    """The goal landed as one commit: no unit's patch is on main, but the goal's branch on origin still holds each."""
    trees = {n: tree(repo, n, f"gates/214-{n}") for n in "ab"}
    for n, path in trees.items():
        commit(path, n)
    put_on(repo, "goal/214-x", "gates/214-a", "gates/214-b", unit=False)  # no trailer: the patches alone prove it
    squash(repo)
    git(repo, "fetch", "-q", "origin")
    assert git(repo, "cherry", "origin/main", "gates/214-a").startswith("+"), "the unit's patch is not on main"
    report = sweep(repo)
    assert sorted(report.removed) == ["worktree a and branch gates/214-a", "worktree b and branch gates/214-b"] and report.kept == []
    assert not any(p.exists() for p in trees.values()) and branches(repo) == {"main"}


def test_a_goal_of_one_unit_goes(repo):
    """Its squash commit carries the unit's own patch, so main proves it even with the goal branch gone from origin."""
    path = tree(repo, "a", "gates/214-a")
    commit(path, "a")
    put_on(repo, "goal/214-x", "gates/214-a")
    squash(repo)
    git(repo, "push", "-q", "origin", ":goal/214-x")
    git(repo, "update-ref", "-d", "refs/remotes/origin/goal/214-x")
    assert sweep(repo).removed == ["worktree a and branch gates/214-a"] and not path.exists()


@pytest.mark.parametrize("trailer", [True, False], ids=["its commit names it", "no commit names it"])
def test_an_amended_unit_goes_by_its_trailer(repo, trailer):
    """After a bounce the unit's branch holds the original commit and the fix, and the goal branch their fold: no patch matches."""
    path = tree(repo, "a", "gates/214-a")
    commit(path, "a", unit="gates/214-a")
    commit(path, "a", "fixed\n", unit="gates/214-a")  # the fix, on top of the original: the door's amend writes the trailer too
    git(repo, "checkout", "-q", "-B", "landing", "origin/main")
    (repo / "a.txt").write_text("fixed\n")  # what the governor folded in, on the goal branch
    git(repo, "add", "a.txt")
    git(repo, "commit", "-q", "-m", "feat(#214): a" + ("\n\nUnit: gates/214-a" if trailer else ""))
    git(repo, "push", "-q", "origin", "landing:goal/214-x")
    git(repo, "checkout", "-q", "main")
    git(repo, "branch", "-D", "landing")
    report = sweep(repo)
    if trailer:
        assert report.removed == ["worktree a and branch gates/214-a"] and not path.exists()
    else:
        assert report.removed == [] and report.kept == [why("a", worktrees.UNPUBLISHED)] and path.is_dir()


def test_a_folded_goal_keeps_its_named_units(repo):
    """The goal's one commit names each unit in a `Unit:` line, and a unit cut from another's tip holds that one's commit too, whose
    patch is on no ref: both go. A unit the commit does not name stays, though it holds the two commits it names."""
    a, b, d = (repo / ".claude" / "worktrees" / n for n in "abd")
    git(repo, "worktree", "add", "-q", "-b", "gates/214-a", str(a))
    commit(a, "a", unit="gates/214-a")
    for path, base in ((b, "a"), (d, "b")):
        git(repo, "worktree", "add", "-q", "-b", f"gates/214-{path.name}", str(path), f"gates/214-{base}")
        commit(path, path.name, unit=f"gates/214-{path.name}")
    git(repo, "checkout", "-q", "-B", "landing", "origin/main")
    commit(repo, "everything")
    git(repo, "commit", "-q", "--amend", "-m", "goal(#214): x\n\nUnit: gates/214-a\nUnit: gates/214-b\nUnit: gates/214-c\nGoal: 214")
    git(repo, "push", "-q", "origin", "landing:goal/214-x")
    git(repo, "checkout", "-q", "main")
    git(repo, "branch", "-D", "landing")
    report = sweep(repo)
    assert sorted(report.removed) == ["worktree a and branch gates/214-a", "worktree b and branch gates/214-b"]
    assert report.kept == [why("d", worktrees.UNPUBLISHED)] and d.is_dir() and not a.exists() and not b.exists()


def test_anothers_trailer_counts_for_nothing(repo):
    """Only a commit on the unit's own goal's branch (`<lane>/<N>-<slug>` is goal N's) names it."""
    path = tree(repo, "b", "gates/214-b")
    commit(path, "b", unit="gates/214-b")
    git(repo, "checkout", "-q", "-B", "landing", "origin/main")
    commit(repo, "elsewhere")
    git(repo, "commit", "-q", "--amend", "-m", "feat(#215): y\n\nUnit: gates/214-b")
    git(repo, "push", "-q", "origin", "landing:goal/215-y")
    git(repo, "checkout", "-q", "main")
    git(repo, "branch", "-D", "landing")
    report = sweep(repo)
    assert report.removed == [] and report.kept == [why("b", worktrees.UNPUBLISHED)] and path.is_dir()


def goal_commit(repo: Path, goal: str, unit: str) -> None:
    """A commit on origin's `goal` branch (made from main) whose `Unit:` trailer names `unit`: the door's copy of some unit's commit."""
    git(repo, "checkout", "-q", "-B", "landing", "origin/main")
    commit(repo, "published-" + unit.replace("/", "-"), unit=unit)
    git(repo, "push", "-q", "origin", f"landing:{goal}")
    git(repo, "checkout", "-q", "main")
    git(repo, "branch", "-D", "landing")


@pytest.mark.parametrize(("branch", "goal", "named"), [
    ("gates/214-b", "goal/214-x", "gates/214-a"), ("lane/4-sweep", "goal/4-x", "lane/4-sweep-cleanup"), ("gates/21-a", "goal/214-x", "gates/21-a")],
    ids=["another unit's trailer", "a longer name", "goal 21 against goal 214"])
def test_the_trailer_must_name_the_branch(repo, branch, goal, named):
    """The branch's own commit carries its trailer, but no commit on its own goal's branch names it: another unit's does, a name
    it is the start of does, or a goal whose number it is the start of."""
    path = tree(repo, "u", branch)
    commit(path, "own", unit=branch)
    goal_commit(repo, goal, named)
    report = sweep(repo)
    assert report.removed == [] and report.kept == [why("u", worktrees.UNPUBLISHED)] and path.is_dir()


@pytest.mark.parametrize("extra", [None, "gates/214-b"], ids=["no trailer", "another unit's trailer"])
def test_a_later_commit_keeps_it(repo, extra):
    """Published with its trailer, then given one more commit that is on no remote and not made by the door as this unit's."""
    path = tree(repo, "a", "gates/214-a")
    commit(path, "a", unit="gates/214-a")
    put_on(repo, "goal/214-x", "gates/214-a")
    assert worktrees.kept(repo, tip(path), "gates/214-a", ["refs/remotes/origin/goal/214-x"]) is True, "published, it is kept"
    commit(path, "after", unit=extra)
    report = sweep(repo)
    assert report.removed == [] and report.kept == [why("a", worktrees.UNPUBLISHED)] and path.is_dir()


def test_a_merge_is_not_proven(repo):
    """`git cherry` skips a merge commit: a branch whose parents' patches are on main but whose merge adds a change of its own is kept."""
    path = tree(repo, "m", "gates/214-m")
    commit(path, "one")
    git(path, "checkout", "-q", "-b", "side", "origin/main")
    commit(path, "two")
    git(path, "checkout", "-q", "gates/214-m")
    git(path, "merge", "-q", "--no-ff", "--no-commit", "side")
    (path / "evil.txt").write_text("a change the merge makes by itself\n")
    git(path, "add", "evil.txt")
    git(path, "commit", "-q", "-m", "merge")
    put_on(repo, "main", "gates/214-m^1", "side", unit=False)  # both parents' patches are on main
    git(repo, "branch", "-D", "side")
    git(repo, "fetch", "-q", "origin")
    assert "+" not in git(repo, "cherry", "origin/main", "gates/214-m"), "cherry sees nothing lacking: it skips the merge"
    report = sweep(repo)
    assert report.removed == [] and report.kept == [why("m", worktrees.UNPUBLISHED)] and path.is_dir()


def test_goal_branch_deleted_proves_nothing(repo, tmp_path):
    """The goal's branch was deleted on origin, but a ref fetched earlier still points at it: the sweep's fetch prunes it."""
    path = tree(repo, "a", "gates/214-a")
    commit(path, "a")
    put_on(repo, "goal/214-x", "gates/214-a")
    git(tmp_path / "origin.git", "update-ref", "-d", "refs/heads/goal/214-x")
    assert git(repo, "rev-parse", "--verify", "-q", "refs/remotes/origin/goal/214-x").strip(), "the stale ref is still here"
    report = sweep(repo)
    assert report.removed == [] and report.kept == [why("a", worktrees.UNPUBLISHED)] and path.is_dir()
    assert git(repo, "for-each-ref", "refs/remotes/origin/goal/") == ""


def test_the_sweep_fetches_the_goal_branches(repo):
    """A goal branch pushed from elsewhere is not here until the sweep fetches it."""
    path = tree(repo, "a", "gates/214-a")
    commit(path, "a")
    put_on(repo, "goal/214-x", "gates/214-a")
    git(repo, "update-ref", "-d", "refs/remotes/origin/goal/214-x")
    assert sweep(repo).removed == ["worktree a and branch gates/214-a"] and not path.exists()


# --- what stays -----------------------------------------------------------------------------------------


def test_what_is_not_theirs_stays(repo, tmp_path, monkeypatch):
    names = ("dirty-tracked", "dirty-staged", "dirty-untracked", "dirty-ignored", "unpublished", "open", "held-branch", "held-path",
             "mine", "detached", "locked")
    trees = {n: tree(repo, n, "gates/214-detached" if n == "detached" else None) for n in names}
    gone = tree(repo, "gone")
    shutil.rmtree(gone)  # git still lists it, as prunable
    (trees["dirty-tracked"] / "README.md").write_text("edited\n")
    (trees["dirty-staged"] / "new.txt").write_text("x\n")
    git(trees["dirty-staged"], "add", "new.txt")
    (trees["dirty-untracked"] / "stray.txt").write_text("x\n")
    (trees["dirty-ignored"] / "notes.log").write_text("x\n")  # ignored by git, and not on kinds.toml's allowlist
    commit(trees["unpublished"], "after")  # a commit on neither main nor a goal branch
    commit(trees["open"], "mine")
    commit(trees["detached"], "before")
    git(trees["detached"], "checkout", "-q", "--detach")
    git(repo, "worktree", "lock", str(trees["locked"]))
    for branch in ("gates/214-loose", "my-new-idea"):  # the second is none of Loom's: left alone, and not even told
        git(repo, "branch", branch, git(repo, "commit-tree", "-p", "HEAD", "-m", branch, "HEAD^{tree}").strip())
    git(repo, "checkout", "-q", "-b", "goal/214-x")  # a local goal branch is never touched, even one origin holds
    git(repo, "push", "-q", "origin", "goal/214-x")
    git(repo, "checkout", "-q", "main")
    (trees["mine"] / "sub").mkdir()
    prs(tmp_path, monkeypatch, ("open", "OPEN", "1" * 40))  # a branch with an open PR is skipped without a word
    report = sweep(repo, here=trees["mine"] / "sub", held={"held-branch", trees["held-path"].resolve()})
    refused = [r for r in report.refused if r[1] == "locked"]
    assert report.removed == [] and len(refused) == 1 and "could not be removed" in refused[0][2]
    assert sorted(report.kept) == sorted([
        *(why(n, worktrees.DIRTY) for n in names[:4]), why("unpublished", worktrees.UNPUBLISHED), why("detached", worktrees.DETACHED),
        why("gates/214-detached", worktrees.UNPUBLISHED, "branch"), why("gates/214-loose", worktrees.UNPUBLISHED, "branch")])
    assert all(p.is_dir() for p in trees.values()) and branches(repo) == {"main", "gates/214-loose", "my-new-idea", "goal/214-x", "gone", "gates/214-detached", *names} - {"detached"}
    assert git(repo, "ls-remote", "--heads", "origin", "goal/214-x").strip()


def test_only_unit_branches_are_judged(repo, tmp_path):
    """Loom is a tenant: a branch it never made is left alone and not even told, whatever it holds; a unit's is judged, whether its
    name has the unit shape or a unit row names it."""
    log = Log(tmp_path)
    for branch in ("my-new-idea", "feature/idea", "gates/x-1", "odd-named", "gates/214-done"):
        git(repo, "branch", branch)
    _unit(log, "R", tmp_path / "odd-named")
    log.ok("unit", "drop", "R")
    report = worktrees.run_sweep(repo, repo, _ALLOW, log.db)
    assert sorted(report.removed) == ["branch gates/214-done", "branch odd-named"] and report.kept == [] and report.note == ""
    assert branches(repo) == {"main", "my-new-idea", "feature/idea", "gates/x-1"}


def test_a_tree_outside_the_units_stays(repo, tmp_path, monkeypatch):
    """Loom touches only what it created: a linked worktree outside `.claude/worktrees/` (a reviewer's scratch, detached
    or on a merged branch, clean) is neither removed nor told, so it never reaches the session start as an open problem."""
    scratch, elsewhere, unit = tmp_path / "scratch", tmp_path / "merged", tree(repo, "landed")
    git(repo, "worktree", "add", "-q", "--detach", str(scratch))
    git(repo, "worktree", "add", "-q", "-b", "elsewhere", str(elsewhere))
    log = Log(tmp_path)
    report = worktrees.run_sweep(repo, repo, _ALLOW, log.db)
    assert report.removed == ["worktree landed and branch landed"] and report.kept == [] and report.refused == []
    assert scratch.is_dir() and elsewhere.is_dir() and "elsewhere" in branches(repo) and not log.db.exists()


def test_the_board_holds_open_units(repo, tmp_path):
    """An open unit's row holds its worktree whatever git says, a closed one's does not, and the sweep only reads the log."""
    log = Log(tmp_path)
    held, free = tree(repo, "held"), tree(repo, "free")
    git(repo, "branch", "gates/214-loose")
    _unit(log, "H", held)
    _unit(log, "F", free)
    log.ok("unit", "drop", "F")
    before = log.db.read_bytes()
    report = worktrees.run_sweep(repo, repo, _ALLOW, log.db)
    assert sorted(report.removed) == ["branch gates/214-loose", "worktree free and branch free"] and held.is_dir() and not free.exists()
    assert log.db.read_bytes() == before and log.entries() == [], "the sweep wrote nothing to the log"
    log.ok("unit", "drop", "H")
    assert worktrees.run_sweep(repo, repo, _ALLOW, log.db).removed == ["worktree held and branch held"]


# --- origin, gh and the log not answering --------------------------------------------------------------


def test_without_origin_nothing_goes(repo, tmp_path):
    path = tree(repo, "u1")
    shutil.rmtree(tmp_path / "origin.git")
    report = sweep(repo)
    assert report.removed == [] and report.note.startswith("origin gave no answer (") and report.note.endswith("so no worktree or branch was removed")
    assert path.is_dir() and "u1" in branches(repo)


def test_an_origin_that_hangs_is_given_up(repo, monkeypatch):
    """No network must not hold a session's start: the fetch is bounded, and nothing is removed on a ref it could not refresh."""
    path, real = tree(repo, "u1"), worktrees._git

    def hangs(repo_dir, *args, timeout=None):
        if args[0] == "fetch":
            assert timeout == worktrees.FETCH_SECONDS
            raise subprocess.TimeoutExpired(args, timeout)
        return real(repo_dir, *args, timeout=timeout)

    monkeypatch.setattr(worktrees, "_git", hangs)
    report = sweep(repo)
    assert report.removed == [] and "no answer in 30 s" in report.note and path.is_dir()


def _gh_says(tmp_path: Path, monkeypatch, body: str) -> None:
    stub = tmp_path / "gh-stub"
    stub.write_text(f"#!/bin/sh\n{body}\n")
    stub.chmod(0o755)
    monkeypatch.setenv("GH", str(stub))


_GH_FAILS = {
    "an error": 'echo "no answer for $*" >&2; exit 1',
    "a revoked credential": 'echo "HTTP 401: Bad credentials (https://api.github.com/graphql)" >&2; exit 4',
    "malformed JSON": "echo '[{\"state\": \"MERGED\", \"headRefName\"'",
    "not a list": "echo '{\"message\": \"Bad credentials\"}'",
    "a list of numbers": "echo '[1, 2]'",
    "a list of nulls": "echo '[null]'",
    "a branch that is no name": "echo '[{\"state\": \"MERGED\", \"headRefName\": [\"g\"], \"headRefOid\": \"a\"}]'",
}


@pytest.mark.parametrize("how", [*_GH_FAILS, "a timeout"])
def test_without_gh_only_git_proves(repo, tmp_path, monkeypatch, how):
    """gh down: what git alone proves still goes (a branch at main), a branch only a merged PR vouches for is kept, and the
    session start gets one plain line about it."""
    plain, by_pr = tree(repo, "plain"), tree(repo, "by-pr")
    commit(by_pr, "work")
    _gh_says(tmp_path, monkeypatch, _GH_FAILS.get(how, "exit 0"))
    if how == "a timeout":
        real = subprocess.run

        def slow(argv, *args, **kwargs):
            if str(argv[0]).endswith("gh-stub"):
                raise subprocess.TimeoutExpired(argv, 60)
            return real(argv, *args, **kwargs)

        monkeypatch.setattr(govloop.subprocess, "run", slow)
    report = sweep(repo)
    assert report.removed == ["worktree plain and branch plain"] and report.kept == [why("by-pr", worktrees.UNPUBLISHED)]
    assert report.note.startswith("gh gave no answer (") and "\n" not in report.note and by_pr.is_dir()


def test_an_unreadable_log_removes_nothing(repo, tmp_path):
    """A hook never migrates: a log at another schema holds no rows the sweep can trust, so it keeps every tree and says why."""
    log = Log(tmp_path)
    _make_v5(log)
    path = tree(repo, "u1")
    report = worktrees.run_sweep(repo, repo, _ALLOW, log.db)
    assert report.removed == [] and path.is_dir() and "the governor log could not be read (it is schema 5" in report.note
    assert rows(log, "PRAGMA user_version") == [(5,)]


# --- a removal git or the sandbox refuses ---------------------------------------------------------------


def test_a_refused_removal_is_kept_and_told(repo, monkeypatch, capsys):
    """The sandbox refuses deletes under .git and .claude/worktrees: the work stays, and one command removes exactly it."""
    shown, hidden = tree(repo, "shown"), tree(repo, "hidden")
    git(repo, "branch", "gates/214-bare")
    done = tree(repo, "done")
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
    git(repo, "push", "-q", "origin", "goal/214-x", "goal/215-y")
    (dirty / "stray.txt").write_text("x\n")
    _unit(log, "by-row", branch_only)
    log.ok("unit", "drop", "by-row")  # a closed row of goal 214 owns its branch, whatever it is called
    _unit(log, "open", open_unit)
    foreign = tree(repo, "foreign", "odd-other")
    _unit(log, "F", foreign, issue="215")
    log.ok("unit", "drop", "F")  # a closed row of another goal, with a branch name no pattern finds: not this goal's to remove
    before = log.db.read_bytes()
    report = worktrees.run_sweep(repo, repo, _ALLOW, log.db, goal="214")
    assert sorted(report.removed) == sorted(["worktree own and branch gates/214-own", "worktree by-row and branch odd-name",
                                             "branch gates/214-bare", "branch goal/214-x"])
    assert report.kept == [why("dirty", worktrees.DIRTY)] and report.refused == []
    assert other.is_dir() and open_unit.is_dir() and dirty.is_dir() and foreign.is_dir()
    assert branches(repo) >= {"gates/215-other", "goal/215-y", "gates/214-open", "odd-other"}
    assert git(repo, "ls-remote", "--heads", "origin", "goal/214-x").strip(), "origin's goal branch stays: the units stay readable there"
    assert log.db.read_bytes() == before, "the sweep wrote nothing to the log"
    plain = worktrees.run_sweep(repo, repo, _ALLOW, log.db)
    assert "goal/215-y" in branches(repo) and not [r for r in plain.removed if "goal/" in r], "a plain sweep never touches a goal branch"


# --- through govlog, as processes ------------------------------------------------------------------------


def test_verify_reads_the_worktrees(repo, tmp_path):
    """A unit has no PR to reconcile (ADR 0015): the board is held to what git says of its worktree and branch."""
    log = Log(tmp_path)
    clean, published, moved, gone = tree(repo, "clean"), tree(repo, "published"), tree(repo, "moved"), tree(repo, "gone")
    _unit(log, "A", clean)
    _unit(log, "B", published, "--status", "published", "--head-sha", tip(published)[:12], "--review", "none")  # no PR names it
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
    said = start(session)["hookSpecificOutput"]
    assert said["hookEventName"] == "SessionStart"
    assert "removed worktree u1 and branch u1" in said["additionalContext"]
    assert f"kept: worktree u2 {worktrees.UNPUBLISHED}" in said["additionalContext"] and not landed.exists() and other.is_dir()
    assert "none of this is logged" in said["additionalContext"]
    assert start(session)["hookSpecificOutput"]["additionalContext"].count("u2") == 1  # what stays is told again: nothing keeps count
    assert Log(tmp_path).entries() == [] if (tmp_path / "state" / "log.sqlite").exists() else True


def test_a_session_start_runs_no_main_audit(session, tmp_path, monkeypatch):
    """The main audit is gone: a commit on main that no PR made is not looked for, no marker is kept, and gh is not asked."""
    calls = prs(tmp_path, monkeypatch)
    start(session)
    commit(session, "sneaked")
    git(session, "push", "-q", "origin", "main")  # a commit on origin's main that no landing made
    assert start(session) is None
    assert not (tmp_path / "state" / "last-main-sweep").exists() and not (tmp_path / "state" / "log.sqlite").exists()
    assert "merged" not in calls.read_text() and not hasattr(agent_hooks, "_audit_main")
    assert not (_ROOT / "scripts" / "mainaudit.py").exists()


def test_a_session_start_says_what_is_down(session, tmp_path, monkeypatch):
    """Origin or gh not answering is one plain line at the session start, never a silent swallow."""
    path = tree(session, "u1")
    commit(path, "work")
    _gh_says(tmp_path, monkeypatch, "echo 'no answer' >&2; exit 1")
    lines = start(session)["hookSpecificOutput"]["additionalContext"].splitlines()
    assert [line for line in lines if "gh gave no answer" in line] == [lines[1]] and lines[1].startswith("  gh gave no answer (no answer)")
    shutil.rmtree(tmp_path / "origin.git")
    lines = start(session)["hookSpecificOutput"]["additionalContext"].splitlines()
    assert lines[1].startswith("  origin gave no answer (") and len(lines) == 2 and path.is_dir()


def test_a_session_start_holds_back(session, tmp_path):
    path = tree(session, "u1")
    assert start(path) is None and path.is_dir()  # a session inside the tree is never swept from under itself
    assert start(session) is not None and not path.exists()


def test_a_stop_sweeps_quietly_and_rarely(session, tmp_path, monkeypatch):
    path = tree(session, "u1")
    calls = prs(tmp_path, monkeypatch)
    stop = {"cwd": str(session), "hook_event_name": "Stop"}
    assert agent_hooks.sweep(stop, _M) is None  # it works, and has nothing to tell a stopping agent
    assert not path.exists()
    assert agent_hooks.sweep(stop, _M) is None
    assert calls.read_text().count("pr list") == 1  # the second stop came inside the window
    start(session)
    assert calls.read_text().count("pr list") == 2  # a session start always sweeps


def test_the_sweep_command_runs(session, tmp_path):
    path = tree(session, "u1")
    assert hook_command("Stop", "sweep").endswith("sweep || exit 1")
    done = spawn(hook_command("SessionStart", "sweep"), {"hook_event_name": "SessionStart"}, project=session, here=True)
    assert done.returncode == 0, done.stderr
    assert "removed worktree u1" in json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"]
    assert not path.exists()


def test_the_context_is_clean_lines(session, tmp_path, monkeypatch):
    """Worktree and branch names, and git's and gh's own words, reach the session's context: no escape, bidi or zero-width
    character may survive in it (agent_hooks.py states the rule for log text; this is the same text)."""
    hostile = "bad\x1b[31m\u202e\u200bname"
    dirty, done = tree(session, hostile, "gates/214-dirty\u202e\u200bx"), tree(session, "done", "gates/214-done\u202e\u200bx")
    (dirty / "stray.txt").write_text("x\n")
    stub = tmp_path / "gh-stub"
    stub.write_text("#!/bin/sh\nprintf '\\033[31mred \\342\\200\\256evil' >&2\nexit 1\n")
    stub.chmod(0o755)
    monkeypatch.setenv("GH", str(stub))
    context = start(session)["hookSpecificOutput"]["additionalContext"]
    assert "removed worktree done and branch gates/214-donex" in context
    assert f"kept: worktree bad [31mname {worktrees.DIRTY}" in context and "[31mred evil" in context
    assert not [c for c in context if unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") and c != "\n"]


def test_a_refusal_reaches_the_context(session, monkeypatch):
    path, real = tree(session, "u1"), worktrees._git

    def refuses(repo_dir, *args, timeout=None):
        if args[:2] == ("worktree", "remove"):
            return subprocess.CompletedProcess(args, 255, "", "fatal: Operation not permitted\n")
        return real(repo_dir, *args, timeout=timeout)

    monkeypatch.setattr(worktrees, "_git", refuses)
    context = start(session)["hookSpecificOutput"]["additionalContext"]
    assert "kept: worktree u1 could not be removed: fatal: Operation not permitted" in context and path.is_dir()

"""The worktree and branch lifecycle (scripts/worktrees.py): each removal, and each refusal.

Real git repositories under `tmp_path` and a stub `gh` that lists PRs. A worktree or branch
goes only when a merged or closed PR's head is exactly its tip and the tree is clean; every
other case (dirty, unpushed, unmatched, in use, an open unit's) keeps it, and says so where the
test can read it. Git is the slow part, so one repository carries every case of a kind and a
single sweep judges them all. The cases through `govlog.py unit close|verify` and the hook
command run the tool as a process.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from .support import copy_tree
from .test_agent_hooks import git, hook_command, spawn
from .test_govlog import Log, _make_v5
from .test_govloop import _PR_HELD, _gh, rows

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
import agent_hooks  # noqa: E402
import govloop  # noqa: E402
import kinds  # noqa: E402
import mainaudit  # noqa: E402
import pr_land  # noqa: E402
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
def repo(tmp_path, _template):
    copy_tree(_template, tmp_path / "repo")
    return tmp_path / "repo"


def tip(path: Path) -> str:
    return git(path, "rev-parse", "HEAD").strip()


def tree(repo: Path, name: str) -> Path:
    """A worktree on a new branch `name`, at main's tip."""
    path = repo / ".claude" / "worktrees" / name
    git(repo, "worktree", "add", "-q", "-b", name, str(path))
    return path


def commit(path: Path, name: str) -> None:
    (path / f"{name}.txt").write_text("work\n")
    git(path, "add", ".")
    git(path, "commit", "-q", "-m", name)


def prs(tmp_path: Path, monkeypatch, *listed: tuple) -> Path:
    """`gh pr list` answers with (branch, state, head) rows, numbered in order."""
    answer = [{"number": n, "state": state, "headRefName": branch, "headRefOid": head}
              for n, (branch, state, head) in enumerate(listed, 1)]
    monkeypatch.setenv("GH", _gh(tmp_path, pr_list=answer)["GH"])
    return tmp_path / "gh-calls"


def sweep(repo: Path, here: Path | None = None, branches=(), paths=()) -> worktrees.Report:
    return worktrees.sweep(repo, here or repo, set(branches), {Path(p).resolve() for p in paths}, _ALLOW)


def branches(repo: Path) -> set:
    return set(git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").split())


def why(name: str, reason: str, kind: str = "worktree") -> tuple:
    return name, f"{kind} {name} {reason}"


# --- what goes -----------------------------------------------------------------------------------------


def test_what_landed_goes(repo, tmp_path, monkeypatch):
    names = ("merged", "closed", "caches", "rebased")
    trees = {n: tree(repo, n) for n in names}
    git(repo, "branch", "bare")
    (trees["caches"] / ".venv").mkdir()  # git ignores them and kinds.toml allows them: not work
    (trees["caches"] / ".venv" / "lib.py").write_text("x\n")
    (trees["caches"] / "pkg" / "__pycache__").mkdir(parents=True)
    (trees["caches"] / "pkg" / "__pycache__" / "m.pyc").write_text("x\n")
    (repo / "later.txt").write_text("main moved on\n")  # a rebase merge rewrote SHAs: the PR's head is what counts
    git(repo, "add", "later.txt")
    git(repo, "commit", "-q", "-m", "main moves")
    head = tip(trees["merged"])
    prs(tmp_path, monkeypatch, ("merged", "MERGED", head), ("closed", "CLOSED", head), ("caches", "MERGED", head),
        ("rebased", "MERGED", head), ("bare", "MERGED", head))
    report = sweep(repo)
    assert report.flagged == [] and sorted(report.removed) == sorted(
        [*(f"worktree {n} and branch {n}" for n in names), "branch bare"])
    assert not any(p.exists() for p in trees.values()) and branches(repo) == {"main"}


# --- what stays -----------------------------------------------------------------------------------------


def test_what_is_not_theirs_stays(repo, tmp_path, monkeypatch):
    names = ("dirty-tracked", "dirty-staged", "dirty-untracked", "dirty-ignored", "unpushed", "unmatched", "open",
             "held-branch", "held-path", "mine", "detached", "locked")
    trees = {n: tree(repo, n) for n in names}
    gone = tree(repo, "gone")
    shutil.rmtree(gone)  # git still lists it, as prunable
    head = tip(trees["open"])
    (trees["dirty-tracked"] / "README.md").write_text("edited\n")
    (trees["dirty-staged"] / "new.txt").write_text("x\n")
    git(trees["dirty-staged"], "add", "new.txt")
    (trees["dirty-untracked"] / "stray.txt").write_text("x\n")
    (trees["dirty-ignored"] / "notes.log").write_text("x\n")  # ignored by git, and not on kinds.toml's allowlist
    commit(trees["unpushed"], "after")  # a commit the PR's head does not hold
    git(trees["detached"], "checkout", "-q", "--detach")
    git(repo, "worktree", "lock", str(trees["locked"]))
    git(repo, "branch", "loose")
    git(repo, "branch", "off-head")
    (trees["mine"] / "sub").mkdir()
    merged = [(n, "MERGED", head) for n in ("dirty-tracked", "dirty-staged", "dirty-untracked", "dirty-ignored",
                                            "held-branch", "held-path", "mine", "locked")]
    prs(tmp_path, monkeypatch, *merged, ("unpushed", "MERGED", head), ("open", "OPEN", head), ("open", "MERGED", head),
        ("off-head", "MERGED", "1" * 40), ("main", "MERGED", head))
    report = sweep(repo, here=trees["mine"] / "sub", branches={"held-branch"}, paths=[trees["held-path"]])
    locked = [f for f in report.flagged if f[0] == "locked"]
    assert report.removed == [] and len(locked) == 1 and "could not be removed" in locked[0][1]
    assert sorted(f for f in report.flagged if f[0] != "locked") == sorted([
        *(why(n, worktrees.DIRTY) for n in names[:4]), why("unpushed", worktrees.UNPUSHED),
        why("unmatched", worktrees.UNMATCHED), why("detached", worktrees.DETACHED),
        why("detached", worktrees.UNMATCHED, "branch"),  # the branch it left behind
        why("loose", worktrees.UNMATCHED, "branch"), why("off-head", worktrees.UNPUSHED, "branch")])
    assert all(p.is_dir() for p in trees.values()) and branches(repo) == {"main", "loose", "off-head", "gone", *names}


def test_a_tree_outside_the_units_stays(repo, tmp_path, monkeypatch):
    """Loom touches only what it created: a linked worktree outside `.claude/worktrees/` (a reviewer's scratch, detached
    or on a merged branch, clean) is neither removed nor flagged, so it never reaches the log as an open problem."""
    scratch, merged, unit = tmp_path / "scratch", tmp_path / "merged", tree(repo, "landed")
    git(repo, "worktree", "add", "-q", "--detach", str(scratch))
    git(repo, "worktree", "add", "-q", "-b", "elsewhere", str(merged))
    prs(tmp_path, monkeypatch, ("landed", "MERGED", tip(unit)), ("elsewhere", "MERGED", tip(merged)))
    log = Log(tmp_path)
    report = worktrees.run_sweep(repo, repo, _ALLOW, log.db)
    assert report.removed == ["worktree landed and branch landed"] and report.flagged == [] and report.fresh == []
    assert scratch.is_dir() and merged.is_dir() and "elsewhere" in branches(repo) and log.entries() == []


def test_without_gh_nothing_goes(repo, tmp_path, monkeypatch):
    path = tree(repo, "u1")
    monkeypatch.setenv("GH", _gh(tmp_path)["GH"])  # a gh with no answer
    with pytest.raises(govloop.Unavailable):
        sweep(repo)
    assert path.is_dir() and "u1" in branches(repo)


def test_the_board_holds_open_units(repo, tmp_path, monkeypatch):
    log = Log(tmp_path)
    held, free = tree(repo, "held"), tree(repo, "free")
    git(repo, "branch", "loose")
    head = tip(held)
    prs(tmp_path, monkeypatch, ("held", "MERGED", head), ("free", "MERGED", head))
    log.ok("unit", "set", "H", "--master-issue", "214", "--worktree", str(held), "--branch", "held", "--model", "m")
    first = worktrees.run_sweep(repo, repo, _ALLOW, log.db)
    again = worktrees.run_sweep(repo, repo, _ALLOW, log.db)
    assert first.removed == ["worktree free and branch free"] and held.is_dir() and not free.exists()
    assert first.fresh == [f"branch loose {worktrees.UNMATCHED}"] and again.fresh == []  # told once
    (entry,) = log.entries()
    assert (entry["kind"], entry["severity"], entry["ref"]) == ("finding", "notice", "loose")
    assert entry["summary"] == f"branch loose {worktrees.UNMATCHED}: left alone"


# --- a goal has one PR: a unit's commit is no PR's head (ADR 0015) -------------------------------------------


def goal_flow(repo: Path, tmp_path: Path) -> Path:
    """An origin holding main and the goal branch `goal/214-x` (pushed from here, one earlier unit on it), and a unit worktree
    `unit-a` branched from it with a commit of its own that is not published yet."""
    origin(repo, tmp_path)
    git(repo, "checkout", "-q", "-b", "goal/214-x")
    commit(repo, "earlier")
    git(repo, "push", "-q", "origin", "goal/214-x")
    git(repo, "checkout", "-q", "main")
    git(repo, "branch", "-D", "goal/214-x")  # the door's own copy is not what is judged: the pushed branch is
    unit = repo / ".claude" / "worktrees" / "unit-a"
    git(repo, "worktree", "add", "-q", "-b", "unit-a", str(unit), "origin/goal/214-x")
    commit(unit, "a")
    return unit


def put_on(repo: Path, onto: str, picks: str = "unit-a") -> None:
    """The commits `picks` names go onto `onto` and are pushed, rebased as the door and a rebase merge do: the patch stays, the
    SHA does not (another commit lands first, so the parent differs)."""
    git(repo, "checkout", "-q", "-B", "landing", f"origin/{onto}")
    git(repo, "commit", "-q", "--allow-empty", "-m", "another unit")
    git(repo, "cherry-pick", picks)
    git(repo, "push", "-q", "origin", f"landing:{onto}")
    git(repo, "checkout", "-q", "main")
    git(repo, "branch", "-D", "landing")


def goal_prs(tmp_path: Path, monkeypatch, *states: str) -> None:
    """`gh pr list` answers with the goal's PR in each of `states` (none: the PR is not opened yet)."""
    prs(tmp_path, monkeypatch, *(("goal/214-x", state, "9" * 40) for state in states))


@pytest.mark.parametrize("states", [(), ("OPEN",)], ids=["the PR is not opened yet", "the PR is open"])
def test_a_unit_waits_for_its_goal(repo, tmp_path, monkeypatch, states):
    unit = goal_flow(repo, tmp_path)
    put_on(repo, "goal/214-x")  # its commit is on the goal branch
    goal_prs(tmp_path, monkeypatch, *states)
    report = sweep(repo)
    assert report.removed == [] and report.flagged == [], "waiting on the goal is neither a removal nor a problem"
    assert unit.is_dir() and "unit-a" in branches(repo)


def test_a_goal_branch_waits_for_its_pr(repo, tmp_path, monkeypatch):
    """A goal's branch has no PR until every unit is closed: pushed and not opened is the normal state, not a problem."""
    goal_flow(repo, tmp_path)
    git(repo, "branch", "goal/214-x", "origin/goal/214-x")
    goal_prs(tmp_path, monkeypatch)
    unpublished = why("unit-a", worktrees.UNMATCHED)  # the unit's own commit is on no goal branch yet: it is flagged, the goal's is not
    report = sweep(repo)
    assert report.removed == [] and report.flagged == [unpublished] and "goal/214-x" in branches(repo)
    commit(repo, "unpushed-on-main")  # a branch no PR names is still flagged when it is not the goal's pushed tip
    git(repo, "branch", "elsewhere")
    assert sorted(sweep(repo).flagged) == sorted([unpublished, ("elsewhere", f"branch elsewhere {worktrees.UNMATCHED}")])


@pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
def test_a_unit_goes_when_its_goal_is_over(repo, tmp_path, monkeypatch, state):
    unit = goal_flow(repo, tmp_path)
    put_on(repo, "goal/214-x")
    goal_prs(tmp_path, monkeypatch, state)  # origin/main has not been fetched: the goal branch holds the commit
    report = sweep(repo)
    assert report.removed == ["worktree unit-a and branch unit-a"] and not unit.exists() and "unit-a" not in branches(repo)


def test_a_unit_goes_with_main(repo, tmp_path, monkeypatch):
    unit = goal_flow(repo, tmp_path)
    put_on(repo, "main", "main..unit-a")  # the goal's rebase merge put the goal's commits on main
    git(repo, "update-ref", "-d", "refs/remotes/origin/goal/214-x")  # and the goal branch is gone from here
    goal_prs(tmp_path, monkeypatch)
    assert sweep(repo).removed == ["worktree unit-a and branch unit-a"] and not unit.exists()


def test_the_goal_flow_keeps_the_rest(repo, tmp_path, monkeypatch):
    unit = goal_flow(repo, tmp_path)
    put_on(repo, "goal/214-x")
    dirty = repo / ".claude" / "worktrees" / "dirty"
    git(repo, "worktree", "add", "-q", "-b", "dirty", str(dirty), "unit-a")  # on the landed commit, with work in the tree
    (dirty / "notes.txt").write_text("unfinished\n")
    commit(unit, "more")  # unit-a now holds a commit the goal branch lacks
    stray = tree(repo, "stray")  # off main: no goal branch holds its commit
    commit(stray, "stray-work")
    goal_prs(tmp_path, monkeypatch, "MERGED")
    report = sweep(repo)
    assert sorted(report.flagged) == sorted([why("unit-a", worktrees.UNMATCHED), why("stray", worktrees.UNMATCHED),
                                             why("dirty", worktrees.DIRTY)]) and report.removed == []
    assert unit.is_dir() and stray.is_dir() and dirty.is_dir() and {"unit-a", "stray", "dirty"} <= branches(repo)


def test_a_bare_branch_goes_by_patch(repo, tmp_path, monkeypatch):
    unit = goal_flow(repo, tmp_path)
    put_on(repo, "goal/214-x")
    git(repo, "worktree", "remove", "--force", str(unit))  # the tree is gone, the branch stays
    goal_prs(tmp_path, monkeypatch, "MERGED")
    assert sweep(repo).removed == ["branch unit-a"] and "unit-a" not in branches(repo)


# --- through govlog, as processes ------------------------------------------------------------------------


def _unit(log: Log, name: str, path: Path, *extra: str) -> None:
    log.ok("unit", "set", name, "--master-issue", "214", "--worktree", str(path), "--branch", path.name, "--model", "m", *extra)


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


def test_a_session_start_sweeps_and_says_so(session, tmp_path, monkeypatch):
    landed, other = tree(session, "u1"), tree(session, "u2")
    prs(tmp_path, monkeypatch, ("u1", "MERGED", tip(landed)))
    said = start(session)["hookSpecificOutput"]
    assert said["hookEventName"] == "SessionStart"
    assert "removed worktree u1 and branch u1" in said["additionalContext"]
    assert f"kept, flagged on the board: worktree u2 {worktrees.UNMATCHED}" in said["additionalContext"]
    assert start(session) is None and other.is_dir()  # the flag is on the board already: nothing new to say


def test_a_session_start_holds_back(session, tmp_path, monkeypatch):
    path = tree(session, "u1")
    monkeypatch.setenv("GH", _gh(tmp_path / "elsewhere")["GH"])  # gh is down: nothing is removed
    assert start(session) is None and path.is_dir()
    prs(tmp_path, monkeypatch, ("u1", "MERGED", tip(path)))
    assert start(path) is None and path.is_dir()  # a session inside the tree is never swept from under itself


def test_a_stop_sweeps_quietly_and_rarely(session, tmp_path, monkeypatch):
    path = tree(session, "u1")
    calls = prs(tmp_path, monkeypatch, ("u1", "MERGED", tip(path)))
    stop = {"cwd": str(session), "hook_event_name": "Stop"}
    assert agent_hooks.sweep(stop, _M) is None  # it works, and has nothing to tell a stopping agent
    assert not path.exists()
    assert agent_hooks.sweep(stop, _M) is None
    assert calls.read_text().count("pr list") == 1  # the second stop came inside the window
    start(session)
    assert calls.read_text().count("pr list") == 2  # a session start always sweeps


def test_the_sweep_command_runs(session, tmp_path, monkeypatch):
    path = tree(session, "u1")
    prs(tmp_path, monkeypatch, ("u1", "MERGED", tip(path)))
    assert hook_command("Stop", "sweep").endswith("sweep || exit 1")
    done = spawn(hook_command("SessionStart", "sweep"), {"hook_event_name": "SessionStart"}, project=session, here=True)
    assert done.returncode == 0, done.stderr
    assert "removed worktree u1" in json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"]
    assert not path.exists()


# --- the main audit: every commit on main traces to a landing ------------------------------------------
# A bare origin holds main; a commit pushed there is a merge, and the stub `gh` says which PR made it.

_LANDED = "Refs #214\n\n## Verified\nGate: suite green\nOutcome: findings=0 bounces=0 mutation=killed fixes=- minutes=40\n"
_PENDING = "Refs #214\n\n## Verified\nGate: pending (pr-land.sh runs the suite)\nOutcome: pending (pr-land.sh writes it)\n"


def origin(repo: Path, tmp_path: Path) -> Path:
    bare = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "origin", "main")
    return bare


def merge(repo: Path, name: str) -> str:
    """A commit lands on origin's main, as a rebase merge leaves one: a new commit, never the PR's head."""
    commit(repo, name)
    git(repo, "push", "-q", "origin", "main")
    return tip(repo)


def merged(monkeypatch, tmp_path: Path, *rows: tuple) -> None:
    """`gh pr list` answers with (sha, body, labels) merged PRs: mergeCommit is the commit on main."""
    answer = [{"number": n, "body": body, "labels": [{"name": x} for x in labels], "mergeCommit": {"oid": sha},
               "state": "MERGED", "headRefName": f"pr-{n}", "headRefOid": "0" * 40}
              for n, (sha, body, labels) in enumerate(rows, 100)]
    monkeypatch.setenv("GH", _gh(tmp_path / "ghdir", pr_list=answer)["GH"])


def audit(repo: Path, tmp_path: Path) -> list:
    """One sweep's audit as the hook runs it, the marker kept beside the log; its findings."""
    marker = tmp_path / "state" / "last-main-sweep"
    found_tip, findings = mainaudit.audit(repo, marker)
    marker.parent.mkdir(exist_ok=True)
    marker.write_text(found_tip + "\n")
    return findings


def test_the_first_audit_judges_nothing(repo, tmp_path, monkeypatch):
    origin(repo, tmp_path)
    merged(monkeypatch, tmp_path)
    assert audit(repo, tmp_path) == []
    assert (tmp_path / "state" / "last-main-sweep").read_text().strip() == tip(repo)


def test_rebase_merge_found_by_its_commit(repo, tmp_path, monkeypatch):
    """The PR's head is not on main after a rebase merge: the commit GitHub made is, and it is the PR's mergeCommit."""
    origin(repo, tmp_path)
    audit(repo, tmp_path)
    first, second = merge(repo, "one"), merge(repo, "two")
    merged(monkeypatch, tmp_path, (first, _LANDED, ()), (second, _PR_HELD, ()))  # a landed PR; a held one, merged
    assert audit(repo, tmp_path) == []


def merged_goal(monkeypatch, tmp_path: Path, tip_sha: str, headlines: list, body: str = _LANDED, number: int = 100) -> None:
    """`gh pr list` answers with one merged PR of these commits (a goal's, a commit a unit): `mergeCommit` is the last one on main."""
    answer = [{"number": number, "body": body, "labels": [], "mergeCommit": {"oid": tip_sha}, "state": "MERGED",
               "headRefName": "goal/214-x", "headRefOid": "0" * 40,
               "commits": [{"oid": f"{i:040x}", "messageHeadline": h, "messageBody": f"Unit: u{i}"} for i, h in enumerate(headlines, 1)]}]
    monkeypatch.setenv("GH", _gh(tmp_path / "ghdir", pr_list=answer)["GH"])


def test_a_goal_accounts_for_its_units(repo, tmp_path, monkeypatch):
    """A goal's PR keeps its unit commits (ADR 0015): a rebase merge lands n of them and only the last is its mergeCommit."""
    origin(repo, tmp_path)
    audit(repo, tmp_path)
    merge(repo, "one"), merge(repo, "two")
    last = merge(repo, "three")
    merged_goal(monkeypatch, tmp_path, last, ["one", "two", "three"])
    cites: list = []
    found_tip, findings = mainaudit.audit(repo, tmp_path / "state" / "last-main-sweep", cites)
    assert findings == [] and found_tip == last
    assert [n for n, _ in cites] == [100], "a PR is named once, however many commits it made"


@pytest.mark.parametrize("how", ["a stray before the goal", "a stray inside the goal", "the headlines differ", "a squash"])
def test_only_the_goals_own_commits(repo, tmp_path, monkeypatch, how):
    origin(repo, tmp_path)
    audit(repo, tmp_path)
    stray = merge(repo, "stray") if how == "a stray before the goal" else None
    one = merge(repo, "one")
    inside = merge(repo, "stray2") if how == "a stray inside the goal" else None
    two = merge(repo, "two")
    headlines = ["uno", "two"] if how == "the headlines differ" else ["one", "two", "three"] if how == "a squash" else ["one", "two"]
    merged_goal(monkeypatch, tmp_path, two, headlines)  # a squash: the PR's three commits are not the two before its merge commit
    lost = {"a stray before the goal": [stray], "a stray inside the goal": [inside, one],
            "the headlines differ": [one], "a squash": [one]}[how]
    assert sorted(f[2] for f in audit(repo, tmp_path)) == sorted(sha[:7] for sha in lost)


def test_a_chain_keeps_a_merge_commit(repo, tmp_path, monkeypatch):
    """Two PRs name `one` (a plain landing made it, a later PR's chain borrows its headline): the commit stays the first's."""
    origin(repo, tmp_path)
    audit(repo, tmp_path)
    one, two = merge(repo, "one"), merge(repo, "two")
    plain = {"number": 100, "body": _LANDED, "labels": [], "mergeCommit": {"oid": one}, "state": "MERGED", "headRefName": "a",
             "headRefOid": "0" * 40, "commits": [{"oid": "1" * 40, "messageHeadline": "one"}]}
    borrowing = {"number": 101, "body": _PENDING, "labels": [], "mergeCommit": {"oid": two}, "state": "MERGED", "headRefName": "b",
                 "headRefOid": "0" * 40, "commits": [{"oid": "2" * 40, "messageHeadline": "one"}, {"oid": "3" * 40, "messageHeadline": "two"}]}
    monkeypatch.setenv("GH", _gh(tmp_path / "ghdir", pr_list=[plain, borrowing])["GH"])
    assert [f[2] for f in audit(repo, tmp_path)] == [two[:7]]  # `two` has only a pending PR; `one` is the landed one's


def test_a_merge_commit_breaks_a_chain(repo, tmp_path, monkeypatch):
    """A rebase merge is linear: a true merge among the commits before the goal's last was not made by it."""
    origin(repo, tmp_path)
    audit(repo, tmp_path)
    git(repo, "checkout", "-q", "-b", "side")
    commit(repo, "side-one")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "-m", "one", "side")  # a true merge whose subject is the goal's first headline
    git(repo, "push", "-q", "origin", "main")
    joined = tip(repo)
    two = merge(repo, "two")
    merged_goal(monkeypatch, tmp_path, two, ["one", "two"])
    assert [f[2] for f in audit(repo, tmp_path)] == [joined[:7]]


def test_a_goal_off_this_sweep(repo, tmp_path, monkeypatch):
    origin(repo, tmp_path)
    audit(repo, tmp_path)
    last = merge(repo, "three")
    merged_goal(monkeypatch, tmp_path, last, ["one", "two", "three"])  # the PR's earlier commits are not on main
    assert audit(repo, tmp_path) == []


def test_a_held_pr_merged_by_them_counts(repo, tmp_path, monkeypatch):
    origin(repo, tmp_path)
    audit(repo, tmp_path)
    labelled, bare = merge(repo, "held"), merge(repo, "bare")
    merged(monkeypatch, tmp_path, (labelled, _PENDING, ("needs-maintainer",)), (bare, _PENDING, ()))
    (found,) = audit(repo, tmp_path)  # a label is a hold; a body whose Outcome is still pending is neither
    assert found[0] == "urgent" and found[2] == bare[:7] and bare[:7] in found[1] and "bare" in found[1]


def test_a_commit_no_pr_made_is_urgent(repo, tmp_path, monkeypatch):
    origin(repo, tmp_path)
    audit(repo, tmp_path)
    sneaked, other = merge(repo, "sneaked"), merge(repo, "other")
    merged(monkeypatch, tmp_path, (other, _LANDED, ()), ("f" * 40, _LANDED, ()))  # one PR names a commit not on main
    (found,) = audit(repo, tmp_path)
    assert found[0] == "urgent" and sneaked[:7] in found[1]
    assert audit(repo, tmp_path) == []  # judged once: the marker moved past it


def test_a_long_run_of_strays_is_counted(repo, tmp_path, monkeypatch):
    origin(repo, tmp_path)
    audit(repo, tmp_path)
    strays = [merge(repo, f"stray{i}") for i in range(7)]
    merged(monkeypatch, tmp_path)
    found = audit(repo, tmp_path)
    assert [f[2] for f in found[:5]] == [s[:7] for s in strays[:5]]
    assert len(found) == 6 and "2 more commits" in found[5][1] and strays[4][:7] in found[5][1]


def test_a_gh_that_is_down_keeps_the_marker(repo, tmp_path, monkeypatch):
    origin(repo, tmp_path)
    audit(repo, tmp_path)
    landed = merge(repo, "waiting")
    monkeypatch.setenv("GH", _gh(tmp_path / "none")["GH"])  # no answer
    marker = tmp_path / "state" / "last-main-sweep"
    before = marker.read_text()
    with pytest.raises(govloop.Unavailable):
        mainaudit.audit(repo, marker)
    assert marker.read_text() == before
    merged(monkeypatch, tmp_path, (landed, _LANDED, ()))
    assert audit(repo, tmp_path) == []  # the next sweep reads the same commit


def test_genesis_is_a_root_commit(repo, tmp_path, monkeypatch):
    """History re-rooted: the last swept commit is gone, the root commit is the maintainer's genesis, and the
    PRs after it are judged as ever."""
    origin(repo, tmp_path)
    audit(repo, tmp_path)
    git(repo, "checkout", "-q", "--orphan", "genesis")
    commit(repo, "genesis")
    git(repo, "push", "-q", "--force", "origin", "genesis:main")
    git(repo, "checkout", "-q", "-B", "main", "genesis")
    after = merge(repo, "after-genesis")
    merged(monkeypatch, tmp_path, (after, _LANDED, ()))
    (found,) = audit(repo, tmp_path)
    assert found[0] == "notice" and "history was rewritten" in found[1] and "root commit counts as" in found[1]
    stray = merge(repo, "stray-after")
    merged(monkeypatch, tmp_path, (after, _LANDED, ()))
    (found,) = audit(repo, tmp_path)
    assert found[0] == "urgent" and stray[:7] in found[1]


def test_no_origin_is_no_audit(repo, tmp_path):
    marker = tmp_path / "state" / "last-main-sweep"
    assert mainaudit.audit(repo, marker) == (None, [])
    assert not marker.exists()


def test_the_hook_logs_and_tells_once(session, tmp_path, monkeypatch):
    origin(session, tmp_path)
    merged(monkeypatch, tmp_path)
    assert start(session) is None  # the first sweep records main's tip
    landed, stray = merge(session, "landed"), merge(session, "stray")
    merged(monkeypatch, tmp_path, (landed, _LANDED, ()))
    said = start(session)["hookSpecificOutput"]["additionalContext"]
    assert "Main audit" in said and f"urgent: main commit {stray[:7]} (stray)" in said and landed[:7] not in said
    (entry,) = rows(Log(tmp_path), "SELECT kind, severity, ref, summary FROM entries WHERE kind = 'finding'")
    assert entry[:3] == ("finding", "urgent", stray[:7]) and stray[:7] in entry[3]
    assert start(session) is None  # told once, logged once


def test_the_stop_hook_audits_quietly(session, tmp_path, monkeypatch):
    origin(session, tmp_path)
    merged(monkeypatch, tmp_path)
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "last-main-sweep").write_text(tip(session) + "\n")  # swept at main's tip before the stray
    stray = merge(session, "stray")
    assert agent_hooks.sweep({"cwd": str(session), "hook_event_name": "Stop"}, _M) is None  # nothing to tell a stopping agent
    (entry,) = rows(Log(tmp_path), "SELECT severity, ref FROM entries WHERE kind = 'finding'")
    assert entry == ("urgent", stray[:7])


def test_a_fetch_that_hangs_is_given_up(repo, tmp_path, monkeypatch):
    """No network must not hold a session's start: the audit reads origin/main as it stands."""
    origin(repo, tmp_path)
    audit(repo, tmp_path)
    stray = merge(repo, "stray")
    merged(monkeypatch, tmp_path)
    real = mainaudit._git

    def hangs(repo_dir, *args, timeout=None):
        if args[0] == "fetch":
            assert timeout == mainaudit.FETCH_SECONDS
            raise subprocess.TimeoutExpired(args, timeout)
        return real(repo_dir, *args, timeout=timeout)

    monkeypatch.setattr(mainaudit, "_git", hangs)
    (found,) = audit(repo, tmp_path)
    assert found[0] == "urgent" and stray[:7] in found[1]


# --- the audit's records, its Outcome rule and its limits (RR-A, RR-D, RR-E, RR-M) ------------------------


def merge_as(repo: Path, subject: str) -> str:
    """A commit with exactly this subject lands on origin's main (the file name stays plain)."""
    git(repo, "commit", "-q", "--allow-empty", "-m", subject)
    git(repo, "push", "-q", "origin", "main")
    return tip(repo)


# Every character str.splitlines() splits a line at, beside \n: a subject holding any used to break its record.
_SPLITTERS = "\u2028\u2029\x0b\x0c\x1c\x1d\x1e\x85\r"


def test_splitting_subject_one_record(repo, tmp_path, monkeypatch):
    origin(repo, tmp_path)
    audit(repo, tmp_path)
    subject = "before" + "".join(f"{c}{n}" for n, c in enumerate(_SPLITTERS))  # all nine in one subject
    sneaked = merge_as(repo, subject)
    merged(monkeypatch, tmp_path)
    (found,) = audit(repo, tmp_path)  # one finding, no crash
    assert found[0] == "urgent" and found[2] == sneaked[:7]
    assert "before 0 1 2 3 4 5 6 7 8" in found[1] and not set(_SPLITTERS) & set(found[1])  # each is a space to the agent


def test_garbled_record_is_a_finding(repo, tmp_path, monkeypatch):
    origin(repo, tmp_path)
    audit(repo, tmp_path)
    good = merge(repo, "good")
    merged(monkeypatch, tmp_path, (good, _LANDED, ()))
    real = mainaudit._git

    def garbled(repo_dir, *args, timeout=None):
        done = real(repo_dir, *args, timeout=timeout)
        if args[0] == "log":
            done.stdout = "not-a-sha\x00" + done.stdout
        return done

    monkeypatch.setattr(mainaudit, "_git", garbled)
    (found,) = audit(repo, tmp_path)
    assert found[0] == "urgent" and "1 record(s) it cannot read (not-a-sha)" in found[1] and "not all checked" in found[1]


def test_records_split_on_nul_alone():
    sha, parent = "a" * 40, "b" * 40
    commits, bad = mainaudit.records(f"{sha}\n{parent}\nsplit here\x00{parent}\n\nroot\x00")
    assert commits == [(sha, parent, "split here"), (parent, "", "root")] and bad == []
    commits, bad = mainaudit.records(f"{sha}\n{parent}\n\x00{sha}\nno parents line\x00\x00")
    assert commits == [(sha, parent, "")] and bad == [f"{sha}\nno parents line"]


def test_subject_cleaned_and_cut():
    said = mainaudit.quoted("ok\x1b[31m red‮​\ttab line\x00 " + "x" * 200)
    assert "\x1b" not in said and "‮" not in said and "​" not in said and " " not in said
    assert said.startswith("ok [31m red tab line x") and len(said) == mainaudit.SUBJECT_CHARS and said.endswith("...")
    assert mainaudit.quoted("short subject") == "short subject"


# What the door accepts, as lines of a PR body, and what it does not. The door's own OUTCOME_RE is the judge.
_NEW = "Outcome: findings=0 bounces=1 mutation=killed fixes=- minutes=95"
_OLD = "Outcome: craft=8 judge=7 bounces=1 mutation=killed fixes=- minutes=95"
_LINES = [
    (_NEW, True), (_OLD, True), ("Outcome: findings=2 bounces=0 mutation=survived fixes=231 minutes=0", True),
    ("Outcome: findings=0 bounces=1 mutation=killed fixes=- minutes=95 extra=1", False),  # any key=value was enough once
    ("Outcome: x=y", False), ("Outcome: findings=zero bounces=1 mutation=killed fixes=- minutes=95", False),
    ("Outcome: findings=0 bounces=1 mutation=maybe fixes=- minutes=95", False),
    ("Outcome: pending (the door writes it)", False), (_NEW + " ", False), (" " + _NEW, False),
    ("Outcome: craft=11 judge=7 bounces=1 mutation=killed fixes=- minutes=95", False),
    ("Outcome: findings=0 bounces=1 mutation=killed minutes=95 fixes=-", False),
    # a landing writes the CPU of the groups it ran after the line it was given (scripts/pr_land.py)
    (_NEW + " tooling=12.3 product=41.3", True), (_NEW + " tooling=- product=-", True), (_NEW + " tooling=170.0 product=-", True),
    (_NEW + " tooling=1 product=2.0", False), (_NEW + " product=2.0 tooling=1.0", False), (_NEW + " tooling=1.0", False),
]


@pytest.mark.parametrize(("line", "accepted"), _LINES, ids=[str(i) for i in range(len(_LINES))])
def test_audit_reads_the_doors_outcome(line, accepted):
    door = re.fullmatch(pr_land.BODY_OUTCOME_RE, line) is not None
    legacy = mainaudit.LEGACY_OUTCOME.fullmatch(line) is not None
    assert (door or legacy) is accepted, line  # the table agrees with the door, and the old shape
    assert mainaudit.has_outcome(f"Refs #214\n\n## Verified\n{line}\n") is accepted


def test_crlf_body_is_read():
    assert mainaudit.has_outcome(f"Refs #214\r\n\r\n## Verified\r\n{_NEW}\r\n\r\n## Danger\r\n")
    assert not mainaudit.has_outcome(f"Refs #214\r\n{_NEW} extra=1\r\n")


def test_the_audit_follows_the_doors_rule(tmp_path, monkeypatch):
    door = tmp_path / "land.py"
    door.write_text("BODY_OUTCOME_RE = '^Outcome: v2 [a-z]+$'\n")
    monkeypatch.setattr(mainaudit, "DOOR", door)
    assert mainaudit.has_outcome("Outcome: v2 landed") and not mainaudit.has_outcome(_NEW)
    assert mainaudit.door_outcome().pattern == "^Outcome: v2 [a-z]+$"


def test_unreadable_door_rule_urgent(repo, tmp_path, monkeypatch):
    origin(repo, tmp_path)
    audit(repo, tmp_path)
    landed = merge(repo, "landed")
    merged(monkeypatch, tmp_path, (landed, _LANDED, ()))
    marker = tmp_path / "state" / "last-main-sweep"
    before = marker.read_text()
    with monkeypatch.context() as unreadable:
        unreadable.setattr(mainaudit, "DOOR", tmp_path / "gone.py")
        found_tip, findings = mainaudit.audit(repo, marker)
    assert found_tip is None and marker.read_text() == before  # the next sweep reads the same commit
    ((severity, text, ref),) = findings
    assert severity == "urgent" and "cannot read the landing door's Outcome rule" in text and ref == "pr_land.py"
    assert audit(repo, tmp_path) == []  # the door readable again: the same commit is judged and accounted for


def test_accounted_by_names_what_accounts():
    pr = lambda body, *labels: {"body": body, "labels": [{"name": n} for n in labels]}  # noqa: E731
    assert mainaudit.accounted_by(pr(_LANDED)) == "outcome"
    assert mainaudit.accounted_by(pr(_LANDED, "needs-maintainer")) == "outcome"  # the door's own hold has both
    assert mainaudit.accounted_by(pr(_PENDING, "needs-maintainer")) == "label"
    assert mainaudit.accounted_by(pr(_PENDING)) is None and mainaudit.accounted_by(None) is None


def test_only_the_first_parent_is_judged(repo, tmp_path, monkeypatch):
    """A true merge brings its side branch's commits onto main: the merge is what a PR made, and they are not judged."""
    origin(repo, tmp_path)
    audit(repo, tmp_path)
    git(repo, "checkout", "-q", "-b", "side")
    commit(repo, "side-one")
    commit(repo, "side-two")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "-m", "merge the side", "side")
    git(repo, "push", "-q", "origin", "main")
    joined = tip(repo)
    assert len(git(repo, "rev-list", "--parents", "-n", "1", joined).split()) == 3  # a true merge: two parents
    merged(monkeypatch, tmp_path, (joined, _LANDED, ()))
    assert audit(repo, tmp_path) == []  # the side commits are on no PR, and are not named


def test_stray_after_rewrite_found(repo, tmp_path, monkeypatch):
    """The new root, a stray and a landed PR all arrive in one sweep: the rewrite is a notice and the stray urgent."""
    origin(repo, tmp_path)
    audit(repo, tmp_path)
    git(repo, "checkout", "-q", "--orphan", "genesis")
    commit(repo, "genesis")
    git(repo, "push", "-q", "--force", "origin", "genesis:main")
    git(repo, "checkout", "-q", "-B", "main", "genesis")
    stray, after = merge(repo, "stray-between"), merge(repo, "after-genesis")
    merged(monkeypatch, tmp_path, (after, _LANDED, ()))
    found = audit(repo, tmp_path)
    assert [f[0] for f in found] == ["notice", "urgent"] and "history was rewritten" in found[0][1]
    assert found[1][2] == stray[:7] and "stray-between" in found[1][1]


# --- the hook around the audit (RR-B, RR-C, RR-M) --------------------------------------------------------


def test_log_behind_keeps_marker(session, tmp_path, monkeypatch):
    """A log at schema 5 cannot take the finding: the marker stays so the next sweep finds it again, the agent is not
    told it was logged, and once any govlog command moves the file forward it is logged and told exactly once."""
    log = Log(tmp_path)
    _make_v5(log)
    origin(session, tmp_path)
    merged(monkeypatch, tmp_path)
    assert start(session) is None  # the first sweep records main's tip
    marker = tmp_path / "state" / "last-main-sweep"
    swept = marker.read_text()
    stray = merge(session, "stray")
    said = start(session)["hookSpecificOutput"]["additionalContext"]
    assert f"urgent: main commit {stray[:7]} (stray)" in said
    assert "none of this is logged" in said and "any govlog.py command moves the log forward" in said
    assert "; logged on the board)" not in said  # the heading no longer claims it
    assert marker.read_text() == swept  # not moved: the finding is still owed
    assert rows(log, "PRAGMA user_version") == [(5,)]  # a hook never migrates
    assert f"main commit {stray[:7]}" in start(session)["hookSpecificOutput"]["additionalContext"]  # told again, not lost
    log.ok("list")  # a govlog command migrates the file
    said = start(session)["hookSpecificOutput"]["additionalContext"]
    assert f"urgent: main commit {stray[:7]} (stray)" in said and "none of this is logged" not in said
    assert marker.read_text().strip() == tip(session)
    (entry,) = rows(log, "SELECT severity, ref FROM entries WHERE kind = 'finding' AND ref = '%s'" % stray[:7])
    assert entry == ("urgent", stray[:7])
    assert start(session) is None  # told once, logged once


def test_logged_finding_told_once(session, tmp_path, monkeypatch):
    """A sweep that logged a finding and died before it moved the marker: the next sweep finds it, finds it logged,
    tells nothing, and moves the marker."""
    origin(session, tmp_path)
    merged(monkeypatch, tmp_path)
    assert start(session) is None
    marker = tmp_path / "state" / "last-main-sweep"
    stray = merge(session, "stray")
    _, findings = mainaudit.audit(session, marker)
    with agent_hooks.govlog.transaction(tmp_path / "state" / "log.sqlite") as conn:
        for severity, text, ref in findings:
            assert agent_hooks.govlog.log_line(conn, "loom", "finding", severity, text, ref)
    assert start(session) is None
    assert marker.read_text().strip() == tip(session)
    assert len(rows(Log(tmp_path), "SELECT id FROM entries WHERE kind = 'finding'")) == 1 and stray


def test_a_down_gh_keeps_the_sweeps_report(session, tmp_path, monkeypatch):
    """The audit needs gh and the worktree sweep already ran: what it removed is still told."""
    path = tree(session, "u1")
    prs(tmp_path, monkeypatch, ("u1", "MERGED", tip(path)))

    def down(main, marker, cites=None):
        raise govloop.Unavailable("gh is down")

    monkeypatch.setattr(mainaudit, "audit", down)
    said = start(session)["hookSpecificOutput"]["additionalContext"]
    assert "removed worktree u1 and branch u1" in said and "Main audit" not in said
    assert not path.exists()

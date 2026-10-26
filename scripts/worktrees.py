#!/usr/bin/env python3
"""Worktree and branch lifecycle: remove what is finished, keep and tell the rest (goal-loop.md, Worktrees and branches).

`sweep` (the SessionStart and Stop hooks, through agent_hooks.py) removes every worktree under .claude/worktrees and every local unit
branch (`<lane>/<N>-<slug>`, or one a unit row names; any other is not Loom's) that no open unit row holds and whose tree is clean,
when git proves its work is kept: a unit's branch is kept once a goal commit on local main or on origin's main names it in a `Unit:`
line (the landing writes one per unit; ADR 0015 rule 1), or when it holds no commit of its own beyond where it forked. A goal branch `goal/<N>-<slug>` is removed only once origin's main holds goal
N's commit (pushed): while only local main holds it, a demo fix may still need it. Nothing is fetched and no pull request is read:
the sweep judges only the refs this checkout already holds. Dirty and unlanded work is kept and told to the session, never deleted,
logged or flagged to the maintainer: the sweep only reads the governor log. Main and a worktree elsewhere are never touched, and a
goal branch only by `sweep --goal N`, which judges goal N's own: its units' rows, its `<lane>/N-*` branches and its goal branch. A log
that cannot be read removes nothing, and the note says so; git or the OS refusing a removal keeps the work and prints the one command
that removes it. Python 3.11+: the allowlist of paths a clean tree may hold is kinds.toml's [tree] (ADR 0014).

`finish --goal N`: a finished goal's one cleanup (goal N's sweep, prunes, `review_scratch`). Every sweep also removes the doors'
throwaway directories a killed run left in TMPDIR (`scratch_sweep`): those named like a door's and older than six hours.
"""

from __future__ import annotations

import argparse
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import govlog  # noqa: E402
import govloop  # noqa: E402
import govreport  # noqa: E402
import kinds  # noqa: E402

BASE = "main"  # the branch every goal lands on: never removed
LANDED = f"refs/heads/{BASE}"  # local main: where a landing moves a goal's commit
PUSHED = f"refs/remotes/origin/{BASE}"  # origin's main as this checkout holds it: moved by the maintainer's push, never fetched here
UNIT_BRANCH = re.compile(r"[^/]+/([0-9]+)-")  # `<lane>/<N>-<slug>`: a unit's branch, N its goal's issue
GOAL_BRANCH = re.compile(r"goal/([0-9]+)-")  # a goal's local branch, N its issue
UNITS = Path(".claude") / "worktrees"  # under the main checkout: where a unit's worktree lives, the only ones a sweep reads
DIRTY = "has uncommitted or untracked files"
UNLANDED = "is named by no goal commit on local main or origin's main yet: its work is not landed"
GOAL_UNPUSHED = "is a goal branch whose goal origin's main does not hold yet: a demo fix may still need it"
DETACHED = "is on a detached HEAD"
SCRATCH_NAME = re.compile(r"(?:unit|land)\.[A-Za-z0-9_]{8}")  # door.py `Scratch`'s prefix, then tempfile.mkdtemp's eight-character suffix
SCRATCH_SECONDS = 6 * 3600  # a scratch directory younger than this may belong to a live run: a landing's suite may run close to an hour
GOAL_HOLDS = "holds work the pushed goal commit lacks"


@dataclass
class Report:
    removed: list = field(default_factory=list)  # what was deleted, one phrase each
    kept: list = field(default_factory=list)  # what stays, and why: told to the session, never logged
    refused: list = field(default_factory=list)  # (path or None, branch or None, why): finished, but git or the OS would not remove it
    note: str = ""  # why the sweep could not judge: the governor log did not answer


def _git(repo: Path, *args: str, timeout: float | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=timeout)


def _said(text: object) -> str:
    return " ".join(str(text).split())[:100]


def _inside(inner: Path, outer: Path) -> bool:
    inner, outer = inner.resolve(), outer.resolve()
    return inner == outer or outer in inner.parents


def landed_units(repo: Path) -> set:
    """Every unit a goal commit on local main or on origin's main names in its `Unit:` lines: the branches whose work a landing kept
    (ADR 0015 rule 1). Read from the refs as they are; a ref this checkout does not hold names nothing."""
    named: set = set()
    for ref in (LANDED, PUSHED):
        for _sha, _goal, message in govreport.goal_commits(repo, ref):
            named |= {line[len("Unit: "):].strip() for line in message.splitlines() if line.startswith("Unit: ")}
    return named


def goal_pushed(repo: Path, goal: str) -> bool:
    """Does origin's main hold goal N's commit (its header and `Goal:` trailer)? Only then is its goal branch finished."""
    return govreport.goal_commit(repo, PUSHED, goal) is not None


def goal_units(repo: Path, goal: str) -> set:
    """The units goal N's own commit names in its `Unit:` lines, on local main or on origin's main (the landing writes one per unit;
    ADR 0015 rule 1): their branches and worktrees go with the goal, whether or not a unit row still names them."""
    named: set = set()
    for ref in (LANDED, PUSHED):
        for _sha, number, message in govreport.goal_commits(repo, ref):
            if number == str(int(goal)):
                named |= {line[len("Unit: "):].strip() for line in message.splitlines() if line.startswith("Unit: ")}
    return named


def own_commits_none(repo: Path, name: str) -> bool:
    """Does a unit branch hold no commit of its own: none beyond the point it forked from its goal branch (local main when the goal
    branch is gone)? Such a branch holds no work, so git keeps nothing by it and nothing is lost by removing it."""
    if not (unit := UNIT_BRANCH.match(name)):
        return False
    goals = _git(repo, "for-each-ref", "--format=%(refname)", f"refs/heads/goal/{unit[1]}-*").stdout.split()
    fork = _git(repo, "merge-base", name, goals[0] if len(goals) == 1 else BASE).stdout.strip()
    return bool(fork) and _git(repo, "rev-list", "--count", f"{fork}..{name}").stdout.strip() == "0"


def verdict(repo: Path, name: str, units: set) -> tuple:
    """(action, why) for a branch: `remove` when git keeps its work (a goal branch whose goal origin's main holds with the same tree, a unit a goal
    commit names, or a unit branch with no commits of its own), else `keep` and why."""
    if goal := GOAL_BRANCH.match(name):
        if not goal_pushed(repo, str(int(goal[1]))):
            return ("keep", GOAL_UNPUSHED)
        pushed = govreport.goal_commit(repo, PUSHED, str(int(goal[1])))[0]
        trees = _git(repo, "rev-parse", f"refs/heads/{name}^{{tree}}", f"{pushed}^{{tree}}").stdout.split()
        return ("remove", "") if len(trees) == 2 and trees[0] == trees[1] else ("keep", GOAL_HOLDS)
    return ("remove", "") if name in units or own_commits_none(repo, name) else ("keep", UNLANDED)


def untidy(path: Path, allow) -> bool:
    """Tracked changes, or untracked paths outside [tree] allow: work a removal would lose."""
    return bool(_git(path, "status", "--porcelain", "--untracked-files=no").stdout.strip()
                or kinds.untracked(path, allow))


def worktrees(repo: Path) -> list:
    """[(path, branch or None, HEAD)] for every worktree, the main checkout first."""
    out = []
    for block in _git(repo, "worktree", "list", "--porcelain").stdout.strip().split("\n\n"):
        fields = dict(line.partition(" ")[::2] for line in block.splitlines())
        branch = fields.get("branch", "").removeprefix("refs/heads/") or None
        out.append((Path(fields["worktree"]), branch, fields.get("HEAD", "")))
    return out


def _remove(repo: Path, path: Path | None, branch: str | None, report: Report, force: bool = False) -> None:
    """Remove the worktree (never forced unless `force`, for a scratch tree no one keeps, so git re-checks it is clean), then the branch
    (-D: a squash leaves it unmerged by git's own reckoning, and `verdict` proved its work kept). Git or the OS refusing (a locked tree;
    the sandbox forbids deletes under .git and .claude/worktrees) keeps the work: told, and in `refused` for the maintainer's one command."""
    remove = ["worktree", "remove", *(["--force"] if force else []), str(path)] if path else []
    steps = ([("worktree", path.name, remove)] if path else []) + (
        [("branch", branch, ["branch", "-D", branch])] if branch else [])
    for noun, name, argv in steps:
        done = _git(repo, *argv)
        if done.returncode:
            why = f"{noun} {name} could not be removed: {_said(done.stderr) or 'git ' + argv[0] + ' failed'}"
            report.refused.append((path if noun == "worktree" else None, branch, why))
            return
    report.removed.append(" and ".join(f"{noun} {name}" for noun, name, _ in steps))


def sweep(repo: Path, here: Path, open_rows: set, allow, goal: str | None = None, owned: set = frozenset(),
          rowed: set = frozenset()) -> Report:
    """Remove every clean worktree and branch whose work git keeps, and keep and tell the rest. `open_rows` are the branches and
    resolved paths open units hold, `here` the session's own directory. A branch with no worktree is judged only when it is a unit's
    (`<lane>/<N>-<slug>` or in `rowed`, the branches any unit row names): Loom is a tenant, so any other is left alone, untold. With a
    `goal`, only the branches in `owned` (the paths and branches of its rows) or named `<lane>/<goal>-*` or `goal/<goal>-*` are judged;
    else a goal branch is never."""
    report = Report()
    units = landed_units(repo)

    def theirs(name: str | None, path: str = "", bare: bool = False) -> bool:
        if goal is None:
            return not (name or "").startswith("goal/") and (not bare or name in rowed or UNIT_BRANCH.match(name or "") is not None)
        return name in owned or path in owned or re.match(rf"[^/]+/{goal}-", name or "") is not None

    (_, main_branch, _), *linked = worktrees(repo)
    held = {main_branch, BASE} | {b for _, b, _ in linked}
    root = (repo / UNITS).resolve()
    for path, branch, _tip in linked:
        if not _inside(path, root) or not theirs(branch, str(path.resolve())):
            continue  # Loom is a tenant: a linked worktree elsewhere (a reviewer's scratch) is no unit's, so not removed or told
        if not path.is_dir() or branch in open_rows or str(path.resolve()) in open_rows or _inside(here, path):
            continue  # a tree whose directory is gone is `git worktree prune`'s, not ours
        action, why = verdict(repo, branch, units) if branch else ("keep", DETACHED)
        if action == "remove" and untidy(path, allow):
            action, why = "keep", DIRTY
        if action == "keep":
            report.kept.append(f"worktree {path.name} {why}")
        elif action == "remove":
            _remove(repo, path, branch, report)
    for line in _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").stdout.splitlines():
        name = line.strip()
        if name in held or name in open_rows or not theirs(name, bare=True):
            continue
        action, why = verdict(repo, name, units)
        if action == "keep":
            report.kept.append(f"branch {name} {why}")
        elif action == "remove":
            _remove(repo, None, name, report)
    return report


def scratch_sweep(repo: Path, tmp: Path, report: Report, now: float | None = None) -> None:
    """Remove the doors' throwaway directories a killed run left in `tmp` (TMPDIR): a directory whose name starts with one of
    SCRATCH_NAME and whose own mtime is over SCRATCH_SECONDS old, owned by this user. A worktree registered inside one goes first, forced (it is scratch
    that no one keeps; git's clean check would refuse a tree a killed run left dirty), and a refusal keeps the directory. Any other name,
    a symlink and a younger directory (maybe a live run) are none of this sweep's."""
    if not tmp.is_dir():
        return
    now = time.time() if now is None else now
    linked = [path for path, _branch, _tip in worktrees(repo)]
    for entry in sorted(tmp.iterdir()):
        if entry.is_symlink() or not entry.is_dir() or not SCRATCH_NAME.fullmatch(entry.name):
            continue
        stat = entry.stat()
        if stat.st_uid != os.getuid() or now - stat.st_mtime < SCRATCH_SECONDS:
            continue
        refused = len(report.refused)
        for path in [p for p in linked if _inside(p, entry)]:
            _remove(repo, path, None, report, force=True)
        if len(report.refused) > refused:
            continue  # a tree git would not remove keeps its directory, and the report names it
        try:
            shutil.rmtree(entry)
        except OSError as exc:
            report.refused.append((entry, None, f"scratch {entry.name} could not be removed: {_said(exc)}"))
        else:
            report.removed.append(f"scratch {entry.name}")


def unit_rows(db: Path) -> list:
    """Every unit row, read-only (the sweep writes nothing to the log, and makes none). [] when there is no log. Raises
    sqlite3.Error when it cannot be read: locked, or at another schema than this govlog writes (a hook never migrates)."""
    if not db.is_file():
        return []
    with closing(sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=2)) as conn:
        conn.row_factory = sqlite3.Row
        if (version := conn.execute("PRAGMA user_version").fetchone()[0]) != govlog.SCHEMA_VERSION:
            raise sqlite3.DatabaseError(f"it is schema {version}, this govlog writes {govlog.SCHEMA_VERSION}")
        return conn.execute("SELECT * FROM units").fetchall()


def run_sweep(repo: Path, here: Path, allow, db: Path, goal: str | None = None, tmp: str | None = None) -> Report:
    """`sweep` held to the board: the branches and worktrees of open units are untouchable, and a goal's own are its rows' and the units
    its goal commit names. A log that cannot be read removes no branch or worktree. Then the stale scratch under `tmp` (TMPDIR)."""
    try:
        rows = unit_rows(db)
    except sqlite3.Error as exc:
        report = Report(note=f"the governor log could not be read ({_said(exc)}), so no worktree or branch was removed")
    else:
        named = lambda wanted: {r["branch"] for r in wanted} | {str(govloop.worktree_path(r, repo).resolve()) for r in wanted}  # noqa: E731
        owned = (named([r for r in rows if govloop.issue_number(r["master_issue"]) == goal]) | goal_units(repo, goal)) if goal else set()
        report = sweep(repo, here, named([r for r in rows if r["status"] not in govloop.CLOSED]), allow, goal, owned,
                       {r["branch"] for r in rows})
    scratch_sweep(repo, Path(tmp or os.environ.get("TMPDIR") or "/tmp"), report)
    return report


def review_scratch(repo: Path, goal: str, report: Report) -> None:
    """The dev loop's reviewer scratch for goal N: the directory `review-N` and its archive `review-N.tar` under .claude/worktrees
    (src/loom_devloop/reviewer.py). A killed review leaves them; a goal's finish removes exactly those two, and says so."""
    for name in (f"review-{goal}", f"review-{goal}.tar"):
        path = repo / UNITS / name
        if not (path.is_symlink() or path.exists()):
            continue
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
        except OSError as exc:
            report.refused.append((path, None, f"scratch {name} could not be removed: {_said(exc)}"))
        else:
            report.removed.append(f"scratch {name}")


def run_finish(repo: Path, here: Path, allow, db: Path, goal: str, tmp: str | None = None) -> Report:
    """A finished goal's one cleanup (`worktrees.py finish`, the land door's --finish, a goal's end): prune the registrations whose
    directories are gone first (a registered tree still holds its branch), then `run_sweep` for goal N, then the reviewer scratch of
    goal N, then prune again for what it removed. Nothing here asks whether the goal is pushed: each removal is judged on its own."""
    _git(repo, "worktree", "prune")
    report = run_sweep(repo, here, allow, db, goal, tmp)
    review_scratch(repo, str(int(goal)), report)
    _git(repo, "worktree", "prune")
    return report


def discard(repo: Path, refused: list) -> str:
    """The one command that removes exactly what git or the OS refused to: finished work, so never forced. A scratch directory with no
    worktree of its own is removed as a directory."""
    quoted = lambda value: shlex.quote(str(value))  # noqa: E731
    steps = []
    for path, *_ in refused:
        if not path:
            continue
        if path.is_dir() and not (path / ".git").is_file():
            steps.append(f"rm -rf {quoted(path)}")
        else:
            steps.append(f"git -C {quoted(repo)} worktree remove {quoted(path)}")
    if branches := [b for _, b, _ in refused if b]:
        steps.append(f"git -C {quoted(repo)} branch -D {' '.join(map(quoted, branches))}")
    return " && ".join(steps)


def render(report: Report, repo: Path) -> list:
    """What a sweep or a finish says, one line each: removed, kept (and why), refused, the note, then the one command for the refused."""
    lines = [*(f"removed {r}" for r in report.removed), *(f"kept {k}" for k in report.kept),
             *(f"refused {why}" for *_, why in report.refused), *(f"note: {n}" for n in [report.note] if n)]
    if report.refused:
        lines.append("$ " + discard(repo, report.refused))
    return lines


def main(argv: list) -> int:
    parser = argparse.ArgumentParser(prog="worktrees.py", description=__doc__.splitlines()[0])
    parser.add_argument("--repo", type=Path, default=govloop.main_checkout(Path(__file__).resolve().parent),
                        help="the main checkout (default: this script's)")
    sub = parser.add_subparsers(dest="mode", required=True)
    sweeper = sub.add_parser("sweep", help="remove every finished worktree and branch no open unit holds")
    finisher = sub.add_parser("finish", help="a goal finished: remove everything goal N left, then prune the registrations")
    for judge in (sweeper, finisher):
        judge.add_argument("--here", type=Path, default=Path.cwd(), help="the session's own directory: never removed")
        judge.add_argument("--db", help="the govlog file (default: $GOVLOG_DB, else the usual one)")
    sweeper.add_argument("--goal", type=govloop.issue_number, help="a goal's end: judge only goal N's own units, branches and goal branch")
    finisher.add_argument("--goal", type=govloop.issue_number, required=True, help="the finished goal's issue number")
    args = parser.parse_args(argv)
    allow, db = kinds.load_manifest(kinds.default_manifest_path()).allow, govlog.db_file(args.db)
    if args.mode == "finish":
        report = run_finish(args.repo, args.here, allow, db, args.goal)
    else:
        report = run_sweep(args.repo, args.here, allow, db, args.goal)
    for line in render(report, args.repo):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

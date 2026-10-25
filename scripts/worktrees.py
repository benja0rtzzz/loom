#!/usr/bin/env python3
"""Worktree and branch lifecycle: remove what is finished, keep and tell the rest (goal-loop.md, Worktrees and branches).

`sweep` (the SessionStart and Stop hooks, through agent_hooks.py) removes every worktree under .claude/worktrees and every local unit
branch (`<lane>/<N>-<slug>`, or one a unit row names; any other is not Loom's) that no open unit row holds, whose tree is clean and
whose work origin keeps: each commit it holds beyond origin/main, a merge included, has its patch on origin/main or a goal branch
there (`git cherry`), or its branch is the `Unit:` trailer of a commit on its own goal's branch and every other commit it holds
carries that trailer too (an amended unit; a squash-merged goal), or it is the head of a merged or closed PR. Dirty and unpublished
work is kept and told to the session, never deleted, logged or flagged to the maintainer: the sweep only reads the governor log.
Main, the goal branches and a worktree elsewhere are never touched. `sweep --goal N` (a goal's end, through govrun.py) judges only
goal N's own: its units' rows and `<lane>/N-*` branches, and its local goal branch. Origin, gh or the log not answering removes
nothing that needs them, and the note says so; git or the OS refusing a removal keeps the work and prints the one command that removes it.
Python 3.11+: the allowlist of paths a clean tree may hold is kinds.toml's [tree] (ADR 0014).
"""

from __future__ import annotations

import argparse
import re
import shlex
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import govlog  # noqa: E402
import govloop  # noqa: E402
import kinds  # noqa: E402

BASE = "main"  # the branch every goal lands on: never removed
MAIN = f"refs/remotes/origin/{BASE}"
UNIT_BRANCH = re.compile(r"[^/]+/([0-9]+)-")  # `<lane>/<N>-<slug>`: a unit's branch, N its goal's issue
GOALS = "refs/remotes/origin/goal/"  # a goal's branch on origin: where a unit's commit waits for its goal
UNITS = Path(".claude") / "worktrees"  # under the main checkout: where a unit's worktree lives, the only ones a sweep reads
FETCH_SECONDS = 30  # a fetch that hangs (no network) must not hold a session's start
DIRTY = "has uncommitted or untracked files"
UNPUBLISHED = "holds work origin does not keep (a commit on neither its main nor a goal branch)"
DETACHED = "is on a detached HEAD"


class Pr(NamedTuple):
    state: str
    head: str


@dataclass
class Report:
    removed: list = field(default_factory=list)  # what was deleted, one phrase each
    kept: list = field(default_factory=list)  # what stays, and why: told to the session, never logged
    refused: list = field(default_factory=list)  # (path or None, branch or None, why): finished, but git or the OS would not remove it
    note: str = ""  # why the sweep could not judge: origin, gh or the log gave no answer


def _git(repo: Path, *args: str, timeout: float | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=timeout)


def _said(text: object) -> str:
    return " ".join(str(text).split())[:100]


def _inside(inner: Path, outer: Path) -> bool:
    inner, outer = inner.resolve(), outer.resolve()
    return inner == outer or outer in inner.parents


def fetch(repo: Path) -> str:
    """Refresh origin's main and goal branches here (remote-tracking refs only; a goal branch gone from origin is pruned, so a stale
    ref proves nothing). Why it could not, else ''."""
    try:
        done = _git(repo, "fetch", "-q", "--prune", "origin", f"+refs/heads/{BASE}:{MAIN}", f"+refs/heads/goal/*:{GOALS}*",
                    timeout=FETCH_SECONDS)
    except subprocess.TimeoutExpired:
        return f"no answer in {FETCH_SECONDS} s"
    return _said(done.stderr.strip().split("\n")[0]) or f"git fetch exited {done.returncode}" if done.returncode else ""


def pr_index(repo: Path) -> dict:
    """Every PR by head branch, from one gh call. Raises govloop.Unavailable (gh failed, or its answer is no list of PRs)."""
    index: dict = {}
    for pr in govloop.gh_json(["pr", "list", "--state", "all", "--limit", "500", "--json", "state,headRefName,headRefOid"], repo):
        index.setdefault(pr.get("headRefName"), []).append(Pr(pr.get("state"), pr.get("headRefOid")))
    return index


def kept(repo: Path, tip: str, name: str, goals: list) -> bool:
    """Does origin keep the work of branch `name` at `tip`? Each commit it holds has its patch on origin's main or a goal branch
    there (`git cherry` marks `+` one a ref lacks; it skips a merge, so one counts as lacking unless a ref holds it), or the branch
    is named in a `Unit:` line of a commit on its own goal's branch (`<lane>/<N>-<slug>` is goal N's) and every commit that no ref
    holds carries a `Unit:` line naming a unit that branch names, as the door writes one on each commit it makes: an amended unit's
    commits match no patch there, nor a unit cut from another's tip once the goal is one commit that names every unit (ADR 0015 rule 1)."""
    lacking = None
    for ref in (MAIN, *goals):
        patches, merges = _git(repo, "cherry", ref, tip), _git(repo, "rev-list", "--merges", f"{ref}..{tip}")
        if patches.returncode == 0 and merges.returncode == 0:
            missing = {line[2:] for line in patches.stdout.splitlines() if line.startswith("+ ")} | set(merges.stdout.split())
            lacking = missing if lacking is None else lacking & missing
    if lacking is not None and not lacking:
        return True
    own = UNIT_BRANCH.match(name)
    if lacking is None or not own:
        return False
    named = {unit for ref in goals if ref.startswith(f"{GOALS}{own[1]}-")
             for unit in _git(repo, "log", "--format=%(trailers:key=Unit,valueonly)", f"{MAIN}..{ref}").stdout.split()}
    door_made = _git(repo, "log", "--no-walk", "--no-merges", "--format=%H %(trailers:key=Unit,valueonly,separator=%x20)", *lacking)
    return name in named and lacking <= {line.split()[0] for line in door_made.stdout.splitlines() if named.intersection(line.split()[1:])}


def verdict(repo: Path, tip: str, name: str, prs: dict, goals: list) -> tuple:
    """(action, why): `skip` a branch with an open PR, `remove` one origin keeps the work of (a merged or closed PR's head is
    exactly this tip, or `kept`), else `keep` and why."""
    made = prs.get(name, [])
    if any(p.state == "OPEN" for p in made):
        return "skip", ""
    return ("remove", "") if any(p.head == tip for p in made) or kept(repo, tip, name, goals) else ("keep", UNPUBLISHED)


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


def _remove(repo: Path, path: Path | None, branch: str | None, report: Report) -> None:
    """Remove the worktree (never forced, so git re-checks it is clean), then the branch (-D: a squash or rebase merge leaves it
    unmerged by git's own reckoning, and `verdict` proved its work kept). Git or the OS refusing (a locked tree; the sandbox forbids
    deletes under .git and .claude/worktrees) keeps the work: told, and in `refused` for the maintainer's one command."""
    steps = ([("worktree", path.name, ["worktree", "remove", str(path)])] if path else []) + (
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
    """Remove every clean worktree and branch whose work origin keeps, and keep and tell the rest. `open_rows` are the branches and
    resolved paths open units hold, `here` the session's own directory. A branch with no worktree is judged only when it is a unit's
    (`<lane>/<N>-<slug>` or in `rowed`, the branches any unit row names): Loom is a tenant, so any other is left alone, untold. With a
    `goal`, only the branches in `owned` (the paths and branches of its rows) or named `<lane>/<goal>-*` are judged, its goal branch
    (a local one) among them; else a goal branch is never."""
    report = Report()
    if why := fetch(repo):
        report.note = f"origin gave no answer ({why}), so no worktree or branch was removed"
        return report
    try:
        prs = pr_index(repo)
    except govloop.Unavailable as exc:
        prs, report.note = {}, f"gh gave no answer ({_said(exc)}), so a branch known only by its pull request was kept"
    goals = _git(repo, "for-each-ref", "--format=%(refname)", GOALS).stdout.split()

    def theirs(name: str | None, path: str = "", bare: bool = False) -> bool:
        if goal is None:
            return not (name or "").startswith("goal/") and (not bare or name in rowed or UNIT_BRANCH.match(name or "") is not None)
        return name in owned or path in owned or re.match(rf"[^/]+/{goal}-", name or "") is not None

    (_, main_branch, _), *linked = worktrees(repo)
    held = {main_branch, BASE} | {b for _, b, _ in linked}
    root = (repo / UNITS).resolve()
    for path, branch, tip in linked:
        if not _inside(path, root) or not theirs(branch, str(path.resolve())):
            continue  # Loom is a tenant: a linked worktree elsewhere (a reviewer's scratch) is no unit's, so not removed or told
        if not path.is_dir() or branch in open_rows or str(path.resolve()) in open_rows or _inside(here, path):
            continue  # a tree whose directory is gone is `git worktree prune`'s, not ours
        action, why = verdict(repo, tip, branch, prs, goals) if branch else ("keep", DETACHED)
        if action == "remove" and untidy(path, allow):
            action, why = "keep", DIRTY
        if action == "keep":
            report.kept.append(f"worktree {path.name} {why}")
        elif action == "remove":
            _remove(repo, path, branch, report)
    for line in _git(repo, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads").stdout.splitlines():
        name, tip = line.split(" ")
        if name in held or name in open_rows or not theirs(name, bare=True):
            continue
        action, why = verdict(repo, tip, name, prs, goals)
        if action == "keep":
            report.kept.append(f"branch {name} {why}")
        elif action == "remove":
            _remove(repo, None, name, report)
    return report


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


def run_sweep(repo: Path, here: Path, allow, db: Path, goal: str | None = None) -> Report:
    """`sweep` held to the board: the branches and worktrees of open units are untouchable, and a goal's own are its rows'. A log
    that cannot be read removes nothing."""
    try:
        rows = unit_rows(db)
    except sqlite3.Error as exc:
        return Report(note=f"the governor log could not be read ({_said(exc)}), so no worktree or branch was removed")
    named = lambda wanted: {r["branch"] for r in wanted} | {str(govloop.worktree_path(r, repo).resolve()) for r in wanted}  # noqa: E731
    owned = named([r for r in rows if govloop.issue_number(r["master_issue"]) == goal]) if goal else set()
    return sweep(repo, here, named([r for r in rows if r["status"] not in govloop.CLOSED]), allow, goal, owned, {r["branch"] for r in rows})


def discard(repo: Path, refused: list) -> str:
    """The one command that removes exactly what git or the OS refused to: finished work, so never forced."""
    steps = [f"git -C {shlex.quote(str(repo))} worktree remove {shlex.quote(str(path))}" for path, *_ in refused if path]
    if branches := [b for _, b, _ in refused if b]:
        steps.append(f"git -C {shlex.quote(str(repo))} branch -D {' '.join(map(shlex.quote, branches))}")
    return " && ".join(steps)


def main(argv: list) -> int:
    parser = argparse.ArgumentParser(prog="worktrees.py", description=__doc__.splitlines()[0])
    parser.add_argument("--repo", type=Path, default=govloop.main_checkout(Path(__file__).resolve().parent),
                        help="the main checkout (default: this script's)")
    sub = parser.add_subparsers(dest="mode", required=True)
    sweeper = sub.add_parser("sweep", help="remove every finished worktree and branch no open unit holds")
    sweeper.add_argument("--here", type=Path, default=Path.cwd(), help="the session's own directory: never removed")
    sweeper.add_argument("--db", help="the govlog file (default: $GOVLOG_DB, else the usual one)")
    sweeper.add_argument("--goal", type=govloop.issue_number, help="a goal's end: judge only goal N's own units, branches and goal branch")
    args = parser.parse_args(argv)
    report = run_sweep(args.repo, args.here, kinds.load_manifest(kinds.default_manifest_path()).allow, govlog.db_file(args.db), args.goal)
    for line in (*(f"removed {r}" for r in report.removed), *(f"kept {k}" for k in report.kept),
                 *(f"refused {why}" for *_, why in report.refused), *(f"note: {n}" for n in [report.note] if n)):
        print(line)
    if report.refused:
        print("$ " + discard(args.repo, report.refused))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

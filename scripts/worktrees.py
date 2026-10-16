#!/usr/bin/env python3
"""Worktree and branch lifecycle: remove what landed, flag what did not (goal-loop.md).

`sweep` (the SessionStart and Stop hooks, through agent_hooks.py) removes every worktree and branch no open unit holds
whose work is kept elsewhere. A clean worktree whose tip is the head of a merged or closed PR goes (a rebase merge keeps that
head at refs/pull/N/head). A unit's branch is no PR's head, since a goal has one PR (ADR 0015): it goes when every commit it
holds has its patch (`git cherry`) on main or on the branch of a goal whose PR is over, and waits while that PR is open or
not yet opened. Dirty, unpushed and unmatched work is flagged on the govlog board for the maintainer, never deleted.
Python 3.11+: the allowlist of paths a clean tree may hold is kinds.toml's [tree] (ADR 0014).
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import govlog  # noqa: E402
import govloop  # noqa: E402
import kinds  # noqa: E402

BASE = "main"  # the branch every PR lands on (pr-land.sh): never removed
UNITS = Path(".claude") / "worktrees"  # under the main checkout: where a unit's worktree lives, the only ones a sweep reads
DIRTY = "has uncommitted or untracked files"
UNPUSHED = "holds commits its PR's head does not (unpushed or amended work)"
UNMATCHED = "no pull request names this branch"
DETACHED = "is on a detached HEAD"


@dataclass(frozen=True)
class Pr:
    number: int
    state: str
    head: str


@dataclass
class Report:
    removed: list = field(default_factory=list)  # what was deleted, one phrase each
    flagged: list = field(default_factory=list)  # (branch, why) left alone
    fresh: list = field(default_factory=list)  # the flags that were not on the board already


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)


def _inside(inner: Path, outer: Path) -> bool:
    inner, outer = inner.resolve(), outer.resolve()
    return inner == outer or outer in inner.parents


def pr_index(repo: Path) -> dict:
    """Every PR by head branch, from one gh call. Raises govloop.Unavailable."""
    found = govloop.gh_json(["pr", "list", "--state", "all", "--limit", "500", "--json",
                             "number,state,headRefName,headRefOid"], repo)
    index: dict = {}
    for pr in found:
        index.setdefault(pr["headRefName"], []).append(Pr(pr["number"], pr["state"], pr["headRefOid"]))
    return index


def verdict(repo: Path, tip: str, name: str, index: dict) -> tuple:
    """(action, why) for a branch tip: `skip` a PR still open, `flag` what must be kept and said, `remove` when a merged or
    closed PR's head is exactly this tip, or, with no PR naming the branch, when the goal flow has its commits (on_goal)."""
    prs = index.get(name, [])
    if any(p.state == "OPEN" for p in prs):
        return "skip", ""
    if not prs:
        return on_goal(repo, index, tip) or ("flag", UNMATCHED)
    return ("remove", "") if any(p.head == tip for p in prs) else ("flag", UNPUSHED)


def landed(repo: Path, rev: str, ref: str) -> bool:
    """Does `ref` hold the patch of every commit `rev` holds beyond it (`git cherry` marks such a commit `-`)? A rebase merge
    rewrites a SHA and keeps the patch. A rev with no commit beyond `ref` proves nothing."""
    done = _git(repo, "cherry", ref, rev)
    return done.returncode == 0 and {line[:1] for line in done.stdout.splitlines()} == {"-"}


def on_goal(repo: Path, prs: dict, rev: str) -> tuple | None:
    """What the goal flow says of a branch no PR names: `remove` when its commits are on main or on a goal's branch whose PR is
    over, `skip` when they are on one still going or it is that branch's own tip (a goal has no PR until every unit is closed),
    None when the flow knows it not."""
    refs = [f"refs/remotes/origin/{BASE}", f"refs/heads/{BASE}"]  # origin's main, else the local one
    main = next((r for r in refs if _git(repo, "rev-parse", "-q", "--verify", r).returncode == 0), "")
    fates = {"remove"} if main and landed(repo, rev, main) else set()
    for ref in _git(repo, "for-each-ref", "--format=%(refname)", "refs/remotes/origin/goal").stdout.split():
        goal = prs.get(ref.removeprefix("refs/remotes/origin/"), [])
        fate = "remove" if goal and not any(p.state == "OPEN" for p in goal) else "skip"
        if landed(repo, rev, ref) or (fate == "skip" and _git(repo, "rev-parse", ref).stdout.strip() == rev):
            fates.add(fate)
    return ("remove", "") if "remove" in fates else ("skip", "") if fates else None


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


def _remove(repo: Path, path: Path | None, branch: str | None) -> str | None:
    """Remove the worktree (never forced, so git re-checks it is clean), then the branch. The
    refusal text when git will not; deleting the branch needs -D: a rebase merge leaves it
    unmerged by git's own reckoning, and verdict() already proved its work is kept."""
    for argv in ([["worktree", "remove", str(path)]] if path else []) + ([["branch", "-D", branch]] if branch else []):
        done = _git(repo, *argv)
        if done.returncode:
            return done.stderr.strip() or f"git {argv[0]} failed"
    return None


def sweep(repo: Path, here: Path, branches: set, paths: set, allow) -> Report:
    """Remove every clean worktree and branch whose merged or closed PR it is, and flag the rest.
    `branches` and `paths` are what open units hold; `here` is the session's own directory."""
    prs, report = pr_index(repo), Report()
    (main_path, main_branch, _), *linked = worktrees(repo)
    held = {main_branch, BASE} | {b for _, b, _ in linked}
    units = (repo / UNITS).resolve()
    for path, branch, tip in linked:
        if not _inside(path, units):
            continue  # Loom is a tenant: a linked worktree elsewhere (a reviewer's scratch) is no unit's, so not removed or flagged
        if not path.is_dir() or branch in branches or path.resolve() in paths or _inside(here, path):
            continue  # a tree whose directory is gone is `git worktree prune`'s, not ours
        action, why = verdict(repo, tip, branch, prs) if branch else ("flag", DETACHED)
        if action == "skip":
            continue
        if action == "remove" and untidy(path, allow):
            action, why = "flag", DIRTY
        if action == "flag":
            report.flagged.append((branch or path.name, f"worktree {path.name} {why}"))
        elif err := _remove(repo, path, branch):
            report.flagged.append((branch, f"worktree {path.name} could not be removed: {err}"[:100]))
        else:
            report.removed.append(f"worktree {path.name} and branch {branch}")
    for line in _git(repo, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads").stdout.splitlines():
        name, tip = line.split(" ")
        if name in held or name in branches:
            continue
        action, why = verdict(repo, tip, name, prs)
        if action == "flag":
            report.flagged.append((name, f"branch {name} {why}"))
        elif action == "remove":
            err = _remove(repo, None, name)
            (report.flagged.append((name, f"branch {name} could not be removed: {err}"[:100])) if err
             else report.removed.append(f"branch {name}"))
    return report


def run_sweep(repo: Path, here: Path, allow, db: Path) -> Report:
    """`sweep` held to the board: open units' branches and worktrees are untouchable, and what
    is flagged is logged once (a line already there is not news). Raises govloop.Unavailable."""
    on_board = not db.is_file() or govloop.current(db, govlog.SCHEMA_VERSION)  # an older file waits for govlog
    branches, paths = set(), set()
    if on_board:
        with govlog.transaction(db) as conn:
            rows = conn.execute(govloop.OPEN_UNITS).fetchall()
        branches = {r["branch"] for r in rows}
        paths = {govloop.worktree_path(r, repo).resolve() for r in rows}
    report = sweep(repo, here, branches, paths, allow)
    if on_board and report.flagged:
        with govlog.transaction(db) as conn:
            report.fresh = [why for ref, why in report.flagged
                            if govlog.log_line(conn, "loom", "finding", "notice", f"{why}: left alone", ref)]
    else:
        report.fresh = [why for _, why in report.flagged]
    return report


def main(argv: list) -> int:
    parser = argparse.ArgumentParser(prog="worktrees.py", description=__doc__.splitlines()[0])
    parser.add_argument("--repo", type=Path, default=govloop.main_checkout(Path(__file__).resolve().parent),
                        help="the main checkout (default: this script's)")
    sub = parser.add_subparsers(dest="mode", required=True)
    sweeper = sub.add_parser("sweep", help="remove every landed worktree and branch no open unit holds")
    sweeper.add_argument("--here", type=Path, default=Path.cwd(), help="the session's own directory: never removed")
    sweeper.add_argument("--db", help="the govlog file (default: $GOVLOG_DB, else the usual one)")
    args = parser.parse_args(argv)
    allow = kinds.load_manifest(kinds.default_manifest_path()).allow
    try:
        report = run_sweep(args.repo, args.here, allow, govlog.db_file(args.db))
    except govloop.Unavailable as exc:
        print(f"worktrees: gh could not list PRs, so nothing was removed: {exc}", file=sys.stderr)
        return 1
    for line in report.removed:
        print(f"removed {line}")
    for _, why in report.flagged:
        print(f"kept {why}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

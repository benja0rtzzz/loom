#!/usr/bin/env python3
"""govreport -- `govlog.py report --goal N`: what a goal's run did, for the maintainer's sitting.

One command names the goal's commit (landed on local main, or pushed to origin's main) with its `## Decision` sentences, then the
goal's rulings. It reads only what the landing wrote, with plain git: the goal commit is the commit whose header is `goal(#N): ...`
and whose trailer is `Goal: N` (ADR 0015; docs/protocols/module-routine.md, The unit flow). The rulings come from the governor log
by their --ref (the goal). A maintainer ruling shows their words; a struck one is listed apart with its reason, so a strike is never
silent. Two more lists are for the maintainer's eye because the log is writable by the party it watches: the urgent entries marked
reviewed, and the entries the governor struck before anyone read them. Stdlib only, Python 3.9+: govlog runs by its shebang under
the system python3. Process: docs/protocols/goal-loop.md.
"""
from __future__ import annotations

import argparse
import re
import subprocess
from pathlib import Path

import govloop
import govrun
from govloop import Refused

LANDED = "refs/heads/main"  # local main: where a landing moves the goal's one commit
PUSHED = "refs/remotes/origin/main"  # origin's main as this checkout holds it: moved only by the maintainer's push, never fetched
SHOWN = 8  # Decision lines the report lists before it counts the rest
_GOAL_HEADER = re.compile(r"goal\(#([0-9]+)\): ")


def goal_number(message: str) -> str | None:
    """The goal N of a goal commit: its header `goal(#N): <title>` and a `Goal: N` trailer; None for any other commit."""
    head = _GOAL_HEADER.match(message.split("\n", 1)[0])
    if not head or f"Goal: {int(head[1])}" not in {line.rstrip() for line in message.splitlines()}:
        return None
    return str(int(head[1]))


def goal_commits(repo: Path, ref: str) -> list:
    """(sha, goal N, message) of every goal commit `ref` holds, newest first. [] when git cannot read `ref` (not there)."""
    done = subprocess.run(["git", "-C", str(repo), "log", "--format=%x1e%H%x1f%B", ref], capture_output=True, text=True)
    if done.returncode:
        return []
    found = []
    for record in done.stdout.split("\x1e")[1:]:
        sha, _, message = record.partition("\x1f")
        if number := goal_number(message):
            found.append((sha.strip(), number, message))
    return found


def goal_commit(repo: Path, ref: str, goal: str) -> tuple | None:
    """(sha, message) of goal N's commit on `ref`, the newest one; None when `ref` holds none."""
    return next(((sha, message) for sha, number, message in goal_commits(repo, ref) if number == goal), None)


def landed(repo: Path, goal: str) -> tuple | None:
    """(sha, message, pushed) of goal N's commit: local main's, else origin's main's; `pushed` when origin's main holds it too.
    None when neither holds one."""
    for ref in (LANDED, PUSHED):
        found = goal_commit(repo, ref, goal)
        if found:
            return found[0], found[1], goal_commit(repo, PUSHED, goal) is not None
    return None


def landing_text(repo: Path, goal: str) -> str:
    """One phrase for the sitting brief: `pushed as <sha7>`, `landed locally as <sha7>`, or `not landed`."""
    found = landed(repo, goal)
    if found is None:
        return "not landed"
    return f"{'pushed' if found[2] else 'landed locally'} as {found[0][:7]}"


def decision_lines(message: str) -> list:
    """The goal commit's `## Decision` section as sentences: no blank line, and no `none` (the landing writes it when no
    decision question is open)."""
    inside, found = False, []
    for line in message.splitlines():
        if line.startswith("## "):
            inside = line.strip() == "## Decision"
        elif line.startswith(("Unit: ", "Goal: ")):  # the trailers end the body, whatever section came last
            inside = False
        elif inside and line.strip() and line.strip() != "none":
            found.append(line.strip())
    return found


def render_landing(goal: str, found: tuple | None) -> list:
    """The goal's commit and whether origin holds it, then the sentences of its `## Decision` section."""
    if found is None:
        return [f"# Goal #{goal}: not landed", "", "No commit on local main or origin's main has this goal's header and Goal trailer."]
    sha, message, pushed = found
    said = decision_lines(message)
    out = [f"# Goal #{goal}: {'pushed' if pushed else 'landed locally'} as {sha[:7]}", "",
           f"## Decision: {len(said)}" if said else "## Decision: none"]
    out += [f"    {line}" for line in said[:SHOWN]]
    if len(said) > SHOWN:
        out.append(f"    (+{len(said) - SHOWN} more lines in the goal commit)")
    if not pushed:
        out.append("Nothing is pushed: after the demo the maintainer pushes local main.")
    return out


def render_clearings(rows: list) -> list:
    """Urgent entries marked reviewed, and entries the governor struck before anyone read them."""
    cleared = [r for r in rows if r["severity"] == "urgent" and r["reviewed_at"]]
    hidden = [r for r in rows if r["struck_by"] == "governor" and not r["reviewed_at"]]
    out = []
    if cleared:
        out += ["", f"## Urgent entries marked reviewed: {len(cleared)} (clearing one takes the maintainer)"]
        out += [f"- {r['id']} {r['kind']} {r['summary']}\n    marked {r['reviewed_at']} by "
                f"{r['reviewed_by'] or 'unknown (before the log kept who)'}" for r in cleared]
    if hidden:
        out += ["", f"## Struck by the governor before anyone read them: {len(hidden)}"]
        out += [f"- {r['id']} {r['kind']}/{r['severity']} {r['summary']}\n    struck {r['struck_at']}: {r['struck_reason']}"
                for r in hidden]
    return out


def render_rulings(rows: list) -> list:
    live = [r for r in rows if not r["struck_at"]]
    out = ["", f"## Rulings: {len(live)}"]
    for row in live:
        out.append(f"- {row['id']} [{row['attributed_to']}] {row['summary']}")
        if row["attributed_to"] == "maintainer":
            quote = (row["quote"] or "").splitlines()
            out += [f"    > {line}" for line in quote] or ["    (no verbatim words: logged before quotes were kept)"]
    struck = [r for r in rows if r["struck_at"]]
    if struck:
        out += ["", f"## Struck rulings: {len(struck)} (marked; the goal end's prune deletes them after saving this report)"]
        for row in struck:
            out.append(f"- {row['id']} [{row['attributed_to']}] {row['summary']}")
            out.append(f"    struck by {row['struck_by']} {row['struck_at']}: {row['struck_reason']}")
    return out


def _number(ref: str | None) -> str | None:
    found = re.search(r"#(\d+)$", ref or "") or re.fullmatch(r"(\d+)", ref or "")
    return found.group(1) if found else None


def report(args: argparse.Namespace, kit) -> int:
    goal = govloop.issue_number(kit.one_line("goal", args.goal, required=True))
    if not goal.isdigit():
        raise Refused(f"--goal must be an issue number or owner/repo#N, got {args.goal!r}")
    found = landed(govrun.repo(args), goal)
    with kit.transaction(kit.db_path(args)) as conn:
        rows = [r for r in conn.execute("SELECT * FROM entries WHERE project = ? AND kind = 'ruling' ORDER BY id",
                                        (args.project,)) if _number(r["ref"]) == goal]
        run = conn.execute("SELECT started_at FROM runs WHERE goal = ?", (goal,)).fetchone()
        since = run["started_at"] if run else ""  # the run's window: what happened since the last sitting began it
        window = conn.execute("SELECT * FROM entries WHERE project = ? AND created_at >= ? ORDER BY id",
                              (args.project, since)).fetchall()
    print("\n".join([*render_landing(goal, found), *render_rulings(rows), *render_clearings(window)]))
    return 0


def register(sub, db_flag, kit) -> None:
    """Add `report` to govlog's parser."""
    parser = sub.add_parser("report", parents=[db_flag, govrun.repo_flag()],
                            help="a goal's landed commit (its Decision lines) and rulings")
    parser.add_argument("--goal", required=True, help="the goal issue: N or owner/repo#N")
    parser.add_argument("--project", default="loom", help="the project whose rulings are listed")
    parser.set_defaults(func=lambda args: report(args, kit))

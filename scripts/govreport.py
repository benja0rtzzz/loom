#!/usr/bin/env python3
"""govreport -- `govlog.py report --goal N`: what a goal's run did, for the maintainer's sitting.

One command lists the goal's pull requests in groups, each with the sentences its body
carries, and the goal's rulings. It reads only what the doors wrote: a PR's `needs-maintainer`
label (held) and the lines of its body's `## Decision` section; the rulings come from the governor log by
their --ref (the goal or one of its PRs). A maintainer ruling shows their words; a struck one
is listed apart with its reason, so a strike is never silent. Three more lists are for the
maintainer's eye because the log and the labels are writable by the party they watch (one gh
account cannot tell the governor from the maintainer): every merge the main audit accepts on a
label alone, the urgent entries marked reviewed, and the entries the governor struck before
anyone read them. Stdlib only, Python 3.9+: govlog runs by its shebang under the system
python3. Process: docs/protocols/goal-loop.md.
"""
from __future__ import annotations

import argparse
import re

import govloop
import govrun
import mainaudit
from govloop import Refused

HELD = "needs-maintainer"  # the label the doors set on a goal PR with a decision question open
SHOWN = 8  # Decision lines a PR lists before it counts the rest
_PLACEHOLDER = re.compile(r"^(Question|Context|Options|Recommendation): pending")


def decision_lines(body: str) -> list:
    """The PR body's `## Decision` section as sentences: no blank line, no governor `Ruling:` line (the
    rulings list has those), no placeholder a hold has not filled."""
    inside, found = False, []
    for line in body.splitlines():
        if line.startswith("## "):
            inside = line.strip() == "## Decision"
        elif inside and line.strip() and not line.startswith("Ruling: ") and not _PLACEHOLDER.match(line):
            found.append(line.strip())
    return found


def classify(pr: dict) -> str:
    """held, landed, open or closed: from the label and the PR's state."""
    if pr["state"] == "CLOSED":
        return "closed"
    if HELD in {label["name"] for label in pr.get("labels", [])}:
        return "held"
    return "landed" if pr["state"] == "MERGED" else "open"


GROUPS = (
    ("held", "Held for the maintainer (needs-maintainer)"),
    ("landed", "Landed"),
    ("open", "Open, no label yet"),
    ("closed", "Closed without landing"),
)


def goal_prs(prs: list, goal: str) -> list:
    """The PRs whose body opens `Refs #goal` or `Closes #goal` (the line the PR door writes)."""
    return [p for p in prs if (p.get("body") or "").splitlines()[:1] in (["Refs #" + goal], ["Closes #" + goal])]


def _number(ref: str | None) -> str | None:
    found = re.search(r"#(\d+)$", ref or "") or re.fullmatch(r"(\d+)", ref or "")
    return found.group(1) if found else None


def render_prs(goal: str, prs: list) -> list:
    out = [f"# Goal #{goal}: {len(prs)} pull request(s)"]
    for key, title in GROUPS:
        group = [p for p in prs if classify(p) == key]
        if not group:
            continue
        out += ["", f"## {title}: {len(group)}"]
        for pr in sorted(group, key=lambda p: p["number"]):
            state = " [merged]" if pr["state"] == "MERGED" and key == "held" else ""
            out.append(f"- #{pr['number']} {pr['title']}{state}")
            said = decision_lines(pr.get("body") or "")
            out += [f"    {line}" for line in said[:SHOWN]]
            if len(said) > SHOWN:
                out.append(f"    (+{len(said) - SHOWN} more lines in the PR body)")
    return out


def render_label_merges(prs: list) -> list:
    """The merged PRs the main audit takes on the hold label alone (no Outcome line in the body): the maintainer's
    merge by its reading, which nothing here can check."""
    try:
        door = mainaudit.door_outcome()
    except mainaudit.Unreadable as exc:
        return ["", f"## Merges accounted for by a label alone: not told ({exc})"]
    found = sorted((p for p in prs if p["state"] == "MERGED" and mainaudit.accounted_by(p, door) == "label"),
                   key=lambda p: p["number"])
    if not found:
        return []
    return ["", f"## Merged with only the hold label to account for them: {len(found)} "
                f"(no Outcome line; the main audit takes the label as your merge, and a label is writable by anyone)",
            *(f"- #{p['number']} {p['title']}" for p in found)]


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


def report(args: argparse.Namespace, kit) -> int:
    goal = govloop.issue_number(kit.one_line("goal", args.goal, required=True))
    if not goal.isdigit():
        raise Refused(f"--goal must be an issue number or owner/repo#N, got {args.goal!r}")
    try:
        listed = govloop.gh_json(["pr", "list", "--state", "all", "--limit", "500", "--json",
                                  "number,title,state,labels,body"], govrun.repo(args))
    except govloop.Unavailable as exc:
        raise Refused(f"gh could not list the pull requests, so the report would be partial: {exc}")
    prs = goal_prs(listed, goal)
    refs = {goal, *(str(p["number"]) for p in prs)}
    with kit.transaction(kit.db_path(args)) as conn:
        rows = [r for r in conn.execute("SELECT * FROM entries WHERE project = ? AND kind = 'ruling' ORDER BY id",
                                        (args.project,)) if _number(r["ref"]) in refs]
        run = conn.execute("SELECT started_at FROM runs WHERE goal = ?", (goal,)).fetchone()
        since = run["started_at"] if run else ""  # the run's window: what happened since the last sitting began it
        window = conn.execute("SELECT * FROM entries WHERE project = ? AND created_at >= ? ORDER BY id",
                              (args.project, since)).fetchall()
    print("\n".join([*render_prs(goal, prs), *render_label_merges(listed), *render_rulings(rows),
                     *render_clearings(window)]))
    return 0


def register(sub, db_flag: argparse.ArgumentParser, kit) -> None:
    """Add `report` to govlog's parser."""
    parser = sub.add_parser("report", parents=[db_flag, govrun.repo_flag()],
                            help="a goal's PRs (held, landed, open, closed) and rulings")
    parser.add_argument("--goal", required=True, help="the goal issue: N or owner/repo#N")
    parser.add_argument("--project", default="loom", help="the project whose rulings are listed")
    parser.set_defaults(func=lambda args: report(args, kit))

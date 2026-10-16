#!/usr/bin/env python3
"""mainaudit -- every commit on main traces to a landing (the SessionStart sweep's second job).

A commit on origin/main is accounted for when it is a root commit (the maintainer's genesis), or when the PR
GitHub merged as that commit carries the Outcome line the landing door writes, or the `needs-maintainer`
label (the maintainer merged a held PR). Anything else is an urgent finding on the governor log. Commits are
read from the sweep before this one (a marker file beside the log), first parent only, as NUL-terminated
records; a rebase merge is found by the commit GitHub made (`mergeCommit`), and a goal's PR, which keeps its unit
commits (ADR 0015), by their position before it too. It detects, it cannot prevent: the
marker and the label are writable by the party audited, and one gh account cannot tell the governor from the
maintainer (`govlog.py report` lists every merge a label alone accounts for). Stdlib only, Python 3.9+.
Process: docs/protocols/goal-loop.md.
"""
# The Outcome rule is the door's: BODY_OUTCOME_RE in scripts/pr_land.py (the line as a landing writes it, with the CPU of
# the groups it ran), read from there as text so the two cannot drift and this module stays stdlib-only on any Python;
# LEGACY_OUTCOME is the shape the door accepted until the score went (ruling 280), which older commits carry. A
# body is read line by line, CRLF as LF (GitHub's web editor writes CRLF), and a line counts only when the whole
# line is the rule. A commit subject quoted into a finding is stripped of control characters and cut short: the
# finding reaches the agent's context.
from __future__ import annotations

import re
import subprocess
import unicodedata
from pathlib import Path

import govloop

HELD = "needs-maintainer"  # the label the landing door's hold carries
DOOR = Path(__file__).with_name("pr_land.py")  # owns the Outcome rule
LEGACY_OUTCOME = re.compile(  # the rule the door held through wave AL; no door writes it now
    r"Outcome: craft=([0-9]|10) judge=([0-9]|10) bounces=[0-9]+ mutation=(killed|survived|none) fixes=([0-9]+|-) minutes=[0-9]+")
SHOWN = 5  # unaccounted commits a sweep names before it counts the rest
HISTORY = 1000  # commits a rewritten main is read back
FETCH_SECONDS = 30  # a fetch that hangs (no network) must not hold a session's start
SUBJECT_CHARS = 60  # a commit subject quoted into a finding
_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")  # a SHA-1 or SHA-256 object name


class Unreadable(Exception):
    """The audit cannot read a rule it depends on (not a commit: those become findings)."""


def door_outcome() -> re.Pattern:
    """The Outcome rule scripts/pr_land.py holds, as a pattern for one whole line."""
    try:
        text = DOOR.read_text(encoding="utf-8")
    except OSError as exc:
        raise Unreadable(f"{DOOR.name} cannot be read ({type(exc).__name__})")
    found = re.search(r"^BODY_OUTCOME_RE = '([^'\n]+)'$", text, re.MULTILINE)
    if not found:
        raise Unreadable(f"{DOOR.name} has no single-quoted BODY_OUTCOME_RE line")
    try:
        return re.compile(found.group(1))
    except re.error as exc:
        raise Unreadable(f"{DOOR.name}'s BODY_OUTCOME_RE is not a pattern ({exc})")


def has_outcome(body: str, door: re.Pattern | None = None) -> bool:
    """Does a PR body hold an Outcome line as the door accepts one (now, or before the score went)?"""
    door = door or door_outcome()
    return any(door.fullmatch(line) or LEGACY_OUTCOME.fullmatch(line) for line in body.replace("\r\n", "\n").split("\n"))


def accounted_by(pr: dict | None, door: re.Pattern | None = None) -> str | None:
    """`outcome` when the body holds the landing door's line, else `label` when only the hold label
    accounts for the PR, else None."""
    if not pr:
        return None
    if has_outcome(pr.get("body") or "", door):
        return "outcome"
    return "label" if HELD in {label["name"] for label in pr.get("labels") or []} else None


def quoted(subject: str) -> str:
    """A commit subject as a finding may carry it: no control, format or separator character (they would
    split a line or hide text in the agent's context), and cut at SUBJECT_CHARS."""
    clean = "".join(" " if unicodedata.category(c) in ("Zl", "Zp", "Cc") else c
                    for c in subject if unicodedata.category(c) not in ("Cf", "Co", "Cn", "Cs"))
    clean = " ".join(clean.split())
    return clean if len(clean) <= SUBJECT_CHARS else clean[:SUBJECT_CHARS - 3] + "..."


def _git(repo: Path, *args: str, timeout: float | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, errors="replace",
                          timeout=timeout)


def records(log: str) -> tuple:
    """(commits, unreadable) from `git log -z --format=%H%n%P%n%s`: records end at NUL, fields at a newline
    (a subject is one line). A record that is not three fields with a full hash is unreadable, not a crash."""
    commits, bad = [], []
    for record in log.split("\0"):
        if not record.strip("\n"):
            continue
        fields = record.split("\n", 2)
        if len(fields) == 3 and _SHA.fullmatch(fields[0]) and all(_SHA.fullmatch(p) for p in fields[1].split()):
            commits.append((fields[0], fields[1], fields[2]))
        else:
            bad.append(record)
    return commits, bad


def landed_by(commits: list, merged: list) -> dict:
    """The PR that landed each commit of main. A PR's `mergeCommit` is the one GitHub made; a rebase merge of a goal's PR (a commit
    a unit, ADR 0015) lands its n commits as the n first-parent commits ending at it, each with the headline of the PR's commit at
    the same place, so those are the PR's too. Position and headlines both have to fit (a `Unit:` trailer anyone can write)."""
    made = {}
    for pr in merged:
        tip, heads = (pr.get("mergeCommit") or {}).get("oid"), [c.get("messageHeadline") for c in pr.get("commits") or []]
        end = next((i + 1 for i, c in enumerate(commits) if c[0] == tip), 0)  # the position after the merge commit
        chain = commits[end - len(heads):end] if end >= len(heads) > 1 else []
        made[tip] = pr
        if [c[2] for c in chain] == heads and all(len(c[1].split()) == 1 for c in chain):
            made.update({c[0]: made.get(c[0], pr) for c in chain})  # a PR's own mergeCommit is never taken over by another's chain
    return made


def audit(repo: Path, marker: Path, cites: list | None = None) -> tuple:
    """(origin/main's tip, findings) for the commits since the sweep `marker` names; findings are
    (severity, text, ref). The caller stores the tip in `marker` once it has logged them. The first sweep
    only records the tip; a tip unreadable (no origin) returns (None, []). Raises govloop.Unavailable when
    gh cannot say which PR made a commit, so the marker stays and the next sweep reads the same commits.
    A door rule it cannot read is an urgent finding with no tip: the marker stays. `cites`, when given, takes
    (PR number, body) of each accounted PR that made a new commit: the text a landing, or the maintainer's merge of
    a hold, may cite findings in (govrecord.cited_ids); this module only finds the PRs."""
    try:
        _git(repo, "fetch", "-q", "origin", "main", timeout=FETCH_SECONDS)
    except subprocess.TimeoutExpired:
        pass  # best effort: offline, the ref stays as it was
    probe = _git(repo, "rev-parse", "--verify", "-q", "refs/remotes/origin/main")
    if probe.returncode != 0:
        return None, []
    tip = probe.stdout.strip()
    last = marker.read_text(encoding="utf-8").strip() if marker.is_file() else ""
    if not last or last == tip:
        return tip, []
    findings = []
    rewritten = _git(repo, "merge-base", "--is-ancestor", last, tip).returncode != 0
    if rewritten:
        findings.append(("notice", f"main no longer holds the last swept commit {last[:7]}: its history was rewritten; "
                                   "a root commit counts as the maintainer's genesis", last[:7]))
    span = ["-n", str(HISTORY), tip] if rewritten else [f"{last}..{tip}"]
    log = _git(repo, "log", "-z", "--first-parent", "--reverse", "--format=%H%n%P%n%s", *span)
    commits, bad = records(log.stdout)
    if log.returncode != 0 or bad:
        what = f"{len(bad)} record(s) it cannot read ({quoted(bad[0])})" if bad else f"git log exited {log.returncode}"
        findings.append(("urgent", f"main's log gave the audit {what}: the commits since {last[:7]} are not all "
                                   "checked", tip[:7]))
    needing = [c for c in commits if c[1].strip()]  # a root commit has no parent: genesis, accounted for
    if not needing:
        return tip, findings
    try:
        door = door_outcome()
    except Unreadable as exc:
        findings.append(("urgent", f"the main audit cannot read the landing door's Outcome rule ({exc}): "
                                   "commits since the last sweep are unchecked", "pr_land.py"))
        return None, findings
    merged = govloop.gh_json(["pr", "list", "--state", "merged", "--limit", "200", "--json",
                              "number,labels,mergeCommit,body,commits"], repo)
    made = landed_by(commits, merged)
    lost = [c for c in needing if not accounted_by(made.get(c[0]), door)]
    if cites is not None:  # a PR once, however many commits it made
        done = {pr["number"]: pr for pr in (made.get(c[0]) for c in needing) if accounted_by(pr, door)}
        cites.extend((number, pr.get("body") or "") for number, pr in done.items())
    for sha, _, subject in lost[:SHOWN]:
        findings.append(("urgent", f"main commit {sha[:7]} ({quoted(subject)}) came from no PR with the landing "
                                   "door's Outcome line or a hold", sha[:7]))
    if len(lost) > SHOWN:
        findings.append(("urgent", f"{len(lost) - SHOWN} more commits on main came from no PR with the landing "
                                   f"door's Outcome line or a hold, after {lost[SHOWN - 1][0][:7]}", lost[SHOWN][0][:7]))
    return tip, findings

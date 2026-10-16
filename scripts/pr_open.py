"""pr_open — the one door for a goal's work to reach its branch on origin, and for the goal's PR to open.

Run through scripts/pr-open.sh (the name scripts/tracker-guard.sh denies raw `gh pr create` for) from a unit's worktree. A unit is one
commit: the staged change, committed with its suite, mutation and rulings as trailer lines (`Unit: <its branch>` finds it again), put on
the tip of the goal's branch `goal/<N>-<slug>` (a goal's first unit makes it from main) and pushed with --force-with-lease; no PR opens.
The covered checklist lines are ticked on the goal issue through tracker.sh and the unit's review verdict is printed (scripts/danger.py
over that unit's diff alone). `--amend` replaces the unit's commit and replays the ones above it. `--open` opens the goal's PR once, when
every line is ticked, with a generated body that says `Refs #N`; after it a new unit is refused and an amend regenerates the body. A header
the diff contradicts is refused, and so is a unit that touches how we work unless the goal carries the `gates` label.
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

import danger
import pr_door
import tracker
from pr_door import (MAX_BODY_EDITS, NEUTRAL, Failed, Proc, Refusal, Scratch, Shell, Signals, Usage, edits_spent, hold_line, lf, lines_under,
                     need, ran, relay, text_of, word_count)

GATES_LABEL = "gates"
MAIN = "main"
MAX_COVERS = 8
MAX_RULINGS = 4
MAX_RULING = 200
MAX_WRITTEN_WORDS = 250
MAX_SUITE = 120
MAX_MUTATION = 200
MAX_COVER = 200
MAX_COMMIT_WORDS = 120  # .githooks/commit-msg `_MAX_BODY_WORDS`: the hook counts the lines this door adds to the body too
MAX_SLUG = 40

USAGE = """usage:
  pr-open.sh <issue-number> --msg-file <f> --suite <line> --mutation <line> --covers <line> [--covers <line> ...]
             [--ruling <line> ...] [--amend]
    publish a unit: commit the staged change, put the commit on the goal branch, push it, tick the covered lines.
    --suite:       the result of the tests run on the change (the landing runs the full suite), e.g. "212 passed".
    --mutation:    the one change that made your main test fail, and the test.
    --covers:      a checklist line of the goal issue this unit finishes (up to 8), whole or its start; an --amend needs none.
    --ruling:      a ruling the governor gave on this unit, one line, verbatim (up to 4); the goal's PR lists it.
    --amend:       rework a bounced unit: replace its commit on the goal branch, keep the commits above it.
    The written parts (--covers, the commit body, --ruling) are capped together in words (MAX_WRITTEN_WORDS, above).
  pr-open.sh <issue-number> --open     open the goal's PR, once, when every checklist line is ticked; its body is generated.
"""


@dataclass
class Args:
    issue: str
    msg: str = ""
    amend: bool = False
    open: bool = False
    suite: str = ""
    mutation: str = ""
    covers: list[str] = field(default_factory=list)
    rulings: list[str] = field(default_factory=list)


_LISTS = {"--covers": "covers", "--ruling": "rulings"}


def parse(argv: list[str]) -> Args:
    """The arguments as given; a flag the door does not know, or one that lacks its value, is its usage."""
    if not argv:
        raise Usage
    if not re.fullmatch("[0-9]+", argv[0]):
        raise Refusal(f"issue must be a number, got '{argv[0]}'.")
    args, rest = Args(argv[0]), iter(argv[1:])
    for flag in rest:
        if flag in ("--amend", "--open"):
            setattr(args, flag[2:], True)
        elif flag in ("--msg-file", "--suite", "--mutation", *_LISTS):
            value = next(rest, None)
            if value is None:
                raise Usage
            if flag in _LISTS:
                getattr(args, _LISTS[flag]).append(value)
            else:
                setattr(args, flag[2:].replace("-file", ""), value)
        else:
            raise Usage
    return args


def one_line(flag: str, value: str, cap: int) -> None:
    if not value.strip() or "\n" in value or len(value) > cap:
        raise Refusal(f"{flag} must be one line of at most {cap} characters, not empty.")


def check_args(args: Args, is_file) -> None:
    """The refusals that need no repository, in the order the door gives them. `is_file` says whether a path is a file."""
    if args.open:
        given = [flag for flag, value in (("--msg-file", args.msg), ("--suite", args.suite), ("--mutation", args.mutation),
                                          ("--covers", args.covers), ("--ruling", args.rulings), ("--amend", args.amend)) if value]
        if given:
            raise Refusal(f"--open opens the goal's PR from the issue and its branch: it takes no other flag (given: {', '.join(given)}).")
        return
    if not args.msg:
        raise Refusal("--msg-file is required (compose the commit message in a file).")
    if not is_file(args.msg):
        raise Refusal(f"no such file: {args.msg}")
    if not args.suite:
        raise Refusal('--suite "<result>" is required: the result of the tests run on the change (the landing runs the full suite), e.g. "212 passed".')
    one_line("--suite", args.suite, MAX_SUITE)
    if not args.mutation:
        raise Refusal('--mutation "<line>" is required: the one change that made your main test fail, and the test.')
    one_line("--mutation", args.mutation, MAX_MUTATION)
    for flag, lines, cap, most in (("--covers", args.covers, MAX_COVER, MAX_COVERS), ("--ruling", args.rulings, MAX_RULING, MAX_RULINGS)):
        for line in lines:
            one_line(flag, line, cap)
        if len(lines) > most:
            raise Refusal(f"{flag} is given {len(lines)} times, cap is {most}: a unit finishes a few checklist lines and carries a few rulings.")
    if not args.covers and not args.amend:
        raise Refusal('--covers "<checklist line>" is required: which line(s) of the goal issue this unit finishes.')


def header_of(message: str) -> str:
    return next((line for line in message.split("\n") if line.strip(" \t\r\n\v\f")), "")


def check_header(header: str, issue: str) -> None:
    found = re.fullmatch(r"[a-z][a-z0-9-]*\(#([0-9]+)\): .*", header)
    if not found:
        raise Refusal(f"message header '{header}' is not `type(#N): title`.")
    if found[1] != issue:
        raise Refusal(f"message header names #{found[1]} but this unit is for #{issue}.")


def change_of(message: str) -> str:
    """What `git commit -F` keeps after the subject's paragraph, `#` lines included (the Change the cap counts)."""
    lines = message.split("\n")
    first = next((i for i, line in enumerate(lines) if line.strip(" \t")), len(lines))
    blank = next((i for i in range(first, len(lines)) if not lines[i].strip(" \t")), len(lines))
    return "\n".join(lines[blank + 1:])


def check_written(covers: list[str], change: str, rulings: list[str]) -> None:
    c, ch, r = word_count(*covers), word_count(change), word_count(*rulings)
    if c + ch + r > MAX_WRITTEN_WORDS:
        raise Refusal(f"the unit's written parts are {c + ch + r} words, cap is {MAX_WRITTEN_WORDS} (Covers {c}, Change {ch}, Rulings {r}).\n"
                      "  The Unit, Suite and Mutation lines the door adds are not counted here: cut the commit body, the covers or the rulings.")


def merge_rulings(kept: list[str], new: list[str]) -> list[str]:
    merged = kept + [line for line in new if line not in kept]
    if len(merged) > MAX_RULINGS:
        raise Refusal(f"the unit would carry {len(merged)} rulings, cap is {MAX_RULINGS}: a unit carries a few rulings.")
    return merged


def compose_message(message: str, args: Args, unit: str) -> str:
    """The commit as it lands: the worker's message, then one paragraph of trailer lines the goal PR's body is generated from."""
    lines = [f"Unit: {unit}", f"Suite: {args.suite.strip()}", f"Mutation: {args.mutation.strip()}", *(f"Ruling: {r.strip()}" for r in args.rulings)]
    return re.sub(r"\A(?:[ \t\v\f]*\n)+", "", message).rstrip() + "\n\n" + "\n".join(lines) + "\n"


def check_composed(composed: str) -> None:
    """The commit as it will land: its words, and no closing keyword (a rebase merge keeps it, and GitHub closes the issue it names)."""
    if (words := word_count(composed.split("\n", 1)[1])) > MAX_COMMIT_WORDS:
        raise Refusal(f"the commit body is {words} words with the Unit, Suite, Mutation and Ruling lines the door adds, cap is "
                      f"{MAX_COMMIT_WORDS} (.githooks/commit-msg): cut {words - MAX_COMMIT_WORDS} words from it.")
    if found := re.search(r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b[ \t]*:?[ \t]*(?:[\w.-]+/[\w.-]+)?#[0-9]+", composed):
        raise Refusal(f"the commit message says '{found[0]}', and GitHub would close that issue when the goal's PR merges: say `Refs #N`.")


_TRAILER = re.compile(r"([A-Za-z][A-Za-z-]*): (.*\S)[ \t]*")


def trailers_of(message: str) -> list[tuple[str, str]]:
    paragraphs = re.split(r"\n(?:[ \t]*\n)+", lf(message).strip("\n"))
    last = paragraphs[-1].split("\n") if len(paragraphs) > 1 else []
    found = [_TRAILER.fullmatch(line) for line in last]
    return [(m[1], m[2]) for m in found] if last and all(found) else []


@dataclass
class UnitCommit:
    sha: str
    subject: str
    unit: str = ""
    suite: str = ""
    mutation: str = ""
    rulings: list[str] = field(default_factory=list)


def unit_commit(sha: str, message: str) -> UnitCommit:
    trailers = trailers_of(message)
    first = lambda key: next((value for name, value in trailers if name == key), "")  # noqa: E731
    return UnitCommit(sha, header_of(message), first("Unit"), first("Suite"), first("Mutation"), [v for k, v in trailers if k == "Ruling"])


def slug_of(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.lower())[:MAX_SLUG].strip("-") or "goal"


class Issue(NamedTuple):
    title: str
    body: str
    labels: list[str]


def gh_json(shell: Shell, *args: str):
    done = shell.gh(*args)
    try:
        return json.loads(done.stdout) if done.returncode == 0 else None
    except ValueError:
        return None


def read_issue(shell: Shell, number: str) -> Issue:
    found = gh_json(shell, "issue", "view", number, "--json", "title,body,labels")
    if not isinstance(found, dict) or not isinstance(found.get("title"), str):
        raise Refusal(f"could not read goal #{number} (gh issue view), so I cannot tell its checklist, its title or its labels.")
    return Issue(found["title"], str(found.get("body") or ""), [x["name"] for x in found.get("labels") or [] if isinstance(x.get("name"), str)])


_BOX = re.compile(r"([ \t]*[-*+][ \t]+)\[([ xX])\]([ \t]*)(.*)")


class Task(NamedTuple):
    at: int  # the line's index in the body
    ticked: bool
    text: str  # the line after its box, blanks squeezed


def checklist(body: str) -> list[Task]:
    """The task lines under `## Checklist` outside code fences, in order: the tracker door reads the same lines."""
    tasks, inside = [], False
    for at, (line, fenced) in enumerate(tracker.fenced([line.removesuffix("\r") for line in body.split("\n")])):
        if fenced:
            continue
        if heading := tracker.heading_of(line):
            inside = tracker.name_of(heading) == "checklist"
        elif inside and (found := _BOX.fullmatch(line)):
            tasks.append(Task(at, found[2] in "xX", " ".join(found[4].split())))
    return tasks


def pick(tasks: list[Task], cover: str, number: str) -> Task:
    """The one checklist line a --covers names: its text whole (a leading `- [ ]` is no part of it), else the start of exactly one."""
    want = " ".join(re.sub(r"\A[-*+][ \t]+\[[ xX]\]", "", cover.strip()).split())
    found = [t for t in tasks if t.text == want] or [t for t in tasks if want and t.text.startswith(want)]
    if len(found) != 1:
        raise Refusal(f"--covers '{cover}' names {len(found)} checklist lines of goal #{number}, not one: nothing is pushed. Give a line of "
                      "its '## Checklist', whole or its start.")
    return found[0]


def with_ticks(body: str, covers: list[str], number: str) -> tuple[str, list[str]]:
    """The body with each covered line's box ticked, and the text of those ticked now: only boxes change, so the tracker door
    takes the edit as the one exempt from the cap."""
    tasks, lines = checklist(body), body.split("\n")
    now = [t for t in {t.at: t for t in (pick(tasks, cover, number) for cover in covers)}.values() if not t.ticked]
    for task in now:
        lines[task.at] = lines[task.at].replace("[ ]", "[x]", 1)
    return "\n".join(lines), [task.text for task in now]


def read_signals(text: str) -> Signals:
    found = pr_door.read_signals(text)
    if found.refused:
        raise Refusal(f"the header contradicts the diff: {found.refused}.")
    return found


def verdict_lines(signals: Signals) -> list[str]:
    flags = [flag for flag in signals.flags if flag.strip()]
    return ["review: needed — " + "; ".join(flags) if flags else "review: none",
            *(hold_line(letter, sentence) for letter, sentence in signals.holds if f"{letter}{sentence}".strip())]


def gates_refusal(paths: list[str], labels: list[str], issue: str, beyond: tuple | list = ()) -> None:
    """Gate changes come only from a goal opened for them; how we work is danger.py's one table (prose holds, referee code flags)."""
    work = sorted(sum(danger.work_paths(paths, beyond), []))
    if work and GATES_LABEL not in labels:
        raise Refusal(f"this unit changes how we work ({', '.join(work)}), and goal #{issue} is not opened for gate changes (no '{GATES_LABEL}' label).\n"
                      "  A gate changes only from a goal opened for it: stop and report to the governor; do not route around the gate.")


def remote_goal(shell: Shell, number: str) -> tuple[str, str] | None:
    """(branch, tip) of the goal's branch on origin, whatever slug it was made with, None before a first unit; origin's main and that
    branch are fetched."""
    done = shell.git("ls-remote", "--heads", "origin", f"refs/heads/goal/{number}-*")
    if done.returncode:
        raise Refusal("could not list origin's branches.")
    found = [(m[1], line.partition("\t")[0]) for line in done.stdout.splitlines()
             if (m := re.fullmatch(rf"refs/heads/(goal/{number}-[^/]+)", line.partition("\t")[2]))]
    if len(found) > 1:
        raise Refusal(f"origin holds several branches for goal #{number} ({', '.join(name for name, _ in found)}): the maintainer removes the others.")
    names = (MAIN, *(name for name, _ in found))
    if shell.git("fetch", "--quiet", "origin", *(f"+refs/heads/{b}:refs/remotes/origin/{b}" for b in names)).returncode:
        raise Refusal(f"could not fetch origin ({', '.join(names)}).")
    return found[0] if found else None


def read_units(shell: Shell, tip: str) -> list[UnitCommit]:
    done = shell.git("log", "--reverse", "-z", "--format=%H%n%B", f"origin/{MAIN}..{tip}")
    if done.returncode:
        raise Refusal("could not read the commits of the goal branch.")
    return [unit_commit(sha, lf(message)) for sha, _, message in (r.partition("\n") for r in done.stdout.split("\0") if r.strip("\n"))]


class Where(NamedTuple):
    goal: str
    tip: str  # "" before a goal's first unit
    target: str  # the ref a first publish lands on: the goal's tip, else main's
    mine: UnitCommit | None  # the unit's commit on the branch, for an --amend
    pr: str = ""  # the goal's open PR, once --open has opened it


def goal_pr(shell: Shell, goal: str, number: str) -> dict | None:
    """The goal's open PR, None before `--open`. One merged or closed ends the goal (its branch may be gone: the name is the title's slug)."""
    found = gh_json(shell, "pr", "list", "--head", goal, "--state", "all", "--json", "number,state,url")
    if not isinstance(found, list):
        raise Refusal(f"could not list the PRs of {goal}.")
    if done := next((pr for pr in found if str(pr.get("state")).lower() != "open"), None):
        raise Refusal(f"goal #{number}'s PR #{done.get('number')} is {str(done.get('state')).lower()}: a follow-up is a new goal.")
    return found[0] if found else None


def locate(args: Args, shell: Shell, issue: Issue, unit: str) -> Where:
    found = remote_goal(shell, args.issue)
    goal, tip = found if found else (f"goal/{args.issue}-{slug_of(issue.title)}", "")
    target = f"origin/{goal}" if tip else f"origin/{MAIN}"
    pr = str(opened["number"]) if (opened := goal_pr(shell, goal, args.issue)) else ""
    if pr and not args.amend:
        raise Refusal(f"goal #{args.issue} is demo-ready: every line is ticked and its PR #{pr} is open, so no new unit is published (an --amend reworks one).")
    if pr and (spent := edits_spent(shell, pr)) >= MAX_BODY_EDITS - 1:
        raise Refusal(f"PR #{pr}'s body already took {spent} of its {MAX_BODY_EDITS} edits, and the last is pr-land.sh's: the amend would leave it none.")
    units = [u for u in (read_units(shell, tip) if tip else []) if u.unit == unit]
    if not args.amend:
        if units:
            raise Refusal(f"unit '{unit}' is already on {goal} ({units[0].sha[:7]}).\n  Reworking a bounced unit is: stage the fix, then rerun with --amend.")
        if ahead := int(need(shell.git("rev-list", "--count", f"{target}..HEAD"))):
            raise Refusal(f"this branch holds {ahead} commit(s) {target} lacks.\n"
                          "  A unit is one commit, made by this door from the staged change: start its worktree from the goal branch's tip.")
        return Where(goal, tip, target, None)
    if not tip:
        raise Refusal(f"--amend: origin holds no branch for goal #{args.issue}, so unit '{unit}' has no commit to rework.")
    if len(units) != 1:
        raise Refusal(f"--amend: {goal} holds {len(units)} commits of unit '{unit}'; an --amend replaces exactly one.")
    return Where(goal, tip, target, units[0], pr)


def rebuild(shell: Shell, scratch: Scratch, unit: str, where: Where, commit: str) -> str:
    """`commit` cherry-picked onto the target, or folded into the unit's commit with the ones above replayed (--amend): a conflict refuses."""
    goal, tip, target, mine, _ = where
    scratch.add(mine.sha if mine else target)
    git = lambda *a: shell.git("-C", str(scratch.wt), *a)  # noqa: E731

    def applied(done: Proc, what: str) -> None:
        if done.returncode:
            relay(Proc(0, "", done.stdout + done.stderr))
            raise Refusal(f"unit '{unit}' does not apply cleanly {what}: the worker restages against the goal branch and the "
                          "governor republishes. Nothing was pushed.")

    if mine is None:
        applied(git("cherry-pick", "--ff", commit), f"onto {target}")
        return need(git("rev-parse", "HEAD"))
    if shell.git("diff", "--quiet", f"{commit}^", commit).returncode:  # the fix has a change to fold in
        applied(git("cherry-pick", "-n", commit), f"onto its commit {mine.sha[:7]} on {goal}")
    ran(git("commit", "--quiet", "--amend", "--allow-empty", "-C", commit))
    unit_tip = need(git("rev-parse", "HEAD"))
    if mine.sha != tip:
        applied(git("cherry-pick", f"{mine.sha}..{tip}"), f"under the commits above it on {goal}")
    return unit_tip


def publish(args: Args, shell: Shell) -> None:
    """Every refusal comes before a push and leaves the worktree as it was (the commit made here undone, the change staged again)."""
    check_args(args, lambda path: Path(path).is_file())
    message = lf(text_of(Path(args.msg).read_bytes()))
    check_header(header_of(message), args.issue)
    unit = shell.git("symbolic-ref", "--quiet", "--short", "HEAD").stdout.strip()  # the unit is named by its branch
    if not unit:
        raise Refusal("HEAD is detached — run from a unit's worktree on its branch.")
    if unit == MAIN:
        raise Refusal("refusing on main — publish from a unit's worktree branch.")
    if not args.amend:
        if shell.git("diff", "--cached", "--quiet").returncode == 0:
            raise Refusal("nothing staged — stage the change first (git add).")
        check_written(args.covers, change_of(message), args.rulings)  # before gh or origin are asked anything
    issue = read_issue(shell, args.issue)
    with_ticks(issue.body, args.covers, args.issue)  # a covered line the issue does not hold refuses here, before anything is pushed
    where = locate(args, shell, issue, unit)
    if args.amend:  # the rulings the unit's commit holds stay, and count
        args.rulings = merge_rulings(where.mine.rulings, args.rulings)
        check_written(args.covers, change_of(message), args.rulings)
    composed = compose_message(message, args, unit)
    check_composed(composed)

    scratch = Scratch(shell, "pr-open.")
    try:
        before = need(shell.git("rev-parse", "HEAD"))
        (scratch.dir / "message.txt").write_text(composed, encoding="utf-8", errors="surrogateescape")
        ran(shell.git("commit", "--quiet", "--allow-empty", "-F", str(scratch.dir / "message.txt")))
        try:
            unit_tip = rebuild(shell, scratch, unit, where, need(shell.git("rev-parse", "HEAD")))
            read = shell.danger("--base", f"{unit_tip}^", "--head", unit_tip, cwd=scratch.wt)
            touched = shell.git("-C", str(scratch.wt), "diff", "--name-only", "--no-renames", "-z", f"{unit_tip}^", unit_tip)
            if read.returncode or touched.returncode:
                raise Refusal("could not read the unit's diff (scripts/danger.py, git diff).")
            signals = read_signals(read.stdout.rstrip("\n"))
            gates_refusal([path for path in touched.stdout.split("\0") if path], issue.labels, args.issue, shell.beyond(scratch.wt, f"{unit_tip}^", unit_tip))
            pushed = shell.git("-C", str(scratch.wt), "push", "--quiet", f"--force-with-lease=refs/heads/{where.goal}:{where.tip}",
                               "origin", f"HEAD:refs/heads/{where.goal}")
            if pushed.returncode:
                relay(Proc(0, "", pushed.stdout + pushed.stderr))
                raise Refusal(f"could not push {where.goal}: origin moved since I read it, or refused. Nothing was pushed; rerun.")
        except (Refusal, Failed, RuntimeError):
            shell.git("reset", "--quiet", "--soft", before)
            raise
        said = f"pr-open: {'amended' if args.amend else 'published'} unit '{unit}' as {unit_tip[:7]} on {where.goal}.\n"
        pr_door.emit(sys.stdout, said + "".join(f"{line}\n" for line in verdict_lines(signals)))
        tick(shell, scratch, args, unit, where.goal)
        if where.pr:
            refresh(shell, where, need(shell.git("-C", str(scratch.wt), "rev-parse", "HEAD")))
    finally:
        scratch.close()


def tick(shell: Shell, scratch: Scratch, args: Args, unit: str, goal: str) -> None:
    body, now = with_ticks(read_issue(shell, args.issue).body, args.covers, args.issue)
    if not now:
        return
    (scratch.dir / "issue-body.md").write_text(body, encoding="utf-8", errors="surrogateescape")
    done = shell.run([pr_door.HERE / "tracker.sh", "edit", args.issue, "--body-file", scratch.dir / "issue-body.md"])
    relay(done)
    if done.returncode:
        raise Refusal(f"unit '{unit}' is on {goal}, but ticking its boxes on #{args.issue} failed: rerun with --amend and the same --covers to tick them.")


def change_lines(units: list[UnitCommit]) -> list[str]:
    return [f"- {u.subject} ({u.unit})" for u in units]


def verified_text(units: list[UnitCommit]) -> str:
    return "".join(f"Suite: {u.suite} (unit {u.unit})\nMutation: {u.mutation} (unit {u.unit})\n" for u in units)


def refresh_body(body: str, units: list[UnitCommit]) -> str:
    """The goal PR's body with Change and Verified regenerated from the commits and their new rulings added to the Decision; the rest stays.
    Each match starts a line, so a `Gate: ` inside a Suite line is no slot."""
    kept = lines_under(body, "Decision", "Ruling: ")
    added = "".join(f"{line}\n" for u in units for r in u.rulings if (line := f"Ruling: {r}") not in kept)
    body = re.sub(r"(?ms)(^## Change\n).*?(\n\n^## Verified\n).*?(?=^Gate: )", lambda m: m[1] + "\n".join(change_lines(units)) + m[2]
                  + verified_text(units), body, count=1)
    return re.sub(r"(?m)^## Decision\n(?:Ruling: .*\n)*", lambda m: m[0] + added, body, count=1)


def refresh(shell: Shell, where: Where, tip: str) -> None:
    body = (gh_json(shell, "pr", "view", where.pr, "--json", "body") or {}).get("body")
    if body is None or shell.gh("pr", "edit", where.pr, "--body", refresh_body(lf(body), read_units(shell, tip))).returncode:
        raise Refusal(f"{where.goal} is amended, but PR #{where.pr}'s body could not be regenerated: tell the governor.")


def compose_goal_body(number: str, texts: list[str], units: list[UnitCommit], signals: Signals) -> str:
    """The goal PR's body, generated once: `Refs`, never `Closes` (the goal closes at demo acceptance), and a slot pr-land.sh fills."""
    rulings = "".join(f"Ruling: {ruling}\n" for u in units for ruling in u.rulings)
    return (f"Refs #{number}\n\n## Covers\n" + "\n".join(f"- {text}" for text in texts) + "\n\n## Change\n"
            + "\n".join(change_lines(units)) + f"\n\n## Verified\n{verified_text(units)}"
            "Gate: pending (pr-land.sh runs the suite on main plus the goal branch)\nOutcome: pending (pr-land.sh writes it)\n\n"
            f"## Danger\n{signals.authority}\n{signals.harm}\nGovernor: pending\n\n## Decision\n{rulings}Landing: pending (pr-land.sh writes it)")


def open_goal(args: Args, shell: Shell) -> None:
    """Open the goal's PR: refused while a line is unticked, before a first unit, over a commit not made here, and a second time."""
    check_args(args, lambda path: Path(path).is_file())
    number, issue = args.issue, read_issue(shell, args.issue)
    if not (tasks := checklist(issue.body)):
        raise Refusal(f"goal #{number} holds no checklist line: there is nothing to cover.")
    if left := [task.text for task in tasks if not task.ticked]:
        raise Refusal(f"{len(left)} of the {len(tasks)} checklist lines of goal #{number} are not ticked yet:\n"
                      + "\n".join(f"  - {line[:120]}" for line in left) + "\n  The goal's PR opens when every line is ticked.")
    found = remote_goal(shell, number)
    goal, tip = found or (f"goal/{number}-{slug_of(issue.title)}", "")
    if pr := goal_pr(shell, goal, number):
        raise Refusal(f"goal #{number}'s PR is already open: #{pr.get('number')} (open) {pr.get('url')}\n  Its body was generated once, when it opened.")
    if not found:
        raise Refusal(f"origin holds no branch for goal #{number}: no unit has been published.")
    units = read_units(shell, tip)
    for u in units:
        if not (u.unit and u.suite and u.mutation):
            raise Refusal(f"commit {u.sha[:7]} '{u.subject}' on {goal} carries no Unit, Suite and Mutation lines: "
                          "every commit of a goal branch comes through this door.")
    read = shell.danger("--base", need(shell.git("merge-base", f"origin/{MAIN}", tip)), "--head", tip, "--subject", NEUTRAL)
    if not units or read.returncode:
        raise Refusal(f"{goal} holds no unit commit, or its diff could not be read (scripts/danger.py).")
    body = compose_goal_body(number, [task.text for task in tasks], units, read_signals(read.stdout.rstrip("\n")))
    ran(shell.gh("pr", "create", "--base", MAIN, "--head", goal, "--title", f"goal(#{number}): {issue.title}", "--body", body))


def main(argv: list[str] | None = None, shell: Shell | None = None) -> int:
    def work() -> None:
        args = parse(sys.argv[1:] if argv is None else list(argv))
        (open_goal if args.open else publish)(args, shell or Shell())
    return pr_door.guarded("pr-open", USAGE, work)


if __name__ == "__main__":
    sys.exit(main())

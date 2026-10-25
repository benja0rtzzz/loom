"""pr_open — the one door for a goal's work to reach its branch on origin, and for the goal's PR to open.

Run through scripts/pr-open.sh (the name scripts/tracker-guard.sh denies raw `gh pr create` for) from a unit's worktree. A unit is one
commit: the staged change, committed with its suite and mutation as trailer lines (`Unit: <its branch>` finds it again), put on the tip of
the goal's branch `goal/<N>-<slug>` (a goal's first unit makes it from main) and pushed with --force-with-lease; no PR opens. The covered
checklist lines are ticked through tracker.sh and the unit's review verdict (scripts/danger.py over its diff alone) is printed. `--amend`
replaces the unit's commit and replays the ones above it. `--open` folds the branch into one commit, the goal's description and a `Unit:` line
each, and opens the goal's PR once, when every line is ticked, with a generated body that pr-land.sh squash-merges as main's one commit. Then
an `--amend` folds the fix into that commit; a PR opened with several, or a goal commit with units above it, is folded by the amend and pushed once with the
fix (ADR 0015 rule 1). A header the diff contradicts is refused, and so is a unit that touches how we work unless the goal carries the `gates` label.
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
from pr_door import (LANDING_SLOT, VERIFIED_SLOT, Failed, Proc, Refusal, Scratch, Shell, Signals, Usage, closing, hold_line, lf, need, ran, relay,
                     text_of, word_count)

GATES_LABEL = "gates"
MAIN = "main"
MAX_COVERS = 8
MAX_WRITTEN_WORDS = 250
MAX_SUITE = 120
MAX_MUTATION = 200
MAX_COVER = 200
MAX_COMMIT_WORDS = 120  # .githooks/commit-msg `_MAX_BODY_WORDS`: the hook counts the lines this door adds to the body too
MAX_SLUG = 40

USAGE = """usage:
  pr-open.sh <issue-number> --msg-file <f> --suite <line> --mutation <line> --covers <line> [--covers <line> ...] [--amend]
    publish a unit: commit the staged change, put the commit on the goal branch, push it, tick the covered lines.
    --suite:       the result of the tests run on the change (the landing runs the full suite), e.g. "212 passed".
    --mutation:    the one change that made your main test fail, and the test.
    --covers:      a checklist line of the goal issue this unit finishes (up to 8), whole or its start; an --amend needs none.
    --amend:       rework a bounced unit: replace its commit, keep the ones above it (once the PR is open: fold the fix into its one commit).
    The written parts (--covers, the commit body) are capped together in words (MAX_WRITTEN_WORDS, above).
  pr-open.sh <issue-number> --open     fold the goal's branch into one commit and open its PR, once, when every line is ticked.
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
        elif flag in ("--msg-file", "--suite", "--mutation", "--covers"):
            value = next(rest, None)
            if value is None:
                raise Usage
            if flag == "--covers":
                args.covers.append(value)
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
                                          ("--covers", args.covers), ("--amend", args.amend)) if value]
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
    for line in args.covers:
        one_line("--covers", line, MAX_COVER)
    if len(args.covers) > MAX_COVERS:
        raise Refusal(f"--covers is given {len(args.covers)} times, cap is {MAX_COVERS}: a unit finishes a few checklist lines.")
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


def check_written(covers: list[str], change: str) -> None:
    c, ch = word_count(*covers), word_count(change)
    if c + ch > MAX_WRITTEN_WORDS:
        raise Refusal(f"the unit's written parts are {c + ch} words, cap is {MAX_WRITTEN_WORDS} (Covers {c}, Change {ch}).\n"
                      "  The Unit, Suite and Mutation lines the door adds are not counted here: cut the commit body or the covers.")


def compose_message(message: str, args: Args, unit: str) -> str:
    """The commit as it lands on the goal branch: the worker's message, then one paragraph of trailer lines (`Unit:` finds it again)."""
    lines = [f"Unit: {unit}", f"Suite: {args.suite.strip()}", f"Mutation: {args.mutation.strip()}"]
    return re.sub(r"\A(?:[ \t\v\f]*\n)+", "", message).rstrip() + "\n\n" + "\n".join(lines) + "\n"


def check_composed(composed: str) -> None:
    """The commit as it will land on the goal branch: its words, and no closing keyword (GitHub closes the issue a merged commit names)."""
    if (words := word_count(composed.split("\n", 1)[1])) > MAX_COMMIT_WORDS:
        raise Refusal(f"the commit body is {words} words with the Unit, Suite and Mutation lines the door adds, cap is "
                      f"{MAX_COMMIT_WORDS} (.githooks/commit-msg): cut {words - MAX_COMMIT_WORDS} words from it.")
    if found := closing(composed):
        raise Refusal(f"the commit message says '{found}', and GitHub would close that issue when the goal's PR merges: say `Refs #N`.")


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
    goal: str = ""  # the goal's one commit has `Goal:` and a `Unit:` line each, not Suite and Mutation
    names: tuple[str, ...] = field(default=(), compare=False)
    message: str = field(default="", compare=False, repr=False)


def unit_commit(sha: str, message: str) -> UnitCommit:
    trailers = trailers_of(message)
    first = lambda key: next((value for name, value in trailers if name == key), "")  # noqa: E731
    return UnitCommit(sha, header_of(message), first("Unit"), first("Suite"), first("Mutation"), first("Goal"),
                      tuple(value for name, value in trailers if name == "Unit"), message)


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
    """The body with each covered line's box ticked, and the text of those ticked now: only boxes change (the tracker's exempt edit)."""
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
    """(branch, tip) of the goal's branch on origin, whatever its slug, None before a first unit; origin's main and that branch are fetched."""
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
    mine: UnitCommit | None  # for an --amend, the unit's commit on the branch, or the goal's one commit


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
    if (opened := goal_pr(shell, goal, args.issue)) and not args.amend:
        raise Refusal(f"goal #{args.issue} is demo-ready: every line is ticked and its PR #{opened['number']} is open, so no new unit is published "
                      "(an --amend reworks one).")
    all_units = read_units(shell, tip) if tip else []
    units = [u for u in all_units if unit in u.names]  # the goal's commit names every unit it folded, not only its first
    if not args.amend:
        if units:
            raise Refusal(f"unit '{unit}' is already on {goal} ({units[0].sha[:7]}).\n  Reworking a bounced unit is: stage the fix, then rerun with --amend.")
        if ahead := int(need(shell.git("rev-list", "--count", f"{target}..HEAD"))):
            raise Refusal(f"this branch holds {ahead} commit(s) {target} lacks.\n"
                          "  A unit is one commit, made by this door from the staged change: start its worktree from the goal branch's tip.")
        return Where(goal, tip, target, None)
    if not tip:
        raise Refusal(f"--amend: origin holds no branch for goal #{args.issue}, so unit '{unit}' has no commit to rework.")
    if one := folded(all_units, args.issue) or (fold(shell, issue, args.issue, goal, tip, all_units) if opened or any(u.goal for u in units) else None):
        return Where(goal, tip, target, one)  # (a PR opened with several commits, or a goal commit with units above it: folded here, pushed with the fix)
    if len(units) != 1:
        raise Refusal(f"--amend: {goal} holds {len(units)} commits of unit '{unit}'; an --amend replaces exactly one.")
    return Where(goal, tip, target, units[0])


def fold(shell: Shell, issue: Issue, number: str, goal: str, tip: str, units: list[UnitCommit]) -> UnitCommit:
    """The branch's tree as one commit on its fork from main (ADR 0015 rule 1), made here and pushed by the caller; a commit the door did not make is refused."""
    door_made(units, goal, number)
    body = compose_goal_body(number, [t.text for t in checklist(issue.body)], decided_of(issue.body)).split("\n\n## Decision\n", 1)[0]
    text = f"goal(#{number}): {issue.title}\n\n{body}\n\n" + "".join(f"Unit: {n}\n" for n in dict.fromkeys(n for u in units for n in u.names)) + f"Goal: {number}"
    sha = need(shell.git("commit-tree", need(shell.git("rev-parse", f"{tip}^{{tree}}")), "-p", need(shell.git("merge-base", f"origin/{MAIN}", tip)), "-m", text))
    return unit_commit(sha, text)


def push_lease(shell: Shell, goal: str, tip: str, ref: str, where: Path | str = ".") -> None:
    """`ref` to origin's goal branch only while it is still at `tip`: a push that got there first stays, and nothing changes."""
    pushed = shell.git("-C", str(where), "push", "--quiet", f"--force-with-lease=refs/heads/{goal}:{tip}", "origin", f"{ref}:refs/heads/{goal}")
    if pushed.returncode:
        relay(Proc(0, "", pushed.stdout + pushed.stderr))
        raise Refusal(f"could not push {goal}: origin moved since I read it, or refused. Nothing was pushed; rerun.")


def rebuild(shell: Shell, scratch: Scratch, unit: str, where: Where, commit: str) -> str:
    """`commit` cherry-picked onto the target, or folded into the unit's commit (the ones above replayed) or the goal's one: a conflict refuses."""
    goal, tip, target, mine = where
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
        applied(git("cherry-pick", "-n", commit), f"onto the commit {mine.sha[:7]} on {goal}")
    if mine.goal:  # the goal's one commit: the fix in its tree, this unit among its `Unit:` lines
        kept = lf(mine.message).rstrip("\n")
        text = kept if unit in mine.names else f"\nUnit: {unit}\nGoal: ".join(kept.rpartition("\nGoal: ")[::2])
        return need(git("commit-tree", need(git("write-tree")), "-p", f"{mine.sha}^", "-m", text))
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
    if not args.amend and shell.git("diff", "--cached", "--quiet").returncode == 0:
        raise Refusal("nothing staged — stage the change first (git add).")
    check_written(args.covers, change_of(message))  # before gh or origin are asked anything
    issue = read_issue(shell, args.issue)
    with_ticks(issue.body, args.covers, args.issue)  # a covered line the issue does not hold refuses here, before anything is pushed
    composed = compose_message(message, args, unit)
    check_composed(composed)
    where = locate(args, shell, issue, unit)  # (a PR opened with several commits is folded here, after every refusal that needs no origin)

    scratch = Scratch(shell, "pr-open.")
    try:
        before = need(shell.git("rev-parse", "HEAD"))
        (scratch.dir / "message.txt").write_text(composed, encoding="utf-8", errors="surrogateescape")
        ran(shell.git("commit", "--quiet", "--allow-empty", "-F", str(scratch.dir / "message.txt")))
        try:
            unit_tip = rebuild(shell, scratch, unit, where, need(shell.git("rev-parse", "HEAD")))
            one = where.mine and where.mine.goal  # the verdict is over the fix alone, under the worker's header: the goal's has no type
            base = where.mine.sha if one else f"{unit_tip}^"
            read = shell.danger("--base", base, "--head", unit_tip, *(["--subject", header_of(message)] if one else []), cwd=scratch.wt)
            touched = shell.git("-C", str(scratch.wt), "diff", "--name-only", "--no-renames", "-z", base, unit_tip)
            if read.returncode or touched.returncode:
                raise Refusal("could not read the unit's diff (scripts/danger.py, git diff).")
            signals = read_signals(read.stdout.rstrip("\n"))
            gates_refusal([path for path in touched.stdout.split("\0") if path], issue.labels, args.issue, shell.beyond(scratch.wt, base, unit_tip))
            push_lease(shell, where.goal, where.tip, unit_tip if one else "HEAD", scratch.wt)
        except (Refusal, Failed, RuntimeError):
            shell.git("reset", "--quiet", "--soft", before)
            raise
        said = f"pr-open: {'amended' if args.amend else 'published'} unit '{unit}' as {unit_tip[:7]} on {where.goal}.\n"
        pr_door.emit(sys.stdout, said + "".join(f"{line}\n" for line in verdict_lines(signals)))
        tick(shell, scratch, args, unit, where.goal)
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


def decided_of(body: str) -> list[str]:
    """The goal issue's `## Decided` lines as typed (backslashes, `#N` and all): the real decisions its PR carries."""
    return [line.rstrip() for line in tracker.section(body, ("decided",)) if tracker.states(line)]


def folded(units: list[UnitCommit], number: str) -> UnitCommit | None:  # the goal's one commit, when the branch is nothing else
    return units[0] if len(units) == 1 and units[0].goal == number else None


def door_made(units: list[UnitCommit], goal: str, number: str) -> None:
    if bad := next((u for u in units if not (u.unit and ((u.suite and u.mutation) or u.goal == number))), None):
        raise Refusal(f"commit {bad.sha[:7]} '{bad.subject}' on {goal} carries no Unit, Suite and Mutation lines: "
                      "every commit of a goal branch comes through this door.")


def compose_goal_body(number: str, texts: list[str], decided: list[str]) -> str:
    """The goal PR's body, once, nothing per unit: `Refs`, never `Closes` (the goal closes at demo acceptance), what Loom now does, the real
    decisions (`## Decided`), `## Decision` for the landing's lines alone and the one Verified line pr-land.sh fills."""
    ruled = "## Decided\n" + "".join(f"{line}\n" for line in decided) + "\n" if decided else ""
    return (f"Refs #{number}\n\n## What Loom now does\n" + "\n".join(f"- {text}" for text in texts)
            + f"\n\n{ruled}## Decision\n{LANDING_SLOT}\n\n## Verified\n{VERIFIED_SLOT}")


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
    pr, units = goal_pr(shell, goal, number), (read_units(shell, tip) if found else [])
    if pr and folded(units, number):
        raise Refusal(f"goal #{number}'s PR is already open: #{pr.get('number')} (open) {pr.get('url')}\n  Its body was generated once, when it opened.")
    if not found:
        raise Refusal(f"origin holds no branch for goal #{number}: no unit has been published.")
    if not units:
        raise Refusal(f"{goal} holds no unit commit.")
    body = compose_goal_body(number, [task.text for task in tasks], decided_of(issue.body))
    if found := closing(body):
        raise Refusal(f"goal #{number}'s checklist or Decided lines say '{found}', and GitHub would close that issue when the goal merges: say `Refs #N`.")
    if not folded(units, number):  # a PR opened with several commits is folded, and stays the PR
        one = fold(shell, issue, number, goal, tip, units)
        push_lease(shell, goal, tip, one.sha)
        pr_door.emit(sys.stdout, f"pr-open: folded the {len(units)} commit(s) of {goal} into one, {one.sha[:7]}.\n")
    if not pr:
        ran(shell.gh("pr", "create", "--base", MAIN, "--head", goal, "--title", f"goal(#{number}): {issue.title}", "--body", body))


def main(argv: list[str] | None = None, shell: Shell | None = None) -> int:
    def work() -> None:
        args = parse(sys.argv[1:] if argv is None else list(argv))
        (open_goal if args.open else publish)(args, shell or Shell())
    return pr_door.guarded("pr-open", USAGE, work)


if __name__ == "__main__":
    sys.exit(main())

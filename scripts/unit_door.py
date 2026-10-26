"""unit_door — the unit door: a unit's staged change becomes one commit on a goal's local branch, and nothing leaves this checkout.

Run through scripts/unit.sh from a unit's worktree. A unit is one commit: the staged change, committed with its suite and
mutation as trailer lines (`Unit: <its branch>` finds it again), put on the tip of the goal's local branch `goal/<N>-<slug>` (a
goal's first unit makes it from main) by a leased local move (`git update-ref`). No push, no fetch, no PR: the landing door
(scripts/land_door.py) folds the goal's units into one main commit, and the maintainer pushes after the demo (ADR 0015). The
covered checklist lines are ticked through tracker.sh and the unit's critical verdict (scripts/danger.py over its diff alone)
is printed. `--amend` replaces the unit's commit and replays the ones above it. A header the diff contradicts is refused, and
so is a unit that touches how we work unless the goal carries the `gates` label, and a goal already pushed takes no unit.
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

import danger
import door
import tracker
from door import (Failed, Proc, Refusal, Scratch, Shell, Signals, Usage, closing, hold_line, lf, need, ran, relay,
                     text_of, word_count)

GATES_LABEL = "gates"
MAIN = "main"
ZERO = "0" * 40  # the old value of a ref that does not exist yet: `git update-ref` creates it only when given this
MAX_COVERS = 8
MAX_WRITTEN_WORDS = 250
MAX_SUITE = 120
MAX_MUTATION = 200
MAX_COVER = 200
MAX_COMMIT_WORDS = 120  # .githooks/commit-msg `_MAX_BODY_WORDS`: the hook counts the lines this door adds to the body too
MAX_SLUG = 40

USAGE = """usage:
  unit.sh <issue-number> --msg-file <f> --suite <line> --mutation <line> --covers <line> [--covers <line> ...] [--amend]
    publish a unit: commit the staged change as the unit's one commit on the goal's local branch goal/<N>-<slug>, tick the covered lines.
    --suite:       the result of the tests run on the change (the landing runs the full suite), e.g. "212 passed".
    --mutation:    the one change that made your main test fail, and the test.
    --covers:      a checklist line of the goal issue this unit finishes (up to 8), whole or its start; an --amend needs none.
    --amend:       rework a bounced unit: replace its commit, keep the ones above it.
    The written parts (--covers, the commit body) are capped together in words (MAX_WRITTEN_WORDS, above).
    Nothing is pushed or fetched, and no PR is opened: the goal lands locally through scripts/land.sh.
"""


@dataclass
class Args:
    issue: str
    msg: str = ""
    amend: bool = False
    suite: str = ""
    mutation: str = ""
    covers: list[str] = field(default_factory=list)


def parse(argv: list[str]) -> Args:
    """The arguments as given; a flag the door does not know (`--open` among them), or one that lacks its value, is its usage."""
    if not argv:
        raise Usage
    if not re.fullmatch("[0-9]+", argv[0]):
        raise Refusal(f"issue must be a number, got '{argv[0]}'.")
    args, rest = Args(argv[0]), iter(argv[1:])
    for flag in rest:
        if flag == "--amend":
            args.amend = True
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
    """The commit as it will land on the goal branch: its words, and no closing keyword (a pushed commit that names an issue closes it)."""
    if (words := word_count(composed.split("\n", 1)[1])) > MAX_COMMIT_WORDS:
        raise Refusal(f"the commit body is {words} words with the Unit, Suite and Mutation lines the door adds, cap is "
                      f"{MAX_COMMIT_WORDS} (.githooks/commit-msg): cut {words - MAX_COMMIT_WORDS} words from it.")
    if found := closing(composed):
        raise Refusal(f"the commit message says '{found}', and GitHub would close that issue once the goal reaches origin: say `Refs #N`.")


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
    goal: str = ""  # a landed goal commit's `Goal:` trailer (goal_base reads it); a unit commit has none
    names: tuple[str, ...] = field(default=(), compare=False)
    message: str = field(default="", compare=False, repr=False)


def unit_commit(sha: str, message: str) -> UnitCommit:
    trailers = trailers_of(message)
    first = lambda key: next((value for name, value in trailers if name == key), "")  # noqa: E731
    return UnitCommit(sha, header_of(message), first("Unit"), first("Suite"), first("Mutation"), first("Goal"),
                      tuple(value for name, value in trailers if name == "Unit"), message)


def read_commits(stdout: str) -> list[UnitCommit]:
    """`git log --reverse -z --format=%H%n%B` output, each commit read as unit_commit reads one."""
    return [unit_commit(sha, lf(message)) for sha, _, message in (r.partition("\n") for r in stdout.split("\0") if r.strip("\n"))]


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
        raise Refusal(f"--covers '{cover}' names {len(found)} checklist lines of goal #{number}, not one: nothing is published. Give a line of "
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
    found = door.read_signals(text)
    if found.refused:
        raise Refusal(f"the header contradicts the diff: {found.refused}.")
    return found


def verdict_lines(signals: Signals) -> list[str]:
    flags = [flag for flag in signals.flags if flag.strip()]
    return ["critical: " + "; ".join(flags) if flags else "critical: none",
            *(hold_line(letter, sentence) for letter, sentence in signals.holds if f"{letter}{sentence}".strip())]


def gates_refusal(paths: list[str], labels: list[str], issue: str, beyond: tuple | list = ()) -> None:
    """Gate changes come only from a goal opened for them; how we work is danger.py's one table (prose holds, referee code flags)."""
    work = sorted(sum(danger.work_paths(paths, beyond), []))
    if work and GATES_LABEL not in labels:
        raise Refusal(f"this unit changes how we work ({', '.join(work)}), and goal #{issue} is not opened for gate changes (no '{GATES_LABEL}' label).\n"
                      "  A gate changes only from a goal opened for it: stop and report to the governor; do not route around the gate.")


def local_goal(shell: Shell, number: str) -> tuple[str, str] | None:
    """(branch, tip) of the goal's local branch, whatever its slug, None before a first unit. Several refuse."""
    done = shell.git("for-each-ref", "--format=%(refname) %(objectname)", f"refs/heads/goal/{number}-*")
    if done.returncode:
        raise Refusal("could not list the local goal branches.")
    found = [(m[1], m[2]) for line in done.stdout.splitlines() if (m := re.fullmatch(rf"refs/heads/(goal/{number}-[^/ ]+) ([0-9a-f]{{40}})", line))]
    if len(found) > 1:
        raise Refusal(f"several local branches hold goal #{number} ({', '.join(name for name, _ in found)}): remove the others and rerun.")
    return found[0] if found else None


def goal_base(shell: Shell, number: str) -> str:
    """The sha a goal's units start from: local main's tip, or main's parent once main's tip is this goal's own landed commit
    (its `goal(#N): ` header and `Goal: N` trailer, ADR 0015)."""
    main = need(shell.git("rev-parse", "--verify", f"refs/heads/{MAIN}"))
    landed = unit_commit(main, need(shell.git("log", "-1", "--format=%B", main)))
    if landed.subject.startswith(f"goal(#{number}): ") and landed.goal == number:
        return need(shell.git("rev-parse", f"{main}^"))
    return main


def pushed(shell: Shell, number: str) -> bool:
    """Whether origin's main, as this clone last saw it (`refs/remotes/origin/main`, never fetched here), holds this goal's landed commit."""
    ref = f"refs/remotes/origin/{MAIN}"
    if shell.git("rev-parse", "--verify", "-q", ref).returncode:
        return False
    done = shell.git("log", "--reverse", "-z", "--format=%H%n%B", "--fixed-strings", f"--grep=goal(#{number}): ", ref)
    if done.returncode:
        raise Refusal("could not read origin's main.")
    return any(c.subject.startswith(f"goal(#{number}): ") and c.goal == number for c in read_commits(done.stdout))


def read_units(shell: Shell, tip: str, base: str = MAIN) -> list[UnitCommit]:
    """The commits of `<base>..<tip>`, oldest first: the goal's units above its base."""
    done = shell.git("log", "--reverse", "-z", "--format=%H%n%B", f"{base}..{tip}")
    if done.returncode:
        raise Refusal("could not read the commits of the goal branch.")
    return read_commits(done.stdout)


def door_made(units: list[UnitCommit], goal: str, number: str) -> None:
    """Every commit of a goal branch carries the trailers this door writes (Unit, Suite, Mutation): a commit it did not make is refused."""
    if bad := next((u for u in units if not (u.unit and u.suite and u.mutation)), None):
        raise Refusal(f"commit {bad.sha[:7]} '{bad.subject}' on {goal} carries no Unit, Suite and Mutation lines: "
                      f"every commit of goal #{number} comes through this door.")


class Where(NamedTuple):
    goal: str
    tip: str  # "" before a goal's first unit
    target: str  # the sha a first publish is cut from: the goal's base (main's tip, or its parent once landed), else the goal's tip
    mine: UnitCommit | None  # for an --amend, the unit's commit on the branch


def locate(args: Args, shell: Shell, issue: Issue, unit: str) -> Where:
    if pushed(shell, args.issue):
        raise Refusal(f"goal #{args.issue} is pushed: a follow-up is a new goal.")
    found = local_goal(shell, args.issue)
    goal, tip = found if found else (f"goal/{args.issue}-{slug_of(issue.title)}", "")
    base = goal_base(shell, args.issue)
    target = tip or base
    all_units = read_units(shell, tip, base) if tip else []
    if all_units:
        door_made(all_units, goal, args.issue)
    units = [u for u in all_units if unit in u.names]  # the goal's commits name every unit they hold, not only its first
    if not args.amend:
        if units:
            raise Refusal(f"unit '{unit}' is already on {goal} ({units[0].sha[:7]}).\n  Reworking a bounced unit is: stage the fix, then rerun with --amend.")
        if ahead := int(need(shell.git("rev-list", "--count", f"{target}..HEAD"))):
            raise Refusal(f"this branch holds {ahead} commit(s) {goal if tip else MAIN} lacks.\n"
                          "  A unit is one commit, made by this door from the staged change: start its worktree from the goal branch's tip.")
        return Where(goal, tip, target, None)
    if not tip:
        raise Refusal(f"--amend: no local branch holds goal #{args.issue}, so unit '{unit}' has no commit to rework.")
    if len(units) != 1:
        raise Refusal(f"--amend: {goal} holds {len(units)} commits of unit '{unit}'; an --amend replaces exactly one.")
    return Where(goal, tip, target, units[0])


def move_goal(shell: Shell, goal: str, old: str, new: str) -> None:
    """The goal's local branch moves to `new` only while it is still at `old` (ZERO to create): a move that lost the race changes nothing."""
    moved = shell.git("update-ref", f"refs/heads/{goal}", new, old)
    if moved.returncode:
        relay(Proc(0, "", moved.stdout + moved.stderr))
        raise Refusal("the goal branch moved since I read it: nothing changed; rerun.")


def rebuild(shell: Shell, scratch: Scratch, unit: str, where: Where, commit: str) -> str:
    """`commit` cherry-picked onto the goal's base or tip, or folded into the unit's commit (the ones above replayed): a conflict refuses.
    Returns the unit's commit; the scratch worktree's HEAD is the goal's new tip."""
    goal, tip, target, mine = where
    scratch.add(mine.sha if mine else target)
    git = lambda *a: shell.git("-C", str(scratch.wt), *a)  # noqa: E731

    def applied(done: Proc, what: str) -> None:
        if done.returncode:
            relay(Proc(0, "", done.stdout + done.stderr))
            raise Refusal(f"unit '{unit}' does not apply cleanly {what}: the worker restages against the goal branch and the "
                          "governor republishes. Nothing was changed.")

    if mine is None:
        applied(git("cherry-pick", "--ff", commit), f"onto {goal if tip else MAIN}")
        return need(git("rev-parse", "HEAD"))
    if shell.git("diff", "--quiet", f"{commit}^", commit).returncode:  # the fix has a change to fold in
        applied(git("cherry-pick", "-n", commit), f"onto the commit {mine.sha[:7]} on {goal}")
    ran(git("commit", "--quiet", "--amend", "--allow-empty", "-C", commit))
    unit_tip = need(git("rev-parse", "HEAD"))
    if mine.sha != tip:
        applied(git("cherry-pick", f"{mine.sha}..{tip}"), f"under the commits above it on {goal}")
    return unit_tip


def publish(args: Args, shell: Shell) -> None:
    """Every refusal comes before the goal branch moves and leaves the worktree as it was (the commit made here undone, the change staged again)."""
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
    check_written(args.covers, change_of(message))  # before gh is asked anything
    issue = read_issue(shell, args.issue)
    with_ticks(issue.body, args.covers, args.issue)  # a covered line the issue does not hold refuses here, before anything moves
    composed = compose_message(message, args, unit)
    check_composed(composed)
    where = locate(args, shell, issue, unit)

    scratch = Scratch(shell, "unit.")
    try:
        before = need(shell.git("rev-parse", "HEAD"))
        (scratch.dir / "message.txt").write_text(composed, encoding="utf-8", errors="surrogateescape")
        ran(shell.git("commit", "--quiet", "--allow-empty", "-F", str(scratch.dir / "message.txt")))
        try:
            unit_tip = rebuild(shell, scratch, unit, where, need(shell.git("rev-parse", "HEAD")))
            head = need(shell.git("-C", str(scratch.wt), "rev-parse", "HEAD"))
            base = f"{unit_tip}^"  # the verdict is over the unit's own change
            read = shell.danger("--base", base, "--head", unit_tip, cwd=scratch.wt)
            touched = shell.git("-C", str(scratch.wt), "diff", "--name-only", "--no-renames", "-z", base, unit_tip)
            if read.returncode or touched.returncode:
                raise Refusal("could not read the unit's diff (scripts/danger.py, git diff).")
            signals = read_signals(read.stdout.rstrip("\n"))
            gates_refusal([path for path in touched.stdout.split("\0") if path], issue.labels, args.issue, shell.beyond(scratch.wt, base, unit_tip))
            move_goal(shell, where.goal, where.tip or ZERO, head)
        except (Refusal, Failed, RuntimeError):
            shell.git("reset", "--quiet", "--soft", before)
            raise
        said = f"unit: {'amended' if args.amend else 'published'} unit '{unit}' as {unit_tip[:7]} on {where.goal}.\n"
        door.emit(sys.stdout, said + "".join(f"{line}\n" for line in verdict_lines(signals)))
        tick(shell, scratch, args, unit, where.goal)
    finally:
        scratch.close()


def tick(shell: Shell, scratch: Scratch, args: Args, unit: str, goal: str) -> None:
    body, now = with_ticks(read_issue(shell, args.issue).body, args.covers, args.issue)
    if not now:
        return
    (scratch.dir / "issue-body.md").write_text(body, encoding="utf-8", errors="surrogateescape")
    done = shell.run([door.HERE / "tracker.sh", "edit", args.issue, "--body-file", scratch.dir / "issue-body.md"])
    relay(done)
    if done.returncode:
        raise Refusal(f"unit '{unit}' is on {goal}, but ticking its boxes on #{args.issue} failed: rerun with --amend and the same --covers to tick them.")


def decided_of(body: str) -> list[str]:
    """The goal issue's `## Decided` lines as typed (backslashes, `#N` and all): the real decisions the landed commit carries."""
    return [line.rstrip() for line in tracker.section(body, ("decided",)) if tracker.states(line)]


def main(argv: list[str] | None = None, shell: Shell | None = None) -> int:
    def work() -> None:
        args = parse(sys.argv[1:] if argv is None else list(argv))
        publish(args, shell or Shell())
    return door.guarded("unit", USAGE, work)


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""The decisions of the tracker door: the contract a goal issue or a milestone text must meet, the caps, and the
grammar of `scripts/tracker.sh`, which is a thin wrapper that runs this file.

Stdlib only, run by the wrapper the way the other doors run scripts/danger.py (`uv run --offline --no-project
--python '>=3.11' python`). Every decision is a function of text or of gh's answer, so the tests call them in
process; gh is the one outside call, made by `Door.gh` with the binary named by `GH` (default `gh`).
`main(argv, env, out, err)` is the whole door: it returns the exit status (0 done, 1 refused, 2 usage).
Raw tracker writes are denied by scripts/tracker-guard.sh, which lets only the wrapper through; the gh calls made
here run inside the process, so that guard never sees them.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import NamedTuple, TextIO

# `create`, `lint`, `edit` and `close` take the type they handle right after the verb (a goal unless `milestone` is said).
#
# goal: the one kind of issue. A finding or follow-up is a checklist line on it, never an issue.
#   - its sections are SECTIONS (a checklist line states its proof). `## Schema`, optional, names a schema change's entries: a body
#     that states one is filed with GATES_LABEL, or edited to gain one only on a goal that has it; an edit refuses a label flag naming it.
#   - a body takes at most MAX_EDITS edits. An edit that changes only task-list boxes (`[ ]` <-> `[x]`) is exempt, and
#     is verified by comparing the old body with the new one, never taken on the caller's word. Rulings live in
#     bodies, batched per edit (the goal issue's ## Decided); a 4th edit is the maintainer's call.
#   - it is filed under a theme (`--milestone <theme>`) or, on purpose, outside any (`--no-milestone`): exactly one.
#   - at most MAX_OPEN_GOALS issues are open at once, repo-wide, so that the goals open together work in separate
#     areas. There are no comments: text goes in the issue body, or in the goal commit's message (scripts/land.sh writes it).
# milestone: a theme, holding as many goals as it needs, its text as MILESTONE_MARKERS says. At most MAX_OPEN_MILESTONES are
#   open at once. GitHub keeps no edit history for a milestone: no edit cap.
MAX_TITLE = 60
MAX_WORDS = 400
MAX_EDITS = 3
STALE_DAYS = 14
MAX_MILESTONE_WORDS = 500
MAX_OPEN_MILESTONES = 2
MAX_OPEN_GOALS = 4
WHY_MIN = 200
GATES_LABEL = "gates"  # the name unit_door.py reads on a goal
GH_TIMEOUT = 60  # seconds a gh call may take: a hung one is killed, never waited for

# A word is a run of ASCII non-whitespace, counted alike by this door, the commit hook and the unit and landing doors
# (docs/protocols/module-routine.md, Issues and bodies); `str.split` would split on a no-break space too.
WORD = re.compile(r"[^ \t\n\r\f\v]+")

# A goal issue's sections, each as the lowercase names a heading is matched by (the first is the one shown).
SECTIONS = (("why",), ("rules that must hold",), ("checklist",), ("tricky cases to test",), ("never",),
            ("done", "definition of done"))
# The markers a milestone's text carries: the marker, whether it is required (exactly once, followed by text; the
# others at most once) and what follows it. A change of shape is an edit here: the check and its messages read this.
MILESTONE_MARKERS = (("**Open:**", True, "the goals open now"), ("**Next:**", True, "the goals after, in order"),
                     ("**Not yet in a goal:**", False, "what waits for a goal"))

USAGE = """  tracker.sh create goal      --title <t> --body-file <f> (--milestone <theme> | --no-milestone) [gh args...]
  tracker.sh create milestone --title <t> --body-file <f>   # a theme: Open and Next goals, no checklist
  tracker.sh lint   goal <file>         # check a goal body without sending
  tracker.sh lint   milestone <file>    # check a milestone text without sending
  tracker.sh edit   [goal] <number> --body-file <f> [--title <t>] [--milestone <theme>]
  tracker.sh edit   milestone <title> --body-file <f> [--title <new title>]   # its text, and its title
  tracker.sh close  [goal] <number>     # posts nothing: there are no comments
  tracker.sh close  milestone <title>   # refused while a goal in it is open
  tracker.sh move   <number> <milestone title>   # move an existing issue into a milestone
  tracker.sh edits  <number> [--count]  # edit history the cap reads
  tracker.sh stale  [days]              # surface untouched open issues"""


class Refusal(Exception):
    """The door refuses: the message goes to stderr as `tracker: <message>` and the status is 1."""


class Usage(Exception):
    """The arguments do not parse: the usage lines of `verb` (all of them without one), status 2."""

    def __init__(self, verb: str = "", problem: str = ""):
        super().__init__(problem)
        self.verb, self.problem = verb, problem


def usage_text(verb: str = "", problem: str = "") -> str:
    """What a bad invocation prints: the problem, then the usage of the verb, or the whole of it."""
    lines = [f"tracker: {problem}"] if problem else []
    shown = [line for line in USAGE.splitlines() if line.startswith(f"  tracker.sh {verb} ")] if verb else USAGE.splitlines()
    return "\n".join([*lines, "usage:", *shown]) + "\n"


# --- reading a body ----------------------------------------------------------------------------------------
# A body is read the same way by every check. A heading is a `## ` line outside a code fence, matched whole
# (`## Whydah` is not `## Why`, and a heading shown in a fenced example is not a heading); a trailing `(remark)` or
# `:` is no part of its name. CRLF is read as LF. The shape is the tracker's: `## ` headings and `- [ ]` task lines
# (`*` and `+` bullets are task lines too). A brief kept outside the tracker is another document and is not linted.

_FENCE = re.compile(r" *(`{3,}|~{3,})")
_HEADING = re.compile(r" {0,3}##[ \t]+[^ \t]")
_TASK = re.compile(r"[ \t]*[-*+][ \t]+\[[ xX]\]")
_BOXED = re.compile(r"[ \t]*(?:[-*+]|[0-9]+[.)])[ \t]+\[[ xX]\]")
_LISTED = re.compile(r"[ \t]*(?:[-*+]|[0-9]+[.)])[ \t]")
_BULLET = re.compile(r"[ \t]*(?:[-*+]|[0-9]+[.)])[ \t]+(?:\[[ xX]\][ \t]*)?")
_PROOF = re.compile(r"(?:^|[^a-z0-9_])proof(?:[^a-z0-9_]|$)")
_DENIED_PROOF = re.compile(r"(?:^|[^a-z0-9_])(?:no|without|not|missing|lacks|lacking) +(?:[a-z]+ +)?proof(?:[^a-z0-9_]|$)")
_NO_PROOF = re.compile(r"proof *: *(?:none|tbd|todo|n/a|pending|missing)(?:[^a-z0-9_]|$)")
_ISSUE_REF = re.compile(r"#[0-9]+")
_LABEL = re.compile(r"--label(?:=(.*))?|-l(?:=?(.+))?", re.S)  # gh's own spellings: `--label V`, `--label=V`, `-l V`, `-lV`, `-l=V`
_LABEL_EDIT = re.compile(r"--(?:add|remove)-label(?:=(.*))?", re.S)  # `gh issue edit`'s: `--add-label V`, `--remove-label=V`
_LOWER = {ord(c): ord(c) + 32 for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"}  # ASCII only: a Kelvin sign is no `k`


def _fold(text: str) -> str:
    """A name read as gh may match it, and wider: NFKC and case-folded, so `gate` plus U+017F or a fullwidth `gates` is `gates`."""
    return unicodedata.normalize("NFKC", text).casefold()


def lines_of(text: str) -> list[str]:
    """The lines of a text with a trailing CR taken off each; a final newline ends a line, it starts none."""
    parts = text.split("\n")
    if parts and parts[-1] == "":
        parts.pop()
    return [part[:-1] if part.endswith("\r") else part for part in parts]


def count_words(text: str) -> int:
    return len(WORD.findall(text))


def fenced(lines: Sequence[str]):
    """(line, fenced) for each line: fenced for a fence line and every line inside one. A fence closes with its own
    mark, as long as it opened, and nothing after it."""
    inside, mark, size = False, "", 0
    for line in lines:
        found = _FENCE.match(line)
        if not found:
            yield line, inside
            continue
        run = found.group(1)
        if not inside:
            inside, mark, size = True, run[0], len(run)
        elif run[0] == mark and len(run) >= size and not line[found.end():].strip(" \t"):
            inside = False
        yield line, True


def heading_of(line: str) -> str:
    """The text of a `## ` heading line, or "" for any other line."""
    if not _HEADING.match(line):
        return ""
    return line.lstrip(" ")[2:].lstrip(" \t").rstrip(" \t")


def name_of(heading: str) -> str:
    """A heading's name: one trailing `(remark)`, then one trailing `:`, off; ASCII lowercase, blanks squeezed."""
    heading = re.sub(r"[ \t]*\([^)]*\)$", "", heading, count=1)
    heading = re.sub(r"[ \t]*:$", "", heading, count=1)
    return re.sub(r"[ \t]+", " ", heading.translate(_LOWER))


def headings(text: str) -> list[tuple[str, str]]:
    """Each heading outside a fence as (name, the heading's text), in order."""
    return [(name_of(h), h) for line, f in fenced(lines_of(text)) if not f and (h := heading_of(line))]


def section(text: str, names: Sequence[str], keep_fenced: bool = False) -> list[str]:
    """The lines under every heading of one of `names`, up to the next heading; the fenced lines only on request."""
    inside, found = False, []
    for line, f in fenced(lines_of(text)):
        if not f and (h := heading_of(line)):
            inside = name_of(h) in names
        elif inside and (keep_fenced or not f):
            found.append(line)
    return found


def says_proof(text: str) -> bool:
    """The word "proof", whole and not negated ("no proof", "without proof", "proof: none")."""
    text = text.translate(_LOWER)
    return bool(_PROOF.search(text)) and not _DENIED_PROOF.search(text) and not _NO_PROOF.search(text)


def states(line: str) -> bool:
    """A line that says something: more than list markers, boxes, comments and punctuation."""
    found = _BULLET.match(line)
    line = line[found.end():] if found else line
    line = re.sub(r"[ \t]+", "", re.sub(r"<!--[^>]*-->", "", line))
    return bool(re.search(r"[A-Za-z0-9]", line) or re.search(r"[^ -~]", line))


def _shown(names: Sequence[str]) -> str:
    return f"'## {names[0][:1].upper()}{names[0][1:]}'"


# --- the checks of a goal body: each refuses (Refusal) or passes; a warning is returned, never raised ------------

def check_title(title: str) -> None:
    if not title:
        raise Refusal("--title is required.")
    if len(title) > MAX_TITLE:
        raise Refusal(f"title is {len(title)} characters, cap is {MAX_TITLE}: a title names the goal, the body explains it.")


def check_words(text: str, cap: int, what: str, hint: str) -> None:
    words = count_words(text)
    if words > cap:
        raise Refusal(f"{what} is {words} words, cap is {cap}.\n  {hint}")


def check_sections(text: str) -> None:
    have = {name for name, _ in headings(text)}
    missing = "".join(" " + _shown(names) for names in SECTIONS if not have.intersection(names))
    if missing:
        raise Refusal(f"""body is missing required section(s):{missing}
  the contract is: ## Why / ## Rules that must hold / ## Checklist / ## Tricky cases to test /
  ## Never / ## Done (## Decided, ## Open and ## Schema optional). A heading is a line of exactly two #
  outside a code fence, named whole.""")
    if any("schema" in _fold(name) and name != "schema" for name in have):
        raise Refusal("a spec names its schema entries under '## Schema': a heading that names the schema otherwise hides them from the gates check.")


def check_sections_state(text: str) -> None:
    """Every section states something: a heading with nothing under it is a promise, not a section. The checklist
    is read by `check_checklist`."""
    empty = "".join(" " + _shown(names) for names in SECTIONS
                    if names != ("checklist",) and not any(states(line) for line in section(text, names, True)))
    if empty:
        raise Refusal(f"""section(s) state nothing:{empty}
  a heading needs text under it (the contract: Why / Rules that must hold / Checklist /
  Tricky cases to test / Never / Done).""")


def checklist_items(text: str) -> list[tuple[bool, str]]:
    """Each task line of the checklist as (whether it states its proof, the line). A task line wraps onto the lines
    under it and a proof there counts for it; a blank line, or a list line no deeper than the task, ends it."""
    items: list[tuple[bool, str]] = []
    item = first = ""
    indent = 0
    for line in section(text, ("checklist",)):
        if _TASK.match(line):
            if item:
                items.append((says_proof(item), first))
            item = first = line
            indent = re.search(r"[-*+]", line).start() + 1
        elif not item:
            continue
        elif not line.strip(" \t"):
            items.append((says_proof(item), first))
            item = ""
        elif _LISTED.match(line) and re.search(r"[-*+0-9]", line).start() + 1 <= indent:
            items.append((says_proof(item), first))
            item = ""
        else:
            item += " " + line
    if item:
        items.append((says_proof(item), first))
    return items


def check_checklist(text: str) -> None:
    """The checklist holds task-list lines, each stating its proof, the test that fails without it: the word in the
    heading covers its lines (as in "## Checklist (each line's proof: a test that fails without it)"), otherwise each
    line carries its own. The word is whole and not negated: "waterproof" and "(no proof yet)" state none."""
    items = checklist_items(text)
    if not items:
        raise Refusal("## Checklist holds no task-list line (- [ ] ...): a goal's progress is its ticked boxes.")
    if says_proof(next(h for name, h in headings(text) if name == "checklist")):
        return
    bare = next((line for proves, line in items if not proves), "")
    if bare:
        raise Refusal(f"""a checklist line states no proof: '{bare}'
  Name the test that fails without it (on real data wherever real data exists), on the line, or
  once in the heading: ## Checklist (each line's proof: a test that fails without it).""")


def check_pointers(text: str) -> None:
    """Ephemeral carriers die with their run; a tracked pointer to one is a dangling reference from the day it is
    written (.githooks/commit-msg rejects the same in commit prose)."""
    if "docs/briefs/" in text:
        raise Refusal("""body points at docs/briefs/ — an ephemeral carrier, and that folder is gone.
  State the decision inline, or cite an ADR (docs/decisions/) that outlives the run.""")


def _refs(lines: Sequence[str]) -> str:
    return " ".join(sorted(set(_ISSUE_REF.findall("\n".join(lines)))))


def check_independence(text: str) -> list[str]:
    """An issue whose Done cannot be verified, or whose open questions cannot be decided, without another open
    issue is a slice of one, and slicing makes a tracker where nothing closes until nearly everything does. A
    reference in `## Done` refuses (a definition of done must be observable alone); one in `## Open` is usually the
    same question twice but occasionally honest, so it warns. Why and the other sections may name neighbours."""
    refs = _refs(section(text, ("done", "definition of done"), True))
    if refs:
        raise Refusal(f"""## Done references another issue: {refs}
  A definition of done must be independently observable. If you cannot tell
  this is finished without checking {refs}, it is not a separate work item —
  it is a slice of one. Fold it in and make the parent an area, or restate
  Done as something you can verify on its own.""")
    refs = _refs(section(text, ("open",), True))
    if not refs:
        return []
    return [f"""tracker: WARNING — ## Open references another issue: {refs}
  An open question that another issue decides is usually the same
  question wearing two hats. If {refs} settles it, these are one
  area. Proceeding — but say why they are genuinely separable."""]


def warn_thin_why(text: str) -> list[str]:
    """A thin Why reads as a work order, not history: a judgment the lint cannot make, so it warns, never refuses."""
    length = len("\n".join(section(text, ("why",), True)).rstrip("\n"))
    if length >= WHY_MIN:
        return []
    return [f"""tracker: WARNING — ## Why is {length} chars (history bar is ~{WHY_MIN}).
  A thin Why reads as a work order, not history — say what happened
  and what breaks without this. Proceeding; this is a smell, not a gate."""]


def schema_entries(text: str) -> list[str]:
    """The lines under `## Schema` that state something (a fence is no heading; a heading with nothing under it names none)."""
    return [line.strip() for line in section(text, ("schema",), True) if not _FENCE.match(line) and states(line)]


def lint_goal(text: str) -> list[str]:
    """Refuse a goal body that breaks the contract; else return its warnings."""
    check_words(text, MAX_WORDS, "body", """A spec is a goal's Why / Rules that must hold / Checklist / Tricky cases / Never /
  Done; evidence belongs in the goal commit's message or govlog with a line here.""")
    check_sections(text)
    check_checklist(text)
    check_sections_state(text)
    check_pointers(text)
    return check_independence(text) + warn_thin_why(text)


# --- a milestone's text: judged whole, every check says what it found and the text is refused once ---------------

# A letter or digit of any script counts as one (`é#5` is a name with a hash, not a reference): `\W` is no letter,
# digit or underscore, and `[^\W_]` is a letter or digit.
_RE_BARE = re.compile(r"(?:^|(?![&/])\W)#[0-9]+")
_RE_REPO = re.compile(r"(?:^|(?![./:-])\W)[^\W_](?:[^\W_]|-)*/[\w.-]+#[0-9]+")
_RE_URL = re.compile(r"(?:^|(?!-)[\W_])github[.]com/[\w.-]+/[\w.-]+/(?:issues|pull)/[0-9]+")


def _reference(line: str) -> str:
    """An issue or PR reference a line holds: `#12`, `owner/repo#12` or a github.com issues or pull URL. A heading
    (`# Title`), an entity (`&#123;`) and a URL fragment (`README.md#install`) are not."""
    for pattern in (_RE_BARE, _RE_REPO, _RE_URL):
        if found := pattern.search(line):
            return re.sub(r"^[^#A-Za-z0-9]", "", found.group(0))
    return ""


def milestone_shape(text: str) -> list[str]:
    """What a milestone's text holds that it must not (a task line, an issue or PR number) and the markers it must
    (`MILESTONE_MARKERS`), one problem each. Every line is read, fenced or not: a theme shows no code."""
    problems, tasks, refs, task, first = [], 0, 0, "", ""
    lines = lines_of(text)
    for line in lines:
        if _BOXED.match(line):
            tasks, task = tasks + 1, task or line
        if ref := _reference(line):
            refs, first = refs + 1, first or ref
    if tasks:
        shown = task.lstrip(" \t")
        shown = shown[:40] + "..." if len(shown) > 40 else shown
        problems.append(f"{tasks} task line{'' if tasks == 1 else 's'}, the first '{shown}': a checklist belongs in a goal "
                        "issue, where each line names its proof.")
    if refs:
        problems.append(f"{refs} issue or PR reference{'' if refs == 1 else 's'}, the first '{first}': a milestone names "
                        "its goals by title, not by number.")
    whole = "".join(line + "\n" for line in lines)
    found = [(m.start(), mark) for mark, _, _ in MILESTONE_MARKERS for m in re.finditer(re.escape(mark), whole)]
    for mark, required, held in MILESTONE_MARKERS:
        count = sum(1 for _, other in found if other == mark)
        if required and count != 1:
            problems.append(f"'{mark}' appears {count} times, and a milestone has it exactly once, followed by {held}.")
        elif not required and count > 1:
            problems.append(f"'{mark}' appears {count} times, and a milestone has it at most once.")
    for at, mark in found:
        stop = min([other for other, _ in found if other > at], default=len(whole))
        if not any(states(line) for line in whole[at + len(mark):stop].split("\n")):
            held = next(held for name, _, held in MILESTONE_MARKERS if name == mark)
            problems.append(f"'{mark}' is followed by no text: name {held} after it.")
    return problems


def lint_milestone(text: str) -> None:
    """Refuse a milestone text once, with all its problems. A check that stops at its first finding is one line."""
    problems = []
    for check in (lambda: check_words(text, MAX_MILESTONE_WORDS, "milestone description",
                                      "A milestone holds its theme's text; each goal's spec lives in its goal issue."),
                  lambda: check_pointers(text)):
        try:
            check()
        except Refusal as stop:
            problems.append(re.sub("  +", " ", str(stop).replace("\n", " ")))
    problems += milestone_shape(text)
    if problems:
        raise Refusal("milestone text is refused:\n" + "\n".join(f"  - {problem}" for problem in problems))


# --- edits: a body's history, and the edits that count -----------------------------------------------------------

def _squash(text: str, unticked: bool = False) -> str:
    """The lines of a body, CRs off and trailing blank lines dropped; with every task-list box unticked on request."""
    lines = [line[:-1] if line.endswith("\r") else line for line in text.rstrip("\n").split("\n")]
    if unticked:
        lines = [re.sub(r"^([ \t\r\v\f]*[-*+][ \t\r\v\f]+)\[[xX ]\]", r"\1[ ]", line) for line in lines]
    while lines and not lines[-1].strip(" \t"):
        lines.pop()
    return "\n".join(lines)


def same_body(old: str, new: str) -> bool:
    """The same text, whatever the CRLF or the blank lines at its end."""
    return _squash(old) == _squash(new)


def tick_only(old: str, new: str) -> bool:
    """True when two bodies differ, and only in task-list boxes (`[ ]` <-> `[x]`)."""
    return not same_body(old, new) and _squash(old, True) == _squash(new, True)


def real_edits(total: int) -> int:
    """`userContentEdits` lists the original revision as a node once a body has been edited at all (one `gh pr edit`
    reads totalCount 2, a never-edited PR reads 0): that snapshot is no edit."""
    return total - 1 if total > 0 else 0


class Thread(NamedTuple):
    """An issue or PR as the edit-history read returns it: its type, its body, GitHub's edit count and the revisions
    fetched (newest first, each the whole body as of that revision)."""
    kind: str
    body: str
    total: int
    revisions: list[str]


def counted_body_edits(thread: Thread) -> int:
    """Body edits that count against the cap. Edit i is judged against its predecessor, revision i+1 (the first edit
    against the original); a revision that changed only boxes is exempt. A list longer than the page fetched hides
    its oldest revisions: the oldest one seen has no predecessor in view and counts, and so does every hidden one
    but the original."""
    seen, counted = len(thread.revisions), 0
    for i, current in enumerate(thread.revisions):
        if i + 1 < seen:
            if tick_only(thread.revisions[i + 1], current):
                continue
        elif thread.total <= seen:
            continue  # the original, last of a complete list
        counted += 1
    return counted + (thread.total - seen - 1 if thread.total > seen else 0)


def check_body_edit(number: str, counted: int) -> None:
    if counted >= MAX_EDITS:
        raise Refusal(f"""#{number}'s body already took {counted} edits (cap {MAX_EDITS}; edits that only tick boxes are exempt).
  Findings and follow-ups are checklist lines already, and rulings batch into one edit
  of ## Decided. A goal that needs another edit is the maintainer's call: raise the
  cap on purpose, or split the goal.""")


def thread_of(data: object) -> Thread | None:
    """The thread out of `gh api graphql`'s answer, or None when it is no issue or PR (or its history is unreadable)."""
    try:
        found = data["data"]["repository"]["issueOrPullRequest"]  # type: ignore[index]
        edits = found["userContentEdits"]
        total, revisions = edits["totalCount"], [raw_json(node["diff"]) for node in edits["nodes"]]
    except (KeyError, TypeError):
        return None
    if not isinstance(found, dict) or type(total) is not int:
        return None
    return Thread(raw_json(found.get("__typename")), raw_json(found.get("body")), total, revisions)


def raw_json(value: object) -> str:
    """A JSON value as `jq -r` prints it: a string as it is, any other as JSON."""
    return value if isinstance(value, str) else json.dumps(value)


# --- what is open (read from GitHub) -------------------------------------------------------------------------------

def open_list(noun: str, text: str) -> list[dict]:
    """The list gh served for what is open; anything else fails closed."""
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
        raise Refusal(f"could not read an open-{noun} count (got '{text[:80]}').")
    return data


def issue_line(item: dict) -> str:
    return f"#{raw_json(item.get('number'))} {raw_json(item.get('title'))}"


def milestone_line(item: dict) -> str:
    return raw_json(item.get("title"))


def names_open(items: Sequence[dict], line: Callable[[dict], str]) -> str:
    return "\n".join(f"  - {line(item)}" for item in items)


def refuse_at_cap(noun: str, cap: int, text: str, line: Callable[[dict], str], why: str) -> None:
    """Refuse when the list already holds the cap, naming what is open so the maintainer sees what to close."""
    items = open_list(noun, text)
    if len(items) >= cap:
        raise Refusal(f"{len(items)} open {noun}s (cap {cap} at once): {why}\n  open now:\n{names_open(items, line)}")


def milestone_number(text: str, title: str) -> str:
    """The number of the open milestone titled exactly `title`, from gh's list; else a refusal naming the open ones."""
    items = open_list("milestone", text)
    for item in items:
        if item.get("title") == title and item.get("number") not in (None, False):
            return raw_json(item["number"])
    raise Refusal(f"no open milestone is titled '{title}'. open now:\n{names_open(items, milestone_line) or '  (none)'}")


# --- the door: gh, and the streams -----------------------------------------------------------------------------

class Result(NamedTuple):
    rc: int
    out: str
    err: str


THREAD_FIELDS = "body userContentEdits(first: 100) { totalCount nodes { diff } }"
THREAD_QUERY = f"""query($owner: String!, $name: String!, $number: Int!) {{
  repository(owner: $owner, name: $name) {{
    issueOrPullRequest(number: $number) {{ __typename ... on Issue {{ {THREAD_FIELDS} }} ... on PullRequest {{ {THREAD_FIELDS} }} }}
  }}
}}"""


class Door:
    """One invocation: the environment gh runs in, the binary `GH` names, and the two streams. Nothing is kept
    between invocations; no temp file is made (gh's stderr is captured apart from its answer by the process call)."""

    def __init__(self, env: Mapping[str, str] | None = None, out: TextIO | None = None, err: TextIO | None = None):
        self.env = dict(os.environ if env is None else env)
        self.binary = self.env.get("GH") or "gh"
        self.out, self.err = out or sys.stdout, err or sys.stderr

    def say(self, text: str) -> None:
        self.out.write(text + "\n")
        self.out.flush()

    def warn(self, text: str) -> None:
        self.err.write(text + "\n")
        self.err.flush()

    def gh(self, *args: str) -> Result:
        """gh's status, its answer and its stderr, kept apart (a notice gh prints beside the answer, such as an
        upgrade hint, is no part of it). A call that outlasts GH_TIMEOUT is killed and fails with status 124."""
        try:
            done = subprocess.run([self.binary, *args], capture_output=True, env=self.env, stdin=subprocess.DEVNULL, timeout=GH_TIMEOUT)
        except subprocess.TimeoutExpired:
            write = args[:2] in (("issue", "create"), ("issue", "edit"), ("issue", "close")) or "--method" in args
            return Result(124, "", f"tracker: {self.binary} timed out after {GH_TIMEOUT:g}s{' (a write may have landed: read before retrying)' * write}\n")
        except OSError as failure:
            reason = "command not found" if isinstance(failure, FileNotFoundError) else failure.strerror
            return Result(127, "", f"tracker: {self.binary}: {reason}\n")
        rc = done.returncode if done.returncode >= 0 else 128 - done.returncode
        return Result(rc, done.stdout.decode("utf-8", "surrogateescape"), done.stderr.decode("utf-8", "surrogateescape"))

    def relay(self, *args: str) -> int:
        """A gh call whose output is the caller's: both streams passed on, its status returned."""
        done = self.gh(*args)
        self.out.write(done.out)
        self.err.write(done.err)
        self.out.flush()
        self.err.flush()
        return done.rc

    def read(self, what: str, *args: str) -> str:
        """gh's answer, trailing newlines off, or a refusal carrying its stderr."""
        done = self.gh(*args)
        if done.rc != 0:
            raise Refusal(f"could not read {what}: {done.err.rstrip(chr(10))}")
        return done.out.rstrip("\n")

    def labels(self, number: str) -> list[str]:
        """An issue's label names in lowercase, read now: an answer that lists none is a refusal, never an assumed label."""
        text = self.read(f"#{number}'s labels", "issue", "view", number, "--json", "labels")
        try:
            return [str(item["name"]).translate(_LOWER) for item in json.loads(text)["labels"]]
        except (ValueError, KeyError, TypeError):
            raise Refusal(f"could not read #{number}'s labels (got '{text[:80]}').") from None

    def repo(self) -> str:
        """The current repo as owner/name. gh's stderr is passed on as it came."""
        done = self.gh("repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner")
        self.err.write(done.err)
        if done.rc != 0:
            raise Refusal("could not resolve the current repo (gh repo view failed).")
        return done.out.rstrip("\n")

    def thread(self, number: str) -> Thread:
        """An issue or PR with its body and the history of its edits: one read, two gh calls (`gh api graphql` is
        POST-shaped, so scripts/tracker-guard.sh refuses it when an agent types it; this call is the door's own)."""
        failed = f"could not read #{number}'s edit history: "
        repo = self.gh("repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner")
        if repo.rc != 0:
            raise Refusal(failed + (repo.err + "tracker: could not resolve the current repo (gh repo view failed).\n").rstrip("\n"))
        name = repo.out.rstrip("\n")
        answer = self.gh("api", "graphql", "-f", f"query={THREAD_QUERY}", "-f", f"owner={name.partition('/')[0]}",
                         "-f", f"name={name.rpartition('/')[2]}", "-F", f"number={number}")
        if answer.rc != 0:
            raise Refusal(failed + (repo.err + answer.err).rstrip("\n"))
        try:
            found = thread_of(json.loads(answer.out))
        except ValueError:
            found = None
        if found is None:
            raise Refusal(f"#{number} is not an issue or PR in this repo, or its history could not be read.")
        return found

    def milestones(self) -> tuple[str, str]:
        """The current repo and the open milestones as gh serves them."""
        repo = self.repo()
        return repo, self.read("the open milestones", "api", f"repos/{repo}/milestones?state=open&per_page=100")

    def find_milestone(self, title: str) -> tuple[str, str]:
        """(repo, number) of the open milestone with this title, found in one read of the open milestones."""
        if not title:
            raise Refusal("the milestone title must be non-empty.")
        repo, text = self.milestones()
        return repo, milestone_number(text, title)

    def patch_milestone(self, repo: str, number: str, *fields: str) -> None:
        done = self.gh("api", "--method", "PATCH", f"repos/{repo}/milestones/{number}", *fields, "-q", ".number")
        if done.rc != 0:
            raise Refusal(f"milestone #{number} was not changed:\n  {(done.out + done.err).rstrip(chr(10))}")


def read_file(path: str) -> str:
    """A file's text; a name that is no file is a refusal."""
    if not Path(path).is_file():
        raise Refusal(f"no such file: {path}")
    try:
        return Path(path).read_bytes().decode("utf-8", "surrogateescape")
    except OSError as failure:
        raise Refusal(f"could not read {path}: {failure.strerror}") from failure


# --- the verbs -----------------------------------------------------------------------------------------------------

_NUMBER = re.compile(r"[0-9]+")
_SPELLING = "use --title <t>: the title cap reads only that form."
_MILESTONE_SPELLING = "use --milestone <title>: the door reads only that form."


def _number(text: str, verb: str, noun: str = "an issue number") -> str:
    if not _NUMBER.fullmatch(text):
        raise Refusal(f"{verb}: expected {noun}, got '{text}'.")
    return text


def _lint(door: Door, args: list[str]) -> int:
    kind = args[0] if args else ""
    if kind not in ("goal", "milestone"):
        raise Usage("lint", "lint takes a type: goal or milestone")
    if len(args) != 2:
        raise Usage("lint")
    text = read_file(args[1])
    if kind == "goal":
        for warning in lint_goal(text):
            door.warn(warning)
        door.say(f"tracker: body passes the contract ({count_words(text)}/{MAX_WORDS} words).")
    else:
        lint_milestone(text)
        door.say(f"tracker: milestone text passes the contract ({count_words(text)}/{MAX_MILESTONE_WORDS} words).")
    return 0


def _create_goal(door: Door, args: list[str]) -> int:
    """Every issue is a goal issue and a pull request is not one, so the count is `gh issue list`'s. --milestone and
    --title are gh's own flags and are forwarded as they came; --no-milestone is this door's, and is not."""
    body = milestone = title = ""
    no_milestone = False
    forward: list[str] = []
    labels: list[str] = []
    for i, arg in enumerate(args):
        following = args[i + 1] if i + 1 < len(args) else ""
        if (found := _LABEL.fullmatch(arg)) and args[max(i - 1, 0)] not in ("--title", "--body-file", "--milestone"):  # their values are no flags
            labels += _fold(next(v for v in (*found.groups(), following) if v is not None)).split(",")
        elif arg == "--body-file":
            body = following
        elif arg == "--title":
            title = following
        elif arg == "-t" or arg.startswith("--title="):
            raise Refusal(_SPELLING)
        elif arg in ("--tracker", "--parent", "--standalone"):
            raise Refusal(f"""{arg} is gone: there is one kind of issue, a declared goal's goal issue
  (--milestone <theme>). A backlog item, sub-task, finding or follow-up is a checklist
  line on its goal issue (docs/protocols/module-routine.md, Goals and units).""")
        elif arg == "-m" or arg.startswith("--milestone="):
            raise Refusal(_MILESTONE_SPELLING)
        elif arg == "--milestone":
            milestone = following
            if not milestone:
                raise Refusal("--milestone takes a milestone title.")
        elif arg == "--no-milestone":
            no_milestone = True
            continue
        forward.append(arg)
    if not body:
        raise Refusal("--body-file is required (compose in a file, not inline).")
    check_title(title)
    if no_milestone and milestone:
        raise Refusal("--milestone and --no-milestone exclude each other: a goal is filed under one theme, or outside any on purpose.")
    if not no_milestone and not milestone:
        raise Refusal("""an issue is a declared goal's goal issue: --milestone <theme> names its theme,
  or --no-milestone files it outside any, on purpose.
  A finding or follow-up is a checklist line on the goal issue (scripts/tracker.sh edit
  <goal> --body-file <f>), not an issue (docs/protocols/module-routine.md, Goals and units).""")
    for warning in lint_goal(text := read_file(body)):
        door.warn(warning)
    if schema_entries(text) and GATES_LABEL not in labels:
        raise Refusal(f"the spec names schema entries (## Schema), so file the goal with --label {GATES_LABEL} (module-routine.md, Goals and units).")
    refuse_at_cap("issue", MAX_OPEN_GOALS, door.read("the open issues", "issue", "list", "--state", "open", "--limit", "100",
                                                     "--json", "number,title"), issue_line,
                  "goals open together work in separate areas, repo-wide; close one (scripts/tracker.sh close <number>) before filing another.")
    return door.relay("issue", "create", *forward)


def _two_values(args: list[str], accepted: Sequence[str], verb: str, only: str) -> dict[str, str]:
    """`--title` and `--body-file` with their values, as `create milestone` and `edit milestone` take them."""
    given: dict[str, str] = {}
    i = 0
    while i < len(args):
        if args[i] in accepted:
            if i + 1 >= len(args):
                raise Refusal(f"{args[i]} takes a value.")
            given[args[i]] = args[i + 1]
            i += 2
        elif args[i] == "-t" or args[i].startswith("--title="):
            raise Refusal(_SPELLING)
        else:
            raise Usage(verb, only)
    return given


def _create_milestone(door: Door, args: list[str]) -> int:
    """`gh` has no `milestone create`, so creation is a REST POST; GitHub refuses a duplicate title itself, and that
    refusal is surfaced verbatim. The text is linted whole before anything is read, and nothing is posted when it fails."""
    given = _two_values(args, ("--title", "--body-file"), "create", "create milestone takes only --title and --body-file")
    body, title = given.get("--body-file", ""), given.get("--title", "")
    if not body:
        raise Refusal("--body-file is required (compose in a file, not inline).")
    check_title(title)
    lint_milestone(read_file(body))
    repo, text = door.milestones()
    refuse_at_cap("milestone", MAX_OPEN_MILESTONES, text, milestone_line,
                  "a theme holds as many goals as it needs, so close one before opening another.")
    done = door.gh("api", "--method", "POST", f"repos/{repo}/milestones", "-f", f"title={title}", "-F", f"description=@{body}",
                   "-q", ".number")
    if done.rc != 0:
        raise Refusal(f"milestone '{title}' was not created (duplicate title, or no access):\n  {(done.out + done.err).rstrip(chr(10))}")
    door.say(f"tracker: milestone #{done.out.strip()} '{title}' created.")
    return 0


def _create(door: Door, args: list[str]) -> int:
    kind = args[0] if args else ""
    if kind == "goal":
        return _create_goal(door, args[1:])
    if kind == "milestone":
        return _create_milestone(door, args[1:])
    raise Usage("create", "create takes a type: goal or milestone")


def _edit_milestone(door: Door, title: str, args: list[str]) -> int:
    """Its text, linted whole as at creation, and its title under the same cap. Nothing is read or PATCHed when
    either fails. No edit cap: GitHub keeps no history of a milestone."""
    given = _two_values(args, ("--title", "--body-file"), "edit", "edit milestone takes only --body-file and --title")
    body = given.get("--body-file", "")
    if not body:
        raise Refusal("--body-file is required.")
    if "--title" in given:
        check_title(given["--title"])
    lint_milestone(read_file(body))
    repo, number = door.find_milestone(title)
    door.patch_milestone(repo, number, "-F", f"description=@{body}", *(["-f", f"title={given['--title']}"] if "--title" in given else []))
    door.say(f"tracker: milestone #{number} '{given.get('--title') or title}' edited.")
    return 0


def _edit(door: Door, args: list[str]) -> int:
    if args[:1] == ["milestone"]:
        if len(args) < 2:
            raise Usage("edit")
        return _edit_milestone(door, args[1], args[2:])
    if args[:1] == ["goal"]:
        args = args[1:]
    if len(args) < 3:
        raise Usage("edit")
    number, rest = _number(args[0], "edit"), args[1:]
    body = ""
    for i, arg in enumerate(rest):
        following = rest[i + 1] if i + 1 < len(rest) else ""
        if arg == "--body-file":
            body = following
        elif arg == "--title":
            check_title(following)
        elif arg == "-t" or arg.startswith("--title="):
            raise Refusal(_SPELLING)
        elif arg == "-m" or arg.startswith("--milestone="):
            raise Refusal(_MILESTONE_SPELLING)
        elif (found := _LABEL_EDIT.fullmatch(arg)) and GATES_LABEL in re.split(  # a quoted or spaced name is read as gh's CSV reads it, and more
                r'[\s,"]+', _fold(following if found[1] is None else found[1])):
            raise Refusal(f"the '{GATES_LABEL}' label is the maintainer's to add or remove, on GitHub: an edit may not name it.")
    if not body:
        raise Refusal("--body-file is required.")
    new = read_file(body)
    thread = door.thread(number)
    if same_body(thread.body, new):
        raise Refusal(f"#{number}'s body is unchanged: nothing to edit.")
    if tick_only(thread.body, new):
        # Only boxes changed: exempt from the cap and from the size lint, so a body written before a cap existed can still be ticked.
        door.say(f"tracker: #{number}: only task-list boxes change; exempt from the edit cap.")
    else:
        for warning in lint_goal(new):
            door.warn(warning)
        check_body_edit(number, counted_body_edits(thread))
        if set(schema_entries(new)) - set(schema_entries(thread.body)) and GATES_LABEL not in door.labels(number):
            raise Refusal(f"#{number} lacks '{GATES_LABEL}': an edit cannot add schema entries until the maintainer adds it (an agent cannot after filing).")
    return door.relay("issue", "edit", number, *rest)


def _close_milestone(door: Door, args: list[str]) -> int:
    """A theme closes when its goals are done, so it is refused while an issue in it is open."""
    if len(args) != 1:
        raise Usage("close")
    title = args[0]
    repo, number = door.find_milestone(title)
    items = open_list("issue", door.read(f"the open issues of milestone '{title}'", "issue", "list", "--state", "open",
                                         "--milestone", title, "--limit", "100", "--json", "number,title"))
    if items:
        raise Refusal(f"""milestone '{title}' still holds {len(items)} open issue(s): a theme closes when its goals are done.
  open now:
{names_open(items, issue_line)}""")
    door.patch_milestone(repo, number, "-f", "state=closed")
    door.say(f"tracker: milestone #{number} '{title}' closed.")
    return 0


def _close(door: Door, args: list[str]) -> int:
    # A closing rationale would be a comment, and there are none: why a goal is done is its Done and the units that covered it.
    if args[:1] == ["milestone"]:
        return _close_milestone(door, args[1:])
    if args[:1] == ["goal"]:
        args = args[1:]
    if len(args) != 1:
        raise Usage("close")
    number = _number(args[0], "close")
    if (rc := door.relay("issue", "close", number)) != 0:
        return rc
    door.say(f"tracker: closed #{number}.")
    return 0


def _move(door: Door, args: list[str]) -> int:
    if len(args) != 2:
        raise Usage("move")
    number = _number(args[0], "move")
    if not args[1]:
        raise Refusal("move: the milestone title must be non-empty.")
    if (rc := door.relay("issue", "edit", number, "--milestone", args[1])) != 0:
        return rc
    door.say(f"tracker: #{number} moved into milestone '{args[1]}'.")
    return 0


def _edits(door: Door, args: list[str]) -> int:
    if not args:
        raise Usage("edits")
    number = _number(args[0], "edits", "an issue or PR number")
    count_only = args[1:2] == ["--count"]
    if len(args) != (2 if count_only else 1):
        raise Usage("edits")
    thread = door.thread(number)
    counted = counted_body_edits(thread)
    if count_only:
        door.say(str(counted))
    else:
        door.say(f"#{number} ({thread.kind}): body {real_edits(thread.total)} edits, {counted} count against the cap of {MAX_EDITS}")
    return 0


def _stale(door: Door, args: list[str]) -> int:
    days = (args[0] if args else "") or str(STALE_DAYS)
    door.say(f"open issues untouched for >{days}d (surfaced, never auto-closed):")
    door.relay("issue", "list", "--state", "open", "--limit", "200", "--json", "number,title,updatedAt,labels", "-q",
               f'.[] | select((now - (.updatedAt | fromdateiso8601)) > ({days} * 86400))\n'
               '            | "  #\\(.number)  \\(.updatedAt[0:10])  \\(.title)"')
    return 0  # a listing that fails is surfaced, never fatal


def _comment(door: Door, args: list[str]) -> int:
    raise Refusal("""there are no comments, on an issue or a PR.
  Text goes in the goal issue's body (a finding is a checklist line, a ruling goes in ## Decided),
  or in the goal commit's message, which scripts/land.sh writes; evidence goes in scripts/govlog.py.""")


VERBS: dict[str, Callable[[Door, list[str]], int]] = {
    "lint": _lint, "create": _create, "comment": _comment, "edit": _edit, "close": _close, "move": _move,
    "edits": _edits, "stale": _stale,
}


def main(argv: Sequence[str] | None = None, env: Mapping[str, str] | None = None, out: TextIO | None = None,
         err: TextIO | None = None) -> int:
    """Run one invocation: the exit status, 0 done, 1 refused, 2 usage (a gh status passes through)."""
    door = Door(env, out, err)
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        if not args or args[0] not in VERBS:
            raise Usage()
        if args[0] in ("edits", "move", "stale") and args[1:2] in (["goal"], ["milestone"]):
            raise Usage(args[0], f"{args[0]} takes no type")
        if args[0] in ("create", "edit") and "--" in args:
            raise Refusal("`--` is not taken: gh reads no flag after it, so a label there would be none.")
        return VERBS[args[0]](door, args[1:])
    except Refusal as stop:
        door.warn(f"tracker: {stop}")
        return 1
    except Usage as bad:
        door.err.write(usage_text(bad.verb, bad.problem))
        door.err.flush()
        return 2


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="surrogateescape")
    sys.exit(main())

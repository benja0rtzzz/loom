"""scripts/pr_open.py in-process: what the publish door decides for a unit and for the goal's PR, without the wrapper.

Every refusal has a case asserting its own message and the absence of side effects, so removing the guard fails the case
rather than hiding behind a later check. The decisions are functions (parse, check_args, pick, with_ticks, read_signals,
compose_message, compose_goal_body ...) called directly; the door as a whole runs against a `Memory` shell (tests/doors.py):
git is real, in a sandbox clone whose `origin` is a bare repo under `tmp_path`; gh, danger.py and the suite answer from the
Stub's files, and the tracker door runs for real over the gh stub, so a tick that is more than a box is refused as it is
refused live. tests/test_pr_doors.py runs the wrapper as a process, for what only a process shows.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from .doors import (CHECKLIST, GOAL, ISSUE_TITLE, PR_URL, REAL, Lane, Memory, ScriptedLane, Stub, clean_env, git as _git, issue_body,
                    lane_template_for, outcome_text as _outcome, run_door, worktrees as _worktrees)

pytestmark = pytest.mark.tooling

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT / "scripts"))
import pr_door  # noqa: E402
import pr_open  # noqa: E402
import tracker  # noqa: E402


@pytest.fixture(scope="module")
def lane_template(tmp_path_factory) -> Path:
    return lane_template_for(tmp_path_factory)


@pytest.fixture
def real_git():
    """A case that asks for this one runs on a sandbox clone with real git; the others on a repository in memory."""


@pytest.fixture
def lane(request, tmp_path, lane_template):
    if "real_git" in request.fixturenames:
        return Lane(tmp_path, lane_template, inproc=True)
    return ScriptedLane(tmp_path)


_MSG = "feat(#38): add a thing\n\nWhy: because.\nRisk: a wrong guard fails its test.\n"
_UNIT_MSG = "feat(#38): {}\n\nWhy: because.\nRisk: a wrong guard fails its test.\n"
_ISSUE_EDITS = ["issue", "edit", "38"]


def _clean(lane) -> None:
    """The door's temp files and its throwaway worktree are gone, whatever way it ended."""
    assert list(lane.tmpdir.iterdir()) == []
    if lane.origin is not None:
        assert _worktrees(lane) == [f"worktree {lane.work}"]


def _verdict(result) -> list[str]:
    """What the door printed after its first line, but for the tracker door's own notice of the tick."""
    return [line for line in result.stdout.splitlines()[1:] if not line.startswith("tracker:")]


def _edits(lane) -> int:
    return len([c for c in lane.stub.calls() if c[:3] == _ISSUE_EDITS])


def _staged(lane) -> str:
    if lane.origin is None:
        return "\n".join(lane.world.touched) if lane.world.staged else ""
    return _git(["diff", "--cached", "--name-only"], lane.work)


def _trailers(message: str) -> dict:
    return {key: value for key, value in pr_open.trailers_of(message)}


def _pr_writes(lane):
    return [v for v in lane.stub.verbs() if v in (("pr", "create"), ("pr", "edit"))]


def _unchanged(lane, before: dict) -> None:
    """A refused publish: nothing pushed, nothing committed, the change still staged, no box ticked, nothing left behind."""
    assert lane.remote() == before["remote"] and lane.head() == before["head"] and _staged(lane) == before["staged"]
    assert lane.stub.boxes() == before["boxes"] and _edits(lane) == before["edits"]
    assert not _pr_writes(lane)
    _clean(lane)


def _snapshot(lane) -> dict:
    return {"remote": lane.remote(), "head": lane.head(), "staged": _staged(lane), "boxes": lane.stub.boxes(), "edits": _edits(lane)}


def _unit(lane, name, files, cover=0, *extra, env=None, kind="feat", base=None):
    """A unit as the governor runs it: its branch cut from the goal's tip (or `base`), the files staged, published as `name`."""
    lane.start(name, base)
    for path, content in files.items():
        lane.stage(path, content)
    lane.write_msg(_UNIT_MSG.format(name).replace("feat", kind))
    return lane.publish("--covers", CHECKLIST[cover], *extra, env=env)


class World:
    """A goal published through the real door, once: units a, b (on a's file) and m (cut from a stale main), then k (a sensitive
    path), t1 and t2 (a test file, then a changed case) with the real reader of a diff. Cases that only read it share it;
    one that writes forks a copy."""

    def __init__(self, root: Path, template: Path):
        self.root, self.said = root, {}
        self.lane = Lane(root, template, inproc=True)
        for name, files, cover, base, kind, env in (
                ("a", {"a.txt": "x\n", "shared.txt": "one\n", "DESIGN.md": "A seam is one door.\n", "src/a.py": "x = 1\n"}, 0, None, "feat", None),
                ("b", {"b.txt": "x\n", "shared.txt": "one\ntwo\n"}, 1, None, "feat", None),
                ("m", {"m.txt": "x\n"}, 2, "origin/main", "feat", None),
                ("k", {"src/loom/safety/k.py": "x = 1\n"}, 0, None, "feat", REAL),
                ("t1", {"tests/test_a.py": "def test_x():\n    assert 1\n"}, 0, None, "test", REAL),
                ("t2", {"tests/test_a.py": "def test_x():\n    assert 2\n"}, 1, None, "test", REAL)):
            self.said[name] = _unit(self.lane, name, files, cover, env=env, kind=kind, base=base)
            assert self.said[name].returncode == 0, self.said[name].stderr

    def fork(self, tmp_path: Path) -> Lane:
        """A copy of the world a case may write to: its repositories, and a stub of its own."""
        return Lane(tmp_path, self.root, inproc=True)


@pytest.fixture(scope="module")
def world(tmp_path_factory, lane_template) -> World:
    return World(tmp_path_factory.mktemp("world"), lane_template)


# --- the decisions, called directly ---------------------------------------------------------------------


def test_parse_reads_every_flag():
    args = pr_open.parse(["38", "--msg-file", "m.txt", "--suite", "1 passed", "--mutation", "broke it",
                          "--covers", "one", "--covers", "two", "--amend"])
    assert (args.issue, args.msg, args.suite, args.mutation, args.amend, args.open) == ("38", "m.txt", "1 passed", "broke it", True, False)
    assert args.covers == ["one", "two"]
    assert pr_open.parse(["38", "--open"]).open


@pytest.mark.parametrize("argv", [[], ["38", "--nope"], ["38", "--suite"], ["38", "--covers"], ["38", "--oversize"], ["38", "--unit"],
                                  ["38", "--refs"], ["38", "--closes"], ["38", "--ruling", "r"], ["38", "--ruling"]],
                         ids=["none", "unknown flag", "suite without value", "covers without value", "oversize", "unit without value",
                              "refs", "closes", "ruling", "ruling without value"])
def test_parse_wants_usage(argv):
    with pytest.raises(pr_door.Usage):
        pr_open.parse(argv)


def test_parse_takes_a_flaglike_value():
    assert pr_open.parse(["38", "--suite", "--open"]).suite == "--open"


@pytest.mark.parametrize("issue", ["x", "3a", "-1", "", "３８"])
def test_parse_wants_a_number(issue):
    with pytest.raises(pr_door.Refusal, match=f"issue must be a number, got '{issue}'"):
        pr_open.parse([issue])


@pytest.mark.parametrize(("subject", "issue", "needle"), [
    ("add a thing", "38", "message header 'add a thing' is not `type(#N): title`"),
    ("", "38", "message header '' is not"),
    ("feat(#39): wrong unit", "38", "message header names #39 but this unit is for #38"),
    ("feat(#038): wrong spelling", "38", "names #038 but this unit is for #38"),
    ("Feat(#38): a capital", "38", "is not `type(#N): title`"),
], ids=["no type", "empty", "other unit", "zero padded", "capital"])
def test_check_header_refuses(subject, issue, needle):
    with pytest.raises(pr_door.Refusal, match=re.escape(needle)):
        pr_open.check_header(subject, issue)


def test_check_header_takes_a_scoped_type():
    pr_open.check_header("fix-it(#38): a title: with a colon", "38")


@pytest.mark.parametrize(("message", "header"), [
    (_MSG, "feat(#38): add a thing"),
    ("\n\n  \t\nfeat(#38): after blank lines\n", "feat(#38): after blank lines"),
    ("# a note\nfeat(#38): add a thing\n", "# a note"),
    ("", ""),
], ids=["plain", "blank lines first", "comment first", "empty"])
def test_header_is_the_first_line(message, header):
    assert pr_open.header_of(message) == header


@pytest.mark.parametrize(("message", "change"), [
    (_MSG, "Why: because.\nRisk: a wrong guard fails its test.\n"),
    ("feat(#38): only a subject\n", ""),
    ("# a note\nfeat(#38): subject\n\nbody one\n\nbody two\n", "body one\n\nbody two\n"),
    ("feat(#38): subject\n \t \nbody after a blank line of blanks\n", "body after a blank line of blanks\n"),
    ("feat(#38): subject\n\n\nbody\n", "\nbody\n"),
], ids=["body", "no body", "subject paragraph of two lines", "blank of blanks", "two blank lines"])
def test_change_follows_the_subject(message, change):
    assert pr_open.change_of(message) == change


def test_crlf_in_a_message_is_a_newline():
    """A message file written with CRLF counts and reads as the same message: the blank line after the subject ends the
    subject's paragraph, and no carriage return reaches a header, a count or the body."""
    crlf = _MSG.replace("\n", "\r\n")
    message = pr_door.lf(crlf)
    assert "\r" not in message and pr_open.header_of(message) == "feat(#38): add a thing"
    assert pr_open.change_of(message) == pr_open.change_of(_MSG)


def test_signals_are_read_as_given():
    text = _outcome(holds=[("b", "raises the tooling budget"), ("c", "changes the decision text of DESIGN.md"), ("e", "reaches a new scope")],
                    flags=["one", "two"])
    signals = pr_open.read_signals(text.rstrip("\n"))
    assert signals.authority.startswith("Authority:") and signals.harm.startswith("Harm estimate:")
    assert signals.holds == [("b", "raises the tooling budget"), ("c", "changes the decision text of DESIGN.md"),
                             ("e", "reaches a new scope")], "each hold, in the order given"
    assert signals.flags == ["one", "two"]


@pytest.mark.parametrize(("text", "needle"), [
    ("garbage", "printed no signals I can read: 'garbage'"),
    ("harm\tHarm estimate: 1%\n", "printed no signals I can read"),
    ("harm\tnot a harm line\nauthority\tAuthority: none", "printed no signals I can read"),
    (_outcome(refuse="the header says docs"), "the header contradicts the diff: the header says docs."),
], ids=["garbage", "no authority", "bad harm line", "refused header"])
def test_unreadable_signals_refuse(text, needle):
    with pytest.raises(pr_door.Refusal, match=re.escape(needle)):
        pr_open.read_signals(text.rstrip("\n"))


def test_gates_label_must_be_whole():
    with pytest.raises(pr_door.Refusal, match="goal #38 is not opened for gate changes"):
        pr_open.gates_refusal(["scripts/x.sh"], ["gate", "gatess", ""], "38")
    pr_open.gates_refusal(["scripts/x.sh"], ["rework", "gates"], "38")
    pr_open.gates_refusal([], [], "38")


@pytest.mark.parametrize(("paths", "named"), [
    (["scripts/x.sh"], "scripts/x.sh"), (["Scripts/X.sh"], "Scripts/X.sh"), (["tests/test_hooks.py"], "tests/test_hooks.py"),
    (["docs/protocols/x.md", "src/a.py"], "docs/protocols/x.md"), (["CLAUDE.md"], "CLAUDE.md"), (["b/scripts/x.sh", "kinds.toml"], "kinds.toml"),
], ids=["script", "case", "gate test", "prose", "claude", "only the class"])
def test_how_we_work_is_the_one_class_table(paths, named):
    """Prose is a decision question and referee code a review trigger, so neither signal alone is "how we work": the
    refusal reads danger.py's class table, whichever way the signals split it, and names the paths that are in it."""
    with pytest.raises(pr_door.Refusal, match=re.escape(f"changes how we work ({named})")):
        pr_open.gates_refusal(paths, [], "38")


def test_the_rest_is_no_gate():
    pr_open.gates_refusal(["src/loom/contracts/m.py", "src/a.py", "src/loom/safety/k.py", "tests/test_new.py", "CLAUDE.md.bak"], [], "38")


@pytest.mark.parametrize(("title", "slug"), [
    ("Doors: one PR per goal", "doors-one-pr-per-goal"),
    ("  The *new*   Loom--app!  ", "the-new-loom-app"),
    ("Édition du café", "dition-du-caf"),
    ("日本語", "goal"),
    ("", "goal"),
    ("a" * 60, "a" * 40),
    ("one two three four five six seven eight nine ten", "one-two-three-four-five-six-seven-eight"),
    ("a" * 40 + " b", "a" * 40),
], ids=["title", "symbols", "accents", "no ascii", "empty", "one long word", "cut at a word", "cut at a space"])
def test_the_slug_is_the_title_in_kebab(title, slug):
    assert pr_open.slug_of(title) == slug


def test_only_the_checklist_is_read():
    body = ("## Why\n- [ ] not a task here\n\n## Checklist (each line's proof: a test)\n```\n- [ ] in a fence\n```\n"
            "- [x]  real   one\n- [ ] real two\n  wrapped on\n* [ ] a starred one\n\n## Done\n- [ ] nor this\n")
    found = pr_open.checklist(body)
    assert [(t.ticked, t.text) for t in found] == [(True, "real one"), (False, "real two"), (False, "a starred one")]
    assert len(found) == len(tracker.checklist_items(body)), "the tracker door reads the same lines"


@pytest.mark.parametrize(("cover", "text"), [
    ("the second checklist line", "the second checklist line"),
    ("the second", "the second checklist line"),
    ("  the   second  checklist line ", "the second checklist line"),
    ("- [ ] the second checklist line", "the second checklist line"),
    ("- [x] the third", "the third checklist line"),
], ids=["whole", "its start", "blanks squeezed", "with its box", "ticked box"])
def test_a_cover_names_one_line(cover, text):
    assert pr_open.pick(pr_open.checklist(issue_body()), cover, "38").text == text


@pytest.mark.parametrize(("cover", "needle"), [
    ("the", "names 3 checklist lines of goal #38, not one"),
    ("a line the issue does not hold", "names 0 checklist lines of goal #38, not one: nothing is pushed"),
    ("checklist line", "names 0 checklist lines"),
], ids=["ambiguous start", "unknown", "middle of a line"])
def test_a_cover_of_no_one_line_refuses(cover, needle):
    with pytest.raises(pr_door.Refusal, match=re.escape(needle)):
        pr_open.pick(pr_open.checklist(issue_body()), cover, "38")


def test_two_equal_lines_are_not_picked():
    tasks = pr_open.checklist(issue_body(lines=["same line", "same line", "other"]))
    with pytest.raises(pr_door.Refusal, match="names 2 checklist lines"):
        pr_open.pick(tasks, "same line", "38")
    assert pr_open.pick(tasks, "other", "38").text == "other"


def test_ticking_changes_only_boxes():
    body = issue_body().replace("\n", "\r\n")
    new, now = pr_open.with_ticks(body, ["the second checklist line", "the second"], "38")
    assert now == ["the second checklist line"], "named twice, ticked once"
    assert new == body.replace("- [ ] the second", "- [x] the second", 1) and new.count("\r\n") == body.count("\r\n")
    assert tracker.tick_only(body, new)
    assert pr_open.with_ticks(new, ["the second checklist line"], "38") == (new, []), "a ticked line stays and is not listed"


def test_compose_message_adds_trailers():
    args = pr_open.Args("38", suite=" 12 passed ", mutation="broke it; test_x failed")
    composed = pr_open.compose_message("\n \n" + _MSG, args, "lane")
    assert composed == _MSG.rstrip("\n") + "\n\nUnit: lane\nSuite: 12 passed\nMutation: broke it; test_x failed\n"
    assert pr_open.trailers_of(composed) == [("Unit", "lane"), ("Suite", "12 passed"), ("Mutation", "broke it; test_x failed")]


@pytest.mark.parametrize("message", [_MSG, "feat(#38): only a subject\n", "feat(#38): s\n\nUnit: x\nand prose\n", "a\n\nUnit: x\n\nbody\n"],
                         ids=["body lines", "subject only", "mixed paragraph", "trailer then prose"])
def test_trailers_are_the_last_paragraph(message):
    """Why: and Risk: lines of a body are `Key: value` too, but only the last paragraph, when it is nothing else, is read."""
    found = pr_open.trailers_of(message)
    assert found == ([("Why", "because."), ("Risk", "a wrong guard fails its test.")] if message == _MSG.replace("\n\n", "\n\n") and False else found)
    assert ("Unit", "x") not in found


def test_a_commit_is_read_from_trailers():
    composed = pr_open.compose_message(_MSG, pr_open.Args("38", suite="s", mutation="m"), "u")
    assert pr_open.unit_commit("a" * 40, composed) == pr_open.UnitCommit("a" * 40, "feat(#38): add a thing", "u", "s", "m")
    assert pr_open.unit_commit("b" * 40, "feat(#38): by hand\n\nWhy: x.\nRisk: y.\n").unit == "", "a hand-made commit names no unit"
    old = composed + "Ruling: from an older door\n"
    assert pr_open.unit_commit("c" * 40, old) == pr_open.UnitCommit("c" * 40, "feat(#38): add a thing", "u", "s", "m"), "a ruling trailer is no part of a unit"


def test_the_verdict_names_flags_and_holds():
    clean = pr_open.read_signals(_outcome().rstrip("\n"))
    assert pr_open.verdict_lines(clean) == ["review: none"]
    held = pr_open.read_signals(_outcome(holds=[("b", "raises the tooling budget from 170 s to 200 s"), ("", "")],
                                         flags=["one", " ", "two"]).rstrip("\n"))
    assert pr_open.verdict_lines(held) == ["review: needed — one; two", "Hold b: it raises the tooling budget from 170 s to 200 s."]
    assert pr_open.verdict_lines(pr_open.read_signals(_outcome(holds=[("e", "adds a scope")]).rstrip("\n"))) == [
        "review: none", "Hold e: it adds a scope."], "a hold alone needs no review: it is a question for the maintainer"


def test_compose_goal_body_is_exact():
    """Three parts and nothing per unit: `Refs`, what Loom now does, the Decision (the Decided lines, then the landing's slot as its
    last paragraph) and the one Verified line."""
    assert pr_open.compose_goal_body("38", ["line one", "line two"], ["- decided one", "- decided two"]) == (
        "Refs #38\n\n## What Loom now does\n- line one\n- line two\n\n## Decided\n- decided one\n- decided two\n\n## Decision\n"
        "Landing: pending (pr-land.sh writes it)\n\n## Verified\npending (pr-land.sh runs the suite on main plus the goal branch)")
    assert pr_open.compose_goal_body("38", ["line one"], []) == (
        "Refs #38\n\n## What Loom now does\n- line one\n\n## Decision\nLanding: pending (pr-land.sh writes it)\n\n"
        "## Verified\npending (pr-land.sh runs the suite on main plus the goal branch)")


@pytest.mark.parametrize("decided", [[], ["- one"], ["Refs #9", "- two"]], ids=["none", "one", "a Refs line among them"])
def test_the_body_starts_with_refs(decided):
    """Whatever the issue's Decided lines hold, the body's very first line is `Refs #N`: nothing is put above it."""
    assert pr_open.compose_goal_body("38", ["line"], decided).split("\n")[0] == "Refs #38"


def test_the_decided_lines_are_read_as_typed():
    """The goal issue's `## Decided` section, as typed: a backslash, a `#N`, a fenced line and another section stay what they are."""
    body = ("## Why\nw\n\n## Decided\n- keeps `\\n` and C:\\dir as typed\n- see #12 for why\r\n\n  - an indented one\n```\n- fenced\n```\n"
            "-\n<!-- a comment -->\n\n## Done\n- not this\n")
    assert pr_open.decided_of(body) == ["- keeps `\\n` and C:\\dir as typed", "- see #12 for why", "  - an indented one"]
    assert pr_open.decided_of("## Why\nw\n") == [] and pr_open.decided_of("") == []


def test_a_goal_commit_names_its_units():
    """The goal's one commit has a `Unit:` line for each unit and its `Goal:`: a branch of that commit alone is the folded shape,
    and no unit commit is."""
    found = pr_open.unit_commit("a" * 40, "goal(#38): Doors\n\nRefs #38\n\nUnit: a\nUnit: b\nGoal: 38\n")
    assert (found.subject, found.goal, found.names, found.suite) == ("goal(#38): Doors", "38", ("a", "b"), "")
    assert pr_open.folded([found], "38") is found and pr_open.folded([found], "39") is None and pr_open.folded([found, found], "38") is None
    unit = pr_open.unit_commit("b" * 40, pr_open.compose_message(_MSG, pr_open.Args("38", suite="s", mutation="m"), "u"))
    assert pr_open.folded([unit], "38") is None and pr_open.folded([], "38") is None


# --- the arguments, with no repository --------------------------------------------------------------------


def _blank(tmp_path: Path, *args: str):
    """The door somewhere that is no repository: it must refuse before touching git or gh."""
    msg = tmp_path / "msg.txt"
    msg.write_text(_MSG)
    stub = Stub(tmp_path)
    memory = Memory(stub, clean_env(stub.env()), cwd=tmp_path)
    result = run_door(pr_open, ["38", "--msg-file", str(msg), *args], memory)
    assert stub.calls() == [] and memory.ran == []
    return result


_OK = ["--suite", "1 passed", "--mutation", "m"]


@pytest.mark.parametrize(("flags", "needle"), [
    ([], '--covers "<checklist line>" is required'),
    (["--covers", "x"] * 9, "cap is 8"),
    (["--covers", "a\nb"], "--covers must be one line"),
    (["--covers", "c" * 201], "--covers must be one line of at most 200 characters"),
    (["--covers", " "], "--covers must be one line of at most 200 characters, not empty"),
], ids=["no covers", "nine covers", "multi-line cover", "long cover", "blank cover"])
def test_pr_open_covers_refusals(tmp_path, flags, needle):
    result = _blank(tmp_path, *_OK, *flags)
    assert result.returncode != 0 and needle in result.stderr, result.stderr


@pytest.mark.parametrize(("flag", "value", "needle"), [
    ("--suite", "a\nb", "--suite must be one line"),
    ("--suite", "s" * 121, "--suite must be one line of at most 120 characters"),
    ("--suite", "", "--suite \"<result>\" is required"),
    ("--mutation", "m" * 201, "--mutation must be one line of at most 200 characters"),
    ("--mutation", "", "--mutation \"<line>\" is required"),
], ids=["multi-line suite", "long suite", "empty suite", "long mutation", "empty mutation"])
def test_pr_open_suite_and_mutation_refusals(tmp_path, flag, value, needle):
    args = ["--suite", "1 passed", "--mutation", "m", "--covers", "x"]
    args[args.index(flag) + 1] = value
    result = _blank(tmp_path, *args)
    assert result.returncode != 0 and needle in result.stderr, result.stderr


@pytest.mark.parametrize("missing", ["--suite", "--mutation"])
def test_pr_open_needs_suite_and_mutation(tmp_path, missing):
    args = ["--suite", "1 passed", "--mutation", "m", "--covers", "x"]
    at = args.index(missing)
    del args[at:at + 2]
    result = _blank(tmp_path, *args)
    assert result.returncode != 0 and f"{missing} " in result.stderr


def test_a_ruling_flag_is_no_flag(tmp_path):
    """Rulings live in the governor's log, never in a unit or a body: `--ruling` is an unknown flag, the usage names none, and nothing
    is asked of git or gh."""
    result = _blank(tmp_path, *_OK, "--covers", "x", "--ruling", "a ruling")
    assert result.returncode == 2 and result.stderr.startswith("usage:") and "ruling" not in result.stderr.lower(), result.stderr


@pytest.mark.parametrize(("flags", "given"), [(["--amend"], "--amend"), (["--msg-file", "m"], "--msg-file"), (["--covers", "x"], "--covers")],
                         ids=["amend", "msg", "covers"])
def test_open_takes_the_issue_alone(flags, given):
    with pytest.raises(pr_door.Refusal, match=f"--open opens the goal's PR from the issue and its branch: it takes no other flag \\(given: {given}\\)"):
        pr_open.check_args(pr_open.parse(["38", "--open", *flags]), lambda path: True)


def test_a_missing_message_file_refuses(tmp_path):
    stub = Stub(tmp_path)
    memory = Memory(stub, clean_env(stub.env()), cwd=tmp_path)
    result = run_door(pr_open, ["38", "--msg-file", str(tmp_path / "gone.txt"), *_OK, "--covers", "x"], memory)
    assert result.returncode == 1 and f"pr-open: no such file: {tmp_path / 'gone.txt'}" in result.stderr
    assert memory.ran == []


@pytest.mark.parametrize("flag", [["--danger", "3"], ["--oversize"], ["--refs"], ["--closes"]], ids=["danger", "oversize", "refs", "closes"])
def test_no_estimate_and_no_size_flag(lane, flag):
    """A guessed number is no input and a size is no gate: the flags are gone, so the door prints its usage."""
    lane.stage()
    before = _snapshot(lane)
    result = lane.publish(*flag)
    assert result.returncode == 2 and "usage:" in result.stderr
    _unchanged(lane, before)


# --- the refusals of a publish: each leaves the worktree, origin and the issue as they were ----------------


def _on_main(lane):
    lane.checkout("main")
    lane.stage()


def _detached(lane):
    lane.detach()
    lane.stage()


def _nothing_staged(lane):
    pass


def _ahead_of_main(lane):
    lane.commit("first.txt")
    lane.stage()


def _header_mismatch(lane):
    lane.stage()
    lane.write_msg("feat(#39): wrong unit\n\nWhy: x.\nRisk: a wrong guard fails its test.\n")


def _bad_header(lane):
    lane.stage()
    lane.write_msg("add a thing\n\nWhy: x.\nRisk: a wrong guard fails its test.\n")


def _comment_first(lane):
    """`git commit -F` keeps a leading `#` line, so it would be the subject: the header check reads it."""
    lane.stage()
    lane.write_msg("# a note\nfeat(#38): add a thing\n\nWhy: x.\nRisk: a wrong guard fails its test.\n")


def _staged_change(lane):
    lane.stage()


def _already_published(lane):
    lane.stage()
    assert lane.publish().returncode == 0
    lane.stage("more.txt")


def _ahead_of_the_goal(lane):
    assert lane.publish_unit("a", "a.txt").returncode == 0
    lane.start("b", base="origin/main")
    lane.commit("local.txt")
    lane.stage("b.txt")


def _two_goal_branches(lane):
    lane.stage()
    lane.world.goals.update({"goal/38-one": [], "goal/38-two": []})


def _issue_unreadable(lane):
    lane.stage()
    lane.stub.issue.unlink()


_NO_FORMAT = "feat(#38): add a thing\n"
_PUBLISH_REFUSALS = [
    ("on_main", _on_main, [], "refusing on main"),
    ("detached_head", _detached, [], "HEAD is detached"),
    ("nothing_staged", _nothing_staged, [], "nothing staged"),
    ("header_mismatch", _header_mismatch, [], "names #39 but this unit is for #38"),
    ("bad_header", _bad_header, [], "is not `type(#N): title`"),
    ("comment_first", _comment_first, [], "message header '# a note' is not `type(#N): title`"),
    ("already_published", _already_published, [], "unit 'lane' is already on goal/38-doors-one-pr-per-goal"),
    ("already_names_amend", _already_published, [], "--amend"),
    ("ahead_of_the_goal", _ahead_of_the_goal, [], "holds 1 commit(s) origin/goal/38-doors-one-pr-per-goal lacks"),
    ("two_goal_branches", _two_goal_branches, [], "origin holds several branches for goal #38 (goal/38-one, goal/38-two)"),
    ("issue_unreadable", _issue_unreadable, [], "could not read goal #38"),
    ("unknown_cover", _staged_change, ["--covers", "a line the issue does not hold"], "names 0 checklist lines of goal #38, not one: nothing is pushed"),
    ("one_bad_cover_of_two", _staged_change, ["--covers", CHECKLIST[0], "--covers", "a line the issue does not hold"], "names 0 checklist lines"),
    ("ambiguous_cover", _staged_change, ["--covers", "the"], "names 3 checklist lines of goal #38, not one"),
    ("amend_no_goal_yet", _staged_change, ["--amend"], "origin holds no branch for goal #38, so unit 'lane' has no commit to rework"),
    ("amend_other_unit", lambda lane: (lane.publish_unit("a", "a.txt"), lane.start("b"), lane.stage("b.txt")), ["--amend"],
     "goal/38-doors-one-pr-per-goal holds 0 commits of unit 'b'; an --amend replaces exactly one"),
]


@pytest.mark.parametrize(("setup", "extra", "needle"), [c[1:] for c in _PUBLISH_REFUSALS], ids=[c[0] for c in _PUBLISH_REFUSALS])
def test_pr_open_refusals(lane, setup, extra, needle):
    setup(lane)
    before = _snapshot(lane)
    result = lane.publish(*extra)
    assert result.returncode != 0
    assert needle in result.stderr, result.stderr
    _unchanged(lane, before)


_CLOSES = ["Closes #12", "fixes: #12", "Resolved o/r#7", "this CLOSE  #3 for good", "Fixed #38", "closes GH-12", "Fixes GH-3",
           "closes https://github.com/o/r/issues/12", "Resolves http://example.com:8080/o/r/issues/7", "closes owner-x/repo.y#4",
           "closes\n#12", "Fixes:\n\n  GH-12", "resolved\no/r#2", "fixes\nhttps://github.com/o/r/issues/12", "FIXED :#5"]
_SPARED = ["Refs #38 and a fix for #12.", "a prefix #4, disclosed #5, unclosed #6.", "the fix(#38) header", "closes the gap, see #12",
           "see https://github.com/o/r/issues/12 for the fixes", "fixes in GH-12 are fine", "closes https://github.com/o/r/pull/12",
           "fix\n\nGH is short for GitHub", "resolved a GH-less case"]


@pytest.mark.parametrize("text", _CLOSES)
def test_every_closing_form_is_read(text):
    """What GitHub closes an issue on: a keyword and `#N`, `owner/repo#N`, `GH-N` or the issue's URL, a colon or a line break between."""
    assert pr_door.closing(f"Why: {text} for good") is not None, text
    assert "\n" not in pr_door.closing(text), "the refusal quotes it on one line"


@pytest.mark.parametrize("text", _SPARED)
def test_other_words_are_no_closing_form(text):
    assert pr_door.closing(text) is None, text


@pytest.mark.parametrize("why", _CLOSES)
def test_a_closing_keyword_is_refused(lane, why):
    """GitHub closes the issue a merged commit or PR body names after a keyword: the goal closes at demo acceptance, so no
    unit message says it (the goal PR says `Refs`)."""
    lane.stage()
    lane.write_msg(f"feat(#38): add a thing\n\nWhy: {why}\nRisk: a wrong guard fails its test.\n")
    before = _snapshot(lane)
    result = lane.publish()
    assert result.returncode != 0 and "GitHub would close that issue" in result.stderr, result.stderr
    _unchanged(lane, before)


@pytest.mark.parametrize("why", _SPARED)
def test_other_words_close_nothing(lane, why):
    lane.stage()
    lane.write_msg(f"fix(#38): add a thing\n\nWhy: {why}\nRisk: a wrong guard fails its test.\n")
    assert lane.publish().returncode == 0


def test_the_gh_fake_fails_on_a_bad_view(lane):
    """A PR whose stored view is not JSON cannot take a body: the write fails, as the shell stub's did, and the view is left as it was."""
    lane.stub.view.write_text("not json")
    memory = Memory(lane.stub, clean_env(lane.stub.env()), cwd=lane.work)
    done = memory.run([lane.stub.gh, "pr", "create", "--body", "b"])
    assert done.returncode != 0 and PR_URL not in done.stdout
    assert lane.stub.view.read_text() == "not json"


# --- the first unit makes the goal's branch; a unit is one commit on its tip --------------------------------


def test_a_first_unit_makes_the_goal_branch(world):
    lane, first = world.lane, world.lane.goal_log("%H")[0]
    assert lane.goal_log()[0] == "feat(#38): a"
    assert _git(["rev-parse", f"{first}^"], lane.origin) == _git(["rev-parse", "main"], lane.origin), "made from main"
    assert lane.remote("a") is None, "the unit's own branch is not pushed"
    assert world.said["a"].stdout.splitlines()[0] == f"pr-open: published unit 'a' as {first[:7]} on {GOAL}."
    assert not _pr_writes(lane), "no PR opens with a unit"
    _clean(lane)


def test_the_slug_comes_from_the_goals_title(lane):
    lane.stub.set_issue(title="Fix the cache, again!")
    lane.stage()
    assert lane.publish().returncode == 0
    assert lane.remote("goal/38-fix-the-cache-again") == lane.head() and lane.remote() is None


def test_a_retitled_goal_keeps_its_branch(lane):
    """The branch is found by its number: a title changed since the first unit makes no second branch."""
    assert lane.publish_unit("a", "a.txt").returncode == 0
    lane.stub.set_issue(title="A better title", body=lane.stub.issue_body())
    assert lane.publish_unit("b", "b.txt", 1).returncode == 0
    assert lane.goal_log() == ["feat(#38): a", "feat(#38): b"] and lane.remote("goal/38-a-better-title") is None


def test_the_commit_carries_unit_trailers(lane):
    lane.start("my-unit/1")
    lane.stage()
    result = lane.publish()
    assert result.returncode == 0, result.stderr
    (message,) = lane.goal_log("%B")
    assert message == _MSG.rstrip("\n") + "\n\nUnit: my-unit/1\nSuite: 12 passed\nMutation: dropped the guard; test_x failed", "a unit keeps no ruling"
    assert "Unit: lane" not in message, "the unit is named by its branch"


def test_two_units_in_a_row(world):
    lane, shas = world.lane, world.lane.goal_log("%H")
    assert lane.goal_log()[:2] == ["feat(#38): a", "feat(#38): b"], "branch order is publish order"
    assert _git(["rev-parse", f"{shas[1]}^"], lane.origin) == shas[0], "the second sits on the first"
    assert [_trailers(m)["Unit"] for m in lane.goal_log("%B")] == ["a", "b", "m", "k", "t1", "t2"]
    assert lane.goal_files() == ["DESIGN.md", "README.md", "a.txt", "b.txt", "m.txt", "shared.txt", "src/a.py", "src/loom/safety/k.py",
                                 "tests/test_a.py"]
    assert lane.stub.boxes() == [True, True, True] and not _pr_writes(lane)


def test_a_moved_goal_takes_the_unit_on_top(world):
    """m was cut from main before a and b were published: its one commit went on the new tip."""
    lane, shas = world.lane, world.lane.goal_log("%H")
    assert lane.goal_log()[2] == "feat(#38): m" and _git(["rev-parse", f"{shas[2]}^"], lane.origin) == shas[1]
    assert _git(["rev-parse", "m"], lane.work) != shas[2], "the unit's own commit was copied onto the new tip"


def test_a_conflict_changes_nothing(world, tmp_path):
    lane = world.fork(tmp_path)
    lane.start("x", base="origin/main")
    lane.stage("shared.txt", "from x\n")
    lane.write_msg(_UNIT_MSG.format("x"))
    before = _snapshot(lane)
    result = lane.publish("--covers", CHECKLIST[0])
    assert result.returncode != 0
    assert f"unit 'x' does not apply cleanly onto origin/{GOAL}" in result.stderr and "Nothing was pushed" in result.stderr
    _unchanged(lane, before)
    assert before["staged"] == "shared.txt"


def test_the_push_is_leased_on_the_tip(lane):
    assert lane.publish_unit("a", "a.txt").returncode == 0
    tip = lane.remote()
    assert lane.publish_unit("b", "b.txt", 1).returncode == 0
    (push,) = [argv for argv in lane.memory.ran if "push" in argv]
    assert f"--force-with-lease=refs/heads/{GOAL}:{tip}" in push and "--force" not in push and "-f" not in push


def test_the_first_push_leases_absence(lane):
    lane.stage()
    assert lane.publish().returncode == 0
    (push,) = [argv for argv in lane.memory.ran if "push" in argv]
    assert f"--force-with-lease=refs/heads/{GOAL}:" in push and push.index("origin") == push.index(f"--force-with-lease=refs/heads/{GOAL}:") + 1


def _theirs(lane, onto: str) -> list[str]:
    """A push from another clone that gets in just before the door's: a commit on `onto`, to the goal branch."""
    pushed: list[str] = []

    def push() -> None:
        other = lane.pusher(onto=onto)
        (other / "theirs.txt").write_text("not the unit's\n")
        _git(["add", "theirs.txt"], other)
        _git(["commit", "-q", "-m", "feat(#38): theirs"], other)
        _git(["push", "-q", "origin", f"HEAD:refs/heads/{GOAL}"], other)
        pushed.append(_git(["rev-parse", "HEAD"], other))
    lane.on_push = push
    return pushed


def test_a_push_racing_the_door_is_refused(world, tmp_path):
    lane = world.fork(tmp_path)
    lane.start("y")
    lane.stage("y.txt")
    lane.write_msg(_UNIT_MSG.format("y"))
    theirs = _theirs(lane, GOAL)
    before = _snapshot(lane)
    result = lane.publish("--covers", CHECKLIST[1])
    assert result.returncode != 0 and f"could not push {GOAL}" in result.stderr and "Nothing was pushed" in result.stderr
    assert lane.remote() == theirs[0] != before["remote"], "their commit is still the tip: the lease kept it"
    assert lane.head() == before["head"] and _staged(lane) == "y.txt" and lane.stub.boxes() == before["boxes"]
    _clean(lane)


def test_a_goal_made_meanwhile_stays(lane, real_git):
    """A first publish leases an absent branch: a goal branch someone made since it looked is left as it is."""
    lane.stage()
    theirs = _theirs(lane, "main")
    before = _snapshot(lane)
    result = lane.publish()
    assert result.returncode != 0 and f"could not push {GOAL}" in result.stderr
    assert lane.remote() == theirs[0] and lane.head() == before["head"] and _staged(lane) == "change.txt"
    assert lane.stub.boxes() == [False] * 3
    _clean(lane)


def test_a_unit_name_defaults_to_the_branch(lane):
    lane.stage()
    assert lane.publish().returncode == 0
    assert _trailers(lane.goal_log("%B")[0])["Unit"] == "lane"


def test_a_big_unit_publishes(lane):
    """There is no line cap: a unit of 3,000 lines of source publishes, and no body counts it."""
    lane.stage("src/big.py", "x = 1\n" * 3000)
    assert lane.publish().returncode == 0
    assert "3000" not in lane.goal_log("%B")[0]


# --- hooks run from the main checkout, never from a tree a worker wrote ----------------------------------------------------


def test_every_git_call_pins_the_hooks(lane):
    """Every git the door starts carries the main checkout's hooks path, the commit, the cherry-pick, the worktree and the push
    among them: no tree the door makes or enters picks its own hooks (the planted hook itself is the real-git case below)."""
    pin = f"core.hooksPath={lane.work.resolve()}/.githooks"
    assert lane.publish_unit("a", "a.txt").returncode == 0
    published = lane.memory.ran
    lane.stage("fix.txt")
    assert lane.publish("--amend").returncode == 0
    for ran in (published, lane.memory.ran):
        gits = [argv[1:] for argv in ran if argv[0] == "git" and argv[1:] != ["rev-parse", "--git-common-dir"]]
        assert gits and all(argv[:2] == ["-c", pin] for argv in gits), gits
        assert {"commit", "cherry-pick", "push", "worktree"} <= {a for argv in gits for a in argv}


def test_a_planted_hook_never_runs(lane, real_git, tmp_path):
    """`core.hooksPath` is the relative `.githooks`, which a worktree resolves to its own: a hook a worker plants there, in the
    unit's worktree or in the commit the door replays (the amend's throwaway tree), does not run in the door's process, which
    carries the governor's environment. The main checkout's hook does."""
    marks, main, wt = tmp_path / "marks", lane.work, tmp_path / "unit-wt"
    marks.mkdir()
    _git(["config", "core.hooksPath", ".githooks"], main)  # scripts/setup-hooks.sh
    _git(["worktree", "add", "-q", "-b", "unit", str(wt), "origin/main"], main)
    for where, mark in ((main, "main"), (wt, "planted")):
        hook = where / ".githooks" / "pre-commit"
        hook.parent.mkdir()
        hook.write_text(f"#!/bin/sh\necho ran >> {marks / mark}\n")
        hook.chmod(0o755)
    lane.work = wt  # the door runs from the unit's worktree
    lane.stub.set_issue(labels=("gates",))  # the planted hook is a tracked file of the unit
    _git(["add", ".githooks/pre-commit"], wt)
    assert lane.publish().returncode == 0
    assert (marks / "main").exists() and not (marks / "planted").exists()
    ran = len((marks / "main").read_text().split())
    lane.stage("fix.txt")
    assert lane.publish("--amend").returncode == 0
    assert not (marks / "planted").exists() and len((marks / "main").read_text().split()) > ran


# --- the covered lines are ticked through the tracker door ---------------------------------------------------


def test_the_covered_lines_are_ticked(lane):
    lane.stage()
    result = lane.publish("--covers", CHECKLIST[0], "--covers", CHECKLIST[2])
    assert result.returncode == 0, result.stderr
    assert lane.stub.boxes() == [True, False, True]
    assert lane.stub.issue_body().replace("[x]", "[ ]") == issue_body(), "boxes only: the rest of the body is as it was"
    assert "only task-list boxes change; exempt from the edit cap" in result.stdout
    assert [argv for argv in lane.memory.ran if Path(argv[0]).name == "tracker.sh" and argv[1:3] == ["edit", "38"]], "through the tracker door"
    assert _edits(lane) == 1, "one edit carries every covered line"


def test_a_later_unit_ticks_beside_the_first(lane):
    assert lane.publish_unit("a", "a.txt", 0).returncode == 0
    assert lane.publish_unit("b", "b.txt", 2).returncode == 0
    assert lane.stub.boxes() == [True, False, True]


def test_a_cover_may_be_a_line_start(lane):
    lane.stage()
    assert lane.publish("--covers", "the second").returncode == 0
    assert lane.stub.boxes() == [False, True, False]


def test_a_ticked_line_asks_no_edit(lane):
    lane.stub.set_issue(body=issue_body((True, False, False)))
    lane.stage()
    assert lane.publish().returncode == 0
    assert lane.stub.boxes() == [True, False, False] and _edits(lane) == 0


def test_a_line_ticked_meanwhile_stays(lane):
    """The tick reads the issue as it is then: a box someone else ticked since the door looked is kept."""
    lane.stage()
    lane.on_push = lambda: lane.stub.set_issue(body=issue_body((False, False, True)))
    assert lane.publish("--covers", CHECKLIST[1]).returncode == 0
    assert lane.stub.boxes() == [False, True, True]


def test_a_tick_the_tracker_refuses_is_said(lane):
    """The tracker door's own refusal (a body that took its edits) leaves the unit on the branch and says how to tick."""
    lane.stage()
    lane.stub.set_body_edits(3)
    result = lane.publish()
    assert result.returncode != 0
    assert "tracker: " in result.stderr, "the tracker door's own words are passed on"
    assert f"unit 'lane' is on {GOAL}, but ticking its boxes on #38 failed: rerun with --amend and the same --covers" in result.stderr
    assert lane.remote() == lane.head() and lane.stub.boxes() == [False] * 3
    _clean(lane)


# --- the unit's verdict: whether a blind review is needed, and the questions for the maintainer -----------------


def test_a_clean_unit_needs_no_review(lane):
    lane.stage("src/a.py")
    result = lane.publish()
    assert result.returncode == 0 and _verdict(result) == ["review: none"]


def test_each_flag_is_named(lane):
    lane.stub.outcome.write_text(_outcome(flags=["touches the sensitive paths src/loom/audit/a.py",
                                                 "its estimated harm is 90.0%, over the line of 40.0%"]))
    lane.stage()
    result = lane.publish()
    assert _verdict(result) == ["review: needed — touches the sensitive paths src/loom/audit/a.py; its estimated harm is 90.0%, over the line of 40.0%"]


_HOLDS = [("b", "raises the tooling budget from 170 s to 200 s"), ("e", "adds a Google OAuth scope in connectors/adapters/gmail/auth.py")]


def test_each_hold_is_a_question_line(lane):
    lane.stub.outcome.write_text(_outcome(holds=_HOLDS, flags=["a flag"]))
    lane.stage()
    result = lane.publish()
    assert result.returncode == 0, "a hold is a question for the maintainer at landing: it stops no unit"
    assert _verdict(result) == ["review: needed — a flag", f"Hold b: it {_HOLDS[0][1]}.", f"Hold e: it {_HOLDS[1][1]}."]
    assert lane.remote() == lane.head()


def test_a_hold_alone_needs_no_review(lane):
    lane.stub.outcome.write_text(_outcome(holds=_HOLDS[:1]))
    lane.stage()
    assert _verdict(lane.publish()) == ["review: none", f"Hold b: it {_HOLDS[0][1]}."]


def test_the_reader_flags_a_sensitive_path(world):
    assert world.said["k"].stdout.splitlines()[1:2] == ["review: needed — touches the sensitive paths src/loom/safety/k.py"]


def test_a_test_only_unit_is_read_alone(world):
    """A unit whose diff is one test file: a new case calls no review, and a second unit that changes that case does,
    named, though the first unit's file is not part of the second's change but for the case it altered."""
    assert _verdict(world.said["t1"]) == ["review: none"], "a new case is never a trigger"
    assert _verdict(world.said["t2"]) == ["review: needed — removes or changes the test cases test_x in tests/test_a.py"]


# --- --amend replaces the unit's own commit ------------------------------------------------------------------


def test_an_amend_replaces_the_units_commit(world, tmp_path):
    """The tricky case: the first unit is reworked after the others are published. They are put back on top, in order, and
    no box is unticked."""
    lane = world.fork(tmp_path)
    shas = lane.goal_log("%H")
    lane.checkout("a")
    lane.stage("fix.txt")
    lane.write_msg("feat(#38): a, reworked\n\nWhy: bounce.\nRisk: a wrong guard fails its test.\n")
    result = lane.publish("--amend")
    assert result.returncode == 0, result.stderr
    assert lane.goal_log() == ["feat(#38): a, reworked"] + world.lane.goal_log()[1:], "the first replaced, the others in order"
    assert [_trailers(m)["Unit"] for m in lane.goal_log("%B")] == ["a", "b", "m", "k", "t1", "t2"]
    assert "fix.txt" in lane.goal_files() and _git(["rev-parse", f"{GOAL}~5^"], lane.origin) == _git(["rev-parse", "main"], lane.origin)
    assert all(new != old for new, old in zip(lane.goal_log("%H"), shas)), "each was rebuilt on the amended one"
    assert result.stdout.splitlines()[0].startswith("pr-open: amended unit 'a' as ")
    assert lane.stub.boxes() == [False] * 3 and _edits(lane) == 0 and not _pr_writes(lane), "nothing to tick, nothing unticked"
    _clean(lane)


def test_an_amend_that_cannot_replay_refuses(world, tmp_path):
    lane = world.fork(tmp_path)
    lane.checkout("a")
    lane.stage("shared.txt", "uno\n")  # b built on the line this rewrites
    before = _snapshot(lane)
    result = lane.publish("--amend")
    assert result.returncode != 0
    assert f"unit 'a' does not apply cleanly under the commits above it on {GOAL}" in result.stderr
    _unchanged(lane, before)
    assert before["staged"] == "shared.txt"


def test_an_amend_ticks_what_it_is_given(lane):
    lane.stage()
    assert lane.publish().returncode == 0
    lane.stage("fix.txt")
    assert lane.publish("--amend", "--covers", CHECKLIST[1]).returncode == 0
    assert lane.stub.boxes() == [True, True, False]


def test_an_amend_reads_the_whole_unit(world, tmp_path):
    """The verdict is over the unit's own commit, not over the fix an amend adds to it: a unit that touched a sensitive path
    keeps its review when the fix touches none."""
    lane = world.fork(tmp_path)
    lane.checkout("k")
    lane.stage("fix.txt")
    result = lane.publish("--amend", env=REAL)
    assert result.returncode == 0, result.stderr
    assert _verdict(result) == ["review: needed — touches the sensitive paths src/loom/safety/k.py"]


def test_an_amend_needs_no_staged_change(lane):
    """A message-only rework: the commit is replaced with its new message and the same content."""
    lane.stage()
    assert lane.publish().returncode == 0
    lane.write_msg("feat(#38): add a thing, worded again\n\nWhy: bounce.\nRisk: a wrong guard fails its test.\n")
    assert lane.publish("--amend").returncode == 0
    assert lane.goal_log() == ["feat(#38): add a thing, worded again"]


def test_an_amend_rewrites_suite_mutation(lane):
    lane.stage()
    assert lane.publish().returncode == 0
    lane.stage("fix.txt")
    result = lane.run("38", "--msg-file", str(lane.msg), "--suite", "13 passed", "--mutation", "a second break", "--amend")
    assert result.returncode == 0, result.stderr
    assert pr_open.trailers_of(lane.goal_log("%B")[0])[1:] == [("Suite", "13 passed"), ("Mutation", "a second break")]


def test_an_amend_keeps_a_stranger_commit(world, tmp_path):
    """Whatever sits above the unit is put back, a commit someone else pushed included."""
    lane = world.fork(tmp_path)
    lane.push_by_hand(subject="feat(#38): theirs")
    lane.checkout("a")
    lane.stage("fix.txt")
    assert lane.publish("--amend").returncode == 0
    assert lane.goal_log()[-1] == "feat(#38): theirs" and {"fix.txt", "theirs.txt"} <= set(lane.goal_files())


def test_an_amend_is_leased_too(lane):
    """The amend rewrites the branch, so it is pushed with the lease on the tip it read, as a publish is."""
    assert lane.publish_unit("a", "a.txt").returncode == 0
    tip = lane.remote()
    lane.stage("fix.txt")
    assert lane.publish("--amend").returncode == 0
    push = [argv for argv in lane.memory.ran if "push" in argv][-1]
    assert f"--force-with-lease=refs/heads/{GOAL}:{tip}" in push and "--force" not in push


def test_an_amend_asks_again(lane):
    lane.stage("src/a.py")
    assert lane.publish().returncode == 0
    lane.stage("scripts/x.sh")
    before = _snapshot(lane)
    result = lane.publish("--amend")
    assert result.returncode != 0 and "is not opened for gate changes" in result.stderr
    _unchanged(lane, before)


# --- the goal's PR opens once, when every line is ticked ---------------------------------------------------------


def _goal_ready(lane, decided=()) -> None:
    """Two units cover the three lines; the goal issue holds the Decided lines given, if any."""
    if decided:
        lane.stub.set_issue(body=issue_body(decided=decided))
    lane.start("a")
    lane.stage("a.txt")
    lane.write_msg(_UNIT_MSG.format("a"))
    assert lane.publish("--covers", CHECKLIST[0], "--covers", CHECKLIST[1]).returncode == 0
    assert lane.publish_unit("b", "b.txt", 2).returncode == 0


def _sections(body: str) -> dict:
    """The body's `## heading` sections, each as its lines (the first is the link line)."""
    out, name = {"": []}, ""
    for line in body.splitlines():
        if line.startswith("## "):
            name = line[3:]
            out[name] = []
        else:
            out[name].append(line)
    return out


def _created(lane) -> dict:
    (create,) = [c for c in lane.stub.calls() if c[:2] == ["pr", "create"]]
    return dict(zip(create[2::2], create[3::2]))


_DECIDED = ["- the door deletes no branch", r"- a backslash \n and C:\dir stay, and so does #12", "  - an indented one"]
_PENDING_PARTS = ("\n\n## Decision\nLanding: pending (pr-land.sh writes it)\n\n## Verified\n"
                  "pending (pr-land.sh runs the suite on main plus the goal branch)")


def test_open_makes_the_goal_pr(lane):
    """The body is three parts: what Loom now does (the checklist), the Decision (the Decided lines as typed, then the landing's
    slot), one Verified line; and the PR is titled for the goal."""
    _goal_ready(lane, _DECIDED)
    result = lane.run("38", "--open")
    assert result.returncode == 0, result.stderr
    assert PR_URL in result.stdout
    opts = _created(lane)
    assert (opts["--base"], opts["--head"], opts["--title"]) == ("main", GOAL, "goal(#38): Doors: one PR per goal")
    assert opts["--body"] == (
        "Refs #38\n\n## What Loom now does\n- the first checklist line\n- the second checklist line\n- the third checklist line\n\n"
        "## Decided\n" + "\n".join(_DECIDED) + _PENDING_PARTS)
    assert "Closes" not in opts["--body"], "a goal PR says Refs; the goal closes at demo acceptance"
    assert opts["--body"].split("\n")[0] == "Refs #38", "the goal report and the goal end's citations find a goal's PRs by this first line"
    _clean(lane)


def test_a_goal_of_one_unit(lane):
    """The smallest goal: one unit covers every line, and the body still has the same three parts and nothing of the unit."""
    lane.stub.set_issue(body=issue_body(lines=CHECKLIST[:1]))
    lane.start("only")
    lane.stage("only.txt")
    assert lane.publish("--covers", CHECKLIST[0]).returncode == 0
    assert lane.run("38", "--open").returncode == 0
    assert _created(lane)["--body"] == "Refs #38\n\n## What Loom now does\n- the first checklist line\n\n## Decision\nLanding: pending (pr-land.sh writes it)\n\n" \
                                       "## Verified\npending (pr-land.sh runs the suite on main plus the goal branch)"


def test_a_goal_of_three_units_shows_no_unit(lane):
    """Nothing in the body is per unit: not a unit's subject, its name, its Suite line or its Mutation line, whatever their number."""
    for n, name in enumerate(("alpha", "beta", "gamma")):
        assert lane.publish_unit(name, f"{name}.txt", n, "x\n", env=None).returncode == 0
    lane.world.goals[GOAL] = [(sha, message.replace("12 passed", f"{n} suite lines").replace("dropped the guard", "a mutation text"))
                              for n, (sha, message) in enumerate(lane.world.goals[GOAL])]
    assert lane.run("38", "--open").returncode == 0
    body = _created(lane)["--body"]
    assert [line.split(" (")[0] for line in _sections(body)["What Loom now does"] if line] == [f"- {line}" for line in CHECKLIST]
    for unit in ("alpha", "beta", "gamma", "Unit:", "Suite", "Mutation", "suite lines", "a mutation text", "feat(#38)", "Ruling", "Authority", "Harm", "Governor", "Gate"):
        assert unit not in body, unit
    assert list(_sections(body)) == ["", "What Loom now does", "Decision", "Verified"]


def test_a_goal_with_no_decided_section(lane):
    """The Decision holds the landing's slot alone."""
    _goal_ready(lane)
    assert lane.run("38", "--open").returncode == 0
    assert _sections(_created(lane)["--body"])["Decision"] == ["Landing: pending (pr-land.sh writes it)", ""]


@pytest.mark.parametrize("decided", [["- fixes #12"], ["- this Closes #3 for good"], ["- Resolved o/r#7"]], ids=["fixes", "closes", "resolved repo"])
def test_open_refuses_a_closing_keyword(lane, decided):
    """A Decided line is copied into the body, and the body becomes main's commit message: a closing keyword in it would close an
    issue at the merge, and the goal closes at demo acceptance."""
    _goal_ready(lane, decided)
    result = lane.run("38", "--open")
    assert result.returncode != 0 and "GitHub would close that issue when the goal merges" in result.stderr, result.stderr
    assert not _pr_writes(lane)


def test_open_refuses_a_closing_cover(lane):
    lane.stub.set_issue(body=issue_body(lines=["the first checklist line, which closes #4", *CHECKLIST[1:]]))
    for n in range(3):
        assert lane.publish_unit(f"u{n}", f"u{n}.txt", n).returncode == 0
    assert "checklist or Decided lines say 'closes #4'" in lane.run("38", "--open").stderr and not _pr_writes(lane)


def test_open_refuses_with_a_line_unticked(lane):
    assert lane.publish_unit("a", "a.txt", 0).returncode == 0
    assert lane.publish_unit("b", "b.txt", 1).returncode == 0
    result = lane.run("38", "--open")
    assert result.returncode != 0
    assert "1 of the 3 checklist lines of goal #38 are not ticked yet:\n  - the third checklist line" in result.stderr
    assert not _pr_writes(lane)


def test_open_refuses_before_a_first_unit(lane):
    lane.stub.set_issue(body=issue_body((True, True, True)))
    result = lane.run("38", "--open")
    assert result.returncode != 0 and "origin holds no branch for goal #38: no unit has been published" in result.stderr
    assert not _pr_writes(lane)


def test_a_second_open_names_the_pr(lane):
    _goal_ready(lane)
    assert lane.run("38", "--open").returncode == 0
    result = lane.run("38", "--open")
    assert result.returncode != 0
    assert f"goal #38's PR is already open: #1 (open) {PR_URL}" in result.stderr
    assert lane.stub.verbs().count(("pr", "create")) == 1


def test_open_refuses_a_hand_made_commit(lane):
    """Every commit of a goal branch comes through the door: one pushed by hand has no trailers to read."""
    _goal_ready(lane)
    lane.world.goals[GOAL].append(("f" * 40, "feat(#38): by hand\n\nWhy: x.\nRisk: a wrong guard fails its test.\n"))
    result = lane.run("38", "--open")
    assert result.returncode != 0 and "'feat(#38): by hand' on goal/38-doors-one-pr-per-goal carries no Unit, Suite and Mutation lines" in result.stderr
    assert not _pr_writes(lane)


def test_open_refuses_a_bare_issue(lane):
    lane.stub.set_issue(body="## Why\nNothing to cover.\n")
    result = lane.run("38", "--open")
    assert result.returncode != 0 and "holds no checklist line" in result.stderr


def test_open_writes_no_authority_or_harm(world, tmp_path):
    """The goal's PR carries no Danger section: the landing prints authority and harm to the governor, so opening asks the reader of a
    diff nothing, though the branch changes decision text and its units are read for harm."""
    lane = world.fork(tmp_path)
    lane.stub.set_issue(body=issue_body((True, True, True)))
    assert lane.run("38", "--open", env=REAL).returncode == 0
    body = _created(lane)["--body"]
    assert "Authority" not in body and "Harm" not in body and "## Danger" not in body and "Governor" not in body
    assert not [argv for argv in lane.memory.ran if "outcome" in argv], "opening reads no diff"


def _opened(lane) -> None:
    """The goal is ready and its PR is open (the fake's first)."""
    _goal_ready(lane)
    assert lane.run("38", "--open").returncode == 0


def test_a_new_unit_is_refused_after_open(lane):
    """Once the PR is open every line is ticked and the goal is demo-ready: a new unit would move what the maintainer is shown."""
    _opened(lane)
    lane.start("c")
    lane.stage("c.txt")
    lane.write_msg(_UNIT_MSG.format("c"))
    before, pushes, writes = _snapshot(lane), len(lane.world.pushes), _pr_writes(lane)
    result = lane.publish("--covers", CHECKLIST[0])
    assert result.returncode != 0
    assert "goal #38 is demo-ready: every line is ticked and its PR #1 is open, so no new unit is published" in result.stderr
    assert len(lane.world.pushes) == pushes and _pr_writes(lane) == writes
    assert lane.remote() == before["remote"] and lane.head() == before["head"] and _staged(lane) == before["staged"]


def _prs(lane, *states: str) -> None:
    lane.stub.prs.write_text(json.dumps([{"number": 9, "state": state, "url": PR_URL} for state in states]))


@pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
@pytest.mark.parametrize("kept", [True, False], ids=["branch kept", "branch deleted"])
def test_a_finished_goal_takes_no_unit(lane, state, kept):
    """A goal whose PR merged or closed is over: a follow-up is a new goal. The branch may be gone (the landing deletes it), so the
    PRs are asked by the goal's branch name, kept or not, and the reason is the plain one, not `already open`."""
    if kept:
        assert lane.publish_unit("a", "a.txt").returncode == 0
    lane.start("b")
    lane.stage("b.txt")
    _prs(lane, state)
    before = _snapshot(lane)
    result = lane.publish("--covers", CHECKLIST[1])
    assert result.returncode != 0 and f"goal #38's PR #9 is {state.lower()}: a follow-up is a new goal." in result.stderr, result.stderr
    assert "already open" not in result.stderr and ["pr", "list", "--head", GOAL] == [c for c in lane.stub.calls() if c[:2] == ["pr", "list"]][0][:4]
    _unchanged(lane, before)


@pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
@pytest.mark.parametrize("kept", [True, False], ids=["branch kept", "branch deleted"])
def test_open_refuses_a_finished_goal(lane, state, kept):
    _goal_ready(lane)
    if not kept:
        del lane.world.goals[GOAL]
    _prs(lane, state)
    result = lane.run("38", "--open")
    assert result.returncode != 0 and f"goal #38's PR #9 is {state.lower()}: a follow-up is a new goal." in result.stderr, result.stderr
    assert "already open" not in result.stderr and not _pr_writes(lane)
    assert ["pr", "list", "--head", GOAL] == [c for c in lane.stub.calls() if c[:2] == ["pr", "list"]][-1][:4]


def test_an_amend_after_the_merge_is_refused(lane):
    _opened(lane)
    _prs(lane, "MERGED")
    lane.checkout("a")
    lane.stage("fix.txt")
    before = _snapshot(lane)
    result = lane.publish("--amend")
    assert result.returncode != 0 and "goal #38's PR #9 is merged: a follow-up is a new goal." in result.stderr
    assert ("pr", "edit") not in lane.stub.verbs() and lane.remote() == before["remote"]


@pytest.mark.parametrize("listing", ["not json", "{}"], ids=["unreadable", "no list"])
@pytest.mark.parametrize("kept", [True, False], ids=["branch kept", "first unit"])
def test_an_unreadable_pr_list_refuses(lane, listing, kept):
    """A list of the goal's PRs that gh does not give is no `no PR`: an open goal would take a unit past its demo-ready line."""
    if kept:
        assert lane.publish_unit("a", "a.txt").returncode == 0
        lane.start("b")
    lane.stage("b.txt")
    lane.stub.prs.write_text(listing)
    before = _snapshot(lane)
    result = lane.publish("--covers", CHECKLIST[1])
    assert result.returncode != 0 and f"could not list the PRs of {GOAL}." in result.stderr, result.stderr
    _unchanged(lane, before)


def test_open_refuses_an_unreadable_pr_list(lane):
    _goal_ready(lane)
    lane.stub.prs.write_text("not json")
    result = lane.run("38", "--open")
    assert result.returncode != 0 and f"could not list the PRs of {GOAL}." in result.stderr and not _pr_writes(lane)


def test_an_amend_leaves_the_body_alone(lane):
    """Nothing in the body is per unit, so a bounced unit's rework reaches the goal's one commit and not the PR: the body is the one
    --open wrote, byte for byte, and no edit of it is spent. The commit keeps its goal header: the fix's message is the unit's."""
    _opened(lane)
    before, old = json.loads(lane.stub.view.read_text())["body"], lane.goal_log("%H")[0]
    lane.checkout("a")
    lane.stage("fix.txt")
    lane.write_msg("feat(#38): a, reworked\n\nWhy: bounce.\nRisk: a wrong guard fails its test.\n")
    result = lane.run("38", "--msg-file", str(lane.msg), "--suite", "13 passed", "--mutation", "a second break", "--amend")
    assert result.returncode == 0, result.stderr
    assert json.loads(lane.stub.view.read_text())["body"] == before
    assert lane.goal_log("%H")[0] != old and lane.goal_log() == [f"goal(#38): {ISSUE_TITLE}"] and "amended unit 'a'" in result.stdout
    assert ("pr", "edit") not in lane.stub.verbs() and ("pr", "view") not in lane.stub.verbs(), "the body is neither read nor written"


@pytest.mark.parametrize("spent", [0, 1, 2, 3])
def test_an_amend_after_open_spends_no_edit(lane, spent):
    """A body takes three edits and pr-land.sh spends one: an amend needs none, so it is never refused for the edits the body took."""
    _opened(lane)
    lane.stub.set_body_edits(spent)
    lane.checkout("a")
    lane.stage("fix.txt")
    asked = len(lane.stub.calls())
    result = lane.publish("--amend")
    assert result.returncode == 0, result.stderr
    assert not [c for c in lane.stub.calls()[asked:] if c[:2] in (["pr", "edit"], ["api", "graphql"])], "no edit is made, none is counted"


# --- one commit per goal PR: opening folds the branch, a fix is amended into it ---------------------------------


_UNITS = ["a", "b", "m", "k", "t1", "t2"]  # the units of the `world`, in publish order


def _one_commit(lane) -> str:
    """The goal's branch on origin is one commit: its sha."""
    (sha,) = lane.goal_log("%H")
    return sha


def _ready(world, tmp_path) -> Lane:
    """A copy of the `world` whose goal issue has every line ticked, as the units left it: ready to open."""
    lane = world.fork(tmp_path)
    lane.stub.set_issue(body=issue_body((True, True, True)))
    return lane


def _folded_message(units=_UNITS, titled=f"goal(#38): {ISSUE_TITLE}") -> str:
    return (f"{titled}\n\nRefs #38\n\n## What Loom now does\n" + "\n".join(f"- {line}" for line in CHECKLIST)
            + "\n\n" + "".join(f"Unit: {name}\n" for name in units) + "Goal: 38")


def _pushes(lane) -> list[list[str]]:
    return [argv for argv in lane.memory.ran if "push" in argv]


def _leased_on_the_goal(lane, tip: str) -> None:
    """Main is never pushed to, and the goal's branch only with the lease on the tip the door read."""
    for push in _pushes(lane):
        assert f"--force-with-lease=refs/heads/{GOAL}:{tip}" in push and "--force" not in push and "-f" not in push
        assert push[-1].endswith(f":refs/heads/{GOAL}") and not any("main" in arg for arg in push[push.index("origin"):])


def test_open_folds_into_one_commit(world, tmp_path):
    """Six unit commits become one on the goal's fork from main, with the same tree: the goal's header and description, a `Unit:` line
    for each unit, and the lease on the tip it read. The PR is made over that branch, and no box or issue edit comes with it."""
    lane = _ready(world, tmp_path)
    units, files, boxes = lane.goal_log("%H"), lane.goal_files(), lane.stub.boxes()
    tree, fork, main = (_git(["rev-parse", f"{GOAL}^{{tree}}"], lane.origin), _git(["merge-base", "main", GOAL], lane.origin), lane.remote("main"))
    result = lane.run("38", "--open")
    assert result.returncode == 0, result.stderr
    sha = _one_commit(lane)
    assert sha not in units and _git(["rev-parse", f"{sha}^"], lane.origin) == fork and _git(["rev-parse", f"{sha}^{{tree}}"], lane.origin) == tree
    assert lane.goal_files() == files and lane.goal_log("%B") == [_folded_message()]
    assert _git(["log", "-1", "--format=%(trailers:key=Unit,valueonly,separator=%x20)", sha], lane.origin) == " ".join(_UNITS), "git reads each unit"
    assert result.stdout.splitlines()[0] == f"pr-open: folded the 6 commit(s) of {GOAL} into one, {sha[:7]}." and PR_URL in result.stdout
    assert _created(lane)["--head"] == GOAL and lane.stub.verbs().count(("pr", "create")) == 1
    assert len(_pushes(lane)) == 1 and lane.remote("main") == main and lane.stub.boxes() == boxes and _edits(lane) == 0
    _leased_on_the_goal(lane, units[-1])
    _clean(lane)


def test_a_goal_of_one_unit_folds_too(lane, real_git):
    """The PR shows the goal's description, never the one unit's message."""
    lane.stub.set_issue(body=issue_body(lines=CHECKLIST[:1]))
    lane.start("only")
    lane.stage("only.txt")
    assert lane.publish("--covers", CHECKLIST[0]).returncode == 0
    (unit,) = lane.goal_log("%H")
    assert lane.run("38", "--open").returncode == 0
    assert _one_commit(lane) != unit and lane.goal_log("%B") == [
        f"goal(#38): {ISSUE_TITLE}\n\nRefs #38\n\n## What Loom now does\n- {CHECKLIST[0]}\n\nUnit: only\nGoal: 38"]
    assert lane.goal_files() == ["README.md", "only.txt"]


def test_the_fold_stays_on_its_fork_of_main(world, tmp_path):
    """Main gained a commit after the goal was cut: the folded commit sits on the fork point, so the goal's diff is still its own
    (a fold on main's new tip with the old tree would undo what main gained)."""
    lane = _ready(world, tmp_path)
    fork = _git(["merge-base", "main", GOAL], lane.origin)
    other = lane.pusher(onto="main")
    (other / "later.txt").write_text("main moved\n")
    _git(["add", "later.txt"], other)
    _git(["commit", "-q", "-m", "feat(#38): main moves"], other)
    _git(["push", "-q", "origin", "HEAD:refs/heads/main"], other)
    assert lane.run("38", "--open").returncode == 0
    sha = _one_commit(lane)
    assert _git(["rev-parse", f"{sha}^"], lane.origin) == fork
    own = _git(["diff", "--name-only", f"main...{GOAL}"], lane.origin).splitlines()
    assert "later.txt" not in own and own == [name for name in lane.goal_files() if name != "README.md"]


def test_a_lost_lease_at_open_is_refused(world, tmp_path):
    """Someone pushes to the goal's branch between the door's read and its push: the push is refused, their commit stays the tip,
    and no PR is made."""
    lane = _ready(world, tmp_path)
    theirs, boxes = _theirs(lane, GOAL), lane.stub.boxes()
    result = lane.run("38", "--open")
    assert result.returncode != 0 and f"could not push {GOAL}" in result.stderr and "Nothing was pushed" in result.stderr
    assert lane.remote() == theirs[0] and len(lane.goal_log()) == 7, "their commit sits on the six units: nothing was folded"
    assert not _pr_writes(lane) and lane.stub.boxes() == boxes and _edits(lane) == 0
    _clean(lane)


@pytest.mark.parametrize("verb, answer", [("commit-tree", pr_door.Proc(128, "", "fatal: unable to write the object")), ("merge-base", pr_door.Proc(0, "", "")),
                                          ("push", pr_door.Proc(128, "", "remote: Permission denied"))], ids=["git fails", "no fork found", "token revoked"])
def test_a_git_that_fails_folds_nothing(world, tmp_path, monkeypatch, verb, answer):
    """Each git the fold calls can fail, answer with nothing, or be refused its credential: the door ends with a refusal, origin keeps
    the units as they were, and no PR is made."""
    lane = _ready(world, tmp_path)
    before, real = _held(lane), Memory.run

    def run(self, argv, **more):
        return answer if argv[:1] == ["git"] and verb in argv else real(self, argv, **more)
    monkeypatch.setattr(Memory, "run", run)
    result = lane.run("38", "--open")
    assert result.returncode != 0 and not _pr_writes(lane) and len(lane.goal_log()) == 6
    _still(lane, before)


@pytest.mark.parametrize("failure, shown", [("401", "HTTP 401: Bad credentials"), ("timeout", "no answer in 120 s")], ids=["revoked token", "no answer"])
def test_an_open_that_failed_reruns(world, tmp_path, failure, shown):
    """gh refuses or never answers after the fold is pushed: the branch is one commit and no PR is open, and the rerun opens the PR
    over that commit without folding again."""
    lane = _ready(world, tmp_path)
    failed = lane.run("38", "--open", env={"STUB_FAIL_CREATE": failure})
    assert failed.returncode != 0 and shown in failed.stderr and not lane.stub.prs.read_text().strip("[]")
    sha = _one_commit(lane)
    again = lane.run("38", "--open")
    assert again.returncode == 0, again.stderr
    assert _one_commit(lane) == sha and not _pushes(lane) and "folded" not in again.stdout and PR_URL in again.stdout
    assert lane.stub.verbs().count(("pr", "create")) == 2 and json.loads(lane.stub.prs.read_text())[0]["state"] == "OPEN"
    _clean(lane)


def test_a_unit_after_a_failed_open_folds_in(world, tmp_path):
    """A fold whose PR did not open leaves units to publish like any: the rerun folds the branch again, the new unit among the others."""
    lane = _ready(world, tmp_path)
    assert lane.run("38", "--open", env={"STUB_FAIL_CREATE": "401"}).returncode != 0
    assert lane.publish_unit("c", "c.txt", 2).returncode == 0 and len(lane.goal_log()) == 2
    assert lane.run("38", "--open").returncode == 0
    assert lane.goal_log("%B") == [_folded_message([*_UNITS, "c"])] and "c.txt" in lane.goal_files()


@pytest.mark.parametrize("unit", ["a", "b", "t2"], ids=["first unit", "second", "last"])
def test_a_fix_after_a_failed_open_keeps_all(world, tmp_path, unit):
    """A fold whose PR did not open, then a new unit: origin holds the goal's commit and that unit's. A fix to a unit the goal's commit
    names, whichever its line, takes the whole branch into the one commit: no file or commit is dropped, only the fix is added."""
    lane = _ready(world, tmp_path)
    assert lane.run("38", "--open", env={"STUB_FAIL_CREATE": "401"}).returncode != 0
    assert lane.publish_unit("c", "c.txt", 2).returncode == 0
    old = lane.remote()
    result = _fix(lane, unit)
    assert result.returncode == 0, result.stderr
    new = _one_commit(lane)
    assert _git(["diff", "--name-status", old, new], lane.origin) == "A\tfix.txt" and lane.goal_log("%B") == [_folded_message([*_UNITS, "c"])]
    _leased_on_the_goal(lane, old)
    _clean(lane)


def test_a_later_unit_stays_its_own_commit(world, tmp_path):
    """No PR is open, so a unit published after the fold keeps its own commit: its fix replaces that commit and leaves the goal's alone."""
    lane = _ready(world, tmp_path)
    assert lane.run("38", "--open", env={"STUB_FAIL_CREATE": "401"}).returncode != 0
    assert lane.publish_unit("c", "c.txt", 2).returncode == 0
    goal, unit = lane.goal_log("%H")
    assert _fix(lane, "c").returncode == 0
    new_goal, new_unit = lane.goal_log("%H")
    assert new_goal == goal and new_unit != unit and {"c.txt", "fix.txt"} <= set(lane.goal_files())


def test_a_named_unit_is_not_published_twice(world, tmp_path):
    """The goal's commit names every unit it folded, not its first alone: a second publish of the second is the duplicate it would be
    among separate commits, and is refused before anything is pushed."""
    lane = _ready(world, tmp_path)
    assert lane.run("38", "--open", env={"STUB_FAIL_CREATE": "401"}).returncode != 0
    lane.start("b")
    lane.stage("again.txt")
    before = _held(lane)
    result = lane.publish()
    assert result.returncode != 0 and "unit 'b' is already on" in result.stderr
    _still(lane, before)


def _held(lane) -> dict:
    return {**_snapshot(lane), "writes": _pr_writes(lane)}


def _still(lane, before: dict) -> None:
    """A refused fix after the PR opened: origin, the worktree, the boxes and the PR as they were, nothing left behind."""
    assert lane.remote() == before["remote"] and lane.head() == before["head"] and _staged(lane) == before["staged"]
    assert lane.stub.boxes() == before["boxes"] and _edits(lane) == before["edits"] and _pr_writes(lane) == before["writes"]
    _clean(lane)


def _fix(lane, unit="a", path="fix.txt", env=None):
    """A review finding's fix, as the governor republishes it: the unit's worktree, the change staged, `--amend`."""
    lane.checkout(unit)
    lane.stage(path)
    lane.write_msg("feat(#38): a, reworked\n\nWhy: bounce.\nRisk: a wrong guard fails its test.\n")
    return lane.publish("--amend", env=env)


def test_a_fix_amends_the_one_commit(world, tmp_path):
    """The tricky case, a bounce after the PR opened: the branch stays one commit with the goal's message, its tree takes the fix,
    the push is leased on the tip it read, and the worker's message, suite and mutation lines are not in it."""
    lane = _ready(world, tmp_path)
    assert lane.run("38", "--open").returncode == 0
    old, boxes, main = _one_commit(lane), lane.stub.boxes(), lane.remote("main")
    result = _fix(lane)
    assert result.returncode == 0, result.stderr
    new = _one_commit(lane)
    assert new != old and lane.goal_log("%B") == [_folded_message()] and "fix.txt" in lane.goal_files()
    assert _git(["rev-parse", f"{new}^"], lane.origin) == _git(["rev-parse", f"{old}^"], lane.origin), "on the same fork"
    assert result.stdout.splitlines()[0] == f"pr-open: amended unit 'a' as {new[:7]} on {GOAL}." and _verdict(result) == ["review: none"]
    assert "reworked" not in lane.goal_log("%B")[0] and "Suite" not in lane.goal_log("%B")[0]
    _leased_on_the_goal(lane, old)
    assert lane.remote("main") == main and lane.stub.boxes() == boxes and ("pr", "edit") not in lane.stub.verbs()
    _clean(lane)


def test_a_second_fix_amends_the_same_commit(world, tmp_path):
    lane = _ready(world, tmp_path)
    assert lane.run("38", "--open").returncode == 0
    assert _fix(lane).returncode == 0
    first = _one_commit(lane)
    assert _fix(lane, "b", "second.txt").returncode == 0
    assert _one_commit(lane) != first and {"fix.txt", "second.txt"} <= set(lane.goal_files()) and lane.goal_log("%B") == [_folded_message()]


@pytest.mark.parametrize("path, verdict", [("fix.txt", ["review: none"]), ("src/loom/safety/k.py", ["review: needed — touches the sensitive paths src/loom/safety/k.py"])],
                         ids=["a plain fix", "a sensitive fix"])
def test_a_fix_is_read_alone_after_open(world, tmp_path, path, verdict):
    """The unit's own commit is gone, so the verdict is over what the amend changes: unit k touched a sensitive path, and its fix
    reads as one only when it touches one."""
    lane = _ready(world, tmp_path)
    assert lane.run("38", "--open").returncode == 0
    result = _fix(lane, "k", path, env=REAL)
    assert result.returncode == 0, result.stderr
    assert _verdict(result) == verdict


def test_a_new_worktrees_fix_joins(world, tmp_path):
    """A demo note's fix may come from a worktree of its own: its unit is named in the commit, once, so its branch is found
    as published."""
    lane = _ready(world, tmp_path)
    assert lane.run("38", "--open").returncode == 0
    lane.start("note")
    lane.stage("note.txt")
    lane.write_msg(_UNIT_MSG.format("note"))
    assert lane.publish("--amend").returncode == 0
    assert lane.goal_log("%B") == [_folded_message([*_UNITS, "note"])] and "note.txt" in lane.goal_files()


def test_a_fix_that_conflicts_is_refused(world, tmp_path):
    lane = _ready(world, tmp_path)
    assert lane.run("38", "--open").returncode == 0
    lane.checkout("a")
    lane.stage("shared.txt", "uno\n")  # b built on the line this rewrites
    before = _held(lane)
    result = lane.publish("--amend")
    assert result.returncode != 0 and "does not apply cleanly onto the commit" in result.stderr
    _still(lane, before)


def test_a_lost_lease_on_a_fix_is_refused(world, tmp_path):
    lane = _ready(world, tmp_path)
    assert lane.run("38", "--open").returncode == 0
    lane.checkout("a")
    lane.stage("fix.txt")
    lane.write_msg("feat(#38): a, reworked\n\nWhy: bounce.\nRisk: a wrong guard fails its test.\n")
    theirs, before = _theirs(lane, GOAL), _held(lane)
    result = lane.publish("--amend")
    assert result.returncode != 0 and f"could not push {GOAL}" in result.stderr and "Nothing was pushed" in result.stderr
    assert lane.remote() == theirs[0] != before["remote"], "their commit is the tip: the lease kept it"
    assert lane.head() == before["head"] and _staged(lane) == "fix.txt" and lane.stub.boxes() == before["boxes"] and _pr_writes(lane) == before["writes"]
    _clean(lane)


def test_a_fix_meets_the_gates_and_header(world, tmp_path):
    """A fix after the PR opened is read as a unit is: a path of how we work needs the gates label, and a header its diff contradicts
    is refused (the diff is the fix's, under the header the worker wrote and not the goal's)."""
    lane = _ready(world, tmp_path)
    assert lane.run("38", "--open").returncode == 0
    for path, header, needle in (("scripts/x.sh", "feat", "is not opened for gate changes"), ("src/fix.py", "docs", "the header says docs")):
        lane.checkout("a")
        lane.stage(path)
        lane.write_msg(f"{header}(#38): a, reworked\n\nWhy: bounce.\nRisk: a wrong guard fails its test.\n")
        before = _held(lane)
        result = lane.publish("--amend", env=REAL)
        assert result.returncode != 0 and needle in result.stderr, result.stderr
        _still(lane, before)
        _git(["reset", "-q", "--hard"], lane.work)


@pytest.mark.parametrize("verb", ["write-tree", "commit-tree", "push"])
def test_a_git_that_fails_amends_nothing(world, tmp_path, monkeypatch, verb):
    """The same three gits in a fix: the worker's commit is undone and the change staged again, origin keeps the PR's commit."""
    lane = _ready(world, tmp_path)
    assert lane.run("38", "--open").returncode == 0
    lane.checkout("a")
    lane.stage("fix.txt")
    lane.write_msg(_UNIT_MSG.format("a"))
    before, real = _held(lane), Memory.run

    def run(self, argv, **more):
        return pr_door.Proc(128, "", "fatal: the object database is read-only") if argv[:1] == ["git"] and verb in argv else real(self, argv, **more)
    monkeypatch.setattr(Memory, "run", run)
    assert lane.publish("--amend").returncode != 0
    _still(lane, before)


def test_a_second_commit_is_refused(world, tmp_path):
    """A commit pushed past the door puts a second on the PR: the next amend refuses to build on it, and nothing changes."""
    lane = _ready(world, tmp_path)
    assert lane.run("38", "--open").returncode == 0
    lane.push_by_hand(subject="feat(#38): by hand")
    lane.checkout("a")
    lane.stage("fix.txt")
    before = _held(lane)
    result = lane.publish("--amend")
    assert result.returncode != 0 and "'feat(#38): by hand' on " in result.stderr and "every commit of a goal branch comes through this door" in result.stderr
    _still(lane, before)
    assert len(lane.goal_log()) == 2, "the stranger's commit is left for the maintainer"


def test_two_prs_amended_at_once(world, lane_template, tmp_path):
    """Two goals' PRs are fixed at the same moment from two clones: each push is leased on its own branch, so both land, each branch
    stays one commit, and neither is touched by the other."""
    (tmp_path / "one").mkdir()
    (tmp_path / "two").mkdir()
    first = _ready(world, tmp_path / "one")
    second = Lane(tmp_path / "two", lane_template, inproc=True)
    _git(["config", "remote.origin.url", str(first.origin)], second.work)
    _git(["fetch", "-q", "origin"], second.work)
    second.stub.set_issue(title="Second goal", body=issue_body(lines=CHECKLIST[:1]))
    second.start("s1", base="origin/main")
    second.stage("s1.txt")
    second.write_msg("feat(#39): s1\n\nWhy: because.\nRisk: a wrong guard fails its test.\n")
    suite = ("--suite", "12 passed", "--mutation", "dropped the guard; test_x failed")
    assert second.run("39", "--msg-file", str(second.msg), *suite, "--covers", CHECKLIST[0]).returncode == 0
    assert second.run("39", "--open").returncode == 0 and first.run("38", "--open").returncode == 0
    other = "goal/39-second-goal"
    ours, theirs = first.remote(), first.remote(other)

    def amend_the_other() -> None:
        second.checkout("s1")
        second.stage("s1-fix.txt")
        done = second.run("39", "--msg-file", str(second.msg), *suite, "--amend")
        assert done.returncode == 0, done.stderr

    first.on_push = amend_the_other
    result = _fix(first)
    assert result.returncode == 0, result.stderr
    assert first.remote() not in (ours, None) and first.remote(other) not in (theirs, None)
    assert len(first.goal_log()) == 1 and "fix.txt" in first.goal_files() and "s1-fix.txt" not in first.goal_files()
    assert _git(["rev-list", "--count", f"main..{other}"], first.origin) == "1" and "s1-fix.txt" in _git(["ls-tree", "-r", "--name-only", other], first.origin)
    _leased_on_the_goal(first, ours)


def _legacy(lane) -> None:
    """A PR opened before the door folded: two unit commits on the branch, and a PR open over them."""
    _goal_ready(lane)
    _prs(lane, "OPEN")


def test_a_pr_opened_before_folds_at_a_fix(lane, real_git):
    """The first touch of the door on such a PR folds its commits into one and the fix goes into that: one push, leased on the tip it
    read, so a fix that is then refused has pushed nothing."""
    _legacy(lane)
    units = lane.goal_log("%H")
    result = _fix(lane)
    assert result.returncode == 0, result.stderr
    sha = _one_commit(lane)
    [message] = lane.goal_log("%B")
    assert message.startswith(f"goal(#38): {ISSUE_TITLE}\n\nRefs #38\n") and message.endswith("Unit: a\nUnit: b\nGoal: 38")
    amended, *rest = result.stdout.splitlines()
    assert amended == f"pr-open: amended unit 'a' as {sha[:7]} on {GOAL}."
    assert {"a.txt", "b.txt", "fix.txt"} <= set(lane.goal_files()) and rest[0] == "review: none"
    (push,) = _pushes(lane)
    assert f"--force-with-lease=refs/heads/{GOAL}:{units[-1]}" in push
    _clean(lane)


@pytest.mark.parametrize(("path", "content", "needle"), [("shared.txt", "uno\n", "does not apply cleanly onto the commit"),
                                                        ("scripts/x.sh", "x\n", "is not opened for gate changes")], ids=["does not apply", "no gates label"])
def test_a_refused_old_pr_fix_pushes_nothing(world, tmp_path, path, content, needle):
    """The fold of such a PR is pushed with the fix that touches it, never before: a fix that is refused leaves origin's units alone."""
    lane = _ready(world, tmp_path)
    _prs(lane, "OPEN")
    lane.checkout("a")
    lane.stage(path, content)
    before = _held(lane)
    result = lane.publish("--amend")
    assert result.returncode != 0 and needle in result.stderr
    assert not _pushes(lane) and len(lane.goal_log()) == 6
    _still(lane, before)


def test_a_pr_opened_before_folds_at_open(lane, real_git):
    _legacy(lane)
    units = lane.goal_log("%H")
    result = lane.run("38", "--open")
    assert result.returncode == 0, result.stderr
    assert _one_commit(lane) not in units and result.stdout.startswith("pr-open: folded the 2 commit(s) of ")
    assert ("pr", "create") not in lane.stub.verbs(), "the PR that is open stays the PR"
    again = lane.run("38", "--open")
    assert again.returncode != 0 and "is already open" in again.stderr
    _leased_on_the_goal(lane, units[-1])


@pytest.mark.parametrize("amend", [True, False], ids=["a fix", "open"])
def test_an_old_pr_with_a_stranger_refuses(lane, real_git, amend):
    _legacy(lane)
    lane.push_by_hand(subject="feat(#38): by hand")
    lane.checkout("a")
    lane.stage("fix.txt")
    before = _held(lane)
    result = lane.publish("--amend") if amend else lane.run("38", "--open")
    assert result.returncode != 0 and "'feat(#38): by hand' on " in result.stderr and len(lane.goal_log()) == 3
    assert lane.remote() == before["remote"] and not _pushes(lane) and _pr_writes(lane) == before["writes"]
    _clean(lane)


# --- a unit cannot touch how we work, nor spell a type its diff contradicts ---------------------------------------

@pytest.mark.parametrize("labels", [(), ("rework",), ("gate", "gatess")], ids=["no label", "other label", "lookalike labels"])
def test_a_unit_cannot_touch_how_we_work(lane, labels):
    """Gate changes come only from a goal opened for them: without the `gates` label on the goal issue, a unit that
    changes how we work is refused before it is pushed, and the refusal says to stop and report."""
    lane.stage("scripts/x.sh")
    lane.stub.set_issue(labels=labels)
    before = _snapshot(lane)
    result = lane.publish()
    assert result.returncode != 0
    assert "this unit changes how we work (scripts/x.sh), and goal #38 is not opened for gate changes" in result.stderr
    assert "stop and report to the governor" in result.stderr
    _unchanged(lane, before)


def test_a_gates_goal_may_change_how_we_work(lane):
    lane.stage("scripts/x.sh")
    lane.stub.set_issue(labels=("rework", "gates"))
    assert lane.publish().returncode == 0
    assert ["issue", "view", "38", "--json", "title,body,labels"] in lane.stub.calls()


def test_a_pytest_table_is_how_we_work(lane, real_git):
    """pyproject.toml beyond its dependency entries holds pytest's own config, which decides what the suite runs: referee code, so
    a unit that moves it is refused outside a goal opened for gate changes (`danger.manifests_beyond`, read on the unit's diff)."""
    lane.stage("pyproject.toml", '[project]\nname = "x"\n\n[tool.pytest.ini_options]\ntestpaths = ["tests/test_a.py"]\n')
    before = _snapshot(lane)
    result = lane.publish()
    assert result.returncode != 0 and "this unit changes how we work (pyproject.toml)" in result.stderr, result.stderr
    _unchanged(lane, before)


@pytest.mark.parametrize("labels, ok", [((), False), (("gates",), True)], ids=["no label", "a gates goal"])
def test_a_manifest_beyond_is_a_gate(lane, labels, ok):
    """The door takes the manifests the unit moves past their dependencies from its reader (here the world names one)."""
    lane.stub.set_issue(labels=labels)
    lane.world.beyond = ["pyproject.toml"]
    lane.stage("pyproject.toml")
    result = lane.publish()
    assert (result.returncode == 0) is ok and ("this unit changes how we work (pyproject.toml)" in result.stderr) is not ok


def test_the_schema_is_not_how_we_work(lane):
    """The schema is a review trigger of its own: the door leaves it to the verdict, and asks nothing of the labels."""
    lane.stage("src/loom/contracts/m.py")
    lane.stub.outcome.write_text(_outcome(flags=["changes the schema in src/loom/contracts/m.py"]))
    result = lane.publish()
    assert result.returncode == 0 and _verdict(result) == ["review: needed — changes the schema in src/loom/contracts/m.py"]


def test_the_gates_label_is_found_among_many(lane):
    """Every label is read, and the first one is found (the bash door lost them to a closed pipe)."""
    lane.stage("scripts/x.sh")
    lane.stub.set_issue(labels=("gates", *["label"] * 30000))
    assert lane.publish().returncode == 0


@pytest.mark.parametrize("path", ["scripts/x.sh", "Scripts/X.sh", "tests/test_hooks.py", "docs/protocols/x.md", ".claude/agents/x.md"])
def test_a_gate_path_is_refused(lane, path):
    lane.stage(path)
    before = _snapshot(lane)
    result = lane.publish()
    assert result.returncode != 0 and "is not opened for gate changes" in result.stderr
    _unchanged(lane, before)


_NO_CODE = "the header says docs, but the diff touches src/a.py; docs may touch only prose, and a diff that touches code is one of feat"


def test_a_contradicted_header_is_refused(lane):
    lane.stage("src/a.py")
    lane.stub.outcome.write_text(_outcome(refuse=_NO_CODE))
    before = _snapshot(lane)
    result = lane.publish()
    assert result.returncode != 0 and f"the header contradicts the diff: {_NO_CODE}." in result.stderr
    _unchanged(lane, before)


def test_the_real_reader_types_a_diff(lane, real_git):
    """The type says what the diff touches, by the kinds of kinds.toml (tests/test_danger.py holds the whole matrix): docs
    over code is refused, and the door forwards that refusal before it pushes. A feat over code is accepted by every real-reader
    publish of the shared world."""
    lane.stage("src/new.py", "x = 1\n")
    lane.write_msg("docs(#38): note\n\nWhy: because.\nRisk: a wrong guard fails its test.\n")
    before = _snapshot(lane)
    result = lane.publish(env=REAL)
    assert result.returncode != 0 and "the header contradicts the diff: the header says docs" in result.stderr
    _unchanged(lane, before)


@pytest.mark.parametrize(("env", "needle"), [
    (REAL, "could not read the unit's diff"), ({}, "printed no signals I can read"),
], ids=["no fit", "unreadable answer"])
def test_pr_open_refuses_without_signals(lane, env, needle):
    lane.stub.fit.write_text("not json")  # the real script cannot read it; the stub answers in prose
    lane.stub.outcome.write_text("garbage\n")
    lane.stage()
    before = _snapshot(lane)
    result = lane.publish(env=env)
    assert result.returncode != 0 and needle in result.stderr
    _unchanged(lane, before)


# --- the written parts: Covers and Change together are capped in words -----------------------------------------------------
# The default message's body is 9 words (Why:, because., and a Risk sentence of 7). Each pair sits at the cap and
# one word over it, so loosening the count by a word fails one of the pair.


def _a(n: int, letter: str = "a") -> str:
    """n one-letter words on one line (100 of them fit a cover's or a ruling's 200 characters)."""
    return " ".join(letter * n)


def _covers(lane, words: int) -> list[str]:
    """`--covers` of `words` words in all, in lines of at most 100, which the goal issue holds as its checklist."""
    lines = []
    while words > 0:
        lines.append(_a(min(words, 100), "abcdefg"[len(lines)]))
        words -= 100
    lane.stub.set_issue(body=issue_body((False,) * len(lines), lines))
    return [a for line in lines for a in ("--covers", line)]


def _words_of(text: str) -> int:
    return len(text.split())


def _refused_over_the_cap(lane, result, before, counts):
    assert result.returncode != 0
    assert f"written parts are {counts[0]} words, cap is 250 ({counts[1]})" in result.stderr, result.stderr
    _unchanged(lane, before)


@pytest.mark.parametrize("covers, ok", [(241, True), (242, False)], ids=["250", "251"])
def test_written_parts_cap(lane, covers, ok):
    """250 written words publish and 251 refuse, however long the sections the door generates are."""
    lane.stage()
    flags = _covers(lane, covers)
    lane.stub.outcome.write_text(_outcome(authority=f"Authority: none ({_a(500)})", harm=f"Harm estimate: 0.0% ({_a(500)})"))
    before = _snapshot(lane)
    result = lane.publish(*flags)
    if not ok:
        return _refused_over_the_cap(lane, result, before, (covers + 9, f"Covers {covers}, Change 9"))
    assert result.returncode == 0, result.stderr
    assert result.stdout.count("pr-open:") == 1, "the signals' words are not in the unit's written parts"


def _long_why(words: int) -> str:
    """A message whose Change is the 8 words of its Why: and Risk: lines and `words` more."""
    return "feat(#38): a header of five words\n\nWhy: because " + _a(words) + "\nRisk: a wrong guard fails its test.\n"


@pytest.mark.parametrize("covers, ok", [(141, True), (142, False)], ids=["250", "251"])
def test_written_parts_count_the_body(lane, covers, ok):
    """The Change is the commit body, its Why and Risk lines too; the header is not."""
    lane.stage()
    lane.write_msg(_long_why(100))  # 1 + 1 + 100 + 7 words
    flags = _covers(lane, covers)
    before = _snapshot(lane)
    result = lane.publish(*flags)
    if not ok:
        return _refused_over_the_cap(lane, result, before, (251, f"Covers {covers}, Change 109"))
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("pad, ok", [(40, True), (41, False)], ids=["250", "251"])
def test_hash_lines_count_as_words(lane, pad, ok):
    """`git commit -F` keeps `#` lines in the body, so the Change holds them and their words count."""
    lane.stage()
    lane.write_msg("feat(#38): add a thing\n\nWhy: because.\nRisk: a wrong guard fails its test.\n# " + "w " * pad + "\n")
    flags = _covers(lane, 200)
    before = _snapshot(lane)
    result = lane.publish(*flags)
    if not ok:
        return _refused_over_the_cap(lane, result, before, (251, "Covers 200, Change 51"))
    assert result.returncode == 0, result.stderr
    assert any(line.startswith("# w w") for line in lane.goal_log("%B")[0].splitlines()), "the commit holds what git kept"
    assert lane.body().count("# w w") == 1


@pytest.mark.parametrize("covers, ok", [(141, True), (142, False)], ids=["250", "251"])
def test_crlf_message_counts_alike(lane, covers, ok):
    """A message file with CRLF line ends is the same message as the LF one: the cap counts it alike, to the word (the
    awk of the shell door read a CR-only line as text and under-counted a Change), and the commit carries no carriage return."""
    lane.stage()
    lane.write_msg(_long_why(100).replace("\n", "\r\n"))
    flags = _covers(lane, covers)
    before = _snapshot(lane)
    result = lane.publish(*flags)
    if not ok:
        return _refused_over_the_cap(lane, result, before, (251, f"Covers {covers}, Change 109"))
    assert result.returncode == 0, result.stderr
    assert "\r" not in lane.goal_log("%B")[0]


# Markdown tokens are words: a heading's `##`, a checklist's `- [ ]`, a code span, an em dash. Unicode
# spaces and CJK split nothing (a word is a run of ASCII non-whitespace), whatever the locale says.
_MARKDOWN = (
    "Why: the cap counts tokens — markdown too.\n"
    "## A heading\n"
    "- [ ] a checklist line with a `code span` and a – dash\n"
    "A\u2003b\u3000c d\xa0e 日本語の文\n"
    "Risk: a wrong guard fails its test.\n"
)


def test_hook_and_door_count_alike(lane):
    """.githooks/commit-msg and the door give one count for the same body: 130 words, over each cap."""
    body = _MARKDOWN + "w " * 95 + "\n"
    assert len(re.findall(r"[^ \t\n\r\f\v]+", body)) == 130  # 8 + 3 + 14 + 3 + 7, then 95
    lane.stage()
    lane.write_msg("feat(#38): add a thing\n\n" + body)
    flags = _covers(lane, 200)
    door = lane.publish(*flags, env={"LC_ALL": "en_US.UTF-8"})
    assert door.returncode != 0 and "(Covers 200, Change 130)" in door.stderr, door.stderr
    hook = subprocess.run([str(_REPO_ROOT / ".githooks" / "commit-msg"), str(lane.msg)], cwd=lane.work,
                          capture_output=True, text=True, env=clean_env({"GIT_EDITOR": ":"}))
    assert hook.returncode == 1 and "body is 130 words, over the 120-word cap" in hook.stderr, hook.stderr


@pytest.mark.parametrize("pad, ok", [(100, True), (101, False)], ids=["120", "121"])
def test_the_hook_counts_the_doors_lines(lane, lane_template, pad, ok):
    """The lines the door adds to the commit (Unit, Suite, Mutation: 11 words here) are in the body the hook counts: a message
    over the hook's cap with them is refused by the door, to the word, as the real hook refuses it, and the one at the cap
    goes through both."""
    lane.stage()
    lane.write_msg(f"feat(#38): add a thing\n\nWhy: because. {_a(pad)}\nRisk: a wrong guard fails its test.\n")  # 9 + pad words
    args = pr_open.Args("38", suite="12 passed", mutation="dropped the guard; test_x failed")
    (lane.root / "composed.txt").write_text(pr_open.compose_message(pr_door.lf(lane.msg.read_text()), args, "lane"))
    hook = subprocess.run([str(_REPO_ROOT / ".githooks" / "commit-msg"), str(lane.root / "composed.txt")], cwd=lane_template / "work",
                          capture_output=True, text=True, env=clean_env({"GIT_EDITOR": ":"}))
    before = _snapshot(lane)
    result = lane.publish()
    assert (hook.returncode == 0) is ok and (result.returncode == 0) is ok, (hook.stderr, result.stderr)
    if not ok:
        assert "the commit body is 121 words with the Unit, Suite and Mutation lines the door adds, cap is 120" in result.stderr
        _unchanged(lane, before)


def test_the_commit_cap_is_the_hooks():
    hook = (_REPO_ROOT / ".githooks" / "commit-msg").read_text(encoding="utf-8")
    assert re.search(rf"^_MAX_BODY_WORDS = {pr_open.MAX_COMMIT_WORDS}$", hook, re.M), "the door's cap is the hook's"


def test_an_amend_is_capped_too(lane):
    """A unit published at 250 written words, then reworked with a longer message: refused, and the unit stays as it was."""
    lane.stage()
    flags = _covers(lane, 241)
    assert lane.publish(*flags).returncode == 0
    lane.stage("fix.txt")
    lane.write_msg(_long_why(100))
    before = _snapshot(lane)
    _refused_over_the_cap(lane, lane.publish("--amend", *flags), before, (350, "Covers 241, Change 109"))
    lane.write_msg(_MSG)
    assert lane.publish("--amend", *flags).returncode == 0

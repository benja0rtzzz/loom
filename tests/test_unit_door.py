"""scripts/unit_door.py in-process: what the unit door decides, without the wrapper.

A unit's staged change becomes one commit on the goal's local branch, and nothing leaves the checkout: no push, no fetch, no PR.
Every refusal has a case asserting its own message and the absence of side effects, so removing the guard fails the case
rather than hiding behind a later check. The decisions are functions (parse, check_args, pick, with_ticks, read_signals,
compose_message, goal_base ...) called directly; the door as a whole runs against a `Memory` shell (tests/doors.py): git is
real, in a sandbox clone whose `origin` is a bare repo under `tmp_path`; gh, danger.py and the suite answer from the Stub's
files, and the tracker door runs for real over the gh stub, so a tick that is more than a box is refused as it is refused
live. Cases that need the fake world (no repository) run on `ScriptedLane`, whose git is answered by tests/doors.py `Unit`.
tests/test_door_wrappers.py runs the wrapper as a process, for what only a process shows.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from .doors import (CHECKLIST, GOAL, REAL, Lane, Memory, ScriptedLane, Stub, clean_env, git as _git, issue_body,
                    lane_template_for, outcome_text as _outcome, run_door, worktrees as _worktrees)

pytestmark = pytest.mark.tooling

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT / "scripts"))
import door  # noqa: E402
import unit_door  # noqa: E402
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
    return {key: value for key, value in unit_door.trailers_of(message)}


def _pr_writes(lane):
    return [v for v in lane.stub.verbs() if v in (("pr", "create"), ("pr", "edit"))]


def _unchanged(lane, before: dict) -> None:
    """A refused publish: the goal branch as it was, the unit's head and staged change as they were, no box ticked, no PR, and
    nothing left behind."""
    assert lane.local() == before["local"] and lane.head() == before["head"] and _staged(lane) == before["staged"]
    assert lane.stub.boxes() == before["boxes"] and _edits(lane) == before["edits"]
    assert not _pr_writes(lane)
    _clean(lane)


def _snapshot(lane) -> dict:
    return {"local": lane.local(), "head": lane.head(), "staged": _staged(lane), "boxes": lane.stub.boxes(), "edits": _edits(lane)}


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
    args = unit_door.parse(["38", "--msg-file", "m.txt", "--suite", "1 passed", "--mutation", "broke it",
                          "--covers", "one", "--covers", "two", "--amend"])
    assert (args.issue, args.msg, args.suite, args.mutation, args.amend) == ("38", "m.txt", "1 passed", "broke it", True)
    assert args.covers == ["one", "two"]


@pytest.mark.parametrize("argv", [[], ["38", "--nope"], ["38", "--suite"], ["38", "--covers"], ["38", "--oversize"], ["38", "--unit"],
                                  ["38", "--refs"], ["38", "--closes"], ["38", "--ruling", "r"], ["38", "--ruling"]],
                         ids=["none", "unknown flag", "suite without value", "covers without value", "oversize", "unit without value",
                              "refs", "closes", "ruling", "ruling without value"])
def test_parse_wants_usage(argv):
    with pytest.raises(door.Usage):
        unit_door.parse(argv)


def test_parse_takes_a_flaglike_value():
    assert unit_door.parse(["38", "--suite", "--open"]).suite == "--open"


@pytest.mark.parametrize("issue", ["x", "3a", "-1", "", "３８"])
def test_parse_wants_a_number(issue):
    with pytest.raises(door.Refusal, match=f"issue must be a number, got '{issue}'"):
        unit_door.parse([issue])


@pytest.mark.parametrize(("subject", "issue", "needle"), [
    ("add a thing", "38", "message header 'add a thing' is not `type(#N): title`"),
    ("", "38", "message header '' is not"),
    ("feat(#39): wrong unit", "38", "message header names #39 but this unit is for #38"),
    ("feat(#038): wrong spelling", "38", "names #038 but this unit is for #38"),
    ("Feat(#38): a capital", "38", "is not `type(#N): title`"),
], ids=["no type", "empty", "other unit", "zero padded", "capital"])
def test_check_header_refuses(subject, issue, needle):
    with pytest.raises(door.Refusal, match=re.escape(needle)):
        unit_door.check_header(subject, issue)


def test_check_header_takes_a_scoped_type():
    unit_door.check_header("fix-it(#38): a title: with a colon", "38")


@pytest.mark.parametrize(("message", "header"), [
    (_MSG, "feat(#38): add a thing"),
    ("\n\n  \t\nfeat(#38): after blank lines\n", "feat(#38): after blank lines"),
    ("# a note\nfeat(#38): add a thing\n", "# a note"),
    ("", ""),
], ids=["plain", "blank lines first", "comment first", "empty"])
def test_header_is_the_first_line(message, header):
    assert unit_door.header_of(message) == header


@pytest.mark.parametrize(("message", "change"), [
    (_MSG, "Why: because.\nRisk: a wrong guard fails its test.\n"),
    ("feat(#38): only a subject\n", ""),
    ("# a note\nfeat(#38): subject\n\nbody one\n\nbody two\n", "body one\n\nbody two\n"),
    ("feat(#38): subject\n \t \nbody after a blank line of blanks\n", "body after a blank line of blanks\n"),
    ("feat(#38): subject\n\n\nbody\n", "\nbody\n"),
], ids=["body", "no body", "subject paragraph of two lines", "blank of blanks", "two blank lines"])
def test_change_follows_the_subject(message, change):
    assert unit_door.change_of(message) == change


def test_crlf_in_a_message_is_a_newline():
    """A message file written with CRLF counts and reads as the same message: the blank line after the subject ends the
    subject's paragraph, and no carriage return reaches a header, a count or the body."""
    crlf = _MSG.replace("\n", "\r\n")
    message = door.lf(crlf)
    assert "\r" not in message and unit_door.header_of(message) == "feat(#38): add a thing"
    assert unit_door.change_of(message) == unit_door.change_of(_MSG)


def test_signals_are_read_as_given():
    text = _outcome(holds=[("b", "raises the tooling budget"), ("c", "changes the decision text of DESIGN.md"), ("e", "reaches a new scope")],
                    flags=["one", "two"])
    signals = unit_door.read_signals(text.rstrip("\n"))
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
    with pytest.raises(door.Refusal, match=re.escape(needle)):
        unit_door.read_signals(text.rstrip("\n"))


def test_gates_label_must_be_whole():
    with pytest.raises(door.Refusal, match="goal #38 is not opened for gate changes"):
        unit_door.gates_refusal(["scripts/x.sh"], ["gate", "gatess", ""], "38")
    unit_door.gates_refusal(["scripts/x.sh"], ["rework", "gates"], "38")
    unit_door.gates_refusal([], [], "38")


@pytest.mark.parametrize(("paths", "named"), [
    (["scripts/x.sh"], "scripts/x.sh"), (["Scripts/X.sh"], "Scripts/X.sh"), (["tests/test_hooks.py"], "tests/test_hooks.py"),
    (["docs/protocols/x.md", "src/a.py"], "docs/protocols/x.md"), (["CLAUDE.md"], "CLAUDE.md"), (["b/scripts/x.sh", "kinds.toml"], "kinds.toml"),
], ids=["script", "case", "gate test", "prose", "claude", "only the class"])
def test_how_we_work_is_the_one_class_table(paths, named):
    """Prose is a decision question and referee code a review trigger, so neither signal alone is "how we work": the
    refusal reads danger.py's class table, whichever way the signals split it, and names the paths that are in it."""
    with pytest.raises(door.Refusal, match=re.escape(f"changes how we work ({named})")):
        unit_door.gates_refusal(paths, [], "38")


def test_the_rest_is_no_gate():
    unit_door.gates_refusal(["src/loom/contracts/m.py", "src/a.py", "src/loom/safety/k.py", "tests/test_new.py", "CLAUDE.md.bak"], [], "38")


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
    assert unit_door.slug_of(title) == slug


def test_only_the_checklist_is_read():
    body = ("## Why\n- [ ] not a task here\n\n## Checklist (each line's proof: a test)\n```\n- [ ] in a fence\n```\n"
            "- [x]  real   one\n- [ ] real two\n  wrapped on\n* [ ] a starred one\n\n## Done\n- [ ] nor this\n")
    found = unit_door.checklist(body)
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
    assert unit_door.pick(unit_door.checklist(issue_body()), cover, "38").text == text


@pytest.mark.parametrize(("cover", "needle"), [
    ("the", "names 3 checklist lines of goal #38, not one"),
    ("a line the issue does not hold", "names 0 checklist lines of goal #38, not one: nothing is published"),
    ("checklist line", "names 0 checklist lines"),
], ids=["ambiguous start", "unknown", "middle of a line"])
def test_a_cover_of_no_one_line_refuses(cover, needle):
    with pytest.raises(door.Refusal, match=re.escape(needle)):
        unit_door.pick(unit_door.checklist(issue_body()), cover, "38")


def test_two_equal_lines_are_not_picked():
    tasks = unit_door.checklist(issue_body(lines=["same line", "same line", "other"]))
    with pytest.raises(door.Refusal, match="names 2 checklist lines"):
        unit_door.pick(tasks, "same line", "38")
    assert unit_door.pick(tasks, "other", "38").text == "other"


def test_ticking_changes_only_boxes():
    body = issue_body().replace("\n", "\r\n")
    new, now = unit_door.with_ticks(body, ["the second checklist line", "the second"], "38")
    assert now == ["the second checklist line"], "named twice, ticked once"
    assert new == body.replace("- [ ] the second", "- [x] the second", 1) and new.count("\r\n") == body.count("\r\n")
    assert tracker.tick_only(body, new)
    assert unit_door.with_ticks(new, ["the second checklist line"], "38") == (new, []), "a ticked line stays and is not listed"


def test_compose_message_adds_trailers():
    args = unit_door.Args("38", suite=" 12 passed ", mutation="broke it; test_x failed")
    composed = unit_door.compose_message("\n \n" + _MSG, args, "lane")
    assert composed == _MSG.rstrip("\n") + "\n\nUnit: lane\nSuite: 12 passed\nMutation: broke it; test_x failed\n"
    assert unit_door.trailers_of(composed) == [("Unit", "lane"), ("Suite", "12 passed"), ("Mutation", "broke it; test_x failed")]


@pytest.mark.parametrize("message", [_MSG, "feat(#38): only a subject\n", "feat(#38): s\n\nUnit: x\nand prose\n", "a\n\nUnit: x\n\nbody\n"],
                         ids=["body lines", "subject only", "mixed paragraph", "trailer then prose"])
def test_trailers_are_the_last_paragraph(message):
    """Why: and Risk: lines of a body are `Key: value` too, but only the last paragraph, when it is nothing else, is read."""
    found = unit_door.trailers_of(message)
    assert found == ([("Why", "because."), ("Risk", "a wrong guard fails its test.")] if message == _MSG.replace("\n\n", "\n\n") and False else found)
    assert ("Unit", "x") not in found


def test_a_commit_is_read_from_trailers():
    composed = unit_door.compose_message(_MSG, unit_door.Args("38", suite="s", mutation="m"), "u")
    assert unit_door.unit_commit("a" * 40, composed) == unit_door.UnitCommit("a" * 40, "feat(#38): add a thing", "u", "s", "m")
    assert unit_door.unit_commit("b" * 40, "feat(#38): by hand\n\nWhy: x.\nRisk: y.\n").unit == "", "a hand-made commit names no unit"
    old = composed + "Ruling: from an older door\n"
    assert unit_door.unit_commit("c" * 40, old) == unit_door.UnitCommit("c" * 40, "feat(#38): add a thing", "u", "s", "m"), "a ruling trailer is no part of a unit"


def test_the_verdict_names_flags_and_holds():
    clean = unit_door.read_signals(_outcome().rstrip("\n"))
    assert unit_door.verdict_lines(clean) == ["critical: none"]
    held = unit_door.read_signals(_outcome(holds=[("b", "raises the tooling budget from 170 s to 200 s"), ("", "")],
                                         flags=["one", " ", "two"]).rstrip("\n"))
    assert unit_door.verdict_lines(held) == ["critical: one; two", "Hold b: it raises the tooling budget from 170 s to 200 s."]
    assert unit_door.verdict_lines(unit_door.read_signals(_outcome(holds=[("e", "adds a scope")]).rstrip("\n"))) == [
        "critical: none", "Hold e: it adds a scope."], "a hold alone needs no review: it is a question for the maintainer"


def test_the_decided_lines_are_read_as_typed():
    """The goal issue's `## Decided` section, as typed: a backslash, a `#N`, a fenced line and another section stay what they are."""
    body = ("## Why\nw\n\n## Decided\n- keeps `\\n` and C:\\dir as typed\n- see #12 for why\r\n\n  - an indented one\n```\n- fenced\n```\n"
            "-\n<!-- a comment -->\n\n## Done\n- not this\n")
    assert unit_door.decided_of(body) == ["- keeps `\\n` and C:\\dir as typed", "- see #12 for why", "  - an indented one"]
    assert unit_door.decided_of("## Why\nw\n") == [] and unit_door.decided_of("") == []


def test_a_unit_commit_names_goal_and_units():
    """A landed goal commit names its `Goal:` and each `Unit:` it holds; a unit commit names its unit and no goal."""
    found = unit_door.unit_commit("a" * 40, "goal(#38): Doors\n\nRefs #38\n\nUnit: a\nUnit: b\nGoal: 38\n")
    assert (found.subject, found.goal, found.names, found.suite) == ("goal(#38): Doors", "38", ("a", "b"), "")
    unit = unit_door.unit_commit("b" * 40, unit_door.compose_message(_MSG, unit_door.Args("38", suite="s", mutation="m"), "u"))
    assert unit.goal == "" and unit.names == ("u",)


# --- the arguments, with no repository --------------------------------------------------------------------


def _blank(tmp_path: Path, *args: str):
    """The door somewhere that is no repository: it must refuse before touching git or gh."""
    msg = tmp_path / "msg.txt"
    msg.write_text(_MSG)
    stub = Stub(tmp_path)
    memory = Memory(stub, clean_env(stub.env()), cwd=tmp_path)
    result = run_door(unit_door, ["38", "--msg-file", str(msg), *args], memory)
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
def test_unit_covers_refusals(tmp_path, flags, needle):
    result = _blank(tmp_path, *_OK, *flags)
    assert result.returncode != 0 and needle in result.stderr, result.stderr


@pytest.mark.parametrize(("flag", "value", "needle"), [
    ("--suite", "a\nb", "--suite must be one line"),
    ("--suite", "s" * 121, "--suite must be one line of at most 120 characters"),
    ("--suite", "", "--suite \"<result>\" is required"),
    ("--mutation", "m" * 201, "--mutation must be one line of at most 200 characters"),
    ("--mutation", "", "--mutation \"<line>\" is required"),
], ids=["multi-line suite", "long suite", "empty suite", "long mutation", "empty mutation"])
def test_unit_suite_and_mutation_refusals(tmp_path, flag, value, needle):
    args = ["--suite", "1 passed", "--mutation", "m", "--covers", "x"]
    args[args.index(flag) + 1] = value
    result = _blank(tmp_path, *args)
    assert result.returncode != 0 and needle in result.stderr, result.stderr


@pytest.mark.parametrize("missing", ["--suite", "--mutation"])
def test_unit_needs_suite_and_mutation(tmp_path, missing):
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


def test_open_is_no_flag(tmp_path):
    """The goal's PR is gone: `--open` is an unknown flag, so the door prints its usage and asks nothing of git or gh."""
    with pytest.raises(door.Usage):
        unit_door.parse(["38", "--open"])
    result = _blank(tmp_path, "--open", *_OK, "--covers", "x")
    assert result.returncode == 2 and result.stderr.startswith("usage:"), result.stderr


def test_a_missing_message_file_refuses(tmp_path):
    stub = Stub(tmp_path)
    memory = Memory(stub, clean_env(stub.env()), cwd=tmp_path)
    result = run_door(unit_door, ["38", "--msg-file", str(tmp_path / "gone.txt"), *_OK, "--covers", "x"], memory)
    assert result.returncode == 1 and f"unit: no such file: {tmp_path / 'gone.txt'}" in result.stderr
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
    lane.world.goals.update({"goal/38-one": [("1" * 40, _MSG)], "goal/38-two": [("2" * 40, _MSG)]})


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
    ("ahead_of_the_goal", _ahead_of_the_goal, [], "holds 1 commit(s) goal/38-doors-one-pr-per-goal lacks"),
    ("two_goal_branches", _two_goal_branches, [], "several local branches hold goal #38 (goal/38-one, goal/38-two)"),
    ("issue_unreadable", _issue_unreadable, [], "could not read goal #38"),
    ("unknown_cover", _staged_change, ["--covers", "a line the issue does not hold"], "names 0 checklist lines of goal #38, not one: nothing is published"),
    ("one_bad_cover_of_two", _staged_change, ["--covers", CHECKLIST[0], "--covers", "a line the issue does not hold"], "names 0 checklist lines"),
    ("ambiguous_cover", _staged_change, ["--covers", "the"], "names 3 checklist lines of goal #38, not one"),
    ("amend_no_goal_yet", _staged_change, ["--amend"], "no local branch holds goal #38, so unit 'lane' has no commit to rework"),
    ("amend_other_unit", lambda lane: (lane.publish_unit("a", "a.txt"), lane.start("b"), lane.stage("b.txt")), ["--amend"],
     "goal/38-doors-one-pr-per-goal holds 0 commits of unit 'b'; an --amend replaces exactly one"),
]


@pytest.mark.parametrize(("setup", "extra", "needle"), [c[1:] for c in _PUBLISH_REFUSALS], ids=[c[0] for c in _PUBLISH_REFUSALS])
def test_unit_refusals(lane, setup, extra, needle):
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
    assert door.closing(f"Why: {text} for good") is not None, text
    assert "\n" not in door.closing(text), "the refusal quotes it on one line"


@pytest.mark.parametrize("text", _SPARED)
def test_other_words_are_no_closing_form(text):
    assert door.closing(text) is None, text


@pytest.mark.parametrize("why", _CLOSES)
def test_a_closing_keyword_is_refused(lane, why):
    """GitHub closes the issue a pushed commit names after a keyword: the goal closes at demo acceptance, so no unit message
    says it (the landed goal commit says `Refs`)."""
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


# --- the first unit makes the goal's local branch; a unit is one commit on its tip --------------------------------


def test_first_unit_makes_local_goal_branch(world):
    lane, first = world.lane, world.lane.local_log("%H")[0]
    assert lane.local_log()[0] == "feat(#38): a"
    assert _git(["rev-parse", f"{first}^"], lane.work) == _git(["rev-parse", "main"], lane.work), "made from main"
    assert lane.remote() is None and lane.remote("a") is None, "origin holds no goal branch: the unit reaches no remote"
    assert world.said["a"].stdout.splitlines()[0] == f"unit: published unit 'a' as {first[:7]} on {GOAL}."
    assert not _pr_writes(lane), "no PR opens with a unit"
    _clean(lane)


def test_a_unit_stays_local(lane, real_git):
    """The unit door pushes and fetches nothing: the commit lands on the local goal branch, and origin holds no goal branch."""
    assert lane.publish_unit("a", "a.txt").returncode == 0
    assert lane.local() and lane.remote() is None
    assert not [argv for argv in lane.memory.ran if "push" in argv or "fetch" in argv or "ls-remote" in argv]
    _clean(lane)


def test_the_slug_comes_from_the_goals_title(lane):
    lane.stub.set_issue(title="Fix the cache, again!")
    lane.stage()
    assert lane.publish().returncode == 0
    assert lane.local("goal/38-fix-the-cache-again") == lane.head() and lane.local() is None


def test_a_retitled_goal_keeps_its_branch(lane):
    """The branch is found by its number: a title changed since the first unit makes no second branch."""
    assert lane.publish_unit("a", "a.txt").returncode == 0
    lane.stub.set_issue(title="A better title", body=lane.stub.issue_body())
    assert lane.publish_unit("b", "b.txt", 1).returncode == 0
    assert lane.local_log() == ["feat(#38): a", "feat(#38): b"] and lane.local("goal/38-a-better-title") is None


def test_the_commit_carries_unit_trailers(lane):
    lane.start("my-unit/1")
    lane.stage()
    result = lane.publish()
    assert result.returncode == 0, result.stderr
    (message,) = lane.local_log("%B")
    assert message == _MSG.rstrip("\n") + "\n\nUnit: my-unit/1\nSuite: 12 passed\nMutation: dropped the guard; test_x failed", "a unit keeps no ruling"
    assert "Unit: lane" not in message, "the unit is named by its branch"


def test_two_units_in_a_row(world):
    lane, shas = world.lane, world.lane.local_log("%H")
    assert lane.local_log()[:2] == ["feat(#38): a", "feat(#38): b"], "branch order is publish order"
    assert _git(["rev-parse", f"{shas[1]}^"], lane.work) == shas[0], "the second sits on the first"
    assert [_trailers(m)["Unit"] for m in lane.local_log("%B")] == ["a", "b", "m", "k", "t1", "t2"]
    assert lane.local_files() == ["DESIGN.md", "README.md", "a.txt", "b.txt", "m.txt", "shared.txt", "src/a.py", "src/loom/safety/k.py",
                                 "tests/test_a.py"]
    assert lane.stub.boxes() == [True, True, True] and not _pr_writes(lane)


def test_a_moved_goal_takes_the_unit_on_top(world):
    """m was cut from main before a and b were published: its one commit went on the new tip."""
    lane, shas = world.lane, world.lane.local_log("%H")
    assert lane.local_log()[2] == "feat(#38): m" and _git(["rev-parse", f"{shas[2]}^"], lane.work) == shas[1]
    assert _git(["rev-parse", "m"], lane.work) != shas[2], "the unit's own commit was copied onto the new tip"


def test_a_conflict_changes_nothing(world, tmp_path):
    lane = world.fork(tmp_path)
    lane.start("x", base="origin/main")
    lane.stage("shared.txt", "from x\n")
    lane.write_msg(_UNIT_MSG.format("x"))
    before = _snapshot(lane)
    result = lane.publish("--covers", CHECKLIST[0])
    assert result.returncode != 0
    assert f"unit 'x' does not apply cleanly onto {GOAL}" in result.stderr and "Nothing was changed" in result.stderr
    _unchanged(lane, before)
    assert before["staged"] == "shared.txt"


# --- the goal branch moves only by a leased local update: a race refuses, and nothing changes ----------------------


def _commit_on_goal(lane, old: str) -> str:
    """A commit made outside the door, set on the local goal branch if it is still at `old` (zeros: not made yet, so it goes on main)."""
    base = _git(["rev-parse", "main"], lane.work) if old == "0" * 40 else old
    tree = _git(["rev-parse", f"{base}^{{tree}}"], lane.work)
    new = _git(["commit-tree", tree, "-p", base, "-m", "feat(#38): theirs"], lane.work)
    _git(["update-ref", f"refs/heads/{GOAL}", new, old], lane.work)
    return new


def _moved_meanwhile(lane, old: str) -> list[str]:
    """Another writer moves the local goal branch between the door's read and its move: its commit is made as the door's update runs."""
    moved: list[str] = []
    lane.on_push = lambda: moved.append(_commit_on_goal(lane, old))
    return moved


def test_the_move_is_leased_on_the_tip(world, tmp_path):
    lane = world.fork(tmp_path)
    assert lane.publish_unit("y", "y.txt").returncode == 0
    tip = lane.local()
    assert lane.publish_unit("z", "z.txt", 1).returncode == 0
    (move,) = [argv for argv in lane.memory.ran if "update-ref" in argv]
    assert f"refs/heads/{GOAL}" in move and move[-2:] == [lane.local(), tip], "the move is leased on the tip it read"


def test_the_first_move_leases_absence(lane, real_git):
    lane.stage()
    assert lane.publish().returncode == 0
    (move,) = [argv for argv in lane.memory.ran if "update-ref" in argv]
    assert move[-1] == "0" * 40, "the branch is created only if none is there"


def test_a_move_racing_the_door_is_refused(world, tmp_path):
    lane = world.fork(tmp_path)
    lane.start("y")
    lane.stage("y.txt")
    lane.write_msg(_UNIT_MSG.format("y"))
    tip = lane.local()
    moved = _moved_meanwhile(lane, tip)
    before = _snapshot(lane)
    result = lane.publish("--covers", CHECKLIST[1])
    assert result.returncode != 0 and "the goal branch moved since I read it: nothing changed; rerun." in result.stderr, result.stderr
    assert lane.local() == moved[0] != tip, "their commit is still the tip: the lease kept it"
    assert lane.head() == before["head"] and _staged(lane) == "y.txt" and lane.stub.boxes() == before["boxes"]
    _clean(lane)


def test_a_branch_made_meanwhile_stays(lane, real_git):
    """A first unit creates the branch from main: a goal branch someone made since it looked is left as it is."""
    lane.stage()
    moved = _moved_meanwhile(lane, "0" * 40)
    before = _snapshot(lane)
    result = lane.publish()
    assert result.returncode != 0 and "the goal branch moved since I read it" in result.stderr, result.stderr
    assert lane.local() == moved[0] and lane.head() == before["head"] and _staged(lane) == "change.txt"
    assert lane.stub.boxes() == [False] * 3
    _clean(lane)


def test_a_commit_not_made_by_door_refuses(world, tmp_path):
    """Every commit of the goal branch comes through this door: a commit someone put there by hand stops the publish."""
    lane = world.fork(tmp_path)
    _commit_on_goal(lane, lane.local())
    lane.start("z")
    lane.stage("z.txt")
    lane.write_msg(_UNIT_MSG.format("z"))
    before = _snapshot(lane)
    result = lane.publish("--covers", CHECKLIST[2])
    assert result.returncode != 0 and "carries no Unit, Suite and Mutation lines" in result.stderr, result.stderr
    _unchanged(lane, before)


# --- a pushed goal takes no unit, and its base is main's parent once it has landed locally ---------------------------


def _pushed_goal(lane) -> None:
    """The goal has landed and reached origin: its landed commit is on origin's main, and this clone has fetched it."""
    other = lane.pusher()
    (other / "landed.txt").write_text("x\n")
    _git(["add", "landed.txt"], other)
    _git(["commit", "-q", "-m", "goal(#38): Doors\n\nRefs #38\n\nUnit: a\nGoal: 38"], other)
    _git(["push", "-q", "origin", "HEAD:refs/heads/main"], other)
    _git(["fetch", "-q", "origin"], lane.work)


def test_a_pushed_goal_takes_no_unit(world, tmp_path):
    lane = world.fork(tmp_path)
    _pushed_goal(lane)
    lane.start("z")
    lane.stage("z.txt")
    lane.write_msg(_UNIT_MSG.format("z"))
    before = _snapshot(lane)
    result = lane.publish("--covers", CHECKLIST[2])
    assert result.returncode != 0 and "goal #38 is pushed: a follow-up is a new goal." in result.stderr, result.stderr
    _unchanged(lane, before)


def test_a_pushed_goal_takes_no_amend(world, tmp_path):
    lane = world.fork(tmp_path)
    _pushed_goal(lane)
    lane.checkout("a")
    lane.stage("fix.txt")
    before = _snapshot(lane)
    result = lane.publish("--amend")
    assert result.returncode != 0 and "goal #38 is pushed: a follow-up is a new goal." in result.stderr, result.stderr
    _unchanged(lane, before)


def test_base_after_local_landing_is_parent(lane, real_git):
    """Once main's tip is the goal's own landed commit, the goal's units start from its parent; another goal starts from main's tip."""
    before = _git(["rev-parse", "main"], lane.work)
    tree = _git(["rev-parse", f"{before}^{{tree}}"], lane.work)
    landed = _git(["commit-tree", tree, "-p", before, "-m", "goal(#38): Doors\n\nRefs #38\n\nUnit: a\nGoal: 38"], lane.work)
    _git(["update-ref", "refs/heads/main", landed, before], lane.work)
    shell = door.Shell(env=clean_env({}), cwd=lane.work)
    assert unit_door.goal_base(shell, "38") == before, "the goal's units start from main's parent, its landed commit aside"
    assert unit_door.goal_base(shell, "39") == landed, "another goal's units start from main's tip"


def test_a_unit_name_defaults_to_the_branch(lane):
    lane.stage()
    assert lane.publish().returncode == 0
    assert _trailers(lane.local_log("%B")[0])["Unit"] == "lane"


def test_a_big_unit_publishes(lane):
    """There is no line cap: a unit of 3,000 lines of source publishes, and no body counts it."""
    lane.stage("src/big.py", "x = 1\n" * 3000)
    assert lane.publish().returncode == 0
    assert "3000" not in lane.local_log("%B")[0]


# --- hooks run from the main checkout, never from a tree a worker wrote ----------------------------------------------------


def test_every_git_call_pins_the_hooks(lane):
    """Every git the door starts carries the main checkout's hooks path, the commit, the cherry-pick, the worktree and the ref move
    among them: no tree the door makes or enters picks its own hooks (the planted hook itself is the real-git case below)."""
    pin = f"core.hooksPath={lane.work.resolve()}/.githooks"
    assert lane.publish_unit("a", "a.txt").returncode == 0
    published = lane.memory.ran
    lane.stage("fix.txt")
    assert lane.publish("--amend").returncode == 0
    for ran in (published, lane.memory.ran):
        gits = [argv[1:] for argv in ran if argv[0] == "git" and argv[1:] != ["rev-parse", "--git-common-dir"]]
        assert gits and all(argv[:2] == ["-c", pin] for argv in gits), gits
        assert {"commit", "cherry-pick", "update-ref", "worktree"} <= {a for argv in gits for a in argv}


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
    assert lane.local() == lane.head() and lane.stub.boxes() == [False] * 3
    _clean(lane)


# --- the unit's verdict: whether a blind review is needed, and the questions for the maintainer -----------------


def test_a_clean_unit_needs_no_review(lane):
    lane.stage("src/a.py")
    result = lane.publish()
    assert result.returncode == 0 and _verdict(result) == ["critical: none"]


def test_each_flag_is_named(lane):
    lane.stub.outcome.write_text(_outcome(flags=["touches the sensitive paths src/loom/audit/a.py",
                                                 "its estimated harm is 90.0%, over the line of 40.0%"]))
    lane.stage()
    result = lane.publish()
    assert _verdict(result) == ["critical: touches the sensitive paths src/loom/audit/a.py; its estimated harm is 90.0%, over the line of 40.0%"]


_HOLDS = [("b", "raises the tooling budget from 170 s to 200 s"), ("e", "adds a Google OAuth scope in connectors/adapters/gmail/auth.py")]


def test_each_hold_is_a_question_line(lane):
    lane.stub.outcome.write_text(_outcome(holds=_HOLDS, flags=["a flag"]))
    lane.stage()
    result = lane.publish()
    assert result.returncode == 0, "a hold is a question for the maintainer at landing: it stops no unit"
    assert _verdict(result) == ["critical: a flag", f"Hold b: it {_HOLDS[0][1]}.", f"Hold e: it {_HOLDS[1][1]}."]
    assert lane.local() == lane.head()


def test_a_hold_alone_needs_no_review(lane):
    lane.stub.outcome.write_text(_outcome(holds=_HOLDS[:1]))
    lane.stage()
    assert _verdict(lane.publish()) == ["critical: none", f"Hold b: it {_HOLDS[0][1]}."]


def test_the_reader_flags_a_sensitive_path(world):
    assert world.said["k"].stdout.splitlines()[1:2] == ["critical: touches the sensitive paths src/loom/safety/k.py"]


def test_a_test_only_unit_is_read_alone(world):
    """A unit whose diff is one test file: a new case calls no review, and a second unit that changes that case does,
    named, though the first unit's file is not part of the second's change but for the case it altered."""
    assert _verdict(world.said["t1"]) == ["critical: none"], "a new case is never a trigger"
    assert _verdict(world.said["t2"]) == ["critical: removes or changes the test cases test_x in tests/test_a.py"]


# --- --amend replaces the unit's own commit ------------------------------------------------------------------


def test_an_amend_replaces_the_units_commit(world, tmp_path):
    """The tricky case: the first unit is reworked after the others are published. They are put back on top, in order, and
    no box is unticked."""
    lane = world.fork(tmp_path)
    shas = lane.local_log("%H")
    lane.checkout("a")
    lane.stage("fix.txt")
    lane.write_msg("feat(#38): a, reworked\n\nWhy: bounce.\nRisk: a wrong guard fails its test.\n")
    result = lane.publish("--amend")
    assert result.returncode == 0, result.stderr
    assert lane.local_log() == ["feat(#38): a, reworked"] + world.lane.local_log()[1:], "the first replaced, the others in order"
    assert [_trailers(m)["Unit"] for m in lane.local_log("%B")] == ["a", "b", "m", "k", "t1", "t2"]
    assert "fix.txt" in lane.local_files() and _git(["rev-parse", f"{GOAL}~5^"], lane.work) == _git(["rev-parse", "main"], lane.work)
    assert all(new != old for new, old in zip(lane.local_log("%H"), shas)), "each was rebuilt on the amended one"
    assert result.stdout.splitlines()[0].startswith("unit: amended unit 'a' as ")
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
    assert _verdict(result) == ["critical: touches the sensitive paths src/loom/safety/k.py"]


def test_an_amend_needs_no_staged_change(lane):
    """A message-only rework: the commit is replaced with its new message and the same content."""
    lane.stage()
    assert lane.publish().returncode == 0
    lane.write_msg("feat(#38): add a thing, worded again\n\nWhy: bounce.\nRisk: a wrong guard fails its test.\n")
    assert lane.publish("--amend").returncode == 0
    assert lane.local_log() == ["feat(#38): add a thing, worded again"]


def test_an_amend_rewrites_suite_mutation(lane):
    lane.stage()
    assert lane.publish().returncode == 0
    lane.stage("fix.txt")
    result = lane.run("38", "--msg-file", str(lane.msg), "--suite", "13 passed", "--mutation", "a second break", "--amend")
    assert result.returncode == 0, result.stderr
    assert unit_door.trailers_of(lane.local_log("%B")[0])[1:] == [("Suite", "13 passed"), ("Mutation", "a second break")]


def test_an_amend_is_leased_too(lane):
    """The amend moves the goal branch as a publish does: on the tip it read."""
    assert lane.publish_unit("a", "a.txt").returncode == 0
    tip = lane.local()
    lane.stage("fix.txt")
    assert lane.publish("--amend").returncode == 0
    (move,) = [argv for argv in lane.memory.ran if "update-ref" in argv]
    assert move[-1] == tip


def test_an_amend_asks_again(lane):
    lane.stage("src/a.py")
    assert lane.publish().returncode == 0
    lane.stage("scripts/x.sh")
    before = _snapshot(lane)
    result = lane.publish("--amend")
    assert result.returncode != 0 and "is not opened for gate changes" in result.stderr
    _unchanged(lane, before)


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
    assert result.returncode == 0 and _verdict(result) == ["critical: changes the schema in src/loom/contracts/m.py"]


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
    over code is refused, and the door forwards that refusal before it moves the branch. A feat over code is accepted by every real-reader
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
def test_unit_refuses_without_signals(lane, env, needle):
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
    assert result.stdout.count("unit:") == 1, "the signals' words are not in the unit's written parts"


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
    assert any(line.startswith("# w w") for line in lane.local_log("%B")[0].splitlines()), "the commit holds what git kept"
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
    assert "\r" not in lane.local_log("%B")[0]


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
    args = unit_door.Args("38", suite="12 passed", mutation="dropped the guard; test_x failed")
    (lane.root / "composed.txt").write_text(unit_door.compose_message(door.lf(lane.msg.read_text()), args, "lane"))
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
    assert re.search(rf"^_MAX_BODY_WORDS = {unit_door.MAX_COMMIT_WORDS}$", hook, re.M), "the door's cap is the hook's"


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

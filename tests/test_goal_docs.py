"""The process documents agree with what enforces them.

A rule written in prose and again in a script drifts; these checks read the one
from the other. The routine's "Issues and bodies" numbers are `scripts/tracker.py`'s
constants, the PR doors spend the same edit cap, the milestone index in the goals README
lists at most the open goals the routine allows, no document points at a protocol that was retired, the
goal loop's text (`goal-loop.md`) carries the numbers `scripts/govloop.py` enforces, the
routine says how a goal lands (one PR per goal, review by risk, decisions for the maintainer: ADR 0015) with the
review triggers and decision questions `scripts/danger.py` reads, and the judge lists missing proof only.
"""
from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from . import budget
from .test_citation_check import check  # `.githooks/check-citations`, which holds the one definition of an index line
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
import agent_hooks  # noqa: E402
import danger  # noqa: E402
import govlog  # noqa: E402
import govloop  # noqa: E402
import govrun  # noqa: E402
import kinds  # noqa: E402
import pr_door  # noqa: E402
import tracker  # noqa: E402
import worktrees  # noqa: E402
_ROUTINE = _ROOT / "docs" / "protocols" / "module-routine.md"
_README = _ROOT / "docs" / "modules" / "README.md"
_JUDGE = _ROOT / "docs" / "protocols" / "judge-protocol.md"
_LOOP = _ROOT / "docs" / "protocols" / "goal-loop.md"
_AGENT = _ROOT / ".claude" / "agents" / "loom-module-worker.md"
_ADR = _ROOT / "docs" / "decisions" / "0015-how-looms-development-lands.md"


def _const(script: str, name: str) -> str:
    text = (_ROOT / "scripts" / script).read_text(encoding="utf-8")
    found = re.search(rf"^{name}=(\S+)$", text, re.MULTILINE)
    assert found, f"scripts/{script} no longer sets {name}"
    return found.group(1).strip("'\"")


def _door_const(module: str, name: str) -> str:
    """A constant of one of the PR doors' Python modules (`NAME = value` at the start of a line)."""
    text = (_ROOT / "scripts" / module).read_text(encoding="utf-8")
    found = re.search(rf"^{name} = (\S+)(?:\s+#.*)?$", text, re.MULTILINE)
    assert found, f"scripts/{module} no longer sets {name}"
    return found.group(1).strip("'\"")


def _tracker_const(name: str) -> str:
    """A constant of the tracker door, which is Python (`scripts/tracker.py`, run by the wrapper `tracker.sh`); the
    PR doors' are read from their text by `_const`."""
    assert hasattr(tracker, name), f"scripts/tracker.py no longer sets {name}"
    return str(getattr(tracker, name))


def _hook_const(name: str) -> str:
    text = (_ROOT / ".githooks" / "commit-msg").read_text(encoding="utf-8")
    found = re.search(rf"^{name} = (\S+)$", text, re.MULTILINE)
    assert found, f".githooks/commit-msg no longer sets {name}"
    return found.group(1)


def _section(text: str, heading: str) -> str:
    found = re.search(rf"^## {re.escape(heading)}\n(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
    assert found, f"no '## {heading}' section"
    return " ".join(found.group(1).split())


def test_issue_numbers_match_the_routine():
    section = _section(_ROUTINE.read_text(encoding="utf-8"), "Issues and bodies")
    title, words, edits = (_tracker_const(n) for n in ("MAX_TITLE", "MAX_WORDS", "MAX_EDITS"))
    for needle in (f"Title at most {title} characters", f"body at most {words} words",
                   f"takes at most {edits} edits", "one kind, the goal issue", "No comments"):
        assert needle in section, f"the routine no longer says '{needle}'"
    for name in ("MAX_COMMENT", "MAX_COMMENTS", "COMMENT_KINDS"):
        assert not hasattr(tracker, name), f"{name} is back: there are no comments"


def test_routine_states_the_issue_shape():
    """Every section the issue door requires is named in the routine's Issues and bodies, and so is the
    subagent guard's reach."""
    section = _section(_ROUTINE.read_text(encoding="utf-8"), "Issues and bodies")
    required = [names[0] for names in tracker.SECTIONS]
    assert required == ["why", "rules that must hold", "checklist", "tricky cases to test", "never", "done"]
    for name in required:
        assert name.replace(" to test", "") in section.lower(), f"the routine no longer names the section '{name}'"
    for needle in ("each line with its proof", "The delete fence (`scripts/path_guard.py`) is a seatbelt"):
        assert needle in section, f"the routine no longer says '{needle}'"


def test_routine_points_at_the_word_caps():
    """The caps counted in words are named by their constants, never restated: each constant is
    set where the routine says, and its number appears nowhere in the section."""
    section = _section(_ROUTINE.read_text(encoding="utf-8"), "Issues and bodies")
    caps = {"MAX_MILESTONE_WORDS": _tracker_const("MAX_MILESTONE_WORDS"),
            "MAX_WRITTEN_WORDS": _door_const("pr_open.py", "MAX_WRITTEN_WORDS"),
            "_MAX_BODY_WORDS": _hook_const("_MAX_BODY_WORDS")}
    for name, number in caps.items():
        assert f"`{name}`" in section, f"the routine does not name {name}"
        assert f"{number} words" not in section, f"the routine restates {name}"
    for name in ("MAX_RULINGS", "MAX_RULING"):  # a ruling is no part of a unit or a body: neither cap is set or named
        assert f"`{name}`" not in section and name not in (_ROOT / "scripts" / "pr_open.py").read_text(encoding="utf-8"), name
    assert "`MAX_MILESTONE_WORDS` (a milestone's description, `tracker.py`)" in section


def test_routine_names_the_decision_cap():
    """The Decision pr-land.sh --record writes has its own cap, named with its number (this test pins it)
    and outside the PR's written parts, which pr-open.sh counts without it."""
    section = _section(_ROUTINE.read_text(encoding="utf-8"), "Issues and bodies")
    words = _door_const("pr_land.py", "MAX_DECISION_WORDS")
    assert "`MAX_DECISION_WORDS`" in section and f"({words} words), outside the written parts" in section
    assert "MAX_DECISION_WORDS" not in (_ROOT / "scripts" / "pr_open.py").read_text(encoding="utf-8")


def test_one_definition_of_a_word():
    """The routine says a word is a run of ASCII non-whitespace, and every counter does that: the
    hook's pattern, the tracker door's the same pattern, and `wc -w` pinned to the C locale in each shell door that
    counts words."""
    section = _section(_ROUTINE.read_text(encoding="utf-8"), "Issues and bodies")
    assert "A word is a run of ASCII non-whitespace, counted alike by hook and doors; markdown tokens count." in section
    hook = (_ROOT / ".githooks" / "commit-msg").read_text(encoding="utf-8")
    assert r'_WORD = re.compile(r"[^ \t\n\r\f\v]+")' in hook and ".split()" not in hook.split("def check")[1]
    assert tracker.WORD.pattern == r"[^ \t\n\r\f\v]+", "the tracker door counts a word otherwise than the hook"
    # The PR doors count in Python, through the one function of pr_door.py: the hook's own pattern.
    assert pr_door._WORD.pattern == r"[^ \t\n\r\f\v]+"
    for name in ("pr_open.py", "pr_land.py"):
        text = (_ROOT / "scripts" / name).read_text(encoding="utf-8")
        assert "word_count" in text and "wc -w" not in text, f"{name} counts words its own way"


def test_a_pr_is_not_sized():
    """No line cap: the manifest has none, the door has no flag for one, and one reviewer reads a PR whatever its size."""
    assert "pr_cap" not in kinds.Manifest.__dataclass_fields__
    assert "oversize" not in (_ROOT / "scripts" / "pr_open.py").read_text(encoding="utf-8").lower()
    routine = _ROUTINE.read_text(encoding="utf-8")
    assert "changed lines" not in _section(routine, "Goals and units")
    assert "one reviewer reads it whatever its size" in _section(routine, "Goals and units")


# Reviews are not split: one blind reviewer reads a PR whatever its size or the lanes it touches (the maintainer's
# ruling: more than one costs too much). A phrase about workers per lane is no split of reviews.
_SPLIT = re.compile(r"(?i)\bper area\b|\beach area\b|\bseveral (?:areas|lanes)\b|\btop folder\b|"
                    r"\b(?:judges?|reviewers?) (?:per|for each) (?:area|lane)\b|\ba judge per\b|\bone judge per\b")
_REVIEW_FILES = ("docs/protocols/module-routine.md", "docs/protocols/judge-protocol.md", ".claude/agents/loom-judge.md",
                 "docs/modules/README.md", "CLAUDE.md")


@pytest.mark.parametrize("path", _REVIEW_FILES)
def test_a_pr_has_one_reviewer(path):
    """No process text splits a review by area or lane; the judge's pin below says what it does say."""
    hits = [line for line in (_ROOT / path).read_text(encoding="utf-8").splitlines() if _SPLIT.search(line)]
    assert hits == [], f"{path} splits reviews again: {hits[:2]}"


@pytest.mark.parametrize("text", ["one judge per area", "a judge per lane", "Reviewers per area", "by top folder",
                                  "a PR that touches several lanes", "each area's diff", "one reviewer per area"])
def test_the_split_pin_bites(text):
    assert _SPLIT.search(text), text


@pytest.mark.parametrize("text", ["1 worker per lane", "one reviewer per PR", "one judge reads a PR, whatever its size"])
def test_the_split_pin_spares_prs(text):
    assert not _SPLIT.search(text), text


def test_pr_doors_spend_the_issue_edit_cap():
    cap = _tracker_const("MAX_EDITS")
    assert _door_const("pr_door.py", "MAX_BODY_EDITS") == cap  # the one number both doors spend
    for name in ("pr_open.py", "pr_land.py"):
        assert "MAX_BODY_EDITS =" not in (_ROOT / "scripts" / name).read_text(encoding="utf-8"), f"{name} sets its own edit cap"
    section = _section(_ROUTINE.read_text(encoding="utf-8"), "Issues and bodies")
    assert f"At most {cap} edits" in section


def test_rulings_live_in_issue_and_log():
    """A goal-level ruling is a `## Decided` line of the goal issue, which its PR's `## Decision` carries; a governor's own is in the
    log. No PR body takes a ruling: the door has no flag for one and no `Ruling:` line."""
    routine = _section(_ROUTINE.read_text(encoding="utf-8"), "Issues and bodies")
    for needle in ("`## Decided`", "`## Decision`", "a governor's own into `scripts/govlog.py`", "4th body edit"):
        assert needle in routine, f"the routine no longer says {needle}"
    assert "--ruling" not in routine and "Rulings live in bodies" not in routine
    opener = (_ROOT / "scripts" / "pr_open.py").read_text(encoding="utf-8")
    assert "--ruling" not in opener and "Ruling:" not in opener and "## Decision" in opener
    judge = _JUDGE.read_text(encoding="utf-8")
    assert "SCOPE" not in judge, "the judge reads bodies, not comments"


def test_judge_reads_the_units_commit():
    """A reviewed unit has no PR yet: the judge reads its one commit from the goal branch at the pinned SHA, and its
    rulings come in the spawn prompt, since the commit message holds the worker's narrative."""
    protocol = " ".join(_JUDGE.read_text(encoding="utf-8").split())
    for needle in ("`git fetch -q origin <goal branch> && git show <sha>:<path>`",
                   "The unit's **rulings**, alone: the governor hands them in the spawn prompt, verbatim",
                   "The rest of its commit message holds the worker's results, which would end the blindness",
                   "the commit message and its trailers, the goal PR"):
        assert needle in protocol, f"the judge protocol no longer says '{needle}'"
    assert "awk" not in protocol and "pull/<PR>/head" not in protocol and "gh pr view" not in protocol, (
        "a unit under review has no PR to fetch a Decision section from")


# The milestone index: an intro paragraph, then one bullet per milestone, `- **Name** — open|done — goals`,
# the goals `none filed yet` or each goal issue as `#N (open)` or `#N (done)`. Nothing else is index. The form is the
# citation hook's (`INDEX_LINE`): it refuses a bare number everywhere else, so it holds the one definition of what may carry one.
_INDEX_LINE = check.INDEX_LINE
_INTRO_WORDS = 100  # an index's intro says what the index is; a definition does not fit


def _milestones(readme: str) -> tuple[str, list[str]]:
    """The Milestones section's intro paragraph and its index bullets; the section holds those two
    blocks and nothing else (no heading, no second paragraph, no prose in a bullet)."""
    found = re.search(rf"^{re.escape(check.INDEX_SECTION)}\n(.*?)(?=^## |\Z)", readme, re.MULTILINE | re.DOTALL)
    assert found, f"no '{check.INDEX_SECTION}' section"
    blocks = found.group(1).strip().split("\n\n")
    assert len(blocks) == 2, f"the Milestones section holds {len(blocks)} blocks: an intro and the index"
    intro, bullets = blocks[0], blocks[1].splitlines()
    assert not any(line.startswith(("#", "-", "|", ">")) for line in intro.splitlines()), (
        "the intro is one paragraph of prose")
    assert len(intro.split()) <= _INTRO_WORDS, f"the intro is over {_INTRO_WORDS} words: a definition belongs in a milestone"
    for line in bullets:
        assert _INDEX_LINE.match(line), f"not a milestone index line: {line!r}"
    return intro, bullets


def _open_goals(readme: str) -> int:
    """The `(open)` goal issues across the index; a milestone marked done lists none."""
    total = 0
    for line in _milestones(readme)[1]:
        state, goals = _INDEX_LINE.match(line).groups()
        opened = len([g for g in re.findall(check.INDEX_GOAL, goals) if g.endswith("(open)")])
        assert state == "open" or opened == 0, f"a done milestone lists an open goal: {line!r}"
        total += opened
    return total


def test_the_open_caps_match_the_door():
    """The caps `scripts/tracker.py` reads from GitHub (goals open at once, milestones open) are the numbers the routine
    states, and the goals README index lists no more than they allow."""
    goals, milestones = (_tracker_const(n) for n in ("MAX_OPEN_GOALS", "MAX_OPEN_MILESTONES"))
    for path in (_ROUTINE,):
        text = " ".join(path.read_text(encoding="utf-8").split())
        for noun, cap in (("goals", goals), ("milestones", milestones)):
            stated = re.search(rf"(?i)at most (\d+) {noun} (?:are )?open", text)
            assert stated, f"{path.name} states no open-{noun} limit"
            assert stated.group(1) == cap, f"{path.name} says {stated.group(1)} {noun} open; the door's cap is {cap}"
    readme = _README.read_text(encoding="utf-8")
    # a tree whose goals are all unfiled lists none; test_the_open_goal_count_reads_the_index pins that the count reads
    assert _open_goals(readme) <= int(goals), (
        "docs/modules/README.md lists more open goals than the door allows: close one or mark it done")
    states = [_INDEX_LINE.match(line).group(1) for line in _milestones(readme)[1]]
    assert states.count("open") <= int(milestones), "docs/modules/README.md lists more open milestones than the door allows"


def test_the_index_form_is_the_hooks():
    """The README's index is checked here and by `.githooks/check-citations`, which reads the same `INDEX_LINE`: the real
    README, with goals listed on its index lines, passes both, and the form this file matches is the hook's own object
    (`re` shares an equal pattern, so a copy that differs by a character is a different object: the two forms disagreed
    once, and the hook refused the `#N (open)` the index must hold)."""
    readme = _README.read_text(encoding="utf-8")
    assert _ROOT / check.INDEX_FILE == _README
    assert _INDEX_LINE is check.INDEX_LINE
    assert _milestones(readme)[1] and check.scan(check.INDEX_FILE, readme) == []


def test_the_index_section_is_the_hooks(monkeypatch):
    """`_milestones` finds the section by the heading the hook names, as it matches the line by the hook's form: patch the
    hook's heading and the finder moves with it."""
    renamed = _readme("- **A** — open — none filed yet").replace("## Milestones", "## Index", 1)
    with pytest.raises(AssertionError, match="no '## Milestones' section"):
        _milestones(renamed)
    monkeypatch.setattr(check, "INDEX_SECTION", "## Index")
    assert _milestones(renamed)[1] == ["- **A** — open — none filed yet"]


@pytest.mark.parametrize("line, ok", [
    ("- **A** — open — #2 (open)", True),
    ("- **A** — done — #2 (done)", True),
    ("- **A** — open — #1 (done), #2 (open)", True),
    ("- **A** — open — none filed yet", True),
    ("- **A** — open — #2 open", False),
    ("- **A** — open — #2 (open) and a sentence", False),
    ("- **A** — open — #1 (open), #2", False),
    ("- **A #2** — open — #1 (open)", False),
], ids=["open", "done", "two", "none", "malformed", "sentence", "bare second", "number in the name"])
def test_the_index_test_and_the_hook_agree(line, ok):
    """A line is an index line here exactly when the hook lets the README's Milestones section carry its number; any other
    file refuses the number whatever the line is."""
    assert bool(_INDEX_LINE.match(line)) is ok
    assert (check.scan(check.INDEX_FILE, _readme(line)) == []) is ok
    assert (check.scan("docs/modules/api.md", _readme(line)) == []) is ("#" not in line)


def test_the_index_names_the_milestones():
    """The maintainer's ruling of 2026-10-09: two milestones, "Loom builds Loom" and "Release, Loom for a few people",
    both open. Goals are filed under them in the repository this tree starts, so their numbers are not pinned, only
    the names and the state."""
    bullets = _milestones(_README.read_text(encoding="utf-8"))[1]
    assert [re.match(r"- \*\*([^*]+)\*\* — (open|done) — ", line).groups() for line in bullets] == [
        ("Loom builds Loom", "open"), ("Release, Loom for a few people", "open")]


def test_the_readme_only_indexes():
    """Theme text lives in the milestones and a goal's spec in its issue: the README holds the index
    and the lanes, and the index is its intro paragraph and one-line bullets."""
    readme = _README.read_text(encoding="utf-8")
    assert re.findall(r"^## (.+)$", readme, re.MULTILINE) == ["Milestones", "Lanes"]
    assert _milestones(readme)[1], "the index lists no milestone"


def _readme(*bullets: str, intro: str = "The index.", extra: str = "") -> str:
    return "## Milestones\n\n" + intro + "\n\n" + "\n".join(bullets) + "\n" + extra + "\n## Lanes\n"


_PROSE = "A definition that belongs in a milestone. " * 60  # 360 words


def test_the_open_goal_count_reads_the_index():
    """The count bites: three open goals are three, a done one and an unfiled milestone are none."""
    three = _readme("- **A** — open — #1 (open), #2 (open)", "- **B** — open — #3 (open)",
                    "- **C** — done — #4 (done)")
    assert _open_goals(three) == 3
    assert _open_goals(_readme("- **A** — open — none filed yet")) == 0
    with pytest.raises(AssertionError, match="a done milestone lists an open goal"):
        _open_goals(_readme("- **A** — done — #1 (open)"))


@pytest.mark.parametrize("readme, needle", [
    (_readme("- **A** open #1 (open)"), "not a milestone index line"),
    (_readme("- **A** — open — #1 (open) and a sentence about it"), "not a milestone index line"),
    (_readme("- **A** — open — none filed yet", extra="\n### Definition\n\n" + _PROSE), "blocks"),
    (_readme("- **A** — open — none filed yet", extra="\n" + _PROSE), "blocks"),
    (_readme("- **A** — open — none filed yet", intro="### Definition\n" + _PROSE), "one paragraph of prose"),
    (_readme("- **A** — open — none filed yet", intro=_PROSE), "over 100 words"),
    (_readme("- **A** — open — none filed yet", extra="### Definition\n" + _PROSE), "not a milestone index line"),
], ids=["no dashes", "prose in a bullet", "heading and prose after", "prose after", "heading in the intro",
        "long intro", "heading under the bullets"])
def test_the_index_holds_nothing_else(readme, needle):
    """A definition under a `###` heading, a second paragraph or a long intro is not the index."""
    with pytest.raises(AssertionError, match=needle):
        _open_goals(readme)


# The protocols that were retired, named in pieces so this file never cites them.
_RETIRED = tuple(f"{a}-{b}" for a, b in (("brief", "template"), ("worker", "protocol"),
                                         ("lead", "protocol"), ("governor", "protocol"),
                                         ("decision", "protocol")))


def test_no_doc_cites_a_retired_protocol():
    docs = [_ROOT / "CLAUDE.md", _ROOT / "DESIGN.md", *(_ROOT / "docs").rglob("*.md"),
            *(_ROOT / ".claude").rglob("*.md"), *(_ROOT / "connectors").rglob("*.md")]
    offenders = []
    for path in docs:
        if ".venv" in path.parts or path.stem in _RETIRED:  # a retired file is on its way out
            continue
        text = path.read_text(encoding="utf-8")
        offenders += [f"{path.relative_to(_ROOT)} cites {name}" for name in _RETIRED if name in text]
    assert not offenders, "\n".join(offenders)


def test_the_loop_text_has_the_numbers():
    """goal-loop.md says what govloop.py does, with govloop's own constants."""
    text = " ".join(_LOOP.read_text(encoding="utf-8").split())
    limits = govloop.LIMITS
    for needle in (
        f"silent for {int(govloop.FRESH.total_seconds() // 60)} minutes", f"a chain stops after {govloop.CHAIN}",
        f"a unit bounces {govloop.BOUNCES} times", f"a failure signature repeats {govloop.SAME_SIGNATURE} times",
        f"no checklist line lands in {govloop.DRY_RUNS} worker runs", f"pass {govloop.COST_FACTOR}x the goal's median",
        f"from {govloop.BASELINE} landed units",
        f"5-hour {limits['five-hour']}%, weekly {limits['weekly']}% or context {limits['context']}%",
        f"reset plus {int(govloop.RESUME_DELAY.total_seconds() // 60)} minutes",
        "No count of resumes refuses one", "until its goal is ready to demo", govloop.RESUME_PROMPT,
        *govloop.STOP_REASONS,
    ):
        assert needle in text, f"goal-loop.md no longer says '{needle}'"
    assert "module-routine.md" in text and "goal-loop.md" in " ".join(_ROUTINE.read_text(encoding="utf-8").split())
    assert not hasattr(govloop, "AUTO_RESUMES"), "a run resumes until its goal is ready to demo: no cap on resumes"


def test_the_loop_text_keeps_no_pace_cap():
    """A run spends the plan to its hard limit (the maintainer): goal-loop.md names no pause below a plan window's
    100%, and no cap on workers for being ahead of the weekly pace."""
    text = " ".join(_LOOP.read_text(encoding="utf-8").split())
    assert "spends the plan to its hard limit" in text
    assert [govloop.LIMITS[window] for window in ("five-hour", "weekly")] == [100, 100]
    for old in ("85%", "90%", "pace", "one worker", "one running worker"):
        assert old not in text, f"goal-loop.md still says '{old}'"


def test_the_judge_unit_command_runs(tmp_path, monkeypatch, capsys):
    """goal-loop.md gives the command that records a spawned judge as a unit: with each placeholder filled it runs against a
    log and creates the row the Stop hook reads (a new unit is refused without its master issue, worktree, branch and model).
    A reviewed unit has no PR yet, so the row names none: it names the commit the judge reads, beside the reviewed
    unit's worktree and branch."""
    monkeypatch.setenv("GOVLOG_DB", str(tmp_path / "log.sqlite"))
    command = re.search(r"`(unit set <name>[^`]*)`", " ".join(_LOOP.read_text(encoding="utf-8").split()))[1]
    assert "--pr" not in command
    values = {"name": "J1", "sha": "abc1234", "goal": "5", "path": str(tmp_path / "worker-worktree"), "branch": "lane/j1",
              "model": "sonnet-5.5"}
    assert govlog.main(shlex.split(re.sub(r"<(\w+)>", lambda placeholder: values[placeholder[1]], command))) == 0
    capsys.readouterr()
    assert govlog.main(["unit", "get", "J1", "--json"]) == 0
    row = json.loads(capsys.readouterr().out)
    assert (row["status"], row["pr"], row["head_sha"], row["master_issue"], row["worktree"], row["branch"]) == (
        "running", None, "abc1234", "5", values["path"], "lane/j1")


def test_the_routine_names_real_commands():
    """The unit-row commands the routine names parse in `govlog.py` as written, with each placeholder filled: a publish
    is recorded with its verdict, a review's outcome is a `--review` value (there is no `unit review`), and the goal PR is
    recorded once it is open."""
    routine = " ".join(_ROUTINE.read_text(encoding="utf-8").split())
    parser = govlog._build_parser()
    for text, argv in (
            ("`govlog.py unit set <unit> --status published --head-sha <sha> --review needed|none`",
             "unit set U1 --status published --head-sha abc1234 --review needed"),
            ("`unit set <unit> --review clean`", "unit set U1 --review clean"),
            ("`--review bounced --status bounced`", "unit set U1 --review bounced --status bounced"),
            ("`--status published --head-sha <the fix>`", "unit set U1 --status published --head-sha abc1234"),
            ("`govlog.py unit pr --goal <N> --pr <PR>`", "unit pr --goal 5 --pr 9"), ("`unit close`", "unit close U1")):
        assert text in routine, f"the routine no longer says {text}"
        parser.parse_args(shlex.split(argv))


def test_sittings_name_the_log_commands():
    """The routine's Sittings and runs names the quote, the strike and the report, and govlog parses each."""
    section = _section(_ROUTINE.read_text(encoding="utf-8"), "Sittings and runs")
    for needle in ("`--by maintainer --quote`", "`strike` marks an entry", "`govlog.py report --goal N`"):
        assert needle in section, f"the routine no longer says '{needle}'"
    parser = govlog._build_parser()
    parser.parse_args(["add", "--project", "p", "--kind", "ruling", "--summary", "s", "--by", "maintainer", "--quote", "q"])
    parser.parse_args(["strike", "1", "--reason", "r", "--by", "maintainer"])
    parser.parse_args(["report", "--goal", "214"])
    help_text = " ".join(parser.format_help().split())
    assert "never deletes" not in " ".join(govlog.__doc__.split()) and "never deleted" not in help_text
    assert "mark one entry struck (a goal end's prune deletes it, after saving it in the report)" in help_text


def test_the_loop_has_no_main_audit():
    """The audit that read every commit new on main is gone: the guard and the doors keep agents off main, and the text says
    nothing of it. The worktree sweep and the goal end's cleanup are what the loop describes in its place."""
    loop = _LOOP.read_text(encoding="utf-8")
    assert "Main audit" not in loop and "mainaudit" not in loop and "main audit" not in loop
    worktree = _section(loop, "Worktrees and branches")
    for needle in ("`scripts/worktrees.py`", "whose tree is clean and whose work origin keeps", "logging nothing",
                   "An origin, gh or log with no answer removes nothing that needs it"):
        assert needle in worktree, f"the Worktrees section no longer says '{needle}'"
    end = _section(loop, "Goal end")
    for needle in ("removes goal N's finished worktrees and branches and its local goal branch (`worktrees.py sweep --goal N`)",
                   "The report ends with a Cleanup section"):
        assert needle in end, f"the Goal end no longer says '{needle}'"
    assert not (_ROOT / "scripts" / "mainaudit.py").exists()


def test_the_loop_names_files_that_exist():
    paths = set(re.findall(r"`((?:scripts|tests|docs)/[\w./-]+)`", _LOOP.read_text(encoding="utf-8")))
    paths |= {f"scripts/{name}" for name in re.findall(r"`(\w+\.py)\b", _LOOP.read_text(encoding="utf-8"))}
    assert {"scripts/resume-prompt.md", "scripts/worktrees.py", "scripts/agent_hooks.py"} <= paths
    assert [p for p in sorted(paths) if not (_ROOT / p).exists()] == []


def test_the_prompt_resumes_then_verifies():
    prompt = (_ROOT / govloop.RESUME_PROMPT).read_text(encoding="utf-8")
    assert 0 < prompt.index("`scripts/govlog.py run resume`") < prompt.index("`scripts/govlog.py unit verify`")
    assert "Never run `run start`" in prompt  # a sitting begins a run, never an unattended resume


def test_no_text_keeps_a_lane_worktree():
    """A worktree lives for one unit: the routine, the worker's agent file and the goals say so."""
    for path in (_ROUTINE, _AGENT, _README):  # goal-loop.md names them to retire them
        text = " ".join(path.read_text(encoding="utf-8").split())
        assert "lane worktree" not in text and "lane-<lane>" not in text, path.name
    assert "A lane owns no worktree" in " ".join(_ROUTINE.read_text(encoding="utf-8").split())
    assert ".claude/worktrees/<unit>" in _AGENT.read_text(encoding="utf-8")


@pytest.mark.parametrize("path", [
    "docs/protocols/a.md", "scripts/a.sh", ".githooks/a", ".github/a.yml", ".claude/agents/a.md", "CLAUDE.md", "kinds.toml",
    "tests/budget.py", "tests/tooling.py", "tests/a/conftest.py", "tests/test_pr_doors.py",
])
def test_how_we_work_is_the_gates(path):
    """The paths the routine calls how we work (the referee layer, the suite's own gates, the prose that sets
    them) are classed by `scripts/danger.py`: a change to one is a review trigger or a decision question."""
    classes = danger.touches(path)
    assert classes and all(name.startswith("how we work") for name in classes), path


def _workflows(tracked: list[str]) -> list[str]:
    """The paths where GitHub looks for a workflow, in any case (a disk may spell the folder another way)."""
    return [path for path in tracked if path.casefold().startswith(".github/workflows/")]


def test_the_tree_runs_no_workflow():
    """Actions is off and stays off (it ran macOS runners on every push and spent the free minutes): no tracked file
    sits where GitHub reads a workflow, so one added later is refused here, and held as how we work (`.github/` is in
    the class table). The scan reads the index, which a fresh root with no commit has too."""
    listed = subprocess.run(["git", "ls-files", "-z"], cwd=_ROOT, capture_output=True, check=True).stdout
    tracked = [path for path in listed.decode("utf-8", "surrogateescape").split("\0") if path]
    assert len(tracked) > 100, "the scan found no tree: it would pass vacuously"
    assert _workflows(tracked) == []


@pytest.mark.parametrize("path, found", [
    (".github/workflows/test.yml", True), (".github/workflows/deep/ci.yaml", True), (".GitHub/Workflows/ci.yml", True),
    (".github/CODEOWNERS", False), ("docs/workflows.md", False),
])
def test_the_workflow_pin_bites(path, found):
    assert (_workflows([path]) == [path]) is found


def test_routine_points_at_the_class_table():
    """The routine names the table and the test that guards its gate test files, never restating the paths."""
    section = _section(_ROUTINE.read_text(encoding="utf-8"), "Authority and harm")
    assert "`scripts/danger.py` `CLASSES` is the one table, and `test_every_gate_test_is_classed` guards its gate test files" in section


def test_routine_names_the_read_paths():
    """A path decides because a file read for what changed cannot be read completely; content is read only where a miss
    is cheap, which is the words of the decision text. The routine says why, and names the paths the table holds."""
    section = _section(_ROUTINE.read_text(encoding="utf-8"), "Authority and harm")
    for needle in ("A path decides because reading a file for what changed cannot be complete",
                   "content is read only where a miss is cheap, and that is the words of decision text",
                   "The frozen fit is the only number: a guess is an input no code can check, "
                   "so landing reads only what code computes"):
        assert needle in section, f"the routine no longer says '{needle}'"
    assert "no better than chance" not in section, "a claim about retired data, which the tree no longer holds"


def test_one_pr_per_goal_squash_merged():
    """ADR 0015 rule 1: a goal has one branch and one PR; each unit is one commit on the branch, its lines ticked as it
    lands there; the PR opens when every line is ticked, folding the branch into one commit with the goal's description, which a
    fix amends with lease (a second commit or a lost lease is refused), and is squash-merged at demo acceptance into one commit whose
    message is its description (the PR body as the landing leaves it), pinned to its head, the goal's branch kept. A hold merges nothing:
    the maintainer runs the ready command. The routine, the worker's file, CLAUDE.md and the ADR say it."""
    routine = " ".join(_ROUTINE.read_text(encoding="utf-8").split())
    flow = _section(_ROUTINE.read_text(encoding="utf-8"), "The unit flow")
    for needle in ("A goal has one branch and one PR: each unit is **one commit** on it",
                   "the PR, opened when every line is ticked, is squash-merged at demo acceptance into one commit"):
        assert needle in routine, f"the routine no longer says '{needle}'"
    for needle in ("branched from the goal branch's tip", "(`goal/<N>-<slug>`, the title in kebab case, made from main by the goal's "
                   "first publish; a conflict refuses and the unit bounces)", "ticks the covered lines (a box-only edit, exempt from the edit cap)",
                   "prints the unit's verdict, `review: none` or `review: needed — <reasons>`",
                   "`pr-open.sh <N> --amend` (the unit's commit is replaced, the later ones stay; after the PR opens, its one commit takes the fix)",
                   "`scripts/pr-open.sh <N> --open` opens the goal PR (refused while a line is unticked); it always says `Refs #N`, "
                   "folds the branch into one commit with the goal's description",
                   "After that a fix is amended into it, with lease; a second commit or a lost lease is refused",
                   "squash-merges the body under the PR's title, pinned to the head SHA; the goal's branch stays",
                   "A hold merges nothing: its description goes to a file beside the governor log, with the maintainer's ready `gh pr merge` printed"):
        assert needle in flow, f"the unit flow no longer says '{needle}'"
    body = _section(_ROUTINE.read_text(encoding="utf-8"), "Issues and bodies")
    assert ("`pr-land.sh` rereads the issue's `## Decided`, fills `## Decision` and the Verified line; "
            "it is main's one commit message") in " ".join(body.split())
    assert "an `--amend` leaves it alone" in body and "`pr-land.sh` spends one" in body
    assert "<base>`, the goal branch's tip, or origin/main for a goal's first unit" in _section(_ROUTINE.read_text(
        encoding="utf-8"), "Lanes"), "a unit's worktree starts from the goal branch"
    worker = " ".join(_AGENT.read_text(encoding="utf-8").split())
    assert "the governor publishes your change as one commit on the goal branch" in worker
    assert "A unit is one commit; a bounce is a fix you stage and report, which the governor amends in" in worker
    claude = " ".join((_ROOT / "CLAUDE.md").read_text(encoding="utf-8").split())
    assert "one commit per unit on a goal branch, one PR per goal, squash-merged at demo acceptance" in claude
    adr = " ".join(_ADR.read_text(encoding="utf-8").split())
    assert ("1. **One PR per goal, one commit.** Opening folds units into one commit carrying the goal's description; a fix amends it "
            "with lease; a second commit or a lost lease is refused (`docs/protocols/module-routine.md`).") in adr
    assert "A goal lands as one squash-merged PR showing one commit" in adr and "rebase" not in adr.lower()
    assert "rebase" not in claude.lower() and "rebase" not in routine.lower(), "no text keeps the rebase merge"


def test_findings_are_checklist_lines():
    """A finding or follow-up is a checklist line on the goal issue, never an issue; the governor amends a small fix itself."""
    routine = " ".join(_ROUTINE.read_text(encoding="utf-8").split())
    assert "- **Findings and follow-ups are checklist lines on the goal issue**, never issues." in routine
    assert "and `unit close` ends it. The governor amends itself, from the unit's worktree, only when the fix is about 15 lines" in routine


def test_review_runs_on_a_trigger_once():
    """ADR 0015 rule 2: most units land on their tests alone; a blind review reads one unit's commit, once, and
    only when a review trigger fired. The routine, the judge's protocol and file, the worker's file and CLAUDE.md say so."""
    flow = _section(_ROUTINE.read_text(encoding="utf-8"), "The unit flow")
    for needle in ("`review: none`: the unit stands on its tests, the one that fails without it and the mutation it kills",
                   "`review: needed`: a **review trigger** fired, and `loom-judge` runs blind over that unit's commit, once",
                   "one reviewer per unit, whatever its size", "A unit gets one review, never a re-review",
                   "A unit that needs a review stays `published` until the governor records its outcome"):
        assert needle in flow, f"the unit flow no longer says '{needle}'"
    protocol = " ".join(_JUDGE.read_text(encoding="utf-8").split())
    for needle in ("The judge runs only on a trigger, over that unit's commit, once; a unit with none lands on its tests alone",
                   "The governor spawns the judge for **every** unit whose verdict reads `review: needed`, and for no other",
                   "One judge reads a unit, whatever its size"):
        assert needle in protocol, f"the judge protocol no longer says '{needle}'"
    assert "You review a unit's commit once, on a review trigger" in " ".join(_JUDGE_FILE.read_text(encoding="utf-8").split())
    worker = " ".join(_AGENT.read_text(encoding="utf-8").split())
    for needle in ("Tests land with the code and are the gate (most units land on them alone): bring the test that fails "
                   "without your change and the mutation that kills it", "Change an existing test case only when the spec's "
                   "behaviour change needs it, and name it: that earns a blind review"):
        assert needle in worker, f"the worker's file no longer says '{needle}'"
    assert "A unit lands on its tests alone" in " ".join((_ROOT / "CLAUDE.md").read_text(encoding="utf-8").split())


def test_the_maintainer_gets_decisions_only():
    """ADR 0015 rule 3: the maintainer approves specs, ratifies ADRs, watches the demo and reads one plain report per
    goal; only a decision question reaches them, as one plain sentence answered yes or no, and the door holds the goal
    PR under the hold label, the only label it sets, until the maintainer merges it. The governor resolves none."""
    routine = _ROUTINE.read_text(encoding="utf-8")
    flat, flow = " ".join(routine.split()), _section(routine, "The unit flow")
    assert "| Maintainer | human | per goal: spec approval (a schema change included), the demo and its one plain report; " \
           "every decision question, restricted lanes, critical questions, ADR ratification |" in flat
    ask = flow[flow.index("**Ask:**"):flow.index("**Land,**")]
    for needle in ("one plain sentence a non-coder can answer yes or no",
                   f"holds a goal PR with one open under `{_door_const('pr_land.py', 'HOLD_LABEL')}`, the only label it sets",
                   "they merge once they have answered; the governor resolves no hold", "`--record` also holds a PR the governor distrusts"):
        assert needle in ask, f"the Ask step no longer says '{needle}'"
    assert "The maintainer gets one plain report per goal, no per-unit ping" in _section(routine, "Reports and the outcome line")
    assert "(2) it is a decision the maintainer owns: new access (secrets or credentials)" in _section(
        routine, "Questions: critical or decided"), "a critical question is a decision, not a code concern"
    assert "the maintainer judges direction, never code (ADR 0015)" in flat
    adr = " ".join(_ADR.read_text(encoding="utf-8").split())
    assert "**The maintainer gets only decisions,**" in adr and "each a yes/no sentence" in adr
    assert "`--resolve`" not in flat and "governor-decided" not in flat
    door = (_ROOT / "scripts" / "pr_land.py").read_text(encoding="utf-8")
    assert "--resolve" not in door and "governor-decided" not in door and "review-later" not in door, "the door still resolves a hold"


def test_workers_publish_nothing():
    """Only the governor writes GitHub (scripts/tracker-guard.sh refuses a subagent the doors): the routine,
    CLAUDE.md and the worker's file say so, and the worker's file keeps no line from before it."""
    agent = " ".join(_AGENT.read_text(encoding="utf-8").split())
    flow = _section(_ROUTINE.read_text(encoding="utf-8"), "The unit flow")
    claude = " ".join((_ROOT / "CLAUDE.md").read_text(encoding="utf-8").split())
    assert "a worker writes no GitHub. The governor publishes with `scripts/pr-open.sh" in flow
    assert "Only the governor writes GitHub" in agent and "only the governor writes GitHub" in claude
    assert "scores Danger" not in agent, "Danger is mechanical: no one scores it"
    assert "Publish only through" not in agent and "the PR URL" not in agent


_JUDGE_FILE = _ROOT / ".claude" / "agents" / "loom-judge.md"
_COVERS = "the product group always, the tooling group when the goal touches what it covers"


def test_the_full_suite_runs_once_at_landing():
    """Run once (the maintainer's ruling: "can't we just run once in merge?"): a worker runs the test files that cover
    its change, a reviewer targeted tests and mutations, and the landing runs the suite once per goal, on main plus the
    goal branch, the product group always and the tooling group when the goal touches what it covers; goal end runs the
    tooling group once more. The routine says it; the worker's file, the judge's file and protocol, CLAUDE.md and the door apply it."""
    flow = _section(_ROUTINE.read_text(encoding="utf-8"), "The unit flow")
    worker = " ".join(_AGENT.read_text(encoding="utf-8").split())
    judge = " ".join(_JUDGE_FILE.read_text(encoding="utf-8").split())
    protocol = " ".join(_JUDGE.read_text(encoding="utf-8").split())
    loop = " ".join(_LOOP.read_text(encoding="utf-8").split())
    claude = " ".join((_ROOT / "CLAUDE.md").read_text(encoding="utf-8").split())
    door = (_ROOT / "scripts" / "pr_land.py").read_text(encoding="utf-8")
    assert ("the test files that cover it green (`uv run --offline pytest -q <files>`): the files it edits under `tests/` "
            "plus the tests of each source or script file it edits (`tests/test_<module>*.py`, or those that run the script), "
            "or the product group when it has none of those; never the full suite, which the landing runs once (step 4)") in flow
    assert f"the suite's one run per goal ({_COVERS}); goal end runs the tooling group once more" in flow
    assert ("Run the test files that cover it (`uv run --offline pytest -q <files>`, as the routine's step 2 says), never the "
            "full suite: the landing runs it once") in worker
    assert ("You may run targeted tests (those that cover what the diff touches) and mutations, only in a scratch worktree "
            "of your own in your scratch folder, at the pinned commit: never the unit's worktree, the live log or the full "
            "suite (the landing runs it once)") in judge
    assert "You edit nothing that ships, gate nothing, message no other agent and post no comment" in judge
    assert "run mutations, message" not in judge, "the judge may run mutations, in a scratch worktree"
    assert ("A judge may run targeted tests (those that cover what the diff touches) and mutations, only in a scratch "
            "worktree of its own in its scratch folder, at the pinned commit, never the unit's worktree, the live log or "
            "the full suite, which the landing runs once") in protocol
    assert "It edits nothing that ships, gates nothing and posts nothing, and its inputs stay as listed above" in protocol
    assert "Mutations tried: <each change and the test that failed or survived, or none>." in protocol
    assert "Tests: `uv run --offline pytest -q <files>`, the files that cover your change; the landing runs the suite once " \
           "(`module-routine.md`, The unit flow)" in claude
    opener = (_ROOT / "scripts" / "pr_open.py").read_text(encoding="utf-8")
    assert opener.count("the result of the tests run on the change (the landing runs the full suite)") == 2
    assert "the full suite's result" not in opener, "the door's text asks for the whole run again"
    for text in (flow, worker, judge, protocol):
        assert "the full suite green" not in text and "the full suite is green" not in text, "an earlier line asks for the whole run"
    assert "runs the tooling tests once in the main checkout" in loop and "this is the catch-all" in loop
    assert door.count('"-m", PRODUCT_MARK') == 1 and door.count('"-m", TOOLING_MARK') == 1, "the door runs each group once"


def test_the_judge_works_in_its_own_tree():
    """A reviewer's scratch worktree lives in its own folder, goes with `git worktree remove` before the report and is
    made again at the new pinned commit after a bounce; the sweep reads only the units' worktrees, so the scratch tree is
    neither removed nor flagged onto the log (tests/test_worktrees.py proves the sweep)."""
    judge = " ".join(_JUDGE_FILE.read_text(encoding="utf-8").split())
    protocol = " ".join(_JUDGE.read_text(encoding="utf-8").split())
    loop = " ".join(_LOOP.read_text(encoding="utf-8").split())
    assert "Remove it with `git worktree remove --force` before you report." in judge
    assert "It removes that worktree with `git worktree remove --force` before it reports." in protocol
    assert "re-check" not in judge and "re-check" not in protocol, "a judge never runs twice on a PR"
    assert ("A sweep reads only the worktrees under the main checkout's `.claude/worktrees/`: a linked worktree elsewhere "
            "(a reviewer's scratch) is neither removed nor flagged") in loop
    assert str(worktrees.UNITS) == ".claude/worktrees"


def test_the_suite_lock_stays_shared():
    """The lock keeps the landing's CPU measurement honest, so no one but the machine's own default points it elsewhere."""
    flow = _section(_ROUTINE.read_text(encoding="utf-8"), "The unit flow")
    assert ("The suite lock stays shared on purpose, so that CPU measure is honest: a worker or reviewer never points "
            f"`{budget.LOCK_ENV}` elsewhere") in flow


def test_goal_end_checks_the_fit():
    loop = " ".join(_LOOP.read_text(encoding="utf-8").split())
    routine = " ".join(_ROUTINE.read_text(encoding="utf-8").split())
    assert "`scripts/danger_calibrate.py --check`" in loop and "`run stop --reason done`" in loop
    assert "it never blocks the stop or a landing" in loop
    assert "a landing never blocks on the fit's age" in routine
    assert "`--record` also holds a PR the governor distrusts" in routine, "the governor's hold"


@pytest.mark.parametrize("path", ["CLAUDE.md", "docs/modules/README.md"])
def test_landing_lines_point_at_landing(path):
    """What lands, lands flagged or holds is the routine's Landing section, said once: these files point at it and
    restate none of its reasons (a second list drifts: the old one lacked the citation flag and `--resolve`)."""
    text = " ".join((_ROOT / path).read_text(encoding="utf-8").split())
    assert "Landing section" in text, f"{path} does not point at the routine's Landing section"
    restated = re.findall(r"(?i)credentials?|outside host|destructive|dependenc\w+|decision text|removed test|harm", text)
    assert restated == [], f"{path} restates the landing reasons: {restated}"
    section = _section(_ROUTINE.read_text(encoding="utf-8"), "The unit flow")
    assert "4. **Landing** is decided by code alone" in section or "**Landing** is decided by code alone" in section


def test_routine_danger_files_exist():
    section = _section(_ROUTINE.read_text(encoding="utf-8"), "Authority and harm")
    for name in ("scripts/danger-fit.json", "scripts/danger_calibrate.py"):
        assert f"`{name}`" in section and (_ROOT / name).is_file(), name


def test_the_judge_lists_missing_proof():
    """The judge's file, its protocol and the routine say missing proof only, a resumed judge after a bounce, one
    reviewer per PR and the outcome line's `findings=`."""
    agent = (_ROOT / ".claude" / "agents" / "loom-judge.md").read_text(encoding="utf-8")
    protocol = _JUDGE.read_text(encoding="utf-8")
    routine = " ".join(_ROUTINE.read_text(encoding="utf-8").split())
    for name, text in (("agent", agent), ("protocol", protocol), ("routine", routine)):
        assert not re.search(r"Risk|Craft|craft=|\bscore", text), f"the {name} scores"
    assert "Missing proof:" in protocol, "the judge names missing proof"
    assert "resumed" not in agent and "once: after a bounce no judge runs again" in " ".join(protocol.split())
    assert "A unit gets one review, never a re-review: after a bounce the governor checks each fix" in routine
    assert "Outcome: findings=0 bounces=1 mutation=killed fixes=- minutes=95" in routine
    assert "`findings=`" in " ".join(protocol.split())
    assert "One judge reads a unit, whatever its size" in " ".join(protocol.split())


def test_judge_reads_cases_in_sentences(capsys, tmp_path, monkeypatch):
    """A unit under review has no PR body, and the rulings name no test case, so the changed or removed cases reach the
    judge in the sentences `scripts/danger.py outcome` prints for the unit's diff; handing them over keeps the review
    blind (they are computed from the diff alone). Both texts say so, and the command they name is real."""
    protocol = " ".join(_JUDGE.read_text(encoding="utf-8").split())
    routine = " ".join(_ROUTINE.read_text(encoding="utf-8").split())
    for needle in ("what `scripts/danger.py outcome` prints for the unit's diff", "the diff read by code, with nothing about how the work was made",
                   "where you read each test case the change removes or alters, since rulings name none"):
        assert needle in protocol, f"the judge protocol no longer says '{needle}'"
    assert "(no suite, no Outcome line; a changed or removed test case shows there)" in routine
    # the command runs with no suite and no Outcome line, in a repository of its own: this checkout's HEAD is not
    # read (the genesis tree is a fresh root with no commit)
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(tmp_path)  # no repository here, so `--repo` is the only way the command finds one
    assert subprocess.run(["git", "rev-parse"], capture_output=True).returncode != 0, "the test's cwd is in a repository"
    (repo / "README.md").write_text("root\n", encoding="utf-8")
    for argv in (["init", "-q", "-b", "main"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@e.x",
                 "-c", "commit.gpgsign=false", "commit", "-qm", "init(unit): root"]):
        subprocess.run(["git", "-C", str(repo), *argv], check=True, capture_output=True)
    assert danger.main(["outcome", "--base", "HEAD", "--head", "HEAD", "--repo", str(repo)]) == 0
    assert "harm" in capsys.readouterr().out


# What no process file may say again: the retired path floors, the Danger score, the worker's estimate, the size
# cap, the Craft mark. The product's `approval` floor (ADR 0003, DESIGN.md section 6, src/loom/safety/gate.py) is a
# concept of the product, not of landing, and is not among the files read.
#
# Also out: the words that rank without a number. To escalate, a ceiling, a rank, a tier, "lands at <=N" and "Danger's"
# anything. The log's `escalation` entry kind and the product's notification `Severity` are not ranking and stay,
# so only the verb is banned, not the noun.
_RANKING = re.compile(r"(?i)\bfloors?\b|FLAG_FLOOR|/10\b|\bcraft\b|\bscore|worker estimate|--danger|--oversize|"
                      r"danger-floor|\bDanger (?:\d|score)|pr-size|pr_size|max_changed_lines|"
                      r"\bescalat(?!ion\b)|\bceilings?\b|\branks?\b|\branking\b|\branked\b|\btiers?\b|lands at (?:<=|≤)|\bDanger's")
_PROCESS_FILES = ("CLAUDE.md", "connectors/CLAUDE.md", "kinds.toml", "docs/protocols/module-routine.md",
                  "docs/protocols/judge-protocol.md", "docs/protocols/goal-loop.md", "docs/modules/README.md",
                  "docs/modules/connectors.md", "docs/modules/safety.md", "docs/modules/schema.md",
                  "docs/modules/persistence.md", "docs/modules/harness.md", "docs/modules/io.md", "docs/modules/api.md",
                  "docs/decisions/0014-content-kinds.md", "docs/decisions/0015-how-looms-development-lands.md", ".claude/agents/loom-judge.md",
                  ".claude/agents/loom-module-worker.md", ".claude/agents/loom-contractor.md", "scripts/danger.py",
                  "scripts/danger_calibrate.py", "scripts/pr-land.sh", "scripts/pr-open.sh", "scripts/pr_door.py",
                  "scripts/pr_land.py", "scripts/pr_open.py", "scripts/tooling_map.py", "scripts/kinds.py",
                  "scripts/tracker-guard.sh", "scripts/govloop.py", "scripts/govrun.py", "scripts/tracker.sh",
                  "scripts/tracker.py", ".githooks/commit-msg")


@pytest.mark.parametrize("text", ["escalate it", "Escalates to the maintainer", "an escalated PR", "a ceiling of 6", "ranked by danger",
                                  "a rank", "ranking", "two tiers", "lands at <=5", "lands at ≤ 5", "Danger's frozen fit",
                                  "Danger 7", "a score"])
def test_the_ranking_pin_bites(text):
    assert _RANKING.search(text), text


@pytest.mark.parametrize("text", ["the urgent escalation entry", "kind `escalation`", "notification Severity", "a frank answer",
                                  "Sonnet by policy", "harm is an estimate"])
def test_the_ranking_pin_spares_nouns(text):
    assert not _RANKING.search(text), text


@pytest.mark.parametrize("path", _PROCESS_FILES)
def test_nothing_in_landing_is_ranked(path):
    """No landing decision, PR body, script output or process doc carries a rank or a score: harm is the one number,
    and it is named an estimate."""
    hits = [line for line in (_ROOT / path).read_text(encoding="utf-8").splitlines() if _RANKING.search(line)]
    assert hits == [], f"{path} ranks again: {hits[:2]}"


def test_claude_md_points_at_the_flow():
    """CLAUDE.md stays lean: it points at the routine's Landing section and the ADR that says why, and restates neither."""
    text = " ".join((_ROOT / "CLAUDE.md").read_text(encoding="utf-8").split())
    assert "docs/protocols/module-routine.md` and ADR 0015" in text and "(the routine's Landing section)" in text
    assert "code decides which earns one blind review or a plain question for the maintainer" in text
    assert _ADR.is_file() and re.match(r"# 0015 — ", _ADR.read_text(encoding="utf-8"))


# What the process texts no longer say: a PR per unit, the three outcomes (land, land flagged, hold), the governor
# resolving a hold, a review of every unit. Spelled so that the new flow's own sentences pass.
_RETIRED_FLOW = re.compile(r"(?i)review-later|governor-decided|--resolve|\blands? flagged\b|flagged for review|"
                           r"\bLand and flag\b|one commit per PR|every PR it publishes|a PR covers|\bPR per unit\b|"
                           r"runs blind on every|for \*\*every\*\* unit it reviews|pr-open\.sh <\w+>\s+--refs|--closes\b|"
                           r"\bunit review\b|rebase-merged|--rebase\b|--ruling\b|unit commits stay\b")
_FLOW_FILES = ("CLAUDE.md", "docs/protocols/module-routine.md", "docs/protocols/judge-protocol.md",
               "docs/protocols/goal-loop.md", "docs/modules/README.md", "docs/modules/schema.md", "docs/modules/safety.md",
               "docs/modules/persistence.md", "docs/modules/connectors.md", ".claude/agents/loom-judge.md",
               ".claude/agents/loom-module-worker.md", "docs/decisions/0015-how-looms-development-lands.md")


@pytest.mark.parametrize("text", ["lands flagged `review-later`", "Land and flag", "governor-decided", "--resolve --decision-file <f>",
                                  "one commit per PR covering", "Every PR it publishes is one commit", "A PR covers some of its lines",
                                  "pr-open.sh 7 --closes", "`loom-judge` runs blind on every unit",
                                  "The governor spawns the judge for **every** unit it reviews", "`govlog.py unit review <unit> --outcome clean`",
                                  "one PR per goal, rebase-merged at demo acceptance", "merges with `--rebase`, so every unit commit stays",
                                  "plus `--ruling \"<line>\"` for each ruling", "a goal is one PR whose unit commits stay on its branch"])
def test_the_retired_flow_pin_bites(text):
    assert _RETIRED_FLOW.search(text), text


@pytest.mark.parametrize("text", ["A unit covers some of its goal's checklist lines", "one commit per unit on a goal branch",
                                  "for **every** unit whose verdict reads `review: needed`", "`pr-open.sh <N> --open`",
                                  "the goal PR says `Refs #N`, never `Closes`", "`unit set <unit> --review clean`",
                                  "one PR per goal, squash-merged at demo acceptance", "squash-merges the body under the PR's title"])
def test_the_retired_flow_pin_spares_the_new(text):
    assert not _RETIRED_FLOW.search(text), text


def test_no_text_keeps_the_retired_flow():
    """ADR 0015: a goal lands as one PR, a review follows a trigger, a decision goes to the maintainer. No process text
    still describes a PR per unit, a landing that flags a PR for later review, the governor resolving a hold or a
    blind review of every unit."""
    hits = [f"{path}: {line.strip()}" for path in _FLOW_FILES
            for line in (_ROOT / path).read_text(encoding="utf-8").splitlines() if _RETIRED_FLOW.search(line)]
    assert hits == [], hits[:3]


def test_the_adr_evidence_is_the_fit():
    """ADR 0015's why quotes the frozen harm fit: its counts are the file's, read cell by cell (the key is the four
    features in `danger.FEATURES` order: contracts or config, churn, feature, mutation not killed)."""
    fit = json.loads((_ROOT / "scripts" / "danger-fit.json").read_text(encoding="utf-8"))
    assert fit["features"] == list(danger.FEATURES) == ["contracts_or_config", "churn", "feature", "mutation_unproven"]
    cells = fit["cells"]
    assert sum(n for n, _ in cells.values()) + fit["noncode"][0] == fit["commits"]
    risky = [cells[k] for k in cells if k[2] == "1" and (k[0] == "1" or k[1] == "1")]  # a feature over contracts, config or churn
    n, hit = (sum(c[i] for c in risky) for i in (0, 1))
    quiet_n, quiet_hit = (fit["noncode"][i] + cells["0000"][i] for i in (0, 1))  # no code, or no feature, contracts, config or churn
    adr = " ".join(_ADR.read_text(encoding="utf-8").split())
    for needle in (f"SZZ over {fit['commits']} commits", f"{quiet_hit} of {quiet_n} commits with no feature, contracts/config or churn",
                   f"{hit} of {n} with a feature over contracts, config or churned files", "`scripts/danger-fit.json`",
                   "a review costs 30-60 minutes (the governor's observation)", "the referee layer always", "fails silently"):
        assert needle in adr, f"the ADR no longer says '{needle}'"


# --- the text is tied to the class table ---------------------------------------------------------------------------


def _landing() -> str:
    """The routine's Landing step, whitespace folded."""
    flow = _section(_ROUTINE.read_text(encoding="utf-8"), "The unit flow")
    return flow[flow.index("4. **Landing**"):]


def _verbs(pattern: str) -> list[str]:
    """The statement each top-level alternative of the destructive reader opens with (DROP, DELETE, ALTER)."""
    parts, depth, start = [], 0, 0
    for i, ch in enumerate(pattern):
        depth += ch == "("
        depth -= ch == ")"
        if ch == "|" and depth == 0:
            parts.append(pattern[start:i])
            start = i + 1
    return [m[0] for part in [*parts, pattern[start:]] if (m := re.search(r"[A-Z]{4,}", part))]


def test_the_triggers_are_the_classes():
    """ADR 0015 rule 2: each review trigger and each decision question the routine lists names a class of
    `danger.CLASSES` or a reader in danger.py, and the literal paths of the classes it spells out; the destructive
    reader's keywords are the ones the routine lists. A class renamed, a path moved or a keyword added in the code fails
    here until the sentence says it. The credentials paths stay in the table, never restated."""
    flow = _section(_ROUTINE.read_text(encoding="utf-8"), "The unit flow")
    verify = flow[flow.index("3. **Governor verifies**"):flow.index("4. **Landing**")]
    ask = flow[flow.index("**Ask:**"):flow.index("**Land,**")]
    assert {"schema", "how we work", "decision text", "dependencies", "credentials", "sensitive"} <= set(danger.CLASSES)
    for phrase in ("the schema", "referee code", "a gate taken out of a class", "a dependency", "an outside host",
                   "a destructive store change", "a sensitive path", "harm over its line", "an existing test case changed or removed",
                   "a module-level skip added", "an ADR citation taken out"):
        assert phrase in verify, f"a review trigger is missing: {phrase}"
    for phrase in ("decision text", "how we work, in prose", "a cap or budget raised", "new access"):
        assert phrase in ask, f"a decision question is missing: {phrase}"
    # the hold letters are retired, never reused: the routine names no letter, and the classes that ask are the three left
    asked = {"how we work": "how we work, in prose", "decision text": "decision text", "credentials": "new access"}
    assert danger.LETTERS.keys() == asked.keys() and all(asked[name] in ask for name in danger.LETTERS)
    assert not re.search(r"\([a-g]\) ", flow), "the routine lists reasons by letter again"
    assert all(f"`{path}`" in verify for path in danger.CLASSES["schema"])
    assert all(f"`{path}`" in ask for path in danger.CLASSES["decision text"])
    assert "src/loom/storage/" in (_ROOT / "scripts" / "danger.py").read_text(encoding="utf-8")
    assert "`src/loom/storage/`" in verify and "TRUNCATE" in verify
    for verb in _verbs(danger._DESTRUCTIVE.pattern):
        assert verb in verify, f"the destructive trigger does not list {verb}"
    assert hasattr(danger, "removed_tests"), "the reader of a changed or removed test case is gone"
    assert not any(f"`{path}`" in _landing() for path in danger.CLASSES["credentials"]), "the table is restated"


_LANE_FILES = sorted(p for p in (_ROOT / "docs" / "modules").glob("*.md") if p.name != "README.md")


def _lane(text: str) -> tuple[list[str], list[str]]:
    """A lane file's scope directories (a bare `audit/` after `src/loom/storage/` is its sibling) and the clauses of
    its Restriction."""
    scope = re.search(r"\*\*Scope:\*\*(.*?)\n\*\*", text, re.DOTALL).group(1)
    restriction = re.search(r"\*\*Restriction:\*\*(.*?)(?=\n\*\*|\Z)", text, re.DOTALL).group(1)
    scopes, parent = [], ""
    for token in re.findall(r"`([^`]+)`", scope):
        if token.startswith(("src/", "connectors/")) or token in danger.CLASSES["how we work"]:
            scopes.append(token)
            parent = token.rsplit("/", 2)[0] + "/"
        elif token.endswith("/") and token.count("/") == 1 and "." not in token and parent:
            scopes.append(parent + token)
    return scopes, re.split(r"[;.] ", " ".join(restriction.split()))


_ASKED = ("decision text", "credentials")  # the classes whose change is a decision question; every other class is reviewed


def _verb(path: str) -> str:
    """Open, asks the maintainer (decision text, credentials, how we work in prose) or reviewed (every other class)."""
    classes = danger.touches(path)
    asked = any(name in _ASKED for name in classes) or bool(danger.work_paths([path])[0])
    return "open" if not classes else "ask" if asked else "review"


def _lane_problems(text: str) -> list[str]:
    """What a lane file gets wrong about its paths: each path of its Scope and each path the class table names inside it
    is reviewed, asks the maintainer or is open as `danger.touches` classes it, and its Restriction says so clause by clause."""
    scopes, clauses = _lane(text)
    expected = {s: _verb(s) for s in scopes if s.startswith("src/loom/") or s in danger.CLASSES["how we work"]}
    for patterns in danger.CLASSES.values():
        for pattern in patterns:
            if "*" not in pattern and any(pattern.startswith(s) and pattern != s for s in scopes):
                expected[pattern] = _verb(pattern)
    problems = [] if expected else ["no path to check"]
    for path, verb in expected.items():
        tail = path.rstrip("/").rsplit("/", 1)[-1] + ("/" if path.endswith("/") else "")
        said = [c for c in clauses if tail in c]
        if verb == "open" and not said:
            if not clauses[0].startswith("open"):
                problems.append(f"{path} is open and the lane does not say so")
        elif not said:
            problems.append(f"the Restriction does not name {path}, which {verb}s")
        problems += [f"{path} is {verb}, the clause says: {c}" for c in said
                     if verb not in c or any(w in c for w in {"review", "ask", "open"} - {verb})]
    return problems


@pytest.mark.parametrize("lane", _LANE_FILES, ids=lambda p: p.stem)
def test_a_lane_states_what_its_paths_are(lane):
    """The table is read, never restated: a path that moves class, or a clause that says otherwise, fails here."""
    assert _lane_problems(lane.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize("lane, old, new", [
    ("schema", "`contracts/` is reviewed", "`contracts/` is open"), ("schema", "`config/` is reviewed", "`config/` asks the maintainer"),
    ("schema", "`config/` is reviewed", "`config/` is open"), ("schema", "; `config/` is reviewed", ""),
    ("safety", "`secrets/` asks the maintainer", "`secrets/` is reviewed"), ("safety", "`safety/` is reviewed", "`safety/` asks the maintainer"),
    ("persistence", "`export/` is open", "`export/` is reviewed"), ("persistence", "`audit/`", "`audit_log/`"),
    ("connectors", "and apple-fm's `native/` are reviewed", "and apple-fm's `native/` ask the maintainer"),
    ("harness", "**Restriction:** open.", "**Restriction:** `core/` is reviewed."), ("api", "**Restriction:** open.", "**Restriction:** none."),
])
def test_the_lane_check_bites(lane, old, new):
    text = (_ROOT / "docs" / "modules" / f"{lane}.md").read_text(encoding="utf-8")
    assert _lane_problems(text) == [] and old in text
    assert _lane_problems(text.replace(old, new)), f"{lane}: '{old}' -> '{new}' passes"


_GATES = _ROOT / "docs" / "modules" / "gates.md"


@pytest.mark.parametrize("old, new", [
    ("`.gitattributes` are reviewed", "`.gitattributes` are open"), ("`setup.cfg` and `.gitattributes` are reviewed", "`setup.cfg` are reviewed"),
    ("`CLAUDE.md` ask the maintainer", "`CLAUDE.md` are reviewed"), ("; `docs/protocols/` and `CLAUDE.md` ask the maintainer", ""),
])
def test_the_gates_lane_check_bites(old, new):
    """The gates lane names the how-we-work paths, which the lane check reads as it reads a lane of `src/`."""
    text = _GATES.read_text(encoding="utf-8")
    assert _lane_problems(text) == [] and old in text
    assert _lane_problems(text.replace(old, new)), f"gates: '{old}' -> '{new}' passes"


_NAMED = sorted({p.removeprefix("*/") for p in danger.CLASSES["how we work"] if not p.startswith("tests/test_")})  # `*/name` is `name` anywhere


def _gaps(text: str) -> list[str]:
    """What the gates lane's Scope leaves out of the how-we-work class: a path of the table, or the gate tests (the files `GATE_TESTS` lists)."""
    named = set(_lane(text)[0])
    return [p for p in _NAMED if p not in named] + ([] if "gate tests" in text.split("**Scope:**")[1].split("**Restriction:**")[0] else ["gate tests"])


def test_the_gates_scope_is_the_class():
    """The lane names every path of the table, so a path added to the class fails here until the lane says it."""
    assert _gaps(_GATES.read_text(encoding="utf-8")) == [] and {".mcp.json", ".github/", "conftest.py", "tests/doors.py"} <= set(_NAMED)


@pytest.mark.parametrize("left_out", [*_NAMED, "gate tests"])
def test_the_gates_scope_check_bites(left_out):
    text = _GATES.read_text(encoding="utf-8")
    assert _gaps(text.replace(f"`{left_out}`, " if left_out != "gate tests" else ", gate tests", "", 1)) == [left_out]


def test_the_readme_restates_no_restriction():
    """The lane table names scopes only; each lane file holds its restriction, so there is one place to keep right."""
    table = [line for line in _README.read_text(encoding="utf-8").splitlines() if line.startswith("|")]
    assert table[0] == "| Lane | Scope |" and all(line.count("|") == 3 for line in table), table[0]


def test_worker_points_at_the_classes():
    """The worker's file points at the class table and the `gates` rule, and keeps no list of paths of its own (the
    old one was shorter than the table and said `scripts/` was off limits to a goal that carries `gates`)."""
    agent = " ".join(_AGENT.read_text(encoding="utf-8").split())
    assert "(the class table in `scripts/danger.py`" in agent and "unless your goal carries the `gates` label" in agent
    listed = [p for p in danger.CLASSES["how we work"] if p.endswith("/") and f"`{p}`" in agent]
    assert listed == [], f"the worker's file lists paths of the class table: {listed}"


def test_the_contractor_knows_goals():
    """A goal has a body and a Done, and no comments: the contractor's file asks for neither the one it lacks."""
    text = (_ROOT / ".claude" / "agents" / "loom-contractor.md").read_text(encoding="utf-8")
    assert not re.search(r"--comments|DoD|dod_", text)
    assert "gh issue view <N>`)" in text and '"done_checkable"' in text


def test_a_goal_gets_gates_when_filed():
    """The `gates` label is set when the governor files the goal, and only the maintainer adds it later; the PR door
    reads the label by this name."""
    section = _section(_ROUTINE.read_text(encoding="utf-8"), "Goals and units")
    assert ("which the governor sets when it files the goal (`tracker.sh create goal … --label gates`) and only the "
            "maintainer adds later") in section
    assert _door_const("pr_open.py", "GATES_LABEL") == "gates"


def test_a_schema_goal_is_filed_with_gates():
    """A spec that changes the schema names each entry under `## Schema`, and the door files it, or accepts an edit that
    adds entries, only with the `gates` label the PR door reads (the door's own cases: tests/test_tracker_contract.py)."""
    routine = _ROUTINE.read_text(encoding="utf-8")
    assert "A goal whose spec changes the schema is filed with it too." in _section(routine, "Goals and units")
    shape = _section(routine, "Issues and bodies")
    for needle in ("(`## Decided`, `## Open` and `## Schema` optional: a spec that changes the schema names each entry under "
                   "`## Schema`, since the schema doc's gate test is how we work)",
                   "`tracker.sh` refuses a body missing a section or a checklist line without its proof, and schema entries "
                   "without the `gates` label, at filing or added by an edit"):
        assert needle in shape, f"the goal shape no longer says '{needle}'"
    assert tracker.GATES_LABEL == _door_const("pr_open.py", "GATES_LABEL")
    assert "schema" not in {name for names in tracker.SECTIONS for name in names}, "`## Schema` is optional, like Decided and Open"


def test_apps_are_named_by_role():
    """Loom's texts call an outside app by what it is to Loom, never by its product name (the maintainer's rule)."""
    routine = _ROUTINE.read_text(encoding="utf-8")
    assert "a named driver (an iOS app that embeds Loom, a tutor app, the dev loop, the Loom app, release)" in " ".join(routine.split())
    assert "Apps (the first two drivers) are low-ceremony" in _section(routine, "Loom and its apps")
    for path in (_ROUTINE, _JUDGE, _AGENT, _JUDGE_FILE, _ROOT / ".claude" / "agents" / "loom-contractor.md", _ROOT / "README.md"):
        assert not re.search(r"(?i)\b(?:oka|suwai)\b", path.read_text(encoding="utf-8")), f"{path.name} names an app by its product"
    assert "The first is an iOS finance app" in " ".join((_ROOT / "README.md").read_text(encoding="utf-8").split())


def test_reports_fit_the_lane_rule():
    """The lane count is gone from the stop that goes out at once; a recorded question's Context is plain facts, as a
    question to the maintainer is; and a sitting still reviews the usage and session limits."""
    routine = _ROUTINE.read_text(encoding="utf-8")
    reports = _section(routine, "Reports and the outcome line")
    assert "A critical stop, or every running unit blocked on a question, goes out at once." in reports
    assert "(or a recorded Question, Context as plain facts, Options with cost, Recommendation)" in reports
    assert "both lanes" not in routine and "file:line" not in reports
    assert "reviewing state (usage and session limits included) and setting direction" in _section(routine, "Sittings and runs")


def test_questions_are_plain_words():
    """A question to the maintainer is plain words with a trade-off and a recommendation and names no code; a decision's
    new wording is asked with it, once; a step only the maintainer can take is one ready command."""
    section = _section(_ROUTINE.read_text(encoding="utf-8"), "Questions: critical or decided")
    for needle in ("A question to the maintainer is plain words a non-coder answers yes or no, with its trade-off and a "
                   "recommendation, and names no path, file, function, flag, constant or command.",
                   "A question whose answer changes decision text or this routine carries the new words, so a decision and its "
                   "wording are asked once and the same words never again (the landing's hold on them is answered by the merge).",
                   "A step only the maintainer can take (a merge, a deletion, an install, a settings or sandbox change) is one "
                   "ready command in its own block; a merge carries the full head SHA read at that moment."):
        assert needle in section, f"the routine no longer says '{needle}'"


def test_the_lane_rule_fits_waves():
    """A lane names an area, not a limit on workers: a wave runs as many as the budget breaker allows, split by files; the
    old count of lanes and workers is gone."""
    routine = _ROUTINE.read_text(encoding="utf-8")
    lanes = _section(routine, "Lanes")
    for needle in ("names its goal and scope: an area, not a limit on workers",
                   "A wave runs as many workers as the budget breaker allows (`goal-loop.md`), split by files: units of one goal that "
                   "must share a file publish in turn, the later restaging onto the goal branch's tip, and goals open together "
                   "never share files."):
        assert needle in lanes, f"the Lanes paragraph no longer says '{needle}'"
    assert "## Budget breaker" in _LOOP.read_text(encoding="utf-8")
    assert not re.search(r"(?i)\d+ lanes active|\d+ worker per lane|a third opens", routine)


def test_briefs_carry_outside_tool_cases():
    """The worker's file (every spawn carries it) and the goal shape name an outside tool's error, a timeout, a revoked
    credential and malformed output, and the judge counts a missing test of them as missing proof."""
    worker = " ".join(_AGENT.read_text(encoding="utf-8").split())
    shape = _section(_ROUTINE.read_text(encoding="utf-8"), "Issues and bodies")
    protocol = " ".join(_JUDGE.read_text(encoding="utf-8").split())
    assert ("Test each outside tool your change calls (a CLI, a host, a model) for its error, a timeout, a revoked credential "
            "and malformed output") in worker
    assert ("Tricky cases to test, for each outside tool the change calls (a CLI, a host, a model) its error, a timeout, a "
            "revoked credential and malformed output, each with a test") in shape
    assert ("a called outside tool (a CLI, a host, a model) with no test of its error, a timeout, a revoked credential or "
            "malformed output") in protocol


def test_routine_describes_the_gates():
    """Process text for what the doors decide (the code and its tests are the doors' workers'): the files that decide
    what the suite runs are referee code, a header is checked against the kinds, a unit that touches how we work is
    refused unless its goal carries the `gates` label (the door's refusal names the paths)."""
    routine = _ROUTINE.read_text(encoding="utf-8")
    flow = _section(routine, "The unit flow")
    for needle in ("the files that decide what the suite runs", "a header the diff contradicts (`kinds.toml` decides)",
                   "a unit that touches how we work, unless the goal carries the `gates` label"):
        assert needle in flow, f"the routine no longer says '{needle}'"
    assert "A goal's units cannot touch how we work" in _section(routine, "Goals and units")


def test_fence_seatbelt_sandbox_enforces():
    """The delete fence is named for what it is, and what enforces is the OS sandbox the maintainer turns on: no
    sandbox setting is written in the repo (agents never change their own permissions)."""
    import json

    section = _section(_ROUTINE.read_text(encoding="utf-8"), "Issues and bodies")
    for needle in ("is a seatbelt for a subagent's common accidents", "its header names what it cannot see",
                   "What enforces is Claude Code's OS sandbox, which the maintainer turns on in their own settings",
                   "no agent changes its own permissions"):
        assert needle in section, f"the routine no longer says '{needle}'"
    assert "any `rm`, `mv` or `git clean`" not in section, "the fence does not read what a program deletes itself"
    settings = json.loads((_ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert "sandbox" not in settings


def test_loop_stops_a_run_moving_nothing():
    """With no cap on resumes, a resume with no worker run since the previous one stops the run, and only the
    maintainer clears an urgent entry that holds the next resume."""
    text = " ".join(_LOOP.read_text(encoding="utf-8").split())
    for needle in ("A resume with no worker run recorded since the previous resume stops the run",
                   "Only the maintainer marks an urgent entry reviewed",
                   "(`run stop --reason tripped`, which logs one batched urgent escalation entry)"):
        assert needle in text, f"goal-loop.md no longer says '{needle}'"
    routine = " ".join(_ROUTINE.read_text(encoding="utf-8").split())
    assert "(`review --mark --by maintainer`)" in routine
    assert "`review` counts the unreviewed entries the governor struck" in routine


_PRUNED = ("every outcome and deviation, a finding or blocker closed or struck, a ruling homed or struck, an escalation "
           "answered or struck")


def test_the_log_cycle_is_named():
    """The log is read at every session start and pruned at a goal's end: the loop's text names both steps with the
    numbers the scripts hold, the routine's Sittings and runs points at them, and the hook is wired."""
    loop = _LOOP.read_text(encoding="utf-8")
    start, end = _section(loop, "Session start"), _section(loop, "Goal end")
    for needle in ("`agent_hooks.py log-read`", f"notice entries follow up to {agent_hooks._LOG_SHOWN} entries in all",
                   "An urgent entry is never cut", f'"{agent_hooks._LOG_NOTE}"',
                   "The hook only reads", "asks neither gh nor the network", "one plain line"):
        assert needle in start, f"goal-loop.md's Session start no longer says '{needle}'"
    end = " ".join(end.split())  # the text wraps; the needles do not
    for needle in (f"`{govrun.REPORTS}/goal-N.md` beside the log", 'a "Deleted from the log" section that lists, verbatim, every row the prune deletes',
                   "a unit with every column of its row", "deletes exactly those rows",
                   "the report takes its name only once that has committed", f"`goal-N.md{govrun.PART}`",
                   "which a prune that failed leaves in place and names in its `finding`",
                   f"deleted when it is done: {_PRUNED}", "stays, whoever read it", "the report lists those as **Carried**",
                   "`owner/repo#N` of this repository's origin (read from git's config, never the network)",
                   "another repository's `#N`, another project's entry and the `runs` and `worker_runs` tables",
                   "A prune that cannot write its report or commit deletes nothing and is a notice-level `finding`",
                   "A `demo-ready` or `tripped` stop prunes nothing"):
        assert needle.lower() in end.lower(), f"goal-loop.md's Goal end no longer says '{needle}'"
    assert "maintainer read it" not in end and "unstruck" not in end, "the read stamp gates no deletion"
    assert _PRUNED in " ".join(govloop.prunable.__doc__.split()), "prunable says what the doc says"
    sitting = _section(_ROUTINE.read_text(encoding="utf-8"), "Sittings and runs")
    for needle in ("`goal-loop.md` holds the rest of the log", "the session start and the goal end's prune",
                   "`strike` marks an entry (the goal end's prune deletes it, after saving it in the report)"):
        assert needle in sitting, f"the routine's Sittings and runs no longer says '{needle}'"
    settings = json.loads((_ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
    commands = [h["command"] for e in settings["hooks"]["SessionStart"] for h in e["hooks"]]
    assert sum('agent_hooks.py" log-read || exit 1' in c for c in commands) == 1


def test_cpu_is_pointed_at_not_restated():
    """The routine names the map's module, the Outcome's two added fields and where they are kept, and states no number
    the code owns (the budgets); CLAUDE.md points at the map. The landing flags nothing for CPU: it reports it."""
    routine = _ROUTINE.read_text(encoding="utf-8")
    flow = _section(routine, "The unit flow")
    reports = _section(routine, "Reports and the outcome line")
    assert "CPU_FLAG_PERCENT" not in routine
    assert "`scripts/tooling_map.py` maps to what changed" in flow and "`tests/test_tooling_map.py` keeps the map complete" in flow
    assert "TOOLING_TRIGGERS" not in routine, "the list moved to the map"
    assert "adds ` tooling=<s> product=<s>` to the line it writes" in reports and "beside the governor log" in reports
    assert "`scripts/tooling_map.py` maps to what changed" in " ".join((_ROOT / "CLAUDE.md").read_text(encoding="utf-8").split())

"""`.githooks/check-citations`: a citation points at an ADR rule, never a tracker.

The fixtures that name a forbidden form are assembled from parts, so this file
passes the check it tests.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import re
import subprocess
from pathlib import Path

import pytest

from .support import copy_tree
from .test_hooks import _MANIFEST

pytestmark = pytest.mark.tooling

_ROOT = Path(__file__).resolve().parent.parent
_CHECK = _ROOT / ".githooks" / "check-citations"
_PRE_COMMIT = _ROOT / ".githooks" / "pre-commit"


def _load():
    loader = importlib.machinery.SourceFileLoader("check_citations", str(_CHECK))
    spec = importlib.util.spec_from_loader("check_citations", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


check = _load()
ISSUE = "see issue " + "#12"
LOOM = "per loom" + "#177"
OWNER = "o/loom-x" + "#3"
URL = "https://github.com/o/loom/issues/" + "9"
OLD_HOME = "moved from loom-" + "adapters"
BARE = "# fixes " + "#7"


@pytest.mark.parametrize(
    "line", [ISSUE, LOOM, OWNER, URL, OLD_HOME], ids=["issue", "loom", "owner-loom", "url", "old-home"]
)
def test_forbidden_form_refused_everywhere(line):
    for path in ("docs/x.md", "tests/test_x.py", "README.md", "src/loom/x.py", "connectors/adapters/gmail/tests/test_x.py"):
        assert check.violations(path, line), (path, line)


@pytest.mark.parametrize("path", ["src/loom/x.py", "connectors/adapters/gmail/x.py", "connectors/adapters/gmail/tests/test_x.py"])
def test_bare_number_refused_in_code(path):
    assert check.violations(path, BARE) == ["a bare `#N`"]


@pytest.mark.parametrize("path", ["tests/test_x.py", "docs/x.md", "README.md", "clients/viewer/app.js", "scripts/x.sh", "kinds.toml"])
def test_bare_number_refused_everywhere(path):
    """Any tracked text: an old number would point at whichever issue holds it now."""
    assert check.violations(path, BARE) == ["a bare `#N`"]


def _scan(path: str, *lines: str) -> list:
    """The numbers of the lines of a file that are not clean."""
    return [n for n, _ in check.scan(path, "\n".join(lines) + "\n")]


def test_a_reference_in_prose_is_refused():
    assert _scan("docs/x.md", "all fine", "see #12 for more", "or (#12)") == [2, 3]
    assert _scan("scripts/x.py", "x = 1  # " + "see #12") == [1]
    assert _scan("tests/test_x.py", '"""A docstring that points at #12."""') == [1]


def test_an_example_is_no_reference():
    """Inline code, a fenced block and a link to a heading are examples of syntax, not pointers; a fence that closes
    ends the exemption, and one that never closes holds the rest of the file."""
    assert _scan("docs/x.md", "write `#12` or `Refs #N`", "[x](#2-setup) and [y](DESIGN.md#2-core)") == []
    assert _scan("docs/x.md", "```", "see #12", "```", "see #12", "~~~~", "#12", "~~~", "#12") == [4]
    assert _scan("scripts/x.sh", "# a reference is `#12`") == []
    assert _scan("docs/x.md", "a `span` then #12") == [1]


@pytest.mark.parametrize("line", ["# 1. Install", "## 2 Setup", "### Step 3: go", "#### 4"])
def test_a_markdown_heading_is_no_reference(line):
    assert _scan("docs/x.md", line) == []


def test_a_colour_is_no_reference():
    css = "a { color: #333; background: #1b1f23; border-color: #ffff; fill: #00000080; outline: #123456 }"
    for path in ("clients/viewer/style.css", "clients/viewer/index.html", "clients/viewer/app.js", "x.svg"):
        assert _scan(path, css) == [], path
    assert _scan("docs/x.md", "the colour #333") == [1]  # prose: a number
    assert _scan("clients/viewer/app.js", "// fixes " + "#7") == [1]  # one digit is no colour


def test_shell_length_is_no_reference():
    assert _scan("scripts/x.sh", '[ "${#2}" -le "$3" ] || die "too long"', "echo $# args") == []
    assert _scan("scripts/x.sh", "# " + "#2 is open") == [1]


def test_an_input_is_no_reference():
    """In Python outside src/ and connectors/, a string literal is what a program takes (a test's data); a comment and
    a docstring are prose. In shipped code every bare number is refused, strings included."""
    source = ['ref = "--ref #214"', 'said = f"closed by #{n} #214"', "x = ['#5', '#6']  # data", "y = 1  # " + "#5", ]
    assert _scan("tests/test_x.py", *source) == [4]
    assert _scan("scripts/x.py", *source) == [4]
    assert _scan("src/loom/x.py", *source) == [1, 2, 3, 4]
    assert _scan("tests/test_x.py", 'broken = "unclosed', "# " + "#5") == [2]  # unreadable Python is read as text


@pytest.mark.parametrize("token", ["09f414a", "3eb32eb4f1c2", "9b32de5", "0123456789abcdef0123456789abcdef01234567"])
def test_an_old_commit_hash_is_refused(token):
    assert check.violations("docs/x.md", f"fixed in {token}.") == ["an old commit hash"]
    assert check.violations("src/loom/x.py", f"x = 1  # since ({token})") == ["an old commit hash"]


@pytest.mark.parametrize("token", [
    "deadbeef", "badcafe", "1234567", "20261015", "abc123", "09F414A", "3eb32eb4f1c2a", "8f3ef9235d21b7d0", "abcdef12-3",
    "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
], ids=["no digit", "no digit 7", "no letter", "a date", "six", "upper case", "thirteen", "a digest", "hyphen", "sha256"])
def test_what_is_no_old_hash_passes(token):
    """The shape is 7-12 or 40 lowercase hex characters with a digit and a letter: what it leaves is named here."""
    assert check.violations("docs/x.md", f"the value {token} here") == []


def test_tests_and_lockfiles_hold_hashes():
    line = "head 09f414a"
    for path in ("tests/test_x.py", "tests/bundles/fixtures/x.json", "connectors/adapters/gmail/tests/fixtures/x.json", "uv.lock"):
        assert check.violations(path, line) == [], path
    assert check.violations("docs/x.md", line) == ["an old commit hash"]


def test_another_projects_pin_passes():
    pin = check.EXTERNAL_PINS[0]
    assert check.violations("connectors/providers/apple-fm/native/build.sh", f'PIN="{pin}"') == []
    assert check.violations("docs/x.md", f'PIN="{pin[:-1]}0"') == ["an old commit hash"]


@pytest.mark.parametrize(
    "line",
    [
        "(ADR 0013 §6)",
        "upstream cloud-custodian/cel-python" + "#114",
        "[DESIGN.md §2](DESIGN.md#2-core-architecture)",
        "--fg: #1b1f23;",
        "&#39; stays",
    ],
    ids=["adr", "external", "anchor", "hex-colour", "entity"],
)
def test_allowed_spellings_pass_in_code(line):
    assert check.violations("src/loom/x.py", line) == []


def test_lockfile_exempt():
    assert check.violations("uv.lock", ISSUE) == []
    assert check.violations("uv.lock", BARE) == []


def test_tracked_tree_is_clean():
    done = subprocess.run([str(_CHECK), "--tree"], cwd=_ROOT, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


README = check.INDEX_FILE
GOOD = "- **Loom builds Loom** — open — #2 (open)"


def _readme(*index: str, intro: str = "The index.", before: str = "", after: str = "") -> str:
    """A README: a Milestones section (intro, then the index lines) and a Lanes section; `before` and `after` add text
    above the first and below the second."""
    return (before + "## Milestones\n\n" + intro + "\n\n" + "\n".join(index)
            + "\n\n## Lanes\n\n| Lane | Scope |\n|---|---|\n| [harness](harness.md) | `src/loom/core/` |\n" + after)


def _flagged(path: str, text: str) -> list[str]:
    """The lines of `text` the hook refuses at `path`."""
    lines = text.split("\n")
    return [lines[n - 1] for n, _ in check.scan(path, text)]


def test_the_real_index_passes_the_hook():
    """The real README, goals and all, passes the hook and is refused in any other file, so the allowance is at work."""
    text = (_ROOT / README).read_text(encoding="utf-8")
    assert sum(1 for line in text.split("\n") if check.INDEX_LINE.match(line)) == 2
    goals = [line for line in text.split("\n") if check.INDEX_LINE.match(line) and "#" in line]
    assert len(goals) == 2, "each milestone lists its goals"
    assert _flagged(README, text) == []
    assert _flagged("docs/x.md", text) == goals


LEGACY_GOAL = "1"  # goal 1 landed as `feat(#1): ...`, before a goal's one commit was titled `goal(#N): ...`


def _landed() -> set[str]:
    """The goals whose landing commit the history holds."""
    log = subprocess.run(["git", "log", "--format=%s"], cwd=_ROOT, capture_output=True, text=True).stdout.split("\n")
    return {n for header in log for n in re.findall(r"^goal\(#(\d+)\):", header)} | {n for header in log for n in re.findall(r"^feat\(#(\d+)\):", header) if n == LEGACY_GOAL}


def _index() -> str:
    return "\n".join(line for line in (_ROOT / README).read_text(encoding="utf-8").split("\n") if check.INDEX_LINE.match(line))


def _states(index: str, landed: set[str]) -> list[str]:
    """Where the index and the history disagree: a goal is `(done)` exactly when its landing commit is in the history."""
    done, still = (set(re.findall(rf"#(\d+) \({state}\)", index)) for state in ("done", "open"))
    return ([f"#{n} is listed (done) with no landing commit" for n in sorted(done - landed)] + [f"#{n} is listed (open) and landed" for n in sorted(still & landed)]
            + [f"#{n} landed and is not listed" for n in sorted(landed - done - still)])


def test_the_index_states_agree_with_history():
    landed = _landed()
    assert landed, "git log names no landed goal: it is broken here"
    assert _states(_index(), landed) == []


def test_a_flipped_index_state_is_found():
    """Each goal of the real index, flipped between open and done, or left out when done, is a disagreement."""
    landed, index = _landed(), _index() + "\n- **Next** — open — #0 (open)"  # every real goal may be done: an unlanded one keeps the open flip tried
    goals = re.findall(r"#\d+ \((?:open|done)\)", index)
    assert goals and any("(done)" in g for g in goals) and any("(open)" in g for g in goals)
    for goal in goals:
        flipped = goal.replace("(done)", "(open)") if "(done)" in goal else goal.replace("(open)", "(done)")
        assert _states(index.replace(goal, flipped), landed), f"{goal} flipped passes"
        assert "(open)" in goal or _states(index.replace(goal, ""), landed), f"{goal} left out passes"


@pytest.mark.parametrize("line", [
    GOOD,
    "- **Release, Loom for a few people** — open — #1 (open)",
    "- **Finished theme** — done — #3 (done)",
    "- **Both** — open — #3 (done), #4 (open)",
    "- **Three** — open — #3 (open), #4 (open), #5 (open)",
    "- **Nothing yet** — open — none filed yet",
], ids=["open", "release", "done", "two", "three", "none"])
def test_an_index_line_may_name_its_goals(line):
    assert _flagged(README, _readme(line)) == []
    assert _flagged("docs/x.md", _readme(line)) == ([line] if "#" in line else [])


@pytest.mark.parametrize("line", [
    "- **A** — open — #2 open",
    "- **A** — open — #2(open)",
    "- **A** — open — #2 (closed)",
    "- **A** — open — #2 (open) and a sentence",
    "- **A** — open — #2 (open),#3 (open)",
    "- **A** — open — #2 (open)  ",
    "- **A** — open — none filed yet, #2 (open)",
    "- **A** — open — see #2 (open)",
    "- **A** — open #2 (open)",
    "- **A** — maybe — #2 (open)",
    "- **Fix #3** — open — #2 (open)",
    "- **Fix #3** — open — none filed yet",
    "* **A** — open — #2 (open)",
    "- A — open — #2 (open)",
    "- **" + "x" * 61 + "** — open — #2 (open)",
], ids=["no parentheses", "no space", "closed", "sentence", "no space after comma", "trailing space", "none and a goal",
        "prefix", "no dash", "state", "number in the name", "number in a name alone", "star bullet", "no bold",
        "long name"])
def test_a_malformed_index_line_is_refused(line):
    """The allowance is the form and nothing near it: a line that is almost an index line keeps its number refused."""
    assert _flagged(README, _readme(line)) == [line]


def test_the_readme_refuses_other_numbers():
    intro = "The goal " + "#2" + " is listed."
    assert _flagged(README, _readme(GOOD, intro=intro)) == [intro]
    row = "| [x](x.md) | `a/` " + "#2" + " |"
    assert _flagged(README, _readme(GOOD, after=row + "\n")) == [row]
    title = "A title " + "#2"
    assert _flagged(README, _readme(GOOD, before=title + "\n\n")) == [title]
    assert _flagged(README, _readme(GOOD, intro=ISSUE)) == [ISSUE]


def test_an_index_line_elsewhere_is_refused():
    other = "- **Other theme** — open — #5 (open)"
    assert _flagged(README, _readme(GOOD, after="\n" + other + "\n")) == [other]  # under Lanes
    assert _flagged(README, _readme(GOOD, before=other + "\n\n")) == [other]  # above the Milestones heading
    assert _flagged(README, "## Notes\n\n" + other + "\n\n## Milestones\n\n" + GOOD + "\n") == [other]


@pytest.mark.parametrize("path", [
    "README.md", "docs/modules/harness.md", "docs/modules/api.md", "docs/protocols/module-routine.md",
    "docs/modules/sub/README.md", "docs/Modules/README.md", "CLAUDE.md",
])
def test_the_allowance_is_one_file(path):
    assert _flagged(path, _readme(GOOD)) == [GOOD]


def test_a_fenced_example_is_no_section():
    """In the README a fence is an example: its text is no pointer, and a heading inside it opens or ends no section."""
    example = "```\n- **A** — open — #2 (open)\n## Lanes\nsee #7\n```"
    text = _readme(example, GOOD, intro="An example:")
    assert _flagged(README, text) == []  # the fenced `## Lanes` did not end the section the real index line sits in
    other = "- **C** — open — #5 (open)"
    assert _flagged(README, "## Lanes\n\n```\n## Milestones\n```\n\n" + other + "\n") == [other]


def test_the_index_hides_no_other_refusal():
    """Only a bare number is allowed on an index line: an old commit hash still is one, and the other forms are refused."""
    line = "- **Fixed in 09f414a** — open — none filed yet"
    assert check.scan(README, _readme(line)) == [(5, ["an old commit hash"])]
    assert check.violations(README, OWNER)
    assert _flagged(README, _readme(GOOD, intro="Upstream cloud-custodian/cel-python" + "#114 is external.")) == []


@pytest.mark.parametrize("name, what", [
    (OLD_HOME, "the name of an earlier home of this repo"), (URL, "a URL into this repo's tracker"),
], ids=["earlier-home", "url"])
def test_an_index_keeps_the_forbidden_forms(name, what):
    """The allowance is for the bare number alone: a milestone name that spells an earlier home of this repo, or a URL
    into its tracker, is refused on a real index line under the Milestones heading, with or without a goal."""
    for goals in ("#2 (open)", "none filed yet"):
        line = f"- **{name}** — open — {goals}"
        assert check.INDEX_LINE.match(line)
        assert check.scan(README, _readme(line)) == [(5, [what])]


@pytest.mark.parametrize("heading", [
    "## Milestones-old", "## Milestones ", "## Milestones\t", "## Milestones and more", "## milestones", "##  Milestones",
    "### Milestones", "# Milestones",
], ids=["suffix", "space", "tab", "words", "case", "two spaces", "h3", "h1"])
def test_only_the_exact_heading_opens(heading):
    """The Milestones heading is matched whole, as the goal-docs test finds it: a near miss opens no section, and a near
    miss at the second level (`## ` and more) ends the one that is open."""
    assert _flagged(README, heading + "\n\n" + GOOD + "\n") == [GOOD]
    if heading.startswith("## "):
        other = "- **Other** — open — #5 (open)"
        assert _flagged(README, "## Milestones\n\n" + GOOD + "\n\n" + heading + "\n\n" + other + "\n") == [other]


def test_the_allowance_reads_the_one_form(monkeypatch):
    """`scan` reads `INDEX_LINE` by name, so a second copy of the form cannot hide in it: patch the one, the allowance moves."""
    other = "- goal #4"
    assert _flagged(README, _readme(GOOD, other)) == [other]
    monkeypatch.setattr(check, "INDEX_LINE", re.compile(r"^- goal #\d+$"))
    assert _flagged(README, _readme(GOOD, other)) == [GOOD]


@pytest.fixture(scope="module")
def _template(tmp_path_factory):
    """One empty repo, built once per module; tests get copies."""
    root = tmp_path_factory.mktemp("citations-template")
    for cmd in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "T"]):
        subprocess.run(["git", *cmd], cwd=root, check=True)
    # The content-kinds check reads the index's own manifest; test_hooks.py owns it.
    (root / "kinds.toml").write_text(_MANIFEST)
    for cmd in (["add", "kinds.toml"], ["commit", "-q", "-m", "init"]):
        subprocess.run(["git", *cmd], cwd=root, check=True)
    return root / ".git"


@pytest.fixture
def repo(tmp_path, _template):
    copy_tree(_template, tmp_path / ".git")
    return tmp_path


def _stage(repo: Path, name: str, text: str) -> None:
    target = repo / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    subprocess.run(["git", "add", name], cwd=repo, check=True)


def _hook(repo: Path):
    env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
    return subprocess.run([str(_PRE_COMMIT)], cwd=repo, capture_output=True, text=True, env=env)


def test_pre_commit_refuses_a_staged_pointer(repo):
    _stage(repo, "src/loom/x.py", "x = 1\n" + BARE + "\n")
    result = _hook(repo)
    assert result.returncode == 1
    assert "src/loom/x.py:2" in result.stderr and "citation format" in result.stderr


@pytest.mark.parametrize("key", ["diff.noprefix", "diff.mnemonicPrefix"])
def test_staged_check_ignores_prefix_config(repo, key):
    subprocess.run(["git", "config", key, "true"], cwd=repo, check=True)
    _stage(repo, "src/loom/x.py", "x = 1\n" + BARE + "\n")
    assert _hook(repo).returncode == 1


def test_pre_commit_passes_a_clean_stage(repo):
    _stage(repo, "src/loom/x.py", "x = 1  # (ADR 0013 §6)\n")
    assert _hook(repo).returncode == 0


def test_pre_commit_checks_only_added_lines(repo):
    legacy = "a = 1\n" + ISSUE + "\n"
    _stage(repo, "docs/protocols/x.md", legacy)
    subprocess.run(["git", "commit", "-q", "--no-verify", "-m", "legacy"], cwd=repo, check=True)
    _stage(repo, "docs/protocols/x.md", legacy + "b = 2\n")
    assert _hook(repo).returncode == 0
    _stage(repo, "docs/protocols/x.md", legacy.replace("a = 1", "a = 3") + "b = 2\n")
    assert _hook(repo).returncode == 0
    _stage(repo, "docs/protocols/x.md", "a = 1\n" + ISSUE + " again\n")
    result = _hook(repo)
    assert result.returncode == 1 and "docs/protocols/x.md:2" in result.stderr


@pytest.mark.parametrize(
    ("first", "refused_at"),
    [
        ("++ a line that reads like a header", "docs/protocols/x.md:2"),
        ("++ b/docs/other.md", "docs/protocols/x.md:2"),
    ],
    ids=["header-like", "names-another-file"],
)
def test_added_plus_plus_line_is_content(repo, first, refused_at):
    # An added line `++ x` shows in the diff as `+++ x`, which is a file header
    # only between hunks: it must neither end the file's check nor rename it.
    _stage(repo, "docs/protocols/x.md", first + "\n" + ISSUE + "\n")
    result = _hook(repo)
    assert result.returncode == 1
    assert refused_at in result.stderr and "docs/other.md" not in result.stderr


def test_removed_dash_dash_line_is_content(repo):
    _stage(repo, "docs/protocols/x.md", "-- old\nkeep\n")
    subprocess.run(["git", "commit", "-q", "--no-verify", "-m", "legacy"], cwd=repo, check=True)
    _stage(repo, "docs/protocols/x.md", ISSUE + "\nkeep\n")
    result = _hook(repo)
    assert result.returncode == 1 and "docs/protocols/x.md:1" in result.stderr


def test_a_staged_line_is_read_in_its_file(repo):
    """An added line inside a fence, or a Python string, is judged by the file it sits in, not alone."""
    _stage(repo, "docs/protocols/x.md", "```\nold\n```\nprose\n")
    subprocess.run(["git", "commit", "-q", "--no-verify", "-m", "legacy"], cwd=repo, check=True)
    _stage(repo, "docs/protocols/x.md", "```\nsee #12\n```\nprose\n")  # the fence is not in the diff
    assert _hook(repo).returncode == 0
    _stage(repo, "docs/protocols/x.md", "```\nold\n```\nsee #12\n")
    result = _hook(repo)
    assert result.returncode == 1 and "docs/protocols/x.md:4: a bare `#N`" in result.stderr
    _stage(repo, "docs/protocols/x.md", "```\nold\n```\nprose\n")
    _stage(repo, "tests/test_y.py", 'x = "see #12"\n')
    assert _hook(repo).returncode == 0


def test_a_staged_old_hash_is_refused(repo):
    _stage(repo, "docs/protocols/x.md", "since 09f414a\n")
    result = _hook(repo)
    assert result.returncode == 1 and "docs/protocols/x.md:1: an old commit hash" in result.stderr


def test_a_staged_index_is_read_in_its_file(repo):
    """A staged index line is judged in the staged README, so one added line under the Milestones heading passes; the
    same line in another file, and a number added under Lanes, are refused. (The citation check alone: the kinds check
    of pre-commit would want a kind for the path.)"""
    def staged():
        return subprocess.run([str(_CHECK), "--staged"], cwd=repo, capture_output=True, text=True)

    _stage(repo, README, _readme(GOOD))
    assert staged().returncode == 0
    subprocess.run(["git", "commit", "-q", "--no-verify", "-m", "legacy"], cwd=repo, check=True)
    _stage(repo, README, _readme(GOOD, "- **Release** — open — #1 (open)"))
    assert staged().returncode == 0
    _stage(repo, README, _readme(GOOD, after="| x | " + "#7" + " |\n"))
    result = staged()
    assert result.returncode == 1 and "docs/modules/README.md:12: a bare `#N`" in result.stderr
    _stage(repo, README, _readme(GOOD))
    _stage(repo, "docs/modules/other.md", _readme(GOOD))
    result = staged()
    assert result.returncode == 1 and "docs/modules/other.md:5: a bare `#N`" in result.stderr

"""Regression coverage for the tracked git hooks (`.githooks/`).

A hook that regresses silently (a refactor that flips an exit code, or loosens
a regex) is worse than no hook, because it *looks* enforced. Both hooks run as
real subprocesses under their own shebang, exactly as git invokes them, never
imported: `commit-msg` targets the system `python3` on PATH, not this
project's venv (see its own docstring), so a Python-version incompatibility
shows up here too. Each test runs them in its own copy of one template repo,
which commits a small manifest of its own (what the content-kinds check reads
is the index's `kinds.toml`; the real one is pinned by tests/test_kinds.py).
"""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path

import pytest

from .support import copy_tree

pytestmark = pytest.mark.tooling

_REPO_ROOT = Path(__file__).resolve().parent.parent
_PRE_COMMIT = _REPO_ROOT / ".githooks" / "pre-commit"
_COMMIT_MSG = _REPO_ROOT / ".githooks" / "commit-msg"
_SCISSORS = "# ------------------------ >8 ------------------------"


_MANIFEST = """\
[tree]
allow = [".venv"]
[memory]
index = "MEMORY.md"
index_max_lines = 30
index_max_line_chars = 150
file_max_words = 300
frontmatter = ["name"]

[kind.manifest]
globs = ["kinds.toml"]
unit = "lines"
per_file = 200

[kind.docs]
globs = ["README.md", "docs/protocols/*.md"]
per_file = 50

[kind.code]
globs = ["**/*.py"]
docstring_lines = 15

[kind.adr]
globs = ["docs/decisions/[0-9][0-9][0-9][0-9]-*.md"]
per_file = 600
total = 650

[kind.adr-guide]
globs = ["docs/decisions/README.md"]
per_file = 3000
"""


@pytest.fixture(scope="module")
def _template(tmp_path_factory):
    """One repo on `main` that committed its manifest, built once per module; tests get copies."""
    root = tmp_path_factory.mktemp("hooks-template")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
    (root / "kinds.toml").write_text(_MANIFEST)
    subprocess.run(["git", "add", "kinds.toml"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=root, check=True)
    return root / ".git"


@pytest.fixture
def scratch_repo(tmp_path, _template):
    """A throwaway git repo, isolated from the real one under test."""
    copy_tree(_template, tmp_path / ".git")
    return tmp_path


def _run_pre_commit(cwd, *, session=False):
    # CLAUDECODE is set only for the in-session guard's own tests: this test
    # process inherits CLAUDECODE=1 from its Claude Code session, and every
    # template repo is on main, so the guard would otherwise confound the rest.
    env = os.environ.copy()
    env.pop("CLAUDECODE", None)
    if session:
        env["CLAUDECODE"] = "1"
    return subprocess.run(
        [str(_PRE_COMMIT)], cwd=cwd, capture_output=True, text=True, env=env
    )


def _stage(repo, name, content):
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    subprocess.run(["git", "add", name], cwd=repo, check=True)


def _docstring(lines):
    return '"""' + "\n".join(f"Line {i}." for i in range(1, lines + 1)) + '\n"""\n'


def _words(count, per_line=10):
    """Exactly `count` whitespace-separated words, `per_line` to a line."""
    tokens = [f"w{i}" for i in range(count)]
    rows = [" ".join(tokens[i : i + per_line]) for i in range(0, count, per_line)]
    return "\n".join(rows) + "\n"


_ADR = "docs/decisions/0099-example.md"
_CONTRACT = "src/loom/contracts/bundle.py"

# --- pre-commit: what one staged file may be ----------------------------------

# (id, path staged, its content, exit code, what stderr names)
_STAGED = [
    # a path no kind holds is refused, which is all that keeps per-run and personal
    # material (a brief, a note) out of a commit
    ("briefs_path", "docs/briefs/some-run/journal.md", "notes\n", 1,
     ["docs/briefs/some-run/journal.md", "matches no kind"]),
    ("notes_path", ".notes/DIRECTION.md", "direction\n", 1, [".notes/DIRECTION.md", "matches no kind"]),
    ("plain_file", "README.md", "hello\n", 0, []),
    ("protocols", "docs/protocols/module-routine.md", "protocol\n", 0, []),
    # a kind's per-file budget (this manifest counts words)
    ("over_budget", "README.md", _words(51), 1, ["README.md", "51 words, over the 50-word budget"]),
    # a module docstring is at most 15 lines; no docstring, or no parse, passes
    ("docstring_16", "mod.py", _docstring(16), 1, ["mod.py", "16"]),
    ("docstring_15", "mod.py", _docstring(15), 0, []),
    ("no_docstring", "mod.py", "x = 1\n", 0, []),
    ("unparseable", "mod.py", "def broken(:\n    pass\n", 0, []),
    # an ADR is at most 600 words, however its lines fall; the README is exempt
    ("adr_601", _ADR, _words(601), 1, [_ADR, "601 words, over the 600-word budget"]),
    ("adr_600", _ADR, _words(600), 0, []),
    ("adr_readme", "docs/decisions/README.md", _words(2000), 0, []),
    ("adr_short_lines", _ADR, _words(300, per_line=1), 0, []),  # past the old 120-line cap
    ("adr_long_lines", _ADR, _words(601, per_line=201), 1, ["601 words"]),  # what a line cap let by
]


@pytest.mark.parametrize(
    ("path", "content", "code", "needles"), [c[1:] for c in _STAGED], ids=[c[0] for c in _STAGED]
)
def test_pre_commit_staged(scratch_repo, path, content, code, needles):
    _stage(scratch_repo, path, content)

    result = _run_pre_commit(scratch_repo)

    assert result.returncode == code, result.stderr
    for needle in needles:
        assert needle in result.stderr


def test_pre_commit_staged_not_worktree(scratch_repo):
    """Working-tree-only edits must neither trip nor dodge this: the hook
    reads the staged blob (`git show :<path>`), never the file on disk."""
    _stage(scratch_repo, "mod.py", _docstring(15))
    (scratch_repo / "mod.py").write_text(_docstring(24))  # over budget, not re-staged

    result = _run_pre_commit(scratch_repo)

    assert result.returncode == 0, result.stderr


def test_pre_commit_mixed_stage_unstaged(scratch_repo):
    """Guards the exact remediation path the hook's own message names."""
    _stage(scratch_repo, "README.md", "hello\n")
    _stage(scratch_repo, "docs/briefs/journal.md", "notes\n")
    # `git restore --staged` needs a resolvable HEAD; this repo has no commits
    # yet, so unstage via the index directly instead.
    subprocess.run(
        ["git", "rm", "--cached", "-q", "docs/briefs/journal.md"],
        cwd=scratch_repo,
        check=True,
    )

    result = _run_pre_commit(scratch_repo)

    assert result.returncode == 0


def test_adr_cap_reads_the_staged_blob(scratch_repo):
    """An unstaged edit can neither trip nor dodge the cap."""
    _stage(scratch_repo, _ADR, _words(600))
    (scratch_repo / _ADR).write_text(_words(700))
    assert _run_pre_commit(scratch_repo).returncode == 0

    _stage(scratch_repo, _ADR, _words(601))
    (scratch_repo / _ADR).write_text(_words(10))
    assert _run_pre_commit(scratch_repo).returncode == 1


# --- pre-commit: the content-kinds check -------------------------------------------


def test_pre_commit_refuses_a_total(scratch_repo):
    """Each ADR is within its per-file budget; together they pass the kind's total."""
    _stage(scratch_repo, "docs/decisions/0098-first.md", _words(400))
    _stage(scratch_repo, _ADR, _words(300))

    result = _run_pre_commit(scratch_repo)

    assert result.returncode == 1
    assert "kind 'adr': 700 words in 2 files, over the 650-word total budget" in result.stderr


def test_pre_commit_budget_grows_by_manifest(scratch_repo):
    """The same commit that edits the manifest may grow a budget; no other may."""
    _stage(scratch_repo, "docs/decisions/0098-first.md", _words(400))
    _stage(scratch_repo, _ADR, _words(300))
    assert _run_pre_commit(scratch_repo).returncode == 1

    _stage(scratch_repo, "kinds.toml", _MANIFEST.replace("total = 650", "total = 700"))

    assert _run_pre_commit(scratch_repo).returncode == 0


def test_pre_commit_needs_the_manifest(scratch_repo):
    subprocess.run(["git", "rm", "--cached", "-q", "kinds.toml"], cwd=scratch_repo, check=True)
    _stage(scratch_repo, "README.md", "hello\n")

    result = _run_pre_commit(scratch_repo)

    assert result.returncode == 1
    assert "kinds.toml: not in the index" in result.stderr


def test_pre_commit_needs_uv(scratch_repo):
    _stage(scratch_repo, "README.md", "hello\n")
    env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
    env["PATH"] = "/usr/bin:/bin"

    result = subprocess.run(
        [str(_PRE_COMMIT)], cwd=scratch_repo, capture_output=True, text=True, env=env
    )

    assert result.returncode == 1
    assert "uv is not on PATH" in result.stderr


_GENERATED = _MANIFEST + """
[kind.gen]
globs = ["gen.txt"]
regenerate = ["python3", "gen.py"]
"""


@pytest.mark.parametrize(("content", "code"), [("hello\n", 0), ("stale\n", 1)], ids=["current", "stale"])
def test_pre_commit_regenerates(scratch_repo, content, code):
    """A generated file is compared with what its generator prints now."""
    _stage(scratch_repo, "kinds.toml", _GENERATED)
    _stage(scratch_repo, "gen.py", "print('hello')\n")
    _stage(scratch_repo, "gen.txt", content)

    result = _run_pre_commit(scratch_repo)

    assert result.returncode == code, result.stderr
    if code:
        assert "gen.txt: differs from `python3 gen.py`" in result.stderr


# --- pre-commit: no in-session commit on main ----------------------------------
# A backstop below the permission layer. Keys on CLAUDECODE, never on identity:
# the maintainer's own `!`-typed commands are indistinguishable from an agent's
# Bash calls at the env level, so both are caught the same way.


@pytest.mark.parametrize(
    ("branch", "session", "code"),
    [
        ("main", True, 1),
        # if the branch check were dropped (always refusing in a session), this refuses
        ("some-feature-branch", True, 0),
        # if the guard keyed on the branch alone, this refuses the maintainer's own
        # out-of-session commits on main
        ("main", False, 0),
    ],
    ids=["session_main", "session_branch", "main_no_session"],
)
def test_pre_commit_session_on_main(scratch_repo, branch, session, code):
    subprocess.run(
        ["git", "symbolic-ref", "HEAD", f"refs/heads/{branch}"], cwd=scratch_repo, check=True
    )
    _stage(scratch_repo, "README.md", "more\n")

    result = _run_pre_commit(scratch_repo, session=session)

    assert result.returncode == code, result.stderr
    if code:
        assert "main" in result.stderr


# --- pre-commit: a schema change is not gated per commit ---------------------------


def test_pre_commit_contracts_need_no_marker(scratch_repo):
    """Staging src/loom/contracts/ is not refused for want of an approval file: the maintainer approves a schema
    change entry by entry in the goal's spec, and pr-land.sh holds the PR for their merge (module-routine.md)."""
    _stage(scratch_repo, _CONTRACT, "x = 1\n")
    assert not list((scratch_repo / ".git").glob("schema-gate*"))

    first = _run_pre_commit(scratch_repo)
    _stage(scratch_repo, _CONTRACT, "x = 2\n")
    second = _run_pre_commit(scratch_repo)

    assert (first.returncode, second.returncode) == (0, 0), first.stderr + second.stderr
    assert "refusing" not in first.stderr + second.stderr


# --- commit-msg: message shape ----------------------------------------------


def _check(cwd, body, **extra_env):
    """Run commit-msg from inside `cwd`, as git runs it from the work tree: the
    `ADR:` rule reads what that directory's index stages (`scratch_repo`; a bare
    `tmp_path` is no repo at all, and the ceiling stops git finding the real one
    above it). `extra_env` is what git adds: GIT_EDITOR=: when no editor runs."""
    msg_file = cwd / "MSG"
    msg_file.write_text(body, encoding="utf-8")
    # A git hook running the suite exports GIT_DIR and friends; the suite's own
    # GIT_CONFIG_* isolation (conftest) stays.
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("GIT_") or k.startswith("GIT_CONFIG")}
    env["GIT_CEILING_DIRECTORIES"] = str(cwd.parent)
    env.update(extra_env)
    return subprocess.run(
        [str(_COMMIT_MSG), str(msg_file)], capture_output=True, text=True, cwd=cwd, env=env
    )


# A Risk line says what a wrong change breaks and what covers it; a bare grade is refused (see
# test_commit_msg_refuses_a_bare_grade). The count-sensitive tests below read its length from here.
_RISK = "Risk: a bad message passes; the cases here cover it."
_RISK_WORDS = len(_RISK.split())
_GOOD_BODY = (
    "fix(#42): tighten a check\n"
    "\n"
    "Why: reasons that matter beyond the diff.\n"
    + _RISK + "\n"
)
_HEADER = "type(#N): title"


def _words_body(n):
    """A message whose body is n words: Why: (two words), one filler line, then the Risk line."""
    return "feat(#7): add a thing\n\nWhy: reasons.\n" + "word " * (n - 2 - _RISK_WORDS) + "\n" + _RISK + "\n"


# (id, message, what stderr says: a warning for an accepted one)
_ACCEPTED = [
    ("well_formed", _GOOD_BODY, None),
    ("whitespace_separator", "fix(#42): tighten a check\n  \nWhy: reasons.\n" + _RISK + "\n", None),
    # the cap counts words, not lines: exactly 120 in one line, and 120 over 118 short lines
    ("body_at_budget", _words_body(120), None),
    ("body_of_short_lines", "feat(#7): add a thing\n\nWhy: reasons.\n"
     + "".join(f"L{i}.\n" for i in range(1, 119 - _RISK_WORDS)) + _RISK + "\n", None),
    ("chunk_warns", "fix(#1): tighten a check\n\nWhy: found while working the chunk boundary.\n"
     + _RISK + "\n", "chunk"),
    # 'session' is ordinary domain vocabulary (a `session_id` field): never refused
    ("session_word", "fix(#1): handle malformed session record\n\n"
     "Why: a non-dict payload crashed the parser.\n" + _RISK + "\n", None),
    ("valid_header", "feat(#12): fix the gate\n\nWhy: reasons.\n" + _RISK + "\n", None),
    # narrative lives on the tracker: Watch:/Tests: still pass, with a warning
    ("watch_tests_warn", "fix(#123): tighten a check\n\nWhy: reasons.\n" + _RISK + "\n"
     "Watch: nothing in particular.\nTests: suite green.\n", "now lives on the issue tracker"),
    ("merge_commit", "Merge branch 'main' into consolidation-mechanisms\n", None),
]


@pytest.mark.parametrize(
    ("body", "warning"), [c[1:] for c in _ACCEPTED], ids=[c[0] for c in _ACCEPTED]
)
def test_commit_msg_accepts(scratch_repo, body, warning):
    result = _check(scratch_repo, body)

    assert result.returncode == 0, result.stderr
    if warning:
        assert warning in result.stderr


# (id, message, what stderr names)
_REFUSED = [
    # with no blank line, git folds Why/Risk into the subject
    ("no_blank_line", "fix(#42): tighten a check\nWhy: reasons.\n" + _RISK + "\n",
     ["line 2 must be blank"]),
    ("missing_why_risk", "fix(#1): tighten a check\n\nJust did a thing, no fields.\n",
     ["Why:", "Risk:"]),
    ("coauthor", "fix(#1): tighten a check\n\nWhy: reasons.\n" + _RISK + "\n\n"
     "Co-Authored-By: Claude Fable 5 <noreply@anthropic.com>\n", ["Co-Authored-By"]),
    ("ephemeral_ref", "fix(#1): tighten a check\n\n"
     "Why: found per run 4's brief that the check was too loose.\n" + _RISK + "\n",
     ["'brief'", "'run'"]),
    # the parenthesized slot is the issue number, not a scope
    ("scope_header", "feat(config): add a validator\n\nWhy: reasons.\n" + _RISK + "\n", [_HEADER]),
    ("no_issue_header", "fix: tighten a check\n\nWhy: reasons.\n" + _RISK + "\n", [_HEADER]),
    ("uppercase_type", "Fix(#1): tighten a check\n\nWhy: reasons.\n" + _RISK + "\n", [_HEADER]),
]


@pytest.mark.parametrize(
    ("body", "needles"), [c[1:] for c in _REFUSED], ids=[c[0] for c in _REFUSED]
)
def test_commit_msg_refuses(scratch_repo, body, needles):
    result = _check(scratch_repo, body)

    assert result.returncode == 1
    for needle in needles:
        assert needle in result.stderr


@pytest.mark.parametrize("risk", ["Risk: low.", "Risk: Medium", "Risk: high - the doors", "Risk:low", "Risk: LOW, tests cover it",
                                  "Risk: low-impact", "Risk:   medium: the guard"],
                         ids=["low", "medium", "high", "no space", "upper case", "hyphen", "spaces"])
def test_commit_msg_refuses_a_bare_grade(scratch_repo, risk):
    """A Risk line says what a wrong change breaks and what covers it; one that opens with a grade says
    neither, whatever follows."""
    result = _check(scratch_repo, f"fix(#1): tighten a check\n\nWhy: reasons.\n{risk}\n")
    assert result.returncode == 1
    assert "the `Risk:` line opens with" in result.stderr and "not a grade" in result.stderr


@pytest.mark.parametrize("risk", ["Risk: a low-traffic path breaks; the cases here cover it.", "Risk: lower bounds slip.",
                                  "Risk: highlights the wrong line; a test covers it.", "Risk: mediums are untyped.",
                                  "Risk: the doors read a wrong count; tests cover it."],
                         ids=["grade not first", "lower", "highlights", "mediums", "plain"])
def test_a_risk_that_says_what_breaks(scratch_repo, risk):
    """Only a grade as the first word is refused: a word that merely starts with one, or a grade inside
    a sentence, is a Risk line."""
    result = _check(scratch_repo, f"fix(#1): tighten a check\n\nWhy: reasons.\n{risk}\n")
    assert result.returncode == 0, result.stderr


def test_commit_msg_rejects_long_body(scratch_repo):
    # 121 words: one over the cap, however few lines they take (120 is accepted above).
    result = _check(scratch_repo, _words_body(121))
    assert result.returncode == 1
    assert "body is 121 words, over the 120-word cap" in result.stderr
    # There are no comments: overflow goes in the goal issue's body, not a comment or a split.
    assert "goal issue's body" in result.stderr
    assert "comment" not in result.stderr and "split" not in result.stderr


# What git tells the hook when -F or -m wrote the message: no editor ran, so no template exists
# and git keeps every line, `#` lines included.
_NO_EDITOR = {"GIT_EDITOR": ":"}


@pytest.mark.parametrize("env", [_NO_EDITOR, {}], ids=["git -F", "by hand"])
@pytest.mark.parametrize(("pad", "ok"), [(117 - _RISK_WORDS, True), (118 - _RISK_WORDS, False)], ids=["120", "121"])
def test_commit_msg_counts_hash_lines(scratch_repo, env, pad, ok):
    """Words on a `#` line count (`git commit -F` keeps the line): 120 pass, 121 do not."""
    body = "feat(#7): add a thing\n\nWhy: reasons.\n" + _RISK + "\n# " + "w " * pad + "\n"
    result = _check(scratch_repo, body, **env)
    assert (result.returncode == 0) is ok, result.stderr
    assert ok or "body is 121 words, over the 120-word cap" in result.stderr


_EDITOR_TEMPLATE = (
    "\n# Please enter the commit message for your changes. Lines starting\n"
    "# with '#' will be ignored, and an empty message aborts the commit.\n#\n"
    "# On branch main\n# Changes to be committed:\n"
    + "".join(f"#\tmodified:   dir/file{i}.py\n" for i in range(60))
)


def test_commit_msg_drops_editor_template(scratch_repo):
    """git strips the template an editor session writes (over 180 words here), so it is not counted;
    the same text in a message no editor wrote is the author's, and counts."""
    assert _check(scratch_repo, _GOOD_BODY + _EDITOR_TEMPLATE).returncode == 0
    refused = _check(scratch_repo, _GOOD_BODY + _EDITOR_TEMPLATE, **_NO_EDITOR)
    assert refused.returncode == 1 and "over the 120-word cap" in refused.stderr


def test_commit_msg_words_are_ascii_tokens(scratch_repo):
    """Unicode spaces split nothing: 300 words joined by EM SPACEs are one, as `LC_ALL=C wc -w` counts."""
    body = "feat(#7): add a thing\n\nWhy: " + " ".join(["w"] * 300) + "\n" + _RISK + "\n"
    assert _check(scratch_repo, body).returncode == 0


# The six separators `str.splitlines` breaks lines at that `LC_ALL=C wc -w` does not: part of a word.
_NOT_SPACES = ["\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"]


@pytest.mark.parametrize("sep", _NOT_SPACES, ids=[f"U+{ord(s):04X}" for s in _NOT_SPACES])
def test_commit_msg_separators_split_no_word(scratch_repo, sep):
    """300 tokens joined by a character `wc -w` reads as part of a word are one word, as the doors count it."""
    body = "feat(#7): add a thing\n\nWhy: " + sep.join(["w"] * 300) + "\n" + _RISK + "\n"
    result = _check(scratch_repo, body)
    assert result.returncode == 0, result.stderr


def test_commit_msg_scissors_without_editor(scratch_repo):
    """Under `git commit -F` git keeps a scissors line and all after it, so those words count; an editor
    session's scissors section (`commit -v`) is stripped by git and is not counted."""
    body = _GOOD_BODY + _SCISSORS + "\n" + "w " * 200 + "\n"
    refused = _check(scratch_repo, body, **_NO_EDITOR)
    assert refused.returncode == 1 and "over the 120-word cap" in refused.stderr
    assert _check(scratch_repo, body).returncode == 0


def _commit(repo, hooks, *args, **extra_env):
    """A real `git commit --allow-empty` in `repo` with only the commit-msg hook wired (through
    core.hooksPath), as git runs it: the same environment `_check` strips of a hook's GIT_ variables.
    `extra_env` is what the caller sets, such as GIT_EDITOR."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k.startswith("GIT_CONFIG")}
    env.update(extra_env)
    return subprocess.run(["git", "-c", f"core.hooksPath={hooks}", "commit", "-q", "--allow-empty", *args],
                          cwd=repo, capture_output=True, text=True, env=env)


def _subjects(repo):
    return subprocess.run(["git", "log", "--format=%s"], cwd=repo, capture_output=True, text=True).stdout.split("\n")


def test_a_real_commit_runs_the_hook(scratch_repo, tmp_path):
    """End to end: git itself runs the hook on `-F` and `-m` (no editor), and a refusal makes no commit."""
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "commit-msg").symlink_to(_COMMIT_MSG)
    good = scratch_repo / "GOOD"
    good.write_text(_GOOD_BODY)
    assert _commit(scratch_repo, hooks, "-F", str(good)).returncode == 0
    assert "fix(#42): tighten a check" in _subjects(scratch_repo)
    bad = _commit(scratch_repo, hooks, "-m", "no header here")
    assert bad.returncode == 1 and "refusing this commit message" in bad.stderr
    assert "no header here" not in _subjects(scratch_repo)
    sneaky = scratch_repo / "SNEAKY"
    sneaky.write_text(_GOOD_BODY + _SCISSORS + "\n" + "w " * 200 + "\n")
    refused = _commit(scratch_repo, hooks, "-F", str(sneaky))
    assert refused.returncode == 1 and "over the 120-word cap" in refused.stderr
    assert _subjects(scratch_repo).count("fix(#42): tighten a check") == 1


def _editor(tmp_path, typed):
    """An editor that puts `typed` above whatever git wrote in the message file (its template and, under
    `commit -v`, its scissors section), as a person typing a message does."""
    typed_file = tmp_path / "typed"
    typed_file.write_text(typed)
    script = tmp_path / "editor.sh"
    script.write_text(f'#!/bin/sh\ncat {shlex.quote(str(typed_file))} "$1" > "$1.new" && mv "$1.new" "$1"\n')
    script.chmod(0o755)
    return {"GIT_EDITOR": str(script)}


@pytest.fixture
def hooked(scratch_repo, tmp_path):
    """The scratch repo with only the commit-msg hook wired, and a hooks folder git is pointed at."""
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "commit-msg").symlink_to(_COMMIT_MSG)
    return scratch_repo, hooks


def test_an_editor_session_runs_the_hook(hooked, tmp_path):
    """End to end through an editor: git strips its template and, under `commit -v`, its scissors section
    (a staged diff of over 120 words) before the commit, and the hook agrees; the message that stays is
    the typed one."""
    repo, hooks = hooked
    _stage(repo, "notes.txt", "diff words " * 100)
    done = _commit(repo, hooks, "-v", **_editor(tmp_path, _GOOD_BODY))
    assert done.returncode == 0, done.stderr
    assert "fix(#42): tighten a check" in _subjects(repo)


def test_a_longer_line_is_no_scissors(hooked, tmp_path):
    """git cuts only at a line that is the scissors and nothing else; the same text inside a longer line is
    kept by git, so the hook counts what follows it. A short tail is kept by git (the commit holds it), a
    long one is over the cap and refused with no commit made."""
    repo, hooks = hooked
    short = _GOOD_BODY.rstrip("\n") + " " + _SCISSORS + " tail words\n"
    assert _commit(repo, hooks, **_editor(tmp_path, short)).returncode == 0
    assert "tail words" in subprocess.run(["git", "log", "-1", "--format=%b"], cwd=repo,
                                          capture_output=True, text=True).stdout
    long = _GOOD_BODY.replace("fix(#42)", "fix(#43)").rstrip("\n") + " " + _SCISSORS + " " + "w " * 200 + "\n"
    refused = _commit(repo, hooks, **_editor(tmp_path, long))
    assert refused.returncode == 1 and "over the 120-word cap" in refused.stderr
    assert "fix(#43): tighten a check" not in _subjects(repo)


def test_only_a_whole_line_cuts(scratch_repo):
    """The hook's own reading of an editor session's message: a scissors line alone cuts, the same text
    followed by anything or after other text does not."""
    tail = "w " * 200
    assert _check(scratch_repo, _GOOD_BODY + _SCISSORS + "\n" + tail + "\n").returncode == 0
    for line in (_SCISSORS + " x", "x " + _SCISSORS, " " + _SCISSORS):
        refused = _check(scratch_repo, _GOOD_BODY + line + "\n" + tail + "\n")
        assert refused.returncode == 1 and "over the 120-word cap" in refused.stderr, line


# --- commit-msg: the `ADR:` line ---------------------------------------------


def _with_adr_line(*lines):
    return _GOOD_BODY + "".join(line + "\n" for line in lines)


def _stage_adrs(repo, *names):
    for name in names:
        _stage(repo, f"docs/decisions/{name}", "# ADR\n")


def test_adr_staged_without_line_refused(scratch_repo):
    _stage_adrs(scratch_repo, "0003-cel.md")

    result = _check(scratch_repo, _GOOD_BODY)

    assert result.returncode == 1
    assert "docs/decisions/0003-cel.md" in result.stderr
    assert "no `ADR:` line" in result.stderr


def test_adr_ruling_line_accepted(scratch_repo):
    _stage_adrs(scratch_repo, "0003-cel.md")

    result = _check(scratch_repo, _with_adr_line("ADR: 0003 §7 maintainer ruling"))

    assert result.returncode == 0, result.stderr


def test_adr_sweep_line_names_every_adr(scratch_repo):
    """A many-ADR change states one reason on one line, README included."""
    _stage_adrs(scratch_repo, "0001-a.md", "0005-b.md", "0013-c.md", "README.md")
    line = "ADR: 0001 §*, 0005 §*, 0013 §* maintainer ruling"

    result = _check(scratch_repo, _with_adr_line(line))

    assert result.returncode == 0, result.stderr


def test_adr_line_must_name_each_staged(scratch_repo):
    _stage_adrs(scratch_repo, "0003-cel.md", "0005-store.md")

    result = _check(scratch_repo, _with_adr_line("ADR: 0003 §4 maintainer ruling"))

    assert result.returncode == 1
    assert "stages ADR 0005 but no `ADR:` line names it" in result.stderr


def test_adr_reasons_may_differ_by_line(scratch_repo):
    _stage_adrs(scratch_repo, "0003-cel.md", "0005-store.md", "0012-hosts.md")
    lines = (
        "ADR: 0003 §4 contradiction src/loom/safety/gate.py:86",
        "ADR: 0005 §verify incident",
        "ADR: 0012 §2 maintainer ruling",
    )

    result = _check(scratch_repo, _with_adr_line(*lines))

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "line",
    [
        "ADR: 0003 maintainer ruling",  # no section
        "ADR: 0003 §0 maintainer ruling",  # rules count from 1
        "ADR: 003 §4 maintainer ruling",  # four digits
        "ADR: 0003 §4",  # no reason
        "ADR: 0003 §4 because I said so",  # not a closed reason
        "ADR: 0003 §4 contradiction src/loom/safety/gate.py",  # no line number
        "ADR: 0003 §4 maintainer ruling, 2026-10-04",  # trailing narrative
        "ADR: 0003 §4,0005 §2 maintainer ruling",  # targets split by ", "
    ],
)
def test_adr_malformed_line_refused(scratch_repo, line):
    """Checked whether or not an ADR is staged: a malformed claim is never kept."""
    result = _check(scratch_repo, _with_adr_line(line))

    assert result.returncode == 1
    assert "is malformed" in result.stderr


def test_adr_git_failure_refused(tmp_path):
    """Outside a work tree git cannot list the staged paths, so the `ADR:` rule
    cannot know whether an ADR is staged: the hook refuses, never passes."""
    result = _check(tmp_path, _GOOD_BODY)

    assert result.returncode == 1
    assert "cannot list the paths this commit stages" in result.stderr
    assert "usage:" not in result.stderr  # git's reason, not its whole usage text


def test_adr_readme_alone_needs_a_line(scratch_repo):
    _stage_adrs(scratch_repo, "README.md")

    assert _check(scratch_repo, _GOOD_BODY).returncode == 1
    lined = _check(scratch_repo, _with_adr_line("ADR: 0007 §* maintainer ruling"))
    assert lined.returncode == 0, lined.stderr


def test_adr_rename_names_both_numbers(scratch_repo):
    """A renumbered ADR is its old number deleted and its new one added."""
    _stage_adrs(scratch_repo, "0005-store.md")
    subprocess.run(
        ["git", "commit", "-q", "--no-verify", "-m", "init"], cwd=scratch_repo, check=True
    )
    subprocess.run(
        ["git", "mv", "docs/decisions/0005-store.md", "docs/decisions/0013-ledger.md"],
        cwd=scratch_repo,
        check=True,
    )

    only_new = _check(scratch_repo, _with_adr_line("ADR: 0013 §* maintainer ruling"))
    both = _check(scratch_repo, _with_adr_line("ADR: 0005 §*, 0013 §* maintainer ruling"))

    assert only_new.returncode == 1
    assert "stages ADR 0005" in only_new.stderr
    assert both.returncode == 0, both.stderr

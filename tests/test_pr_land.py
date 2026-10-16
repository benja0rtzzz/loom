"""scripts/pr_land.py in-process: what the governor's landing door decides, without starting the wrapper.

The decisions are functions (parse, check_args, check_view, read_signals, decide_mode, the body writers), called directly. The door as a whole runs against a `Memory` shell (tests/doors.py): gh, the suite's uv, danger.py's
answer and kinds.py answer from memory; git is answered by a `Scripted` repository (the default `land` fixture) or run
for real in a sandbox clone (a test that asks for `real_git`: drift, conflicts, the real reader of a diff). The suite
groups, the CPU figures and the tooling map are in tests/test_pr_land_suite.py, and the wrapper as a process in
tests/test_pr_doors.py.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

from .doors import (AUTHORITY_DESIGN, AUTHORITY_NONE, BODY, BODY_SIGNALS, OUTCOME, PRODUCT_MARK, REAL, Land, Memory, ScriptedLand,
                    Stub, clean_env, git as _git, land_template_for, outcome_text as _outcome, run_door, worktrees as _worktrees)

pytestmark = pytest.mark.tooling

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT / "scripts"))
import pr_door  # noqa: E402
import pr_land  # noqa: E402
import pr_open  # noqa: E402

_ROUTINE = _REPO_ROOT / "docs" / "protocols" / "module-routine.md"
_BODY, _BODY_SIGNALS = BODY, BODY_SIGNALS
_HELD = "Governor: held for the maintainer, who merges (docs/protocols/module-routine.md)"
# A slot an older pr-open.sh opened: the door still replaces it.
_DECISION_SLOT = """

## Decision
Question: pending (the governor investigates; pr-land.sh --record writes it)
Context: pending
Options: pending
Recommendation: pending"""
_PENDING = _BODY_SIGNALS + _DECISION_SLOT
_NO_CODE = "the header says docs, but the diff touches src/a.py; docs may touch only prose, and a diff that touches code is one of feat"


@pytest.fixture(scope="module")
def land_template(tmp_path_factory) -> Path:
    return land_template_for(tmp_path_factory)


@pytest.fixture
def real_git():
    """A test that asks for this one runs on a sandbox clone with real git; the others on a repository in memory."""


@pytest.fixture
def land(request, tmp_path, land_template):
    if "real_git" in request.fixturenames:
        return Land(tmp_path, land_template, inproc=True)
    return ScriptedLand(tmp_path)


def _writes(land):
    """Everything the door sent that changes something: the body, the merge, the delete."""
    return [c for c in land.stub.calls()
            if c[:2] in (["pr", "comment"], ["pr", "edit"], ["pr", "merge"]) or (c[0] == "api" and c[1] != "graphql")]


def _body_after(land) -> str:
    (edit,) = [c for c in land.stub.calls() if c[:2] == ["pr", "edit"]]
    assert edit[2] == "7" and edit[3] == "--body"
    return edit[4]


def _label_args(land) -> list[str]:
    """The label flags the one `pr edit` carried after the body."""
    (edit,) = [c for c in land.stub.calls() if c[:2] == ["pr", "edit"]]
    return edit[5:]


def _lines(body: str, section: str) -> list:
    out, inside = [], False
    for line in body.splitlines():
        if line.startswith("## "):
            inside = line == f"## {section}"
        elif inside and line:
            out.append(line)
    return out


def _in_main(land, files: dict[str, str]) -> None:
    """Put `files` on main: committed and pushed in a sandbox (tracked, and equal to origin/main), else in the repository in memory."""
    if land.origin is None:
        land.world.main_files.update(files)
        return
    for path, text in files.items():
        (land.work / path).parent.mkdir(parents=True, exist_ok=True)
        (land.work / path).write_text(text)
    _git(["add", *files], land.work)
    _git(["commit", "-q", "-m", "feat(#8): referee files"], land.work)
    _git(["push", "-q", "origin", "main"], land.work)


def _clean_exit(land) -> None:
    """Every exit path removes the throwaway worktree and its temp dir."""
    if land.origin is None:
        assert land.world.wt is None or not land.world.wt.exists()
    else:
        assert _worktrees(land) == [f"worktree {land.work}"]
    assert list(land.tmpdir.iterdir()) == []


_DELETE_REMOTE = ["api", "-X", "DELETE", "repos/{owner}/{repo}/git/refs/heads/harness/7-thing"]


# --- the arguments ---------------------------------------------------------------------------------------


def test_parse_reads_every_flag():
    args = pr_land.parse(["7", "--outcome", "o", "--decision-file", "d.md", "--record", "--dry-run"])
    assert (args.pr, args.outcome, args.decision_file, args.record, args.dry) == ("7", "o", "d.md", True, True)
    assert not any((pr_land.parse(["7"]).record, pr_land.parse(["7"]).dry))


@pytest.mark.parametrize("argv", [[], ["7", "--danger", "3"], ["7", "--outcome"], ["7", "--decision-file"], ["7", "--oversize"],
                                  ["7", "--resolve"]],
                         ids=["none", "danger", "outcome without value", "file without value", "oversize", "resolve is gone"])
def test_parse_wants_usage(argv):
    with pytest.raises(pr_door.Usage):
        pr_land.parse(argv)


@pytest.mark.parametrize("pr", ["x", "7a", "", "-7", "７"])
def test_parse_wants_a_number(pr):
    with pytest.raises(pr_door.Refusal, match=f"PR must be a number, got '{pr}'"):
        pr_land.parse([pr])


_BAD_OUTCOMES = [
    ("blank", "", "--outcome"),
    ("no_prefix", "findings=0 bounces=1 mutation=killed fixes=- minutes=95", "malformed"),
    ("missing_key", "Outcome: findings=0 bounces=1 mutation=killed fixes=-", "malformed"),
    ("key_order", "Outcome: bounces=1 findings=0 mutation=killed fixes=- minutes=95", "malformed"),
    ("findings_not_int", "Outcome: findings=many bounces=1 mutation=killed fixes=- minutes=95", "malformed"),
    ("mutation_value", "Outcome: findings=0 bounces=1 mutation=passed fixes=- minutes=95", "malformed"),
    ("fixes_value", "Outcome: findings=0 bounces=1 mutation=none fixes=#12 minutes=95", "malformed"),
    # The retired shape (a score and a judge mark) is no longer written, and no longer read.
    ("old_shape", "Outcome: craft=8 judge=7 bounces=1 mutation=killed fixes=- minutes=95", "malformed"),
    ("old_beside_new", "Outcome: craft=8 judge=7 findings=0 bounces=1 mutation=killed fixes=- minutes=95", "malformed"),
    ("trailing_text", OUTCOME + " (clean)", "malformed"),
    ("two_lines", OUTCOME + "\n" + OUTCOME, "malformed"),
    # The landing adds the CPU of the groups it ran: a line that brings its own is not the governor's record.
    ("brings_its_cpu", OUTCOME + " tooling=1.0 product=2.0", "malformed"),
    ("trailing_newline", OUTCOME + "\n", "malformed"),
]


@pytest.mark.parametrize(("outcome", "needle"), [c[1:] for c in _BAD_OUTCOMES], ids=[c[0] for c in _BAD_OUTCOMES])
def test_pr_land_refuses_bad_outcome(land, outcome, needle):
    # "The loop learns" is a mechanism. Nothing is written, no suite runs.
    result = land.run("7", "--outcome", outcome)
    assert result.returncode != 0
    assert needle in result.stderr, result.stderr
    assert _writes(land) == []
    assert land.suite_runs() == []
    assert ("pr", "diff") not in land.stub.verbs(), "refused before any gh read"


def test_pr_land_no_outcome_dry_run(land):
    result = land.run("7", "--dry-run", outcome=None)
    assert result.returncode != 0
    assert "--outcome" in result.stderr and "is required" in result.stderr
    assert _writes(land) == []


def test_a_guessed_score_is_refused(land):
    result = land.run("7", "--danger", "6", outcome=None)
    assert result.returncode == 2 and "usage:" in result.stderr, "there is no flag for a guessed score"
    assert land.stub.calls() == [] and land.suite_runs() == []


def test_pr_land_accepts_routine_outcome(land):
    # The routine's example line and the script's pattern are two spellings of one shape; this keeps them from drifting apart.
    lines = [ln for ln in _ROUTINE.read_text(encoding="utf-8").splitlines() if ln.startswith("Outcome: ")]
    assert len(lines) == 1, lines
    result = land.run("7", "--dry-run", "--outcome", lines[0])
    assert result.returncode == 0, result.stderr
    assert lines[0] in result.stdout


def test_the_audit_reads_the_outcome():
    """scripts/mainaudit.py reads BODY_OUTCOME_RE from this door: the line as governed, with the CPU of the groups that
    ran (`-` for one that did not), or as a landing before the figures wrote it, and nothing else."""
    body = re.compile(pr_land.BODY_OUTCOME_RE)
    strict = re.compile(pr_land.OUTCOME_RE)
    for line in (OUTCOME, OUTCOME + " tooling=- product=41.2", OUTCOME + " tooling=170.0 product=-", OUTCOME + " tooling=0.5 product=0.0"):
        assert body.fullmatch(line), line
    for line in (OUTCOME + " tooling=1 product=2.0", OUTCOME + " product=2.0 tooling=1.0", OUTCOME + " tooling=1.0", OUTCOME + " x"):
        assert not body.fullmatch(line), line
    assert strict.fullmatch(OUTCOME) and not strict.fullmatch(OUTCOME + " tooling=- product=-")
    assert pr_land.OUTCOME_RE[:-1] in pr_land.BODY_OUTCOME_RE


def _bare_land(tmp_path: Path, *args: str):
    """The door somewhere that is no repository: these refusals come before any gh or git."""
    stub = Stub(tmp_path)
    memory = Memory(stub, clean_env(stub.env()), cwd=tmp_path)
    result = run_door(pr_land, ["7", *args, "--outcome", OUTCOME], memory)
    assert stub.calls() == [] and memory.ran == []
    return result


@pytest.mark.parametrize(("args", "needle"), [
    (["--record"], "--record needs --decision-file"),
    (["--decision-file", "x.md"], "--decision-file goes with --record."),
    (["--record", "--decision-file", "{tmp}/missing.md"], "no such file"),
], ids=["no file", "file without record", "missing file"])
def test_record_flag_refusals(tmp_path, args, needle):
    result = _bare_land(tmp_path, *[a.replace("{tmp}", str(tmp_path)) for a in args])
    assert result.returncode != 0 and needle in result.stderr


@pytest.mark.parametrize("text", [
    "Question: q\nContext: c\nOptions: o\n",
    "Question: q\nOptions: o\nContext: c\nRecommendation: r\n",
    "Question: q\nContext: c\nOptions: o\nRecommendation: r\nRecommendation: again\n",
    "Context: c\nQuestion: q\nOptions: o\nRecommendation: r\n",
    "prose only\n",
    "Question: q\nContext: c\nOptions: o\nRecommendation: " + "word " * 300,
], ids=["no recommendation", "out of order", "repeated", "swapped", "prose", "too long"])
def test_record_refuses_a_malformed_decision(tmp_path, text):
    f = tmp_path / "decision.md"
    f.write_text(text)
    result = _bare_land(tmp_path, "--record", "--decision-file", str(f))
    assert result.returncode != 0
    assert "must hold one each of Question:" in result.stderr or "over 300 words" in result.stderr, result.stderr


def test_crlf_in_a_decision_file(tmp_path):
    """A decision file written with CRLF reads as the LF one: its labels are found, its words counted alike, and no
    carriage return reaches the body."""
    text = "Question: q\r\nContext: c\r\nOptions: o\r\nRecommendation: r\r\n"
    path = tmp_path / "decision.md"
    path.write_bytes(text.encode())
    assert pr_land.read_text(str(path)) == text.replace("\r\n", "\n")
    assert pr_land.read_text(str(tmp_path / "gone.md")) is None
    assert pr_land.check_args(pr_land.Args("7", OUTCOME, str(path), record=True), pr_land.read_text) == text.replace("\r\n", "\n")


# --- the PR's shape and checks ----------------------------------------------------------------------------


def _view(**overrides) -> str:
    return json.dumps({"commits": [{"oid": "a"}], "baseRefName": "main", "headRefName": "h", "mergeable": "MERGEABLE",
                       "headRefOid": "a" * 40, "isCrossRepository": False, "statusCheckRollup": [], "body": BODY, **overrides})


@pytest.mark.parametrize(("overrides", "needle"), [
    ({"commits": []}, "PR #7 has 0 commits; a goal's PR holds at least one unit commit."),
    ({"commits": None}, "has 0 commits"),
    ({"baseRefName": "develop"}, "PR #7 targets 'develop', not main."),
    ({"baseRefName": None}, "targets 'null', not main."),
    ({"headRefName": ""}, "PR #7 reports no head branch."),
    ({"headRefName": None}, "reports no head branch"),
    ({"mergeable": "CONFLICTING"}, "PR #7 is not mergeable (GitHub says: CONFLICTING)."),
    ({"mergeable": "UNKNOWN"}, "GitHub says: UNKNOWN"),
    ({"mergeable": None}, "GitHub says: null"),
    ({"headRefOid": None}, "PR #7 reports no head commit SHA."),
    ({"headRefOid": "A" * 40}, "reports no head commit SHA"),
    ({"headRefOid": "a" * 39}, "reports no head commit SHA"),
    ({"statusCheckRollup": [{"name": "test", "status": "COMPLETED", "conclusion": "FAILURE"}]}, "has checks that are not SUCCESS:\n  test: FAILURE"),
    ({"statusCheckRollup": [{"name": "test", "status": "IN_PROGRESS", "conclusion": None}]}, "\n  test: IN_PROGRESS"),
    ({"statusCheckRollup": [{"context": "ci/x", "state": "PENDING"}]}, "\n  ci/x: PENDING"),
    ({"statusCheckRollup": [{"name": "a", "conclusion": "SUCCESS"}, {"name": "b", "conclusion": "NEUTRAL"}]}, "\n  b: NEUTRAL"),
    ({"body": "prose with no sections"}, "pr-open.sh did not write it"),
    ({"body": BODY.replace("Outcome: ", "Result: ")}, "no 'Outcome:' line under '## Verified'"),
    ({"body": BODY.replace("## Verified", "## Checked")}, "no 'Gate:' line under '## Verified'"),
    ({"body": BODY.replace("Governor: ", "Judge: ")}, "no 'Governor:' line under '## Danger'"),
    ({"body": BODY.replace("Authority: ", "Power: ")}, "no 'Authority:' line under '## Danger'"),
    ({"body": BODY.replace("Harm estimate: ", "Harm: ")}, "no 'Harm estimate:' line under '## Danger'"),
], ids=lambda value: value if isinstance(value, str) and len(value) < 30 else None)
def test_check_view_refuses(overrides, needle):
    with pytest.raises(pr_door.Refusal) as caught:
        pr_land.check_view("7", _view(**overrides))
    assert needle in caught.value.message


def test_check_view_reads_a_good_one():
    found = pr_land.check_view("7", _view(isCrossRepository=True, statusCheckRollup=[
        {"name": "test", "conclusion": "SUCCESS"}, {"context": "ci/x", "state": "SUCCESS"}], body=BODY + "\n\n"))
    assert (found.sha, found.head, found.cross, found.body) == ("a" * 40, "h", True, BODY)
    assert pr_land.check_view("7", _view(isCrossRepository=None)).cross is False
    assert pr_land.check_view("7", _view(commits=[{"oid": "a"}, {"oid": "b"}, {"oid": "c"}])).sha == "a" * 40, "a goal holds several units"


def test_check_view_refuses_what_is_not_json():
    for text in ("not json", "[1]", "null", ""):
        with pytest.raises(pr_door.Refusal, match="could not read PR #7"):
            pr_land.check_view("7", text)


def test_crlf_in_a_pr_body_is_a_newline():
    """GitHub's web editor writes CRLF: a body edited there is still the body this door wrote, and no carriage return reaches
    the body it writes back."""
    found = pr_land.check_view("7", _view(body=BODY.replace("\n", "\r\n")))
    assert "\r" not in found.body and found.body == BODY


@pytest.mark.parametrize(("spent", "ok"), [(0, True), (2, True), (3, False), (4, False)])
def test_check_edits_leaves_one(spent, ok):
    if ok:
        pr_land.check_edits("7", spent)
    else:
        with pytest.raises(pr_door.Refusal, match=f"PR #7's body already took {spent} edits \\(cap 3\\)"):
            pr_land.check_edits("7", spent)


def test_the_edit_cap_is_shared():
    assert pr_door.MAX_BODY_EDITS == 3


@pytest.mark.parametrize("body", [
    "prose with no sections",
    _BODY.replace("Outcome: ", "Result: "),
    _BODY.replace("## Verified", "## Checked"),
], ids=["prose", "no Outcome", "no Verified"])
def test_pr_land_refuses_a_foreign_body(land, body):
    land.set_view(body=body)
    result = land.run("7")
    assert result.returncode != 0
    assert "pr-open.sh did not write it" in result.stderr
    assert "scripts/pr-open.sh <goal> --open" in result.stderr
    assert _writes(land) == [] and land.suite_runs() == []


@pytest.mark.parametrize(("spent", "ok"), [(2, True), (3, False)])
def test_pr_land_needs_an_edit_left(land, spent, ok):
    land.stub.set_body_edits(spent)
    result = land.run("7")
    assert (result.returncode == 0) is ok, result.stderr
    if not ok:
        assert f"body already took {spent} edits (cap 3)" in result.stderr
        assert _writes(land) == [] and land.suite_runs() == []


def _failing(land, *verb: str) -> Memory:
    """The door's shell, where one gh verb fails (`gh` with no network)."""
    shell = Memory(land.stub, clean_env(land.stub.env()), cwd=land.work, world=getattr(land, "world", None))
    answer = shell.run
    shell.run = lambda argv, **kw: pr_door.Proc(1, "", "gh: boom\n") if argv[:1 + len(verb)] == [shell.gh_bin, *verb] else answer(argv, **kw)
    return shell


@pytest.mark.parametrize(("verb", "said"), [(("pr", "diff"), "could not read the diff of PR #7."), (("pr", "view"), "could not read PR #7.")],
                         ids=["diff", "view"])
def test_an_unreadable_diff_or_view_refuses(land, verb, said):
    result = run_door(pr_land, ["7", "--outcome", OUTCOME], _failing(land, *verb))
    assert result.returncode == 1 and f"pr-land: {said}" in result.stderr
    assert _writes(land) == []


# --- the main checkout and the throwaway worktree -----------------------------------------------------------


@pytest.mark.parametrize(("rc", "out", "err", "needle"), [
    (1, "stray.txt\nsub/x.py\n", "hint\n", "outside the allowlist ([tree] in kinds.toml); move each out of the checkout or delete it:\n  stray.txt\n  sub/x.py"),
    (1, "stray.txt\n", "WARN uv\n", "delete it:\n  stray.txt"),
    (3, "", "kinds: crashed on purpose\n", "kinds.py untracked exited 3; its stderr:\n  kinds: crashed on purpose"),
    (3, "", "line one\nline two\n", "its stderr:\n  line one\n  line two"),
    (3, "", "", "kinds.py untracked exited 3 with no output"),
], ids=["strays", "uv warning", "crash", "two lines", "silent"])
def test_stray_refusal_reads_the_streams(rc, out, err, needle):
    with pytest.raises(pr_door.Refusal) as caught:
        pr_land.stray_refusal(rc, out, err, "/co")
    assert needle in caught.value.message
    assert ("WARN" not in caught.value.message) and ("holds untracked" not in caught.value.message or out)


def test_a_clean_stray_check_passes():
    pr_land.stray_refusal(0, "", "a hint on stderr\n", "/co")
    pr_land.stray_refusal(0, "ignored when the exit is zero\n", "", "/co")


def test_stray_check_crash_shows_stderr(land):
    """A failure with nothing on stdout shows its stderr under its own header, never as a stray list."""
    land.world.stray = (3, "", "kinds: crashed on purpose\n")
    result = land.run("7")
    assert result.returncode != 0
    assert "kinds.py untracked exited 3; its stderr:\n  kinds: crashed on purpose\n" in result.stderr, result.stderr
    assert "holds untracked" not in result.stderr, result.stderr
    assert list(land.tmpdir.iterdir()) == []


def test_stray_check_silent_failure_says_so(land):
    """A non-zero exit with no output at all is refused as that failure, never as an empty stray list."""
    land.world.stray = (3, "", "")
    result = land.run("7")
    assert result.returncode != 0
    assert "pr-land: kinds.py untracked exited 3 with no output\n" in result.stderr, result.stderr
    assert "holds untracked" not in result.stderr, result.stderr
    assert list(land.tmpdir.iterdir()) == []


def test_drift_refusal_names_every_path():
    pr_land.drift_refusal("/co", "")
    pr_land.drift_refusal("/co", "\n")
    with pytest.raises(pr_door.Refusal) as caught:
        pr_land.drift_refusal("/co", ".claude/settings.json\nscripts/x.sh\n")
    assert caught.value.message == ("the main checkout (/co) differs from origin/main in the referee layer:\n  .claude/settings.json\n  scripts/x.sh\n"
                                    "  Hooks and doors run from that checkout: bring it level with origin/main (pull, or drop the change), then rerun.")


_LAND_REFUSALS = [
    # A guessed score is no input to landing: there is no flag for it, and what the change touches decides.
    ("danger_flag", None, ["--danger", "3"], "usage:"),
    ("zero_commits", lambda l: l.set_view(commits=[]), [], "has 0 commits"),
    ("base_not_main", lambda l: l.set_view(baseRefName="develop"), [], "targets 'develop', not main"),
    ("conflicting", lambda l: l.set_view(mergeable="CONFLICTING"), [], "not mergeable"),
    ("mergeable_unknown", lambda l: l.set_view(mergeable="UNKNOWN"), [], "not mergeable"),
    ("check_failed", lambda l: l.set_view(statusCheckRollup=[{"name": "test", "status": "COMPLETED", "conclusion": "FAILURE"}]), [], "test: FAILURE"),
    ("check_pending", lambda l: l.set_view(statusCheckRollup=[{"name": "test", "status": "IN_PROGRESS", "conclusion": None}]), [], "test: IN_PROGRESS"),
    ("status_pending", lambda l: l.set_view(statusCheckRollup=[{"context": "ci/x", "state": "PENDING"}]), [], "ci/x: PENDING"),
    ("no_head", lambda l: l.set_view(headRefName=""), [], "no head branch"),
    ("no_head_sha", lambda l: l.set_view(headRefOid=None), [], "no head commit SHA"),
    ("head_moved", lambda l: l.set_view(headRefOid="f" * 40), [], "but GitHub reports " + "f" * 40),
    ("suite_fails", lambda l: l.push_head(fail=True), [], "the suite fails on PR #7"),
    ("suite_fails_dry", lambda l: l.push_head(fail=True), ["--dry-run"], "the suite fails"),
    ("suite_fails_no_checks", lambda l: (l.push_head(fail=True), l.set_view(statusCheckRollup=[])), [], "FAILED tests/test_x.py::test_boom"),
    ("main_moved_during_run", lambda l: l.set_view(), [], "main moved during the run; re-run pr-land"),  # MOVE_MAIN is passed below
    ("main_moved_during_dry_run", lambda l: l.set_view(), ["--dry-run"], "main moved during the run"),
    # ADR 0014: the main checkout holds nothing untracked outside the allowlist.
    ("stray_in_main", lambda l: setattr(l.world, "stray", (1, "stray.txt\n", "hint\n")), [],
     "holds untracked or ignored paths outside the allowlist ([tree] in kinds.toml); move each out of the checkout or delete it:\n  stray.txt"),
    # A fit or an answer the door cannot read refuses (REAL runs danger.py itself for the fit).
    ("fit_unreadable", lambda l: l.stub.fit.write_text("not json"), [], "could not compute the holds and flags"),
    ("signals_unreadable", lambda l: l.stub.outcome.write_text("garbage\n"), [], "printed no signals I can read"),
    # No PR lands under a type its diff contradicts, whatever opened it.
    ("header_contradicted", lambda l: l.stub.outcome.write_text(_outcome(refuse=_NO_CODE)), [],
     f"PR #7's header contradicts its diff: {_NO_CODE}."),
    # A body the door wrote as held lands through the maintainer's merge, never through a plain landing.
    ("held_then_plain", lambda l: l.set_view(body=_BODY.replace("Governor: pending", _HELD)), [],
     "was held for the maintainer and nothing the code reads holds it now"),
    ("held_then_plain_long", lambda l: l.set_view(body=_BODY.replace("Governor: pending", _HELD) + "\n\n## Decision\n" + "padding line\n" * 10000), [],
     "was held for the maintainer and nothing the code reads holds it now"),
    # ... and a header the real reader finds contradicting the diff refuses before the suite runs
    ("docs_over_code", lambda l: l.push_head(subject="docs(#7): thing", extra={"src/new.py": "x = 1\n"}), ["--dry-run"],
     "PR #7's header contradicts its diff: the header says docs, but the diff touches change.txt, src/new.py; docs may touch only prose"),
]


@pytest.mark.parametrize(("setup", "args", "needle"), [c[1:] for c in _LAND_REFUSALS], ids=[c[0] for c in _LAND_REFUSALS])
def test_pr_land_refusals(land, setup, args, needle, request):
    if setup:
        setup(land)
    case = request.node.callspec.id
    env = {"MOVE_MAIN": "1"} if "main_moved" in case else {}
    if case.startswith(("fit_", "docs_")):
        env = REAL
    result = land.run("7", *args, env=env)
    assert result.returncode != 0
    assert needle in result.stderr, result.stderr
    verbs = land.stub.verbs()
    assert ("pr", "comment") not in verbs
    assert ("pr", "edit") not in verbs
    assert ("pr", "merge") not in verbs
    assert not [c for c in land.stub.calls() if c[0] == "api" and c[1] != "graphql"]
    _clean_exit(land)


_REFEREE = {"scripts/x.sh": "a\n", ".githooks/pre-commit": "a\n", ".claude/settings.json": "{}\n", ".mcp.json": "{}\n", "kinds.toml": "a = 1\n"}


def _drifted(land, edit) -> None:
    """The checkout holds the referee files at origin/main, then `edit` changes it."""
    _in_main(land, _REFEREE)
    edit(land)


def _commit_locally(land) -> None:
    (land.work / "scripts/x.sh").write_text("local\n")
    _git(["commit", "-qam", "feat(#8): local, unpushed"], land.work)


def _behind_origin(land) -> None:
    _git(["reset", "-q", "--hard", "HEAD~1"], land.work)


def _edit_all(land) -> None:
    """Every path of the layer drifts, one of them by deletion."""
    for path in _REFEREE:
        (land.work / path).write_text("edited\n")
    (land.work / "kinds.toml").unlink()


_GIT_REFUSALS = [
    ("conflicts_with_main", lambda l: (l.push_head(name="README.md", content="pr\n"), l.advance_main("README.md", "main\n")), [],
     "does not apply cleanly onto main"),
    # Hooks and doors run from the main checkout: its referee layer must be origin/main's, whatever the drift.
    ("referee_drift_edited", lambda l: _drifted(l, lambda l: (l.work / "scripts/x.sh").write_text("b\n")), [],
     "differs from origin/main in the referee layer:\n  scripts/x.sh\n"),
    ("referee_drift_staged", lambda l: _drifted(l, lambda l: (
        (l.work / ".claude/settings.json").write_text("{\"a\": 1}\n"), _git(["add", ".claude/settings.json"], l.work))), [],
     "differs from origin/main in the referee layer:\n  .claude/settings.json\n"),
    ("referee_drift_mcp", lambda l: _drifted(l, lambda l: (l.work / ".mcp.json").write_text("{\"a\": 1}\n")), [],
     "differs from origin/main in the referee layer:\n  .mcp.json\n"),
    ("referee_drift_unpushed", lambda l: _drifted(l, _commit_locally), [], "differs from origin/main in the referee layer:\n  scripts/x.sh\n"),
    ("referee_drift_behind", lambda l: _drifted(l, _behind_origin), [],
     "differs from origin/main in the referee layer:\n  .claude/settings.json\n  .githooks/pre-commit\n  .mcp.json\n  kinds.toml\n  scripts/x.sh\n"),
    ("referee_drift_all_named", lambda l: _drifted(l, _edit_all), [],
     "referee layer:\n  .claude/settings.json\n  .githooks/pre-commit\n  .mcp.json\n  kinds.toml\n  scripts/x.sh\n"),
]


@pytest.mark.parametrize(("setup", "args", "needle"), [c[1:] for c in _GIT_REFUSALS], ids=[c[0] for c in _GIT_REFUSALS])
def test_pr_land_refusals_in_git(land, real_git, setup, args, needle):
    setup(land)
    result = land.run("7", *args)
    assert result.returncode != 0
    assert needle in result.stderr, result.stderr
    assert not [v for v in land.stub.verbs() if v in (("pr", "comment"), ("pr", "edit"), ("pr", "merge"))]
    _clean_exit(land)


def test_drift_refuses_before_the_suite(land, real_git):
    _drifted(land, lambda l: (l.work / "scripts/x.sh").write_text("b\n"))
    result = land.run("7")
    assert result.returncode != 0 and "Hooks and doors run from that checkout" in result.stderr
    assert land.suite_runs() == [] and _writes(land) == []


def test_a_held_pr_is_refused_on_drift_too(land, real_git):
    _drifted(land, lambda l: (l.work / "scripts/x.sh").write_text("b\n"))
    result = land.run("7", "--record", "--decision-file", _decision(land))
    assert result.returncode != 0 and "differs from origin/main in the referee layer" in result.stderr
    assert _writes(land) == []


def test_a_clean_referee_layer_lands(land, real_git):
    _in_main(land, _REFEREE)
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    assert ["pr", "merge", "7", "--rebase", "--match-head-commit", land.sha] in land.stub.calls()


def test_an_edit_outside_the_layer_lands(land, real_git):
    """Only the layer's own paths count: a path that merely looks like one, a nested directory of the
    same name and a lookalike file are the checkout's business, as the allowlist test keeps them."""
    near = {"scripts.txt": "a\n", "docs/scripts/x.sh": "a\n", ".claude-x/a": "a\n", "kinds.toml.bak": "a\n",
            "sub/kinds.toml": "a\n", ".mcp.json.bak": "a\n", "sub/.mcp.json": "a\n", "README.md": "hello\n"}
    _in_main(land, {**_REFEREE, **near})
    for path in near:
        (land.work / path).write_text("edited\n")
    result = land.run("7", "--dry-run")
    assert result.returncode == 0, result.stderr


def test_a_lanes_own_edits_are_no_drift(land, real_git, tmp_path):
    """The check reads the main checkout whichever worktree it runs from: a unit's edits to the layer
    in its own worktree are the work, and only the main checkout's drift refuses."""
    _in_main(land, _REFEREE)
    lane = tmp_path / "lane-wt"
    _git(["worktree", "add", "-q", "-b", "lane-wt", str(lane)], land.work)
    (lane / "scripts/x.sh").write_text("the unit's edit\n")
    assert land.run("7", "--dry-run", cwd=lane).returncode == 0
    (land.work / "scripts/x.sh").write_text("drift\n")
    refused = land.run("7", "--dry-run", cwd=lane)
    assert refused.returncode != 0
    assert f"the main checkout ({land.work.resolve()}) differs from origin/main" in refused.stderr


def test_pr_land_allows_the_allowlist(land, real_git):
    """Every allowlisted path and a tracked edit, in one run: none of it blocks landing."""
    for stray in (".venv/lib/x.py", "src/__pycache__/m.pyc", ".DS_Store", ".loom/db", ".hypothesis/a",
                  ".pytest_cache/v", ".claude/worktrees/lane/a.py", ".claude/settings.local.json"):
        (land.work / stray).parent.mkdir(parents=True, exist_ok=True)
        (land.work / stray).write_text("x\n")
    (land.work / "README.md").write_text("a tracked modification\n")
    result = land.run("7", "--dry-run")
    assert result.returncode == 0, result.stderr


def test_pr_land_checks_main_from_worktree(land, real_git, tmp_path):
    lane = tmp_path / "lane-wt"
    _git(["worktree", "add", "-q", "-b", "lane-wt", str(lane)], land.work)
    (land.work / "stray.txt").write_text("x\n")
    result = land.run("7", "--dry-run", cwd=lane)
    assert result.returncode != 0
    assert f"the main checkout ({land.work.resolve()})" in result.stderr


# --- what the landing writes -----------------------------------------------------------------------------


def test_every_git_call_pins_the_hooks(land):
    """The commits the landing replays are the PR's: the hooks any git call runs are the main checkout's, never a tree's own
    (a hook the PR added would run in the door's process, with the governor's environment)."""
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    pin = f"core.hooksPath={land.work.resolve()}/.githooks"
    gits = [argv[1:] for argv in land.memory.ran if argv[0] == "git" and argv[1:] != ["rev-parse", "--git-common-dir"]]
    assert gits and all(argv[:2] == ["-c", pin] for argv in gits), gits
    assert {"cherry-pick", "worktree"} <= {a for argv in gits for a in argv}


def test_pr_land_merge_deletes_remote(land):
    # The local branch lives in a lane worktree, so `--delete-branch` errored on every landing; the merge must leave it and delete the remote.
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    writes = _writes(land)
    assert [w[:3] for w in writes[:1]] == [["pr", "edit", "7"]]
    assert writes[1:] == [["pr", "merge", "7", "--rebase", "--match-head-commit", land.sha], _DELETE_REMOTE]
    assert ("pr", "comment") not in land.stub.verbs(), "the outcome is in the body, not a comment"


def test_land_writes_outcome_to_body(land):
    land.set_view(body=_BODY_SIGNALS + _DECISION_SLOT)  # a slot an older door opened is replaced
    result = land.run("7", env=REAL)
    assert result.returncode == 0, result.stderr
    body = _body_after(land)
    verified = _lines(body, "Verified")
    base = land.world.tip
    assert verified[:2] == _lines(_BODY, "Verified")[:2], "the worker's lines are untouched"
    assert verified[2] == (f"Gate: suite green (3 passed in 0.01s) on {land.sha[:7]} over main {base[:7]}; tooling tests not run: "
                           "no changed path is a tooling trigger")
    assert verified[3] == OUTCOME + " tooling=- product=1.5"
    assert _lines(body, "Danger")[-1] == "Governor: landed by governor under docs/protocols/module-routine.md"
    # Everything else is as pr-open.sh wrote it.
    assert _lines(body, "Covers") == _lines(_BODY, "Covers")
    assert _lines(body, "Change") == _lines(_BODY, "Change")
    assert body.startswith("Refs #214\n")
    assert _lines(body, "Decision") == ["Not held: no decision question applies and no review trigger fired."]
    assert _label_args(land) == [], "a plain landing sets no label"
    # The signals are read again over the commit as it lands, and the Outcome's mutation is an input.
    assert _lines(body, "Danger")[:2] == [
        AUTHORITY_NONE,
        "Harm estimate: 26.9% against a line of 99.0% (contracts_or_config=0 churn=0 feature=1 mutation_unproven=0; scripts/danger-fit.json)"]


def test_pr_land_dry_run_edits_nothing(land):
    result = land.run("7", "--dry-run")
    assert result.returncode == 0, result.stderr
    assert "Gate: suite green (3 passed in 0.01s)" in result.stdout
    assert f"           {OUTCOME}" in result.stdout
    assert "Governor: landed by governor" in result.stdout
    assert _writes(land) == []


def test_pr_land_dry_run_writes_nothing(land):
    result = land.run("7", "--dry-run")
    assert result.returncode == 0, result.stderr
    assert "dry run" in result.stdout
    assert "signals: Authority: none" in result.stdout and "Harm estimate: 0.0% against a line of 99.0%" in result.stdout
    assert "(land). Would:" in result.stdout and "/10" not in result.stdout, "the mode, no rank"
    assert OUTCOME in result.stdout
    assert f"gh pr merge 7 --rebase --match-head-commit {land.sha}\n" in result.stdout
    assert "gh api -X DELETE repos/{owner}/{repo}/git/refs/heads/harness/7-thing" in result.stdout
    assert len(land.suite_runs()) == 1, "a dry run still runs the suite"
    assert _writes(land) == []
    verbs = land.stub.verbs()
    assert ("pr", "view") in verbs and ("pr", "diff") in verbs
    assert ("pr", "comment") not in verbs
    assert ("pr", "merge") not in verbs


def test_pr_land_keeps_a_fork_head_branch(land):
    land.set_view(isCrossRepository=True)
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    assert ["pr", "merge", "7", "--rebase", "--match-head-commit", land.sha] in land.stub.calls()
    assert not [c for c in land.stub.calls() if c[0] == "api" and c[1] != "graphql"]


def test_a_fork_dry_run_keeps_the_branch(land):
    land.set_view(isCrossRepository=True)
    result = land.run("7", "--dry-run")
    assert "  keep:    harness/7-thing (fork branch, not ours)" in result.stdout and "delete:" not in result.stdout


def test_pr_land_remote_delete_failure(land):
    result = land.run("7", env={"STUB_API_FAIL": "1"})
    assert result.returncode != 0
    assert "landed, but deleting remote branch 'harness/7-thing' failed" in result.stderr
    assert _writes(land)[-2:] == [["pr", "merge", "7", "--rebase", "--match-head-commit", land.sha], _DELETE_REMOTE]


def test_no_body_no_merge(land):
    result = run_door(pr_land, ["7", "--outcome", OUTCOME], _failing(land, "pr", "edit"))
    assert result.returncode == 1 and "could not write PR #7's body and labels — nothing was merged." in result.stderr
    assert "gh: boom" in result.stderr and ("pr", "merge") not in land.stub.verbs()


def test_pr_land_reads_only_the_names(land):
    """The paths pick the suite groups; what the diff says is danger.py's, which reads the commit as it lands."""
    land.run("7", "--dry-run")
    diffs = [c for c in land.stub.calls() if c[:2] == ["pr", "diff"]]
    assert diffs == [["pr", "diff", "7", "--name-only"]]


# --- what the PR changes: the door asks only for the names ---------------------------------------------------

_SCOPE_FILE = {"connectors/adapters/gmail/src/loom_adapter_gmail/auth.py": "scopes = ['https://www.googleapis.com/auth/gmail.readonly']\n"}


def test_pr_land_holds_an_oauth_scope(land):
    """New access (an OAuth scope or a signing setting added to a file that is no test) is a decision question, and the
    outside host it names a review trigger: the reader reads the diff itself, end to end, and the door writes each as it
    came, the questions as hold lines and the trigger listed after them."""
    land.push_head(extra=_SCOPE_FILE)
    result = land.run("7", env=REAL)
    assert result.returncode == 0, result.stderr
    assert "held for the maintainer" in result.stdout
    *questions, listed = _lines(_body_after(land), "Decision")
    assert questions and all(q.startswith("Hold e: it ") and q.endswith("auth.py.") for q in questions), questions
    assert listed.startswith("Review triggers: ") and "outside host" in listed
    assert _label_args(land) == ["--add-label", "needs-maintainer"] and ("pr", "merge") not in land.stub.verbs()


# --- authority and harm: the two signals the door gates on ----------------------------------------------------


def test_land_reads_the_outcome_mutation(land):
    land.stub.set_fit(weights={"contracts_or_config": 1.5, "churn": 1.0, "feature": 1.0, "mutation_unproven": 2.0}, line=0.5)
    survived = land.run("7", "--dry-run", env=REAL, outcome=OUTCOME.replace("mutation=killed", "mutation=survived"))
    assert survived.returncode == 0, survived.stderr
    assert "against a line of 50.0% (contracts_or_config=0 churn=0 feature=1 mutation_unproven=1" in survived.stdout
    assert "triggers: its estimated harm is 73.1%, over the line of 50.0%" in survived.stdout
    assert "triggers:" not in land.run("7", "--dry-run", env=REAL).stdout, "a killed mutation stays under the line"


_DECISION = """Question: Should the gate also read the signing settings?
Context: danger.py reads an added OAuth scope only; the signing settings have no reader.
Options: wire it (small, one test) or leave it advisory (no cost, no teeth).
Recommendation: wire it.
"""


def _decision(land, text=_DECISION) -> str:
    f = land.work.parent / "decision.md"
    f.write_text(text)
    return str(f)


def test_record_keeps_the_codes_reasons(land):
    land.push_head(extra={"DESIGN.md": "new rules\n"})
    land.set_view(body=_BODY_SIGNALS)
    result = land.run("7", "--record", "--decision-file", _decision(land), env=REAL)
    assert result.returncode == 0, result.stderr
    assert "recorded; it waits for the maintainer" in result.stdout
    assert len(land.suite_runs()) == 1, "every check a landing makes still runs"
    assert [w[:3] for w in _writes(land)] == [["pr", "edit", "7"]], "no merge, no branch delete"
    body = _body_after(land)
    assert _lines(body, "Decision") == ["Hold c: it changes the decision text of DESIGN.md.", *_DECISION.splitlines()]
    assert _lines(body, "Danger")[0] == AUTHORITY_DESIGN
    assert _label_args(land) == ["--add-label", "needs-maintainer"]
    land.push_head()  # a clean diff, but its harm is over the line
    land.stub.set_fit(line=0.1)
    dry = land.run("7", "--record", "--decision-file", _decision(land), "--dry-run", env=REAL)
    assert dry.returncode == 0, dry.stderr
    assert "Harm estimate: 26.9% against a line of 10.0%" in dry.stdout and "record:  the maintainer then runs" in dry.stdout


def test_no_history_no_harm_refusal(land):
    """Genesis (`history: false` in the fit): harm is not computed, so a line it would cross flags nothing;
    the holds and the other flags still decide. The same line flags in `test_harm_over_the_line_lands_flagged`."""
    land.stub.set_fit(line=0.1, history=False)
    land.set_view(body=_BODY_SIGNALS + _DECISION_SLOT)
    result = land.run("7", env=REAL)
    assert result.returncode == 0, result.stderr
    assert "do not land" not in result.stderr
    body = _body_after(land)
    assert _lines(body, "Danger")[:2] == [
        AUTHORITY_NONE, "Harm estimate: not computed (history=false; the holds and flags alone decide; scripts/danger-fit.json)"]
    assert _lines(body, "Decision") == ["Not held: no decision question applies and no review trigger fired."]
    assert ("pr", "merge") in land.stub.verbs() and _label_args(land) == []


# --- two outcomes: land, hold; what danger.py flags is listed and labels nothing -------------------------------


def _say(land, **answer) -> None:
    """What the stubbed danger.py answers to `outcome`: the harm and authority lines, holds, flags."""
    land.stub.outcome.write_text(_outcome(**answer))


def _landed(land, sentence: str) -> None:
    body = _body_after(land)
    assert _lines(body, "Danger")[-1] == f"Governor: landed by governor under docs/protocols/module-routine.md; review triggers: {sentence}"
    assert _lines(body, "Decision") == [f"Not held: no decision question applies. Review triggers: {sentence}."]
    assert _label_args(land) == [], "a trigger is listed, and no label marks it: its review happens before landing"
    assert ["pr", "merge", "7", "--rebase", "--match-head-commit", land.sha] in land.stub.calls()


@pytest.mark.parametrize(("flags", "sentence"), [
    (["touches the sensitive paths src/loom/audit/a.py"], "touches the sensitive paths src/loom/audit/a.py"),
    (["removes or changes the test cases test_x in tests/test_a.py", "removes the ADR citation ADR 0004 from src/x.py"],
     "removes or changes the test cases test_x in tests/test_a.py; removes the ADR citation ADR 0004 from src/x.py"),
], ids=["one flag", "two flags"])
def test_a_flag_is_listed_and_lands(land, flags, sentence):
    """Whatever danger.py flags is listed in the Danger section and the Decision, the sentences in one, in the order it gave
    them; the PR lands, and no label is set."""
    _say(land, flags=flags)
    land.set_view(body=_PENDING)
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    assert f"landed (review triggers: {sentence})." in result.stdout
    _landed(land, sentence)


def test_backslashes_reach_the_body(land):
    """A path or a case name may hold `\\n`, `\\t` or `\\\\` (a label prints an odd path as an escape): the body takes
    them as they are, not as the escapes `awk -v` would read."""
    sentence = r"touches the sensitive paths src/loom/safety/a\tb\n.py and a \\ end"
    authority = r"Authority: present, the diff changes a decision: changes the decision text of 'docs/decisions/a\tb.md'"
    _say(land, authority=authority, flags=[sentence])
    land.set_view(body=_PENDING)
    assert land.run("7").returncode == 0
    danger = _lines(_body_after(land), "Danger")
    assert danger[0] == authority
    assert danger[-1] == f"Governor: landed by governor under docs/protocols/module-routine.md; review triggers: {sentence}"


def test_a_sensitive_path_is_listed(land):
    land.push_head(extra={"src/loom/safety/k.py": "x = 1\n"})
    land.set_view(body=_PENDING)
    assert land.run("7", env=REAL).returncode == 0
    _landed(land, "touches the sensitive paths src/loom/safety/k.py")


_RULINGS = "Ruling: cross-lane edit authorized\nRuling: the cap stays 3"


def test_a_flag_without_a_slot_says_why(land):
    """A PR with no pending slot (nothing opened one) gets its Decision from the flag: the judge reads it there,
    and the rulings stay."""
    _say(land, flags=["a flag"])
    land.set_view(body=_BODY + "\n\n## Decision\n" + _RULINGS)
    assert land.run("7").returncode == 0
    assert _lines(_body_after(land), "Decision") == [*_RULINGS.splitlines(), "Not held: no decision question applies. Review triggers: a flag."]


def test_harm_over_the_line_is_listed(land):
    land.stub.set_fit(line=0.1)
    land.set_view(body=_PENDING)
    assert land.run("7", env=REAL).returncode == 0
    _landed(land, "its estimated harm is 26.9%, over the line of 10.0%")


# a hold: nothing merges, the PR is labelled and the Decision gives one plain sentence per reason
_HOLDS = [("b", "raises the tooling budget from 170 s to 200 s"), ("e", "adds a Google OAuth scope in connectors/adapters/gmail/auth.py")]
_HOLD_LINES = [f"Hold {k}: it {s}." for k, s in _HOLDS]


def test_a_hold_stops_at_the_body(land):
    """A hold beats a flag: this one is flagged too, the flag is named in the Decision, and the label is the hold's alone."""
    _say(land, holds=_HOLDS, flags=["a flag"])
    land.set_view(body=_BODY_SIGNALS + "\n\n## Decision\n" + _RULINGS + "\n" + _DECISION_SLOT.split("## Decision\n")[1])
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    assert "PR #7 held for the maintainer" in result.stdout
    assert f"gh pr merge 7 --rebase --match-head-commit {land.sha}" in result.stdout
    assert len(land.suite_runs()) == 1, "a hold runs every check a landing runs"
    assert [w[:3] for w in _writes(land)] == [["pr", "edit", "7"]], "no merge, no branch delete"
    body = _body_after(land)
    assert _lines(body, "Decision") == [*_RULINGS.splitlines(), *_HOLD_LINES, "Review triggers: a flag."]
    assert _lines(body, "Danger")[-1] == _HELD
    assert _label_args(land) == ["--add-label", "needs-maintainer"]


def test_a_hold_with_no_flag_has_one_label(land):
    _say(land, holds=_HOLDS)
    assert land.run("7").returncode == 0
    assert _label_args(land) == ["--add-label", "needs-maintainer"]
    assert "Review triggers" not in _body_after(land)


def test_a_flagged_record_has_one_label(land):
    _say(land, flags=["a flag"])
    land.set_view(body=_BODY_SIGNALS)
    dry = land.run("7", "--record", "--decision-file", _decision(land), "--dry-run")
    assert dry.returncode == 0 and "labels:  --add-label needs-maintainer\n" in dry.stdout and "triggers: a flag" in dry.stdout
    assert land.run("7", "--record", "--decision-file", _decision(land)).returncode == 0
    assert _label_args(land) == ["--add-label", "needs-maintainer"]
    assert _lines(_body_after(land), "Decision")[-1] == "Review triggers: a flag."


def test_a_hold_dry_run_writes_nothing(land):
    _say(land, holds=_HOLDS)
    result = land.run("7", "--dry-run")
    assert result.returncode == 0, result.stderr
    assert all(f"  hold:    {line}" in result.stdout for line in _HOLD_LINES)
    assert "labels:  --add-label needs-maintainer" in result.stdout and _writes(land) == []


def test_a_hold_still_runs_the_checks(land):
    _say(land, holds=_HOLDS)
    land.push_head(fail=True)
    result = land.run("7")
    assert result.returncode != 0 and "the suite fails on PR #7" in result.stderr and _writes(land) == []


_BUDGET_170 = "PRODUCT = 'product'\nTOOLING = 'tooling'\nCPU_SECONDS = {PRODUCT: 80.0, TOOLING: 170.0}\n"  # main's file, which the landing reads
# letter -> (files of the PR, files main already has, the lines the reader gives): danger.py itself, end to end
# (tests/test_danger.py holds the reading of every reason; here the door reads one of each kind of its answer)
_REAL_HOLDS = {
    "b a cap": ({"tests/budget.py": _BUDGET_170.replace("170.0", "200.0")}, {"tests/budget.py": _BUDGET_170},
                ["Hold b: it raises the tooling budget from 170 s to 200 s.",
                 "Review triggers: changes referee code in tests/budget.py."]),
    "b prose": ({"docs/protocols/x.md": "words\n"}, {}, ["Hold b: it changes how we work in docs/protocols/x.md."]),
    "c": ({"DESIGN.md": "new rules\n"}, {}, ["Hold c: it changes the decision text of DESIGN.md."]),
}


@pytest.mark.parametrize("case", list(_REAL_HOLDS))
def test_the_reader_holds_what_it_names(land, case):
    files, on_main, lines = _REAL_HOLDS[case]
    if on_main:
        _in_main(land, on_main)
    land.push_head(extra=files)
    land.set_view(body=_PENDING)
    result = land.run("7", env=REAL)
    assert result.returncode == 0, result.stderr
    assert "held for the maintainer" in result.stdout and ("pr", "merge") not in land.stub.verbs()
    assert _lines(_body_after(land), "Decision") == lines


# what the reader flags for a review, and the door lists: the schema, a dependency, referee code. None holds the PR.
_REAL_TRIGGERS = {
    "the schema": ({"src/loom/contracts/m.py": "x = 1\n"}, "changes the schema in src/loom/contracts/m.py"),
    "a dependency": ({"pyproject.toml": '[project]\nname = "x"\ndependencies = ["ruff>=0.5"]\n'},
                     "changes referee code in pyproject.toml; changes dependencies in pyproject.toml: adds ruff>=0.5; and other entries of the file"),
    "referee code": ({"scripts/x.sh": "echo\n"}, "changes referee code in scripts/x.sh"),
}


@pytest.mark.parametrize("case", list(_REAL_TRIGGERS))
def test_the_reader_lists_what_it_flags(land, case):
    files, sentence = _REAL_TRIGGERS[case]
    land.push_head(extra=files)
    land.set_view(body=_PENDING)
    result = land.run("7", env=REAL)
    assert result.returncode == 0, result.stderr
    _landed(land, sentence)


# --- --record: a hold of the governor's own ----------------------------------------------------------------------


def test_record_writes_decision(land):
    result = land.run("7", "--record", "--decision-file", _decision(land))
    assert result.returncode == 0, result.stderr
    assert "recorded; it waits for the maintainer" in result.stdout
    assert f"gh pr merge 7 --rebase --match-head-commit {land.sha}" in result.stdout
    assert len(land.suite_runs()) == 1, "every check a landing makes still runs"
    writes = _writes(land)
    assert [w[:3] for w in writes] == [["pr", "edit", "7"]], "no merge, no branch delete"
    body = _body_after(land)
    assert _lines(body, "Decision") == _DECISION.splitlines()
    assert "pending" not in "\n".join(_lines(body, "Decision"))
    assert _lines(body, "Verified")[3] == OUTCOME + " tooling=- product=1.5"
    assert _lines(body, "Danger")[-1] == "Governor: held for the maintainer, who merges (docs/protocols/module-routine.md)"


def test_record_replaces_the_pending_slot(land):
    land.set_view(body=_BODY + _DECISION_SLOT)
    result = land.run("7", "--record", "--decision-file", _decision(land))
    assert result.returncode == 0, result.stderr
    body = _body_after(land)
    assert body.count("## Decision") == 1
    assert "pending (the governor" not in body
    assert body.endswith(_DECISION.strip())


def test_record_keeps_the_rulings(land):
    land.set_view(body=_BODY + "\n\n## Decision\n" + _RULINGS + "\n" + _DECISION_SLOT.split("## Decision\n")[1])
    result = land.run("7", "--record", "--decision-file", _decision(land))
    assert result.returncode == 0, result.stderr
    assert _lines(_body_after(land), "Decision") == [*_RULINGS.splitlines(), *_DECISION.splitlines()]


def test_landing_keeps_the_rulings(land):
    land.set_view(body=_BODY + "\n\n## Decision\n" + _RULINGS + "\n" + _DECISION_SLOT.split("## Decision\n")[1])
    assert land.run("7").returncode == 0
    assert _lines(_body_after(land), "Decision") == [*_RULINGS.splitlines(), "Not held: no decision question applies and no review trigger fired."]


def test_landing_writes_its_sentence(land):
    """With or without a slot, every landing leaves its Decision: the goal report reads that sentence."""
    land.set_view(body=_BODY + "\n\n## Decision\n" + _RULINGS)
    assert land.run("7").returncode == 0
    assert _lines(_body_after(land), "Decision") == [*_RULINGS.splitlines(), "Not held: no decision question applies and no review trigger fired."]


def test_record_holds_any_pr(land):
    # The governor's hold: a PR no class, authority or harm reaches is recorded all the same.
    result = land.run("7", "--record", "--decision-file", _decision(land))
    assert result.returncode == 0, result.stderr
    assert "recorded; it waits for the maintainer" in result.stdout
    assert [w[:3] for w in _writes(land)] == [["pr", "edit", "7"]], "no merge, no branch delete"
    assert _lines(_body_after(land), "Decision") == _DECISION.splitlines()


def test_record_dry_run_writes_nothing(land):
    result = land.run("7", "--record", "--decision-file", _decision(land), "--dry-run")
    assert result.returncode == 0, result.stderr
    assert "record:  the maintainer then runs" in result.stdout
    assert _writes(land) == []


def test_a_record_still_runs_the_checks(land):
    land.push_head(fail=True)
    result = land.run("7", "--record", "--decision-file", _decision(land))
    assert result.returncode != 0 and "the suite fails on PR #7" in result.stderr
    assert _writes(land) == []


def test_crlf_in_a_decision_reaches_no_body(land):
    """A decision file with CRLF line ends lands as the LF one: the Decision the body keeps has no carriage return."""
    result = land.run("7", "--record", "--decision-file", _decision(land, _DECISION.replace("\n", "\r\n")))
    assert result.returncode == 0, result.stderr
    assert "\r" not in _body_after(land)
    assert _lines(_body_after(land), "Decision") == _DECISION.splitlines()


# --- a goal's PR: several unit commits land together, on main's tip as it is ------------------------------------


def _danger_calls(land) -> list[list[str]]:
    """The arguments of each `danger.py outcome` the landing asked, in order."""
    return [argv[2:] for argv in land.memory.ran if argv[1:2] == ["outcome"]]


def test_one_commit_is_read_by_header(land):
    assert land.run("7").returncode == 0
    assert _danger_calls(land) == [["--base", "HEAD~1", "--head", "HEAD", "--mutation", "killed"]]


def test_a_goal_is_read_whole_and_by_commit(land):
    """Several commits are one diff under a subject that is no type, and then each commit against its own header."""
    land.push_goal([(f"feat(#7): {name}", {f"{name}.txt": "x\n"}) for name in ("one", "two", "three")])
    assert land.run("7").returncode == 0
    calls = _danger_calls(land)
    assert calls[0] == ["--base", "HEAD~3", "--head", "HEAD", "--mutation", "killed", "--subject", "the goal branch"]
    assert calls[1:] == [["--base", f"HEAD~{back + 1}", "--head", f"HEAD~{back}"] for back in range(3)]


def test_goal_commits_land_in_order(land, real_git):
    land.push_goal([("feat(#7): one", {"one.txt": "1\n"}), ("feat(#7): two", {"two.txt": "2\n"})])
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    (run,) = land.suite_runs()
    main = _git(["rev-parse", "main"], land.work)
    assert {"one.txt", "two.txt"} <= set(run["files"]), "the suite ran on main plus both units"
    assert _git(["rev-parse", f"{run['parent']}^"], land.work) == main and _git(["log", "-1", "--format=%s", run["parent"]], land.work) == "feat(#7): one"
    assert _git(["log", "-1", "--format=%s", run["head"]], land.work) == "feat(#7): two"
    assert ["pr", "merge", "7", "--rebase", "--match-head-commit", land.sha] in land.stub.calls(), "pinned to the PR's head, rebased"
    assert f"on {land.sha[:7]} over main {main[:7]}" in _lines(_body_after(land), "Verified")[-2]
    _clean_exit(land)


def test_main_moving_under_the_goal_is_taken(land, real_git):
    """Main gained a commit since the goal was cut: the units are put on its new tip, and the suite runs there."""
    land.push_goal([("feat(#7): one", {"one.txt": "1\n"}), ("feat(#7): two", {"two.txt": "2\n"})])
    tip = land.advance_main()
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    (run,) = land.suite_runs()
    assert {"other.txt", "one.txt", "two.txt"} <= set(run["files"])
    assert f"over main {tip[:7]}" in _lines(_body_after(land), "Verified")[-2]
    assert _git(["rev-parse", f"{run['parent']}^"], land.work) == tip


def test_a_later_unit_that_conflicts_refuses(land, real_git):
    land.push_goal([("feat(#7): one", {"one.txt": "1\n"}), ("feat(#7): two", {"README.md": "pr\n"})])
    land.advance_main("README.md", "main\n")
    result = land.run("7")
    assert result.returncode != 0 and "PR #7 does not apply cleanly onto main" in result.stderr
    assert not [v for v in land.stub.verbs() if v in (("pr", "edit"), ("pr", "merge"))] and land.suite_runs() == []
    _clean_exit(land)


def test_each_header_meets_its_own_diff(land, real_git):
    """A docs header over code in any one commit (here the middle one) refuses, though the goal's others are feat: the whole
    diff is read under no type, and each commit against its own."""
    land.push_goal([("feat(#7): thing", {"src/other.py": "y = 1\n"}), ("docs(#7): note", {"src/new.py": "x = 1\n"}),
                    ("feat(#7): more", {"src/more.py": "z = 1\n"})])
    result = land.run("7", env=REAL)
    assert result.returncode != 0
    assert "PR #7's header contradicts its diff: the header says docs, but the diff touches src/new.py" in result.stderr
    assert not [v for v in land.stub.verbs() if v in (("pr", "edit"), ("pr", "merge"))]
    _clean_exit(land)


def test_each_message_is_read_for_cites(land):
    """A finding a unit's message cites closes when the goal lands, whichever commit says so: each message is read apart."""
    land.push_goal([("feat(#7): one for govlog 1", {"one.txt": "1\n"}), ("feat(#7): two", {"two.txt": "2\n"})])
    land.world.messages = ["feat(#7): two\n", "feat(#7): one for govlog 1\n"]
    assert land.run("7").returncode == 0
    (cite,) = land.memory.cites
    files = [cite[at + 1] for at, arg in enumerate(cite) if arg == "--file"]
    assert [Path(f).name for f in files] == ["cite-body.txt", "cite-message-0.txt", "cite-message-1.txt"]


def test_the_goal_body_is_one_the_door_reads():
    """What pr-open.sh --open generates is what this door requires: its Verified lines, its Danger lines, and a Decision
    slot the landing replaces, keeping the rulings."""
    units = [pr_open.UnitCommit("a" * 40, "feat(#214): one", "a", "1 passed", "broke it", ["a ruling"])]
    body = pr_open.compose_goal_body("214", ["the line"], units, pr_open.Signals("Harm estimate: 1%", "Authority: none"))
    assert pr_land.check_view("7", _view(body=body)).body == body
    landed = pr_land.landed_body(body, gate="g", outcome=OUTCOME, verdict="v", signals=pr_land.Signals("Harm estimate: 2%", "Authority: none"),
                                 decision="Not held.")
    assert _lines(landed, "Decision") == ["Ruling: a ruling", "Not held."] and "Landing: pending" not in landed
    assert _lines(landed, "Verified")[:2] == ["Suite: 1 passed (unit a)", "Mutation: broke it (unit a)"]


def test_the_governor_resolves_no_hold():
    """Every hold is the maintainer's decision: the door has no way to land one, no label for having done so, and no
    label that marks a flag for a later review (a triggered review happens before landing)."""
    for name in ("check_resolve", "check_cites", "GitSource", "DECIDED_LABEL", "REVIEW_LABEL", "MIN_PART_WORDS", "part"):
        assert not hasattr(pr_land, name), name
    assert "--resolve" not in pr_land.USAGE and not pr_land.parse(["7"]).__dict__.keys() & {"resolve"}


# --- the decisions as functions ----------------------------------------------------------------------------------


def test_mode_is_decided_by_the_code_first():
    args = pr_land.Args("7")
    assert pr_land.decide_mode("7", args, [], False) == "land"
    assert pr_land.decide_mode("7", args, [("b", "s")], False) == "hold"
    assert pr_land.decide_mode("7", pr_land.Args("7", record=True), [], False) == "record"
    assert pr_land.decide_mode("7", pr_land.Args("7", record=True), [("b", "s")], True) == "record"
    with pytest.raises(pr_door.Refusal, match="was held for the maintainer and nothing the code reads holds it now"):
        pr_land.decide_mode("7", args, [], True)


@pytest.mark.parametrize(("body", "held"), [
    (_BODY.replace("Governor: pending", _HELD), True), ("a\nGovernor: held for the maintainer", True),
    (_BODY, False), ("x Governor: held for the maintainer", False), ("", False),
])
def test_a_held_body_is_the_doors(body, held):
    assert pr_land.is_held(body) is held


def test_signals_are_read_as_given():
    text = _outcome(holds=[("b", "raises a cap"), ("e", "adds a scope")], flags=["one", "two"]).rstrip("\n")
    found = pr_land.read_signals("7", text)
    assert found.holds == [("b", "raises a cap"), ("e", "adds a scope")]
    assert found.flags == ["one", "two"] and found.harm.startswith("Harm estimate:") and found.authority.startswith("Authority:")


def test_unreadable_signals_refuse():
    with pytest.raises(pr_door.Refusal, match="printed no signals I can read: 'garbage'"):
        pr_land.read_signals("7", "garbage\n")
    with pytest.raises(pr_door.Refusal, match=f"PR #7's header contradicts its diff: {re.escape(_NO_CODE)}.\n  Republish it with a type"):
        pr_land.read_signals("7", _outcome(refuse=_NO_CODE))


def test_body_writers_keep_the_text_as_it_is():
    body = "x\n\n## Verified\nGate: old\nOutcome: old\n\n## Danger\nGovernor: old\n"
    out = pr_land.body_set(body, "Verified", "Gate", r"a \n b \\ c \t")
    assert out == "x\n\n## Verified\nGate: a \\n b \\\\ c \\t\nOutcome: old\n\n## Danger\nGovernor: old"
    assert pr_land.body_set(body, "Danger", "Gate", "x") is None, "a label under another section is none"
    assert pr_land.body_set(body, "Verified", "Outcome", "new").count("Outcome: new") == 1
    assert pr_land.body_without("a\n## Decision\nRuling: r\n## Danger\nd\n", "Decision") == "a\n## Danger\nd"
    assert pr_land.body_without("a\n## Decision\nRuling: r", "Decision") == "a"


def test_only_the_first_label_is_set():
    body = "## Verified\nGate: one\nGate: two\n"
    assert pr_land.body_set(body, "Verified", "Gate", "new") == "## Verified\nGate: new\nGate: two"


def test_verdicts_and_decisions():
    flags = "touches the sensitive paths src/loom/safety/k.py"
    assert pr_land.verdict_of("land", "") == "landed by governor under docs/protocols/module-routine.md"
    assert pr_land.verdict_of("land", flags) == f"landed by governor under docs/protocols/module-routine.md; review triggers: {flags}"
    assert pr_land.verdict_of("hold", flags) == pr_land.verdict_of("record", "") == "held for the maintainer, who merges (docs/protocols/module-routine.md)"
    assert pr_land.decision_of("land", "", "", "") == "Not held: no decision question applies and no review trigger fired."
    assert pr_land.decision_of("land", "", flags, "") == f"Not held: no decision question applies. Review triggers: {flags}."
    assert pr_land.decision_of("hold", "Hold b: it x.", flags, "") == f"Hold b: it x.\nReview triggers: {flags}."
    assert pr_land.decision_of("record", "", "", "Question: q\n\n") == "Question: q"
    assert pr_land.labels_of("land") == [] and pr_land.labels_of("record") == pr_land.labels_of("hold") == ["--add-label", "needs-maintainer"]
    assert pr_land.flag_sentence_of(["a", " ", "b"]) == "a; b"
    assert pr_land.hold_lines_of([("b", "s"), ("", "")]) == "Hold b: it s."


def test_the_marks_and_caps():
    assert pr_land.PRODUCT_MARK == PRODUCT_MARK and pr_land.TOOLING_MARK == "tooling and not real_inference"
    assert pr_land.MAX_DECISION_WORDS == 300

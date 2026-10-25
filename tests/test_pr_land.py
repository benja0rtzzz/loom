"""scripts/pr_land.py in-process: what the governor's landing door decides, without starting the wrapper.

The decisions are functions (parse, check_args, check_view, read_signals, decide_mode, the body writers), called directly. The door as a whole runs against a `Memory` shell (tests/doors.py): gh, the suite's uv, danger.py's
answer and kinds.py answer from memory; git is answered by a `Scripted` repository (the default `land` fixture) or run
for real in a sandbox clone (a test that asks for `real_git`: drift, conflicts, the real reader of a diff). The suite
groups, the CPU figures and the tooling map are in tests/test_pr_land_suite.py, and the wrapper as a process in
tests/test_pr_doors.py.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

from .doors import (AUTHORITY_DESIGN, AUTHORITY_NONE, BODY, OUTCOME, PRODUCT_MARK, REAL, Land, Memory, ScriptedLand,
                    Stub, clean_env, git as _git, issue_body, land_template_for, outcome_text as _outcome, run_door, worktrees as _worktrees)

pytestmark = pytest.mark.tooling

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT / "scripts"))
import govreport  # noqa: E402
import pr_door  # noqa: E402
import pr_land  # noqa: E402
import pr_open  # noqa: E402

_ROUTINE = _REPO_ROOT / "docs" / "protocols" / "module-routine.md"
_BODY = BODY
_HELD = [{"name": "needs-maintainer"}]  # the label a hold sets, which keeps the PR held
_NOT_HELD = "Not held: no decision question applies."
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
    """Everything the door sent that changes something: a comment, the body, the merge, any call of the API (a branch delete)."""
    return [c for c in land.stub.calls()
            if c[:2] in (["pr", "comment"], ["pr", "edit"], ["pr", "merge"]) or (c[0] == "api" and c[1] != "graphql")]


def _body_after(land) -> str:
    (edit,) = [c for c in land.stub.calls() if c[:2] == ["pr", "edit"]]
    assert edit[2] == "7" and edit[3] == "--body"
    return edit[4]


def _squash(land) -> list[str]:
    """The one `gh pr merge` the landing made, as sent."""
    (merge,) = [c for c in land.stub.calls() if c[:2] == ["pr", "merge"]]
    return merge


def _files_beside_the_log(land) -> dict[str, str]:
    """What the door left beside the governor log (where landing-cpu.jsonl goes), by name."""
    return {path.name: path.read_text() for path in land.stub.govlog.parent.glob("*") if path.is_file() and path.name != land.stub.govlog.name}


def _ready(result) -> list[str]:
    """The maintainer's command a hold prints, as the shell would split it."""
    (line,) = [line.strip() for line in result.stdout.splitlines() if line.strip().startswith("gh pr merge")]
    return shlex.split(line)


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
    return json.dumps({"commits": [{"oid": "a"}], "baseRefName": "main", "mergeable": "MERGEABLE", "title": "goal(#7): t", "labels": [],
                       "url": "https://github.com/o/r/pull/7", "headRefOid": "a" * 40, "statusCheckRollup": [], "body": BODY, **overrides})


@pytest.mark.parametrize(("overrides", "needle"), [
    ({"commits": []}, "PR #7 has 0 commits; a goal's PR holds at least one unit commit."),
    ({"commits": None}, "has 0 commits"),
    ({"baseRefName": "develop"}, "PR #7 targets 'develop', not main."),
    ({"baseRefName": None}, "targets 'null', not main."),
    ({"title": ""}, "PR #7 reports no title: the squash commit's subject is the PR's title."),
    ({"title": None}, "reports no title"),
    ({"title": "  "}, "reports no title"),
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
    ({"body": BODY.replace("## Decision", "## Decided")}, "lacks the first line `Refs #N`, a '## Decision' section, or a line under the '## Verified' after it"),
    ({"body": BODY.replace("## Verified", "## Checked")}, "pr-open.sh did not write it"),
    ({"body": BODY.replace("\npending (pr-land.sh runs the suite on main plus the goal branch)", "")}, "pr-open.sh did not write it"),
    ({"body": BODY.replace("\npending (pr-land.sh runs", "\n\npending (pr-land.sh runs")}, "pr-open.sh did not write it"),
    ({"body": BODY.replace("## Verified", "## Danger\nGovernor: pending\n\n## Verified")}, "pr-open.sh did not write it"),
    ({"body": "## Verified\nx\n\n## Decision\nLanding: pending"}, "pr-open.sh did not write it"),
    ({"body": BODY.replace(BODY.split("## Decision\n")[1].split("\n\n## Verified")[0], "")}, "pr-open.sh did not write it"),  # an empty Decision
], ids=lambda value: value if isinstance(value, str) and len(value) < 30 else None)
def test_check_view_refuses(overrides, needle):
    with pytest.raises(pr_door.Refusal) as caught:
        pr_land.check_view("7", _view(**overrides))
    assert needle in caught.value.message


def test_check_view_reads_a_good_one():
    found = pr_land.check_view("7", _view(labels=[{"name": "x"}, {"name": "needs-maintainer"}], statusCheckRollup=[
        {"name": "test", "conclusion": "SUCCESS"}, {"context": "ci/x", "state": "SUCCESS"}], body=BODY + "\n\n"))
    assert (found.sha, found.title, found.held, found.repo, found.body) == ("a" * 40, "goal(#7): t", True, "o/r", BODY)
    plain = pr_land.check_view("7", _view(labels=None, url="https://example.com/not-a-pr"))
    assert (plain.held, plain.repo) == (False, ""), "no label, no URL of a PR: neither is held against the door until a hold needs the repository"
    assert pr_land.check_view("7", _view(labels=[{"name": "x"}, "text", None])).held is False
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
    _BODY.replace("## Decision", "## Decided"),
    _BODY.replace("## Verified", "## Checked"),
], ids=["prose", "no Decision", "no Verified"])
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
    assert "gh: boom" in result.stderr, "gh's own words come first, so the refusal says what happened"
    assert _writes(land) == []


@pytest.mark.parametrize("said", ["HTTP 401: Bad credentials (https://api.github.com/graphql)\nTry authenticating with:  gh auth login",
                                  "Post \"https://api.github.com/graphql\": context deadline exceeded", "i/o timeout"],
                         ids=["revoked credential", "timeout", "network"])
def test_a_failing_gh_read_says_why(land, said):
    """A credential revoked, a request timed out: gh's words reach the governor, the door says it could not read, and nothing is
    written, merged or left behind."""
    shell = Memory(land.stub, clean_env(land.stub.env()), cwd=land.work, world=land.world)
    answer = shell.run
    shell.run = lambda argv, **kw: pr_door.Proc(1, "", said + "\n") if argv[:3] == [shell.gh_bin, "pr", "view"] else answer(argv, **kw)
    result = run_door(pr_land, ["7", "--outcome", OUTCOME], shell)
    assert result.returncode == 1 and said in result.stderr and "pr-land: could not read PR #7." in result.stderr
    assert _writes(land) == [] and land.suite_runs() == [] and _files_beside_the_log(land) == {}
    _clean_exit(land)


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
    ("no_title", lambda l: l.set_view(title=""), [], "reports no title"),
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
    # A PR the door held (it carries the hold label) lands through the maintainer's merge, never through a plain landing.
    ("held_then_plain", lambda l: l.set_view(labels=_HELD), [], "was held for the maintainer and nothing the code reads holds it now"),
    ("held_among_labels", lambda l: l.set_view(labels=[{"name": "rework"}, *_HELD]), [],
     "was held for the maintainer and nothing the code reads holds it now"),
    # A hold prints a command the maintainer runs for the repository: a PR whose URL names none cannot be held.
    ("hold_without_a_repository", lambda l: (l.set_view(url="not a url"), l.stub.outcome.write_text(_outcome(holds=[("b", "s")]))), [],
     "reports no repository URL"),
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
    assert _files_beside_the_log(land) == {}, "a refused landing leaves no description and no CPU figure: main moving included"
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
    assert _squash(land)[:3] == ["pr", "merge", "7"] and _squash(land)[-2:] == ["--match-head-commit", land.sha]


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


def _decided_lines() -> list[str]:
    """The Decided lines the default body carries, which a landing keeps as they are."""
    return _lines(_BODY, "Decided")


def _description(land) -> str:
    """The text a landing of the default PR leaves: the Decided lines kept, the slot and the Verified line filled."""
    verified = (f"suite green (3 passed in 0.01s) on {land.sha[:7]} over main {land.world.tip[:7]}; tooling tests not run: "
                f"no changed path is a tooling trigger. {OUTCOME} tooling=- product=1.5")
    return _BODY.replace("Landing: pending (pr-land.sh writes it)", _NOT_HELD).replace("pending (pr-land.sh runs the suite on main plus the goal branch)", verified)


def test_landing_squashes_the_description(land):
    """An unheld PR lands as ONE squash commit: its subject the PR's title, its message the body the landing leaves in the PR (one
    text, never a second copy), pinned to the head the suite tested; and no branch is deleted, local or remote."""
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    assert result.stderr == "" and "PR #7 landed as one squash commit." in result.stdout
    body = _body_after(land)
    assert _squash(land) == ["pr", "merge", "7", "--squash", "--subject", "goal(#214): the thing", "--body", body, "--match-head-commit", land.sha]
    assert body == _description(land), "the Decided lines as typed (backslashes, #12), the slot filled, the one Verified line"
    assert body.split("\n")[0] == _squash(land)[7].split("\n")[0] == "Refs #214", "`Refs #N` stays the first line, in the PR and in the squash message"
    assert [w[:2] for w in _writes(land)] == [["pr", "merge"], ["pr", "edit"]], "the merge goes first: a merge gh refuses leaves the body alone"
    assert not [c for c in land.stub.calls() if c[0] == "api" and c[1] != "graphql"], "the goal's branch stays on origin"
    assert not any({"--delete-branch", "DELETE"} & set(argv) for argv in land.memory.ran if argv[0] == land.memory.gh_bin)
    assert not any({"push", "branch"} & set(argv) for argv in land.memory.ran if argv[0] == "git"), "no branch is pushed or deleted, local or remote"
    assert _label_args(land) == [], "a plain landing sets no label"
    assert _files_beside_the_log(land).keys() == {"landing-cpu.jsonl"}, "a landing leaves no description file: the commit holds it"
    assert ("pr", "comment") not in land.stub.verbs(), "the outcome is in the body, not a comment"


def test_signals_print_to_the_governor(land):
    """Authority, harm, the review triggers and a group over its CPU share are the governor's to read, in the landing's output, and
    reach no body: the squash commit holds the description alone."""
    land.stub.outcome.write_text(_outcome(flags=["touches the sensitive paths src/loom/audit/a.py"]))
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    assert "  signals: Authority: none (a stub)" in result.stdout and "Harm estimate: 0.0% against a line of 99.0% (a stub)" in result.stdout
    assert "  triggers: touches the sensitive paths src/loom/audit/a.py" in result.stdout
    body = _body_after(land)
    assert body == _description(land) and "Authority" not in body and "Harm" not in body and "sensitive" not in body and "Governor" not in body
    assert _squash(land)[7] == body


def test_land_writes_outcome_to_body(land):
    result = land.run("7", env=REAL)
    assert result.returncode == 0, result.stderr
    body = _body_after(land)
    assert _lines(body, "Verified") == [f"suite green (3 passed in 0.01s) on {land.sha[:7]} over main {land.world.tip[:7]}; tooling tests not run: "
                                        f"no changed path is a tooling trigger. {OUTCOME} tooling=- product=1.5"]
    assert _lines(body, "Decision") == [_NOT_HELD] and "Landing: pending" not in body
    assert _lines(body, "What Loom now does") == _lines(_BODY, "What Loom now does") and body.startswith("Refs #214\n")
    # The signals are read again over the commit as it lands, and the Outcome's mutation is an input.
    assert "Harm estimate: 26.9% against a line of 99.0% (contracts_or_config=0 churn=0 feature=1 mutation_unproven=0; scripts/danger-fit.json)" in result.stdout
    assert AUTHORITY_NONE in result.stdout


def test_a_dry_run_writes_nothing(land):
    result = land.run("7", "--dry-run")
    assert result.returncode == 0, result.stderr
    assert "dry run" in result.stdout and "(land). Would:" in result.stdout and "/10" not in result.stdout, "the mode, no rank"
    assert f"  verified: suite green (3 passed in 0.01s) on {land.sha[:7]}" in result.stdout and OUTCOME + " tooling=- product=1.5" in result.stdout
    assert f"  decision: {_NOT_HELD}" in result.stdout
    assert "signals: Authority: none" in result.stdout and "Harm estimate: 0.0% against a line of 99.0%" in result.stdout
    assert f"  merge:   gh pr merge 7 --squash --subject 'goal(#214): the thing' --body <the description above> --match-head-commit {land.sha}\n" in result.stdout
    assert "--rebase" not in result.stdout and "DELETE" not in result.stdout
    assert len(land.suite_runs()) == 1, "a dry run still runs the suite"
    assert _writes(land) == [] and _files_beside_the_log(land) == {}
    verbs = land.stub.verbs()
    assert ("pr", "view") in verbs and ("pr", "diff") in verbs
    assert ("pr", "comment") not in verbs and ("pr", "merge") not in verbs


def test_a_forks_branch_is_no_concern(land):
    """The door deletes no branch, so a PR from a fork is landed as any other: no API call, no flag about its head."""
    land.set_view(headRefName="from-a-fork", isCrossRepository=True)
    assert land.run("7").returncode == 0
    assert _squash(land)[3] == "--squash" and not [c for c in land.stub.calls() if c[0] == "api" and c[1] != "graphql"]


@pytest.mark.parametrize("said", ["HTTP 401: Bad credentials", "Post \"https://api.github.com/graphql\": context deadline exceeded",
                                  "Head branch was modified. Review the latest commits and try again.", "Pull request is not mergeable"],
                         ids=["revoked credential", "timeout", "head moved", "not mergeable"])
def test_a_refused_merge_writes_nothing(land, said):
    """gh failing at the merge: its words reach the governor and the door says it wrote nothing and to look before a rerun. No
    body edit (the edit budget stays whole for the rerun), no label, no description file, no CPU figure kept."""
    shell = Memory(land.stub, clean_env(land.stub.env()), cwd=land.work, world=land.world)
    answer = shell.run
    shell.run = lambda argv, **kw: pr_door.Proc(1, "", said + "\n") if argv[:3] == [shell.gh_bin, "pr", "merge"] else answer(argv, **kw)
    result = run_door(pr_land, ["7", "--outcome", OUTCOME], shell)
    assert result.returncode == 1 and said in result.stderr
    assert "gh pr merge failed (exit 1, above): nothing was written. Look at PR #7 before rerunning" in result.stderr
    assert ("pr", "edit") not in land.stub.verbs() and "landed" not in result.stdout
    assert _files_beside_the_log(land) == {}, "no CPU figure, no description"
    _clean_exit(land)
    again = land.run("7")
    assert again.returncode == 0 and ("pr", "edit") in land.stub.verbs(), "the rerun lands: nothing of the failed run is in its way"


def test_a_gh_that_never_answers_is_stopped(tmp_path, monkeypatch):
    """A gh that hangs (no network) is killed after GH_SECONDS and the door says so, in the words of a failed call: exit 124."""
    slow = tmp_path / "slow-gh"
    slow.write_text("#!/bin/sh\nexec sleep 30\n")
    slow.chmod(0o755)
    monkeypatch.setattr(pr_door, "GH_SECONDS", 0.3)
    began = time.monotonic()
    done = pr_door.Shell(env={"GH": str(slow), "PATH": "/usr/bin:/bin"}).gh("pr", "merge", "7")
    assert done.returncode == 124 and "no answer in 0.3 s, stopped (it may have done its work: look before rerunning)" in done.stderr
    assert time.monotonic() - began < 10


def test_a_body_edit_after_merge_is_said(land):
    """The merge went through and carries the description: a body edit gh refuses then is said, as what it is, and the landing's
    record (CPU figures, citations) is still kept."""
    result = run_door(pr_land, ["7", "--outcome", OUTCOME], _failing(land, "pr", "edit"))
    assert result.returncode == 1 and "gh: boom" in result.stderr
    assert "PR #7 landed, and its commit carries the description, but its body could not be rewritten to match: set it by hand." in result.stderr
    assert "PR #7 landed as one squash commit." in result.stdout and _squash(land)[6] == "--body"
    assert _files_beside_the_log(land).keys() == {"landing-cpu.jsonl"}


def test_no_body_no_merge(land):
    """A hold whose body gh refuses to write: nothing is merged, no description file is left, and the label is not set."""
    land.stub.outcome.write_text(_outcome(holds=[("b", "raises a cap")]))
    result = run_door(pr_land, ["7", "--outcome", OUTCOME], _failing(land, "pr", "edit"))
    assert result.returncode == 1 and "could not write PR #7's body and labels — nothing was merged." in result.stderr
    assert "gh: boom" in result.stderr and ("pr", "merge") not in land.stub.verbs()
    assert _files_beside_the_log(land) == {}, "the description file went with the failed edit"


def test_an_unwritable_file_is_said(land):
    """A hold whose description file cannot be written (the log's folder is a file): nothing is written, no body, no label."""
    land.stub.outcome.write_text(_outcome(holds=[("b", "raises a cap")]))
    land.stub.govlog.parent.write_text("not a folder")
    result = land.run("7")
    assert result.returncode == 1 and "could not write the description to" in result.stderr and "nothing was written" in result.stderr
    assert _writes(land) == []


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
    questions = _lines(_body_after(land), "Decision")
    assert questions and all(q.startswith("Hold e: it ") and q.endswith("auth.py.") for q in questions), questions
    assert "  triggers: " in result.stdout and "outside host" in result.stdout and "outside host" not in _body_after(land), "the trigger goes to the governor"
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
    result = land.run("7", "--record", "--decision-file", _decision(land), env=REAL)
    assert result.returncode == 0, result.stderr
    assert "recorded; it waits for the maintainer" in result.stdout
    assert len(land.suite_runs()) == 1, "every check a landing makes still runs"
    assert [w[:3] for w in _writes(land)] == [["pr", "edit", "7"]], "no merge, no branch delete"
    body = _body_after(land)
    assert _lines(body, "Decision") == ["Hold c: it changes the decision text of DESIGN.md.", *_DECISION.splitlines()]
    assert AUTHORITY_DESIGN in result.stdout and "Authority" not in body, "the authority goes to the governor"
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
    result = land.run("7", env=REAL)
    assert result.returncode == 0, result.stderr
    assert "do not land" not in result.stderr
    assert AUTHORITY_NONE in result.stdout
    assert "Harm estimate: not computed (history=false; the holds and flags alone decide; scripts/danger-fit.json)" in result.stdout
    assert _lines(_body_after(land), "Decision") == [_NOT_HELD]
    assert ("pr", "merge") in land.stub.verbs() and _label_args(land) == [] and "  triggers:" not in result.stdout


# --- two outcomes: land, hold; what danger.py flags goes to the governor and labels nothing --------------------


def _say(land, **answer) -> None:
    """What the stubbed danger.py answers to `outcome`: the harm and authority lines, holds, flags."""
    land.stub.outcome.write_text(_outcome(**answer))


def _landed(land, result, sentence: str) -> None:
    """A landing with review triggers: the Decision says what any landing says, the triggers print to the governor and reach no
    body or label (their review happened before landing)."""
    body = _body_after(land)
    assert f"  triggers: {sentence}\n" in result.stdout and "PR #7 landed as one squash commit." in result.stdout
    assert body == _description(land) and sentence not in body and _squash(land)[7] == body
    assert _label_args(land) == [], "a trigger is listed, and no label marks it: its review happens before landing"
    assert _squash(land)[3] == "--squash"


@pytest.mark.parametrize(("flags", "sentence"), [
    (["touches the sensitive paths src/loom/audit/a.py"], "touches the sensitive paths src/loom/audit/a.py"),
    (["removes or changes the test cases test_x in tests/test_a.py", "removes the ADR citation ADR 0004 from src/x.py"],
     "removes or changes the test cases test_x in tests/test_a.py; removes the ADR citation ADR 0004 from src/x.py"),
], ids=["one flag", "two flags"])
def test_a_flag_is_printed_and_lands(land, flags, sentence):
    """Whatever danger.py flags is printed to the governor, the sentences in one, in the order it gave them; the PR lands, and
    no label is set and no body carries it."""
    _say(land, flags=flags)
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    _landed(land, result, sentence)


def test_backslashes_reach_the_description(land):
    """A Decided line may hold `\\n`, `\\t` or `\\\\` and a `#N`, a path or a case name the same: the description takes them as they
    are, not as the escapes `awk -v` would read, and the squash message is that text."""
    decided = [r"- a line with `\n`, `\t` and `\\` in it, and C:\dir", "- and a reference to #12, which closes nothing"]
    land.stub.set_issue(body=issue_body(decided=decided))
    assert land.run("7").returncode == 0
    body = _body_after(land)
    assert _lines(body, "Decided") == decided and _lines(body, "Decision") == [_NOT_HELD]
    assert _squash(land)[7] == body


def test_a_sensitive_path_is_printed(land):
    land.push_head(extra={"src/loom/safety/k.py": "x = 1\n"})
    result = land.run("7", env=REAL)
    assert result.returncode == 0
    _landed(land, result, "touches the sensitive paths src/loom/safety/k.py")


def test_a_landing_keeps_decided_lines(land):
    """Every landing leaves its Decision: the goal report reads the sentence, and the Decided lines, a section of their own, stay."""
    assert land.run("7").returncode == 0
    assert _lines(_body_after(land), "Decision") == [_NOT_HELD] and _lines(_body_after(land), "Decided") == _decided_lines()


def test_a_goal_with_no_decided_lines_lands(land):
    """The Decision is the landing's sentence alone, and the body has no `## Decided` section."""
    land.stub.set_issue(body=issue_body())
    land.set_view(body=_BODY.replace("## Decided\n" + "\n".join(_decided_lines()) + "\n\n", ""))
    assert land.run("7").returncode == 0
    assert _lines(_body_after(land), "Decision") == [_NOT_HELD] and "## Decided" not in _body_after(land)


def test_a_late_decision_reaches_main(land):
    """The landing reads the issue's Decided lines again when it writes the body: one added after `--open` is in the squash message
    (and the PR's), one taken out is not, and the Decision keeps the landing's lines alone."""
    land.stub.set_issue(body=issue_body(decided=[_decided_lines()[1], "- decided at the demo: ship it"]))
    assert land.run("7").returncode == 0
    body = _body_after(land)
    assert _lines(body, "Decided") == [_decided_lines()[1], "- decided at the demo: ship it"]
    assert _squash(land)[7] == body and "the door deletes no branch" not in body and _lines(body, "Decision") == [_NOT_HELD]


def test_a_late_decided_section_appears(land):
    """A body opened with no `## Decided` section gets one when the issue gained a decision since."""
    land.set_view(body=_BODY.replace("## Decided\n" + "\n".join(_decided_lines()) + "\n\n", ""))
    assert land.run("7").returncode == 0
    body = _body_after(land)
    assert _lines(body, "Decided") == _decided_lines() and body.index("## Decided") < body.index("## Decision")


def test_the_issue_unread_nothing_lands(land):
    """The Decided lines come from the goal issue: one gh cannot show stops the landing before the suite, the merge and any write."""
    result = run_door(pr_land, ["7", "--outcome", OUTCOME], _failing(land, "issue", "view"))
    assert result.returncode == 1 and "could not read goal #214" in result.stderr
    assert land.suite_runs() == [] and _writes(land) == [] and _files_beside_the_log(land) == {}
    _clean_exit(land)


def test_a_closing_decision_stops_it(land):
    """A decision added to the issue after `--open` is main's message: a closing keyword in it would close an issue at the merge."""
    land.stub.set_issue(body=issue_body(decided=["- this one fixes #12"]))
    result = land.run("7")
    assert result.returncode == 1 and "GitHub would close that issue" in result.stderr and "fixes #12" in result.stderr
    assert _writes(land) == [] and _files_beside_the_log(land) == {}


def test_harm_over_the_line_is_printed(land):
    land.stub.set_fit(line=0.1)
    result = land.run("7", env=REAL)
    assert result.returncode == 0
    _landed(land, result, "its estimated harm is 26.9%, over the line of 10.0%")


# a hold: nothing merges, the PR is labelled and the Decision gives one plain sentence per reason
_HOLDS = [("b", "raises the tooling budget from 170 s to 200 s"), ("e", "adds a Google OAuth scope in connectors/adapters/gmail/auth.py")]
_HOLD_LINES = [f"Hold {k}: it {s}." for k, s in _HOLDS]


def _held_description(land) -> str:
    """The text a hold leaves: the Decided lines kept, the slot replaced by the hold lines, the Verified line filled."""
    return _description(land).replace(_NOT_HELD, "\n".join(_HOLD_LINES))


def test_a_hold_prints_the_command(land):
    """A hold merges nothing. The description goes to a file beside the governor log, the same text the PR's body now holds, and the
    command the maintainer runs squash-merges it under the PR's title, pinned to the head the suite tested."""
    _say(land, holds=_HOLDS, flags=["a flag"])
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    assert "PR #7 held for the maintainer" in result.stdout
    assert len(land.suite_runs()) == 1, "a hold runs every check a landing runs"
    assert [w[:3] for w in _writes(land)] == [["pr", "edit", "7"]], "no merge, no branch delete"
    body = _body_after(land)
    assert body == _held_description(land) and _lines(body, "Decision") == [*_HOLD_LINES]
    (name, text), = _files_beside_the_log(land).items()
    assert name == "landing-o-r-7.md" and text == body, "the file is the description exactly: one text, never a second copy"
    assert text.split("\n")[0] == "Refs #214", "`Refs #N` stays the first line of the maintainer's squash message too"
    assert _ready(result) == ["gh", "pr", "merge", "7", "-R", "o/r", "--squash", "--subject", "goal(#214): the thing",
                              "--body-file", str(land.stub.govlog.parent / "landing-o-r-7.md"), "--match-head-commit", land.sha]
    assert "  Hold b: it raises the tooling budget from 170 s to 200 s." in result.stdout
    assert "  triggers: a flag" in result.stdout and "a flag" not in body, "a flag goes to the governor, never to the body"
    assert _label_args(land) == ["--add-label", "needs-maintainer"]


def test_a_title_is_quoted_for_a_shell(land):
    """The ready command is typed into a shell: a title with quotes, a dollar sign or a backtick comes back as the title."""
    title = "goal(#214): it's \"quoted\" $HOME `date` \\n"
    _say(land, holds=_HOLDS)
    land.set_view(title=title)
    result = land.run("7")
    assert _ready(result)[8] == title and _ready(result)[7] == "--subject"
    assert land.stub.govlog.parent.joinpath("landing-o-r-7.md").read_text() == _body_after(land)


def test_a_hold_with_no_flag_has_one_label(land):
    _say(land, holds=_HOLDS)
    assert land.run("7").returncode == 0
    assert _label_args(land) == ["--add-label", "needs-maintainer"]


def test_a_flagged_record_has_one_label(land):
    _say(land, flags=["a flag"])
    dry = land.run("7", "--record", "--decision-file", _decision(land), "--dry-run")
    assert dry.returncode == 0 and "labels:  --add-label needs-maintainer\n" in dry.stdout and "triggers: a flag" in dry.stdout
    assert land.run("7", "--record", "--decision-file", _decision(land)).returncode == 0
    assert _label_args(land) == ["--add-label", "needs-maintainer"]
    assert "a flag" not in _body_after(land)


def test_a_hold_dry_run_writes_nothing(land):
    _say(land, holds=_HOLDS)
    result = land.run("7", "--dry-run")
    assert result.returncode == 0, result.stderr
    assert all(f"  decision: {line}" in result.stdout for line in _HOLD_LINES)
    described = land.stub.govlog.parent / "landing-o-r-7.md"
    assert f"  write:   {described}\n" in result.stdout and "record:  the maintainer then runs: gh pr merge 7 -R o/r --squash" in result.stdout
    assert "labels:  --add-label needs-maintainer" in result.stdout and _writes(land) == [] and _files_beside_the_log(land) == {}


def test_a_hold_rerun_rewrites_its_part(land):
    """A hold is rerun (the unit was amended, or the questions changed): the `## Decision` and the Verified line are replaced, the Decided
    lines and the label stay, and the description file is the new body."""
    _say(land, holds=_HOLDS[:1])
    assert land.run("7").returncode == 0
    first = _body_after(land)
    land.set_view(body=first, labels=_HELD)
    _say(land, holds=_HOLDS)
    assert land.run("7").returncode == 0
    second = [c for c in land.stub.calls() if c[:2] == ["pr", "edit"]][-1][4]
    assert second == _held_description(land) and _lines(second, "Decision") == [*_HOLD_LINES]
    assert land.stub.govlog.parent.joinpath("landing-o-r-7.md").read_text() == second
    assert second.count("Hold b:") == 1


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
                ["Hold b: it raises the tooling budget from 170 s to 200 s."]),
    "b prose": ({"docs/protocols/x.md": "words\n"}, {}, ["Hold b: it changes how we work in docs/protocols/x.md."]),
    "c": ({"DESIGN.md": "new rules\n"}, {}, ["Hold c: it changes the decision text of DESIGN.md."]),
}


@pytest.mark.parametrize("case", list(_REAL_HOLDS))
def test_the_reader_holds_what_it_names(land, case):
    files, on_main, lines = _REAL_HOLDS[case]
    if on_main:
        _in_main(land, on_main)
    land.push_head(extra=files)
    result = land.run("7", env=REAL)
    assert result.returncode == 0, result.stderr
    assert "held for the maintainer" in result.stdout and ("pr", "merge") not in land.stub.verbs()
    assert _lines(_body_after(land), "Decision") == [*lines]


# what the reader flags for a review, and the door lists: the schema, a dependency, referee code. None holds the PR.
_REAL_TRIGGERS = {
    "the schema": ({"src/loom/contracts/m.py": "x = 1\n"}, "changes the schema in src/loom/contracts/m.py"),
    "a dependency": ({"pyproject.toml": '[project]\nname = "x"\ndependencies = ["ruff>=0.5"]\n'},
                     "changes referee code in pyproject.toml; changes dependencies in pyproject.toml: adds ruff>=0.5; and other entries of the file"),
    "referee code": ({"scripts/x.sh": "echo\n"}, "changes referee code in scripts/x.sh"),
}


@pytest.mark.parametrize("case", list(_REAL_TRIGGERS))
def test_the_reader_prints_what_it_flags(land, case):
    files, sentence = _REAL_TRIGGERS[case]
    land.push_head(extra=files)
    result = land.run("7", env=REAL)
    assert result.returncode == 0, result.stderr
    _landed(land, result, sentence)


# --- --record: a hold of the governor's own ----------------------------------------------------------------------


def test_record_writes_decision(land):
    result = land.run("7", "--record", "--decision-file", _decision(land))
    assert result.returncode == 0, result.stderr
    assert "recorded; it waits for the maintainer" in result.stdout
    assert len(land.suite_runs()) == 1, "every check a landing makes still runs"
    assert [w[:3] for w in _writes(land)] == [["pr", "edit", "7"]], "no merge, no branch delete"
    body = _body_after(land)
    assert _lines(body, "Decision") == [*_DECISION.splitlines()]
    assert "pending" not in "\n".join(_lines(body, "Decision")) and "Landing:" not in body
    assert _lines(body, "Verified") == [f"suite green (3 passed in 0.01s) on {land.sha[:7]} over main {land.world.tip[:7]}; tooling tests not run: "
                                        f"no changed path is a tooling trigger. {OUTCOME} tooling=- product=1.5"]
    (name, text), = _files_beside_the_log(land).items()
    assert (name, text) == ("landing-o-r-7.md", body), "the record is held like a hold: its description is written for the maintainer's merge"
    assert _ready(result)[1:9] == ["pr", "merge", "7", "-R", "o/r", "--squash", "--subject", "goal(#214): the thing"]
    assert _ready(result)[9:] == ["--body-file", str(land.stub.govlog.parent / name), "--match-head-commit", land.sha]


def test_record_keeps_the_decided_lines(land):
    result = land.run("7", "--record", "--decision-file", _decision(land))
    assert result.returncode == 0, result.stderr
    body = _body_after(land)
    assert body.count("## Decision") == 1 and "pending" not in body.split("## Verified")[0]
    assert body.split("## Verified")[0].endswith(_DECISION.strip() + "\n\n")
    assert body.startswith("Refs #214\n\n## What Loom now does\n- the first checklist line\n\n## Decided\n" + "\n".join(_decided_lines())
                           + "\n\n## Decision\nQuestion: ")


def test_a_decision_is_one_paragraph(land):
    """The landing's lines are all of `## Decision`, so a rerun finds them: a blank line of the decision file is dropped."""
    spaced = _DECISION.replace("\nContext", "\n\n\nContext")
    assert land.run("7", "--record", "--decision-file", _decision(land, spaced)).returncode == 0
    assert _lines(_body_after(land), "Decision") == [*_DECISION.splitlines()]
    assert "\n\n\n" not in _body_after(land)


def test_record_holds_any_pr(land):
    # The governor's hold: a PR no class, authority or harm reaches is recorded all the same.
    result = land.run("7", "--record", "--decision-file", _decision(land))
    assert result.returncode == 0, result.stderr
    assert "recorded; it waits for the maintainer" in result.stdout
    assert [w[:3] for w in _writes(land)] == [["pr", "edit", "7"]], "no merge, no branch delete"
    assert _lines(_body_after(land), "Decision") == [*_DECISION.splitlines()]


def test_record_dry_run_writes_nothing(land):
    result = land.run("7", "--record", "--decision-file", _decision(land), "--dry-run")
    assert result.returncode == 0, result.stderr
    assert "record:  the maintainer then runs: gh pr merge 7 -R o/r --squash --subject 'goal(#214): the thing' --body-file" in result.stdout
    assert _writes(land) == [] and _files_beside_the_log(land) == {}


def test_a_record_still_runs_the_checks(land):
    land.push_head(fail=True)
    result = land.run("7", "--record", "--decision-file", _decision(land))
    assert result.returncode != 0 and "the suite fails on PR #7" in result.stderr
    assert _writes(land) == []


def test_crlf_in_a_decision_reaches_no_body(land):
    """A decision file with CRLF line ends lands as the LF one: the Decision the body keeps has no carriage return."""
    result = land.run("7", "--record", "--decision-file", _decision(land, _DECISION.replace("\n", "\r\n")))
    assert result.returncode == 0, result.stderr
    assert "\r" not in _body_after(land) and "\r" not in _files_beside_the_log(land)["landing-o-r-7.md"]
    assert _lines(_body_after(land), "Decision") == [*_DECISION.splitlines()]


# --- a goal's PR: several unit commits land together, on main's tip as it is ------------------------------------


def _danger_calls(land) -> list[list[str]]:
    """The arguments of each `danger.py outcome` the landing asked, in order."""
    return [argv[2:] for argv in land.memory.ran if argv[1:2] == ["outcome"]]


def test_one_commit_is_read_by_header(land):
    assert land.run("7").returncode == 0
    assert _danger_calls(land) == [["--base", "HEAD~1", "--head", "HEAD", "--mutation", "killed"]]


def test_a_goal_commit_has_no_type(land):
    """The commit a goal folds into is typed `goal`, as its PR is: it is one diff under no type, with no header of its own to read."""
    land.world.subject = "goal(#7): thing"
    assert land.run("7").returncode == 0
    assert _danger_calls(land) == [["--base", "HEAD~1", "--head", "HEAD", "--mutation", "killed", "--subject", "the goal branch"]]


def test_an_unreadable_subject_lands_nothing(land):
    """A git that cannot say the commit's subject fails the landing closed: it is not read under a header it was never shown."""
    shell = Memory(land.stub, clean_env(land.stub.env()), cwd=land.work, world=land.world)
    answer = shell.run
    shell.run = lambda argv, **kw: pr_door.Proc(128, "", "fatal: bad revision 'HEAD'\n") if "--format=%s" in argv else answer(argv, **kw)
    result = run_door(pr_land, ["7", "--outcome", OUTCOME], shell)
    assert result.returncode == 128 and "fatal: bad revision" in result.stderr
    assert _writes(land) == [] and not [argv for argv in shell.ran if argv[1:2] == ["outcome"]]


def test_a_goal_header_over_code_lands(land, real_git):
    """The real reader refuses a header whose type its diff contradicts, and `goal` is no type of code: the folded commit is read
    under none, so a goal that changes code lands, and a unit's `docs` header over code still does not."""
    land.push_head(subject="goal(#7): thing", extra={"src/new.py": "x = 1\n"})
    result = land.run("7", env=REAL)
    assert result.returncode == 0, result.stderr
    assert "header contradicts" not in result.stderr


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
    assert _squash(land)[-2:] == ["--match-head-commit", land.sha], "pinned to the PR's head, and one squash commit for the goal's several"
    assert f"on {land.sha[:7]} over main {main[:7]}" in _lines(_body_after(land), "Verified")[0]
    _clean_exit(land)


def test_main_moving_under_the_goal_is_taken(land, real_git):
    """Main gained a commit since the goal was cut: the units are put on its new tip, and the suite runs there."""
    land.push_goal([("feat(#7): one", {"one.txt": "1\n"}), ("feat(#7): two", {"two.txt": "2\n"})])
    tip = land.advance_main()
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    (run,) = land.suite_runs()
    assert {"other.txt", "one.txt", "two.txt"} <= set(run["files"])
    assert f"over main {tip[:7]}" in _lines(_body_after(land), "Verified")[0]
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


@pytest.mark.parametrize("decided", [[], ["- one"], ["- one", r"- two \n and #12", "  - three"]], ids=["none", "one", "three"])
def test_the_goal_body_is_one_the_door_reads(decided):
    """What pr-open.sh --open generates is what this door requires: a `## Decision` that is the slot it replaces, the real decisions
    in a `## Decided` of their own (the issue's, whatever they are when it lands), and the one line under Verified; and a rerun finds
    what the first run wrote."""
    body = pr_open.compose_goal_body("214", ["the line"], decided)
    assert pr_land.check_view("7", _view(body=body)).body == body
    landed = pr_land.landed_body(body, "all green", "Not held.", decided)
    assert _lines(landed, "Decision") == ["Not held."] and _lines(landed, "Decided") == decided and "Landing: pending" not in landed
    assert _lines(landed, "Verified") == ["all green"] and landed.startswith("Refs #214\n\n## What Loom now does\n- the line\n\n")
    assert ("## Decided" in landed) is bool(decided) and (not decided or landed.index("## Decided") < landed.index("## Decision"))
    again = pr_land.landed_body(landed, "green again", "Hold b: it x.\nHold c: it y.", [*decided, "- more"])
    assert again == pr_land.landed_body(body, "green again", "Hold b: it x.\nHold c: it y.", [*decided, "- more"])
    assert _lines(again, "Decided") == [*decided, "- more"]
    assert pr_land.landed_body(landed, "green again", "d", []) == pr_land.landed_body(body, "green again", "d", []) and "## Decided" not in pr_land.landed_body(landed, "v", "d", [])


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


def test_landed_body_keeps_the_text_as_it_is():
    """The landing replaces three places, `## Decided`, `## Decision` and the one line under Verified, and touches nothing else:
    not the first line, not a section a person added, not a backslash or a `#N`, not the text added under Verified."""
    body = ("Refs #7\n\n## What Loom now does\n- a\n\n## Notes\nkept\n\n## Decided\n- old\n\n## Decision\nLanding: pending\n\n"
            "## Verified\npending\nAlso govlog 2.\n```\nopen")
    out = pr_land.landed_body(body, r"a \n b \\ c \t", "Hold b: it x.\nHold c: it y.", ["- keeps \\n and #12"])
    assert out == ("Refs #7\n\n## What Loom now does\n- a\n\n## Notes\nkept\n\n## Decided\n- keeps \\n and #12\n\n## Decision\nHold b: it x.\nHold c: it y."
                   "\n\n## Verified\na \\n b \\\\ c \\t\nAlso govlog 2.\n```\nopen")
    assert pr_land.landed_body(out, "v", "z", ["- keeps \\n and #12"]) == out.replace("Hold b: it x.\nHold c: it y.", "z").replace(
        "a \\n b \\\\ c \\t", "v")


@pytest.mark.parametrize("body", [
    "", "no sections", "## Decision\nx\n\n## Verified", "## Decision\nx\n\n## Verified\n", "## Decision\nx\n\n## Verified\n\nline after a blank",
    "## Decision\nx\n\n## Verified\n## Next\nline", "## Verified\nx\n\n## Decision\ny", "## Decision\n\n\n## Verified\nx",
    "## Decision\nx\n## Danger\ny\n## Verified\nz", "## Decided\nx\n\n## Verified\nz",
    "## Decision\nx\n\n## Verified\nz",  # the sections of a body, but no `Refs #N` first
], ids=["empty", "prose", "no verified line", "empty verified", "blank first", "heading first", "order", "empty decision", "section between", "no decision",
        "no Refs"])
def test_a_foreign_body_is_refused(body):
    assert pr_land.landed_body(body, "v", "d", []) is None


@pytest.mark.parametrize("first", ["Closes #7", "Refs #7 and more", " Refs #7", "refs #7", "Refs #x", "Refs 7", ""],
                         ids=["closes", "trailing words", "leading blank", "lower case", "no number", "no hash", "empty"])
def test_the_first_line_is_refs(first):
    """The goal report and the goal end's citations find a goal's PRs by the first line: a body without `Refs #N` there is not
    the door's, whatever else it holds, so it is never landed (and a closing keyword there would close the goal's issue)."""
    assert pr_land.landed_body(_BODY.replace("Refs #214", first, 1), "v", "d", []) is None
    with pytest.raises(pr_door.Refusal, match="lacks the first line `Refs #N`"):
        pr_land.check_view("7", _view(body=_BODY.replace("Refs #214", first, 1)))


def test_the_whole_decision_is_replaced():
    """`## Decision` is the landing's lines alone, so all of it goes: the slot, or what an earlier landing wrote, several lines or one."""
    one = "Refs #7\n\n## Decision\nonly\n\n## Verified\nv"
    assert pr_land.landed_body(one, "w", "d", []) == "Refs #7\n\n## Decision\nd\n\n## Verified\nw"
    two = "Refs #7\n\n## Decision\nlanding one\nlanding two\n\n## Verified\nv"
    assert pr_land.landed_body(two, "w", "d", []) == "Refs #7\n\n## Decision\nd\n\n## Verified\nw"
    assert pr_land.landed_body(two, "w", "d", ["- x"]) == "Refs #7\n\n## Decided\n- x\n\n## Decision\nd\n\n## Verified\nw"


def test_decisions_and_the_rest():
    assert pr_land.decision_of("land", "", "") == _NOT_HELD
    assert pr_land.decision_of("hold", "Hold b: it x.\nHold c: it y.", "ignored") == "Hold b: it x.\nHold c: it y."
    assert pr_land.decision_of("record", "", "Question: q\n\n\nContext: c\n\n") == "Question: q\nContext: c"
    assert pr_land.decision_of("record", "Hold b: it x.", "Question: q\n") == "Hold b: it x.\nQuestion: q"
    assert pr_land.labels_of("land") == [] and pr_land.labels_of("record") == pr_land.labels_of("hold") == ["--add-label", "needs-maintainer"]
    assert pr_land.flag_sentence_of(["a", " ", "b"]) == "a; b"
    assert pr_land.hold_lines_of([("b", "s"), ("", "")]) == "Hold b: it s."
    signals = pr_land.read_signals("7", _outcome().rstrip("\n"))
    assert pr_land.signal_lines(signals, "") == ["  signals: Authority: none (a stub)", "           Harm estimate: 0.0% against a line of 99.0% (a stub)"]
    assert pr_land.signal_lines(signals, "a; b")[-1] == "  triggers: a; b"
    for gone in ("verdict_of", "body_set", "body_without", "BODY_OUTCOME_RE"):
        assert not hasattr(pr_land, gone), gone


def test_the_marks_and_caps():
    assert pr_land.PRODUCT_MARK == PRODUCT_MARK and pr_land.TOOLING_MARK == "tooling and not real_inference"
    assert pr_land.MAX_DECISION_WORDS == 300


# --- main's message cannot close an issue: the landing refuses a closing word wherever it came from ----------------


def _record_with(land, line: str) -> object:
    return land.run("7", "--record", "--decision-file", _decision(land, _DECISION.replace("Recommendation: wire it.", f"Recommendation: {line}")))


@pytest.mark.parametrize("setup, args, said", [
    (lambda l: _say(l, holds=[("b", "closes #5")]), [], "closes #5"),                                       # a hold sentence
    (lambda l: _say(l, holds=[("b", "fixes GH-5")]), [], "fixes GH-5"),
    (lambda l: l.set_view(title="goal(#214): resolves o/r#9"), [], "resolves o/r#9"),                        # a title edited after open
    (lambda l: l.set_view(title="goal(#214): fixes\n#9"), [], "fixes #9"),
    (lambda l: l.set_view(body=_BODY.replace("- the first checklist line", "- the first line, which Fixes https://github.com/o/r/issues/4")), [],
     "Fixes https://github.com/o/r/issues/4"),                                                               # a hand-edited body
    (lambda l: l.set_view(body=_BODY.replace("- the first checklist line", "- the first line, which closes\n#9")), [], "closes #9"),
    (lambda l: l.set_view(body=_BODY.replace("Refs #214", "Closes #214", 1)), [], "lacks the first line"),   # ... its first line most of all
    (lambda l: None, ["--dry-run"], "closes #5"),                                                            # the preview refuses too
], ids=["hold sentence", "hold sentence, GH-N", "title", "title, line break", "body, URL", "body, line break", "first line", "dry run"])
def test_a_closing_word_stops_main_s_text(land, setup, args, said):
    """The squash message is the title and the description: a hold sentence, a title edited after `--open` or a hand-edited body can each
    bring GitHub's closing words into it, and the landing refuses all of them before any write, the preview too."""
    setup(land)
    if "--dry-run" in args:
        _say(land, holds=[("b", "closes #5")])
    result = land.run("7", *args)
    assert result.returncode == 1 and said in result.stderr, result.stderr
    if "lacks the first line" not in said:
        assert "GitHub would close that issue" in result.stderr
    assert _writes(land) == [] and _files_beside_the_log(land) == {}
    _clean_exit(land)


def test_a_closing_decision_file_stops(land):
    """A decision file is typed by the governor and reaches main's message in a record: its closing words are refused as any other's."""
    result = _record_with(land, "fixes #3.")
    assert result.returncode == 1 and "GitHub would close that issue" in result.stderr and "fixes #3" in result.stderr
    assert _writes(land) == [] and _files_beside_the_log(land) == {}
    assert _record_with(land, "fix the gate (see #3).").returncode == 0, "words that close nothing pass"


# --- a hold is read from the body the door wrote, the label is only its mark --------------------------------------


def test_a_hold_outlives_its_label(land):
    """`gh pr edit --remove-label` is no raw body edit, so the guard lets an agent do it: the hold rests on what the door wrote into the
    body. A held PR whose label was removed and whose holds cleared is still refused a plain landing."""
    _say(land, holds=_HOLDS)
    assert land.run("7").returncode == 0
    held = _body_after(land)
    _say(land)  # the holds are gone: nothing the code reads holds it now
    land.set_view(body=held, labels=[])
    result = land.run("7")
    assert result.returncode == 1 and "was held for the maintainer and nothing the code reads holds it now" in result.stderr
    assert not [c for c in land.stub.calls() if c[:2] == ["pr", "merge"]]


def test_a_label_alone_holds_too(land):
    """The label the maintainer or the door put on is respected: a PR carrying it is not landed by the governor."""
    land.set_view(labels=_HELD)
    result = land.run("7")
    assert result.returncode == 1 and "was held for the maintainer" in result.stderr and _writes(land) == []


@pytest.mark.parametrize("decision, held", [
    (pr_land.LANDING_SLOT, False), (pr_land.NOT_HELD, False), ("Hold b: it raises a cap.", True), ("Hold b: it x.\nHold c: it y.", True),
    ("Question: q\nContext: c\nOptions: o\nRecommendation: r", True), (pr_land.NOT_HELD + "\nHold c: it y.", True), ("Landing: pending", True),
], ids=["slot", "not held", "one hold", "two holds", "a record", "not held beside a hold", "a slot that is not the door's"])
def test_the_body_says_if_it_was_held(decision, held):
    body = _BODY.replace("Landing: pending (pr-land.sh writes it)", decision)
    assert pr_land.is_held(body) is held
    assert pr_land.check_view("7", _view(body=body, labels=[])).held is held


def test_a_hold_rerun_by_the_door_stays_held():
    """What a hold leaves is what the next read calls held, and a landing's own not-held sentence is not."""
    body = pr_open.compose_goal_body("214", ["a"], [])
    assert not pr_land.is_held(body)
    assert pr_land.is_held(pr_land.landed_body(body, "v", "Hold b: it x.", []))
    assert not pr_land.is_held(pr_land.landed_body(body, "v", pr_land.NOT_HELD, []))


# --- the goal report shows every hold -------------------------------------------------------------------------------


def test_nine_decided_lines_hide_no_hold():
    """`govlog.py report` lists the first 8 lines of a body's `## Decision`: the real decisions sit in a `## Decided` of their own, so nine
    of them hide none of the two hold questions the maintainer must answer."""
    decided = [f"- decided {n}" for n in range(9)]
    landed = pr_land.landed_body(pr_open.compose_goal_body("214", ["the line"], decided), "v", "Hold b: it raises a cap.\nHold e: it adds a scope.", decided)
    pr = {"number": 7, "title": "goal(#214): t", "state": "OPEN", "labels": [{"name": "needs-maintainer"}], "body": landed}
    out = govreport.render_prs("214", [pr])
    assert "    Hold b: it raises a cap." in out and "    Hold e: it adds a scope." in out
    assert not [line for line in out if "decided" in line or "more lines" in line], out
    assert govreport.goal_prs([pr], "214") == [pr], "and the report still finds a goal's PRs by the first line"


# --- a decision file cannot open a section of the body ---------------------------------------------------------------


@pytest.mark.parametrize("line", ["## Verified", "## Decision", "# Title", "   ### deep", "##", "###### six", "## Verified   "])
def test_a_decision_file_heading_is_refused(land, line):
    result = land.run("7", "--record", "--decision-file", _decision(land, _DECISION.replace("\nOptions:", f"\n{line}\nOptions:")))
    assert result.returncode == 1 and "is a markdown heading" in result.stderr and "would open a section of the PR body" in result.stderr
    assert land.stub.calls() == [] and land.suite_runs() == [], "refused before gh or the suite are asked anything"


@pytest.mark.parametrize("line", ["#hashtag", "see #12 for why", "    ## four spaces is code"])
def test_a_hash_that_is_no_heading_passes(land, line):
    assert land.run("7", "--record", "--decision-file", _decision(land, _DECISION.replace("\nOptions:", f"\n{line}\nOptions:"))).returncode == 0
    assert line.strip() in _body_after(land)


def test_a_refused_heading_spares_a_rerun(land):
    """The rerun of a record finds its `## Decision` and `## Verified` where the door put them: a heading line is refused before it
    can plant a second `## Verified`, the earlier landing's body is left as it was, and a clean rerun then replaces only the record."""
    assert land.run("7", "--record", "--decision-file", _decision(land)).returncode == 0
    first = _body_after(land)
    land.set_view(body=first, labels=_HELD)
    refused = land.run("7", "--record", "--decision-file", _decision(land, _DECISION.replace("\nOptions:", "\n## Verified\nOptions:")))
    assert refused.returncode == 1 and len([c for c in land.stub.calls() if c[:2] == ["pr", "edit"]]) == 1
    newer = _DECISION.replace("wire it", "leave it advisory")
    assert land.run("7", "--record", "--decision-file", _decision(land, newer)).returncode == 0
    second = [c for c in land.stub.calls() if c[:2] == ["pr", "edit"]][-1][4]
    assert second.count("## Verified") == 1 and second.count("## Decision") == 1
    assert _lines(second, "Decision") == newer.splitlines() and _lines(second, "Decided") == _decided_lines()


# --- the bound is gh's alone ------------------------------------------------------------------------------------------


def test_the_bound_is_gh_alone(tmp_path, monkeypatch):
    """The 120 s bound stops a gh that never answers and nothing else: the suite, git, uv and the tracker door may take as long as
    they take. With the bound at 0.3 s a gh that sleeps is stopped and a child that sleeps past it finishes."""
    slow = tmp_path / "slow-gh"
    slow.write_text("#!/bin/sh\nexec sleep 30\n")
    slow.chmod(0o755)
    monkeypatch.setattr(pr_door, "GH_SECONDS", 0.3)
    shell = pr_door.Shell(env={"GH": str(slow), "PATH": "/usr/bin:/bin"})
    began = time.monotonic()
    assert shell.gh("pr", "view").returncode == 124
    done = shell.run(["sh", "-c", "sleep 1; echo finished"])
    assert (done.returncode, done.stdout) == (0, "finished\n") and time.monotonic() - began < 15


# --- one file a repository and a pull request --------------------------------------------------------------------------


@pytest.mark.parametrize("url, name", [
    ("https://github.com/o/r/pull/7", "landing-o-r-7.md"), ("https://github.com/other/thing/pull/7", "landing-other-thing-7.md"),
    ("https://github.com/we ird/na$me/pull/7", "landing-we-ird-na-me-7.md"), ("https://github.com/../..x/pull/7", "landing-..-..x-7.md"),
], ids=["o/r", "other/thing", "odd characters", "dots"])
def test_a_description_is_per_repository(land, url, name):
    """The log's folder is shared across projects: PR 7 of one repository must not overwrite PR 7 of another's hold."""
    _say(land, holds=_HOLDS)
    land.set_view(url=url)
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    assert list(_files_beside_the_log(land)) == [name]
    assert _ready(result)[10] == str(land.stub.govlog.parent / name) and _ready(result)[4:6] == ["-R", url.split("/pull/")[0].split("github.com/")[1]]


def test_two_repositories_two_files(land):
    _say(land, holds=_HOLDS)
    land.set_view(url="https://github.com/o/r/pull/7")
    assert land.run("7").returncode == 0
    land.set_view(url="https://github.com/other/thing/pull/7")
    assert land.run("7").returncode == 0
    assert sorted(_files_beside_the_log(land)) == ["landing-o-r-7.md", "landing-other-thing-7.md"]


# --- a merge that timed out may have merged ------------------------------------------------------------------------------


def test_a_merge_timeout_may_have_merged(land):
    """Exit 124 is the door stopping a gh that never answered: the merge may have gone through. The refusal says so, and how to recover,
    in place of claiming that nothing happened."""
    shell = Memory(land.stub, clean_env(land.stub.env()), cwd=land.work, world=land.world)
    answer = shell.run
    stopped = pr_door.Proc(124, "", f"gh: no answer in {pr_door.GH_SECONDS} s, stopped (it may have done its work: look before rerunning)\n")
    shell.run = lambda argv, **kw: stopped if argv[:3] == [shell.gh_bin, "pr", "merge"] else answer(argv, **kw)
    result = run_door(pr_land, ["7", "--outcome", OUTCOME], shell)
    assert result.returncode == 1 and "gh pr merge timed out (above): PR #7 may have merged" in result.stderr
    assert "scripts/govlog.py cite --pr 7 --text '<its body>'" in result.stderr and "if not, rerun" in result.stderr
    assert "nothing was written" not in result.stderr and "no answer in" in result.stderr, "gh's own words come first"
    assert ("pr", "edit") not in land.stub.verbs() and _files_beside_the_log(land) == {}


def test_no_trace_of_the_main_audit():
    """The audit is gone, and with it the door's Outcome rule it read: no constant, no mention."""
    text = Path(pr_land.__file__).read_text(encoding="utf-8")
    assert "BODY_OUTCOME_RE" not in text and "mainaudit" not in text and "main audit" not in text.lower()
    assert not hasattr(pr_land, "BODY_OUTCOME_RE")

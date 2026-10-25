"""The goal loop's rules (scripts/govloop.py), driven through govlog's CLI and its functions.

The efficiency check, the run marker, the budget breaker with its tracked resume prompt
and the reconciler's verdicts. Cases call `main()` in this process against a database
under `tmp_path` (HOME and GOVLOG_DB redirected, as test_govlog.py does), and `gh` is a
stub handed in through `GH`. Each refusal asserts its own message and that nothing moved,
so removing a guard fails its case rather than a later one. docs/protocols/goal-loop.md.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from .support import copy_tree
from .test_govlog import _GOVLOG, Log

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
import agent_hooks  # noqa: E402
import govlog  # noqa: E402
import govloop  # noqa: E402
import govrun  # noqa: E402

pytestmark = pytest.mark.tooling

NOW = datetime(2026, 10, 5, 12, 0, tzinfo=timezone.utc)
_UNIT = ("--master-issue", "214", "--worktree", "w", "--branch", "b", "--model", "m")


def unit(log: Log, name: str, *extra: str, issue: str = "214"):
    return log.ok("unit", "set", name, "--master-issue", issue, "--worktree", f"w-{name}",
                  "--branch", f"b-{name}", "--model", "m", *extra)


def refused(result, text: str) -> None:
    assert result.returncode == 1 and text in result.stderr, result.stderr


def zulu(moment: datetime) -> str:
    return govloop.stamp(moment)


def later(**delta) -> str:
    return zulu(datetime.now(timezone.utc) + timedelta(**delta))


def rows(log: Log, query: str) -> list:
    with closing(sqlite3.connect(log.db)) as conn:
        return conn.execute(query).fetchall()


def runs(log: Log) -> list:
    return json.loads(log.ok("run", "status", "--json").stdout)


def ready(log: Log, goal: str = "214", session: str = "s1") -> None:
    """A run whose board is verified, so a unit may be spawned."""
    log.ok("run", "start", "--goal", goal, "--session", session)
    log.ok("unit", "verify")


def finished(log: Log, name: str, outcome: str, minutes: int = 10, signature: str | None = None):
    extra = ["--signature", signature] if signature else []
    return log.ok("unit", "run", name, "--outcome", outcome, "--minutes", str(minutes), *extra)


def tripped(log: Log) -> bool:
    return log.run("run", "status").returncode == 3


# --- the efficiency check -----------------------------------------------------------------------


def test_a_third_bounce_trips(tmp_path):
    log = Log(tmp_path)
    ready(log)
    unit(log, "U1")
    for sig in "ab":
        finished(log, "U1", "bounced", signature=sig)
    assert "efficiency ok" in log.run("run", "status").stdout
    out = finished(log, "U1", "bounced", signature="c").stdout
    assert "TRIPPED: unit U1 bounced 3 times" in out
    assert tripped(log)


def test_one_signature_twice_trips(tmp_path):
    log = Log(tmp_path)
    unit(log, "U1")
    unit(log, "U2")
    finished(log, "U1", "failed", signature="Tests  hang on CI")
    assert "TRIPPED" not in finished(log, "U2", "failed", signature="other thing").stdout
    out = finished(log, "U2", "bounced", signature="tests hang on ci").stdout  # the same, normalized
    assert "failure signature 'tests hang on ci' seen 2 times" in out


def test_four_runs_without_a_line_trip(tmp_path):
    log = Log(tmp_path)
    for name in ("U1", "U2"):
        unit(log, name)
    for i, name in enumerate(("U1", "U2", "U1")):
        assert "TRIPPED" not in finished(log, name, "bounced", signature=f"s{i}").stdout
    out = finished(log, "U2", "failed", signature="s3").stdout
    assert "no checklist line landed in the last 4 worker runs" in out


def test_a_landed_run_resets_the_dry_spell(tmp_path):
    log = Log(tmp_path)
    for name in ("U1", "U2", "U3"):
        unit(log, name)
    finished(log, "U1", "failed", signature="s0")
    finished(log, "U2", "landed")
    for i in range(1, 4):
        out = finished(log, "U3", "failed" if i % 2 else "bounced", signature=f"s{i}").stdout
    assert "TRIPPED" not in out  # the landed run is among the last four


def _baseline(log: Log, minutes=(10, 10, 10)) -> None:
    for i, spent in enumerate(minutes):
        unit(log, f"L{i}")
        finished(log, f"L{i}", "landed", minutes=spent)


def test_cost_over_triple_the_median_trips(tmp_path):
    log = Log(tmp_path)
    _baseline(log)
    unit(log, "U1", "--lines", "2")
    assert "TRIPPED" not in finished(log, "U1", "bounced", minutes=60, signature="x").stdout  # 30 a line: 3x, not over
    out = finished(log, "U1", "bounced", minutes=2, signature="y").stdout  # 62 min on 2 lines: 31 a line
    assert "unit U1 spent 62 min on 2 line(s), over 3x the goal's median of 10 min a line" in out


def test_cost_needs_a_baseline_of_three(tmp_path):
    log = Log(tmp_path)
    _baseline(log, (10, 10))
    unit(log, "U1")
    assert "TRIPPED" not in finished(log, "U1", "bounced", minutes=500, signature="x").stdout


def test_a_new_sitting_starts_the_runs_over(tmp_path):
    log = Log(tmp_path)
    ready(log)
    unit(log, "U1")
    finished(log, "U1", "bounced", signature="same")
    finished(log, "U1", "bounced", signature="same")
    assert tripped(log)
    log.sql("UPDATE worker_runs SET ended_at = '2020-01-01T00:00:00Z'")
    assert not tripped(log)  # runs from before the sitting are history


@pytest.mark.parametrize(("argv", "text"), [
    (["--outcome", "failed", "--minutes", "5"], "needs --signature"),
    (["--outcome", "landed", "--minutes", "5", "--signature", "x"], "takes none"),
    (["--outcome", "landed", "--minutes", "-1"], "--minutes must be 0 or more"),
    (["--outcome", "failed", "--minutes", "5", "--signature", "x " + "sk-" + "a" * 20], "looks like it holds an sk- API key"),
])
def test_a_run_record_refusals(tmp_path, argv, text):
    log = Log(tmp_path)
    unit(log, "U1")
    refused(log.run("unit", "run", "U1", *argv), text)
    assert rows(log, "SELECT * FROM worker_runs") == []


def test_a_run_needs_an_open_unit(tmp_path):
    log = Log(tmp_path)
    refused(log.run("unit", "run", "ghost", "--outcome", "landed", "--minutes", "1"), "no open unit 'ghost'")
    unit(log, "U1")
    log.ok("unit", "drop", "U1")
    refused(log.run("unit", "run", "U1", "--outcome", "landed", "--minutes", "1"), "no open unit 'U1'")


# --- the run marker ------------------------------------------------------------------------------


def _gh(tmp_path: Path, **answers: object) -> dict:
    """A `gh` that answers `<a> <b> [<c>]` from <a>-<b>[-<c>].json under tmp_path, else fails;
    every call is logged to `gh-calls` beside it."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    stub = tmp_path / "gh"
    stub.write_text('#!/bin/sh\necho "$*" >> "${0%/*}/gh-calls"\nf="${0%/*}/gh-answers/$1-$2.json"\n'
                    '[ "$1 $2" = "pr view" ] && f="${0%/*}/gh-answers/pr-view-$3.json"\n'
                    '[ -f "$f" ] && exec cat "$f"\necho "no answer for $*" >&2\nexit 1\n')
    stub.chmod(0o755)
    (tmp_path / "gh-answers").mkdir(exist_ok=True)
    for name, body in answers.items():
        (tmp_path / "gh-answers" / f"{name.replace('_', '-')}.json").write_text(json.dumps(body))
    return {"GH": str(stub), **_calibrate(tmp_path)}


def _calibrate(tmp_path: Path, code: int = 0, text: str = "fit.json: matches its counts and the retained database rows") -> dict:
    """A `danger_calibrate.py` that logs its argv to `calibrate-calls` beside it and answers `text` with `code`:
    the goal-end fit check (`run stop --reason done`) runs it through $DANGER_CALIBRATE."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    stub = tmp_path / "calibrate"
    stub.write_text(f'#!/bin/sh\necho "$*" >> "${{0%/*}}/calibrate-calls"\ncat <<\'END\'\n{text}\nEND\nexit {code}\n')
    stub.chmod(0o755)
    return {"DANGER_CALIBRATE": str(stub)}


def _uv(tmp_path: Path, says: str = "3 passed in 0.01s", code: int = 0, err: str = "") -> dict:
    """A `uv` that logs its directory and arguments to `uv-calls` beside it, prints `says`
    (and `err` on stderr) and exits `code`: what the goal-end run of the tooling tests calls."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    stub = tmp_path / "uv"
    stub.write_text('#!/bin/sh\npwd >> "${0%/*}/uv-calls"\necho "$*" >> "${0%/*}/uv-calls"\n'
                    f"cat <<'SAYS'\n{says}\nSAYS\ncat >&2 <<'ERR'\n{err}\nERR\nexit {code}\n")
    stub.chmod(0o755)
    return {"UV": str(stub)}


@pytest.fixture(autouse=True)
def _green_uv(tmp_path, monkeypatch):
    """No stop in this file runs the real tooling tests: `uv` is a stub that passes."""
    monkeypatch.setenv("UV", _uv(tmp_path)["UV"])


def test_start_takes_the_session_and_resets(tmp_path):
    log = Log(tmp_path)
    log.ok("run", "start", "--goal", "owner/repo#214", "--session", "s1")
    (run,) = runs(log)
    assert (run["goal"], run["session"], run["state"], run["auto_resumes"]) == ("214", "s1", "active", 0)
    refused(log.run("run", "start", "--goal", "214", env={"CLAUDE_CODE_SESSION_ID": ""}), "no session id")
    log.ok("run", "start", "--goal", "214", env={"CLAUDE_CODE_SESSION_ID": "from-env"})
    assert runs(log)[0]["session"] == "from-env"


@pytest.mark.parametrize(("reason", "answer", "setup", "text"), [
    ("tripped", {}, "", "has not tripped"),
    ("demo-ready", {"state": "OPEN", "body": "## Checklist\n- [x] a\n- [ ] b\n"}, "", "1 unticked checklist line(s)"),
    ("demo-ready", {"state": "OPEN", "body": "## Checklist\n- [x] a\n"}, "open", "open units U1"),
    ("done", {"state": "OPEN", "body": ""}, "", "#214 is still open"),
])
def test_stop_needs_the_board_to_agree(tmp_path, reason, answer, setup, text):
    log = Log(tmp_path)
    env = _gh(tmp_path, issue_view=answer)
    log.ok("run", "start", "--goal", "214", "--session", "s")
    if setup:
        log.ok("unit", "verify")
        unit(log, "U1")
    refused(log.run("run", "stop", "--goal", "214", "--reason", reason, "--repo", str(tmp_path), env=env), text)
    assert runs(log)[0]["state"] == "active" and log.entries() == []


def test_stop_without_gh_stays_unverified(tmp_path):
    log = Log(tmp_path)
    log.ok("run", "start", "--goal", "214", "--session", "s")
    result = log.run("run", "stop", "--goal", "214", "--reason", "done", "--repo", str(tmp_path),
                     env=_gh(tmp_path))  # a gh with no answer
    refused(result, "gh could not read issue")


# --- malformed gh output reads as no answer, never a crash ------------------------------------------------------------------


def gh_prints(tmp_path: Path, payload: bytes) -> dict:
    """A gh that exits 0 and prints `payload` to every call: what a gh cut short, or a proxy in its way, leaves behind."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    stub = tmp_path / "gh"
    stub.write_text('#!/bin/sh\nexec cat "${0%/*}/gh-says"\n')
    stub.chmod(0o755)
    (tmp_path / "gh-says").write_bytes(payload)
    return {"GH": str(stub), **_calibrate(tmp_path)}


_VIEW, _LIST = b'{"headRefName":"goal/214-the-board","state":"OPEN"}\n', b'[{"number":7,"state":"OPEN"},{"number":8,"state":"MERGED"}]\n'
# one case per way an answer is no answer, for a verb that answers an object and one that answers an array
_MALFORMED = {"view": [b"", b"<html>502 Bad Gateway</html>", b'{"state": "\xff\xfe"}', b"[]", b'"rate limited"', b"42", b"null"],
              "list": [b"", b"<html>502 Bad Gateway</html>", b'[{"number": "\xff\xfe"}]', b'{"message": "Bad credentials"}', b'"rate limited"']}


@pytest.mark.parametrize("verb, payload", [(verb, said) for verb, payloads in _MALFORMED.items() for said in payloads],
                         ids=lambda v: v if isinstance(v, str) else repr(v)[:28])
def test_malformed_gh_output_is_unavailable(tmp_path, monkeypatch, verb, payload):
    monkeypatch.setenv("GH", gh_prints(tmp_path, payload)["GH"])
    with pytest.raises(govloop.Unavailable):
        govloop.gh_json(["pr", verb, "7", "--json", "state"], tmp_path)


@pytest.mark.parametrize("verb, whole", [("view", _VIEW), ("list", _LIST)])
def test_a_cut_gh_answer_is_unavailable(tmp_path, monkeypatch, verb, whole):
    """gh killed or its pipe cut at any byte leaves a prefix of its answer: the whole answer reads, no shorter one does."""
    monkeypatch.setenv("GH", gh_prints(tmp_path, whole)["GH"])
    assert govloop.gh_json(["pr", verb, "7"], tmp_path) == json.loads(whole)
    for size in range(len(whole.rstrip())):
        monkeypatch.setattr(govloop.subprocess, "run", lambda *a, _out=whole[:size].decode(), **k: subprocess.CompletedProcess(a, 0, _out, ""))
        with pytest.raises(govloop.Unavailable):
            govloop.gh_json(["pr", verb, "7"], tmp_path)


@pytest.mark.parametrize("raised", [subprocess.TimeoutExpired("gh", 60), FileNotFoundError("gh"), PermissionError("gh")], ids=["a hang", "no gh", "not allowed"])
def test_a_gh_that_cannot_run_is_unavailable(monkeypatch, tmp_path, raised):
    def run(*args, **kwargs):
        raise raised
    monkeypatch.setattr(govloop.subprocess, "run", run)
    with pytest.raises(govloop.Unavailable):
        govloop.gh_json(["pr", "view", "7"], tmp_path)


def test_a_revoked_credential_is_unavailable(tmp_path, monkeypatch):
    stub = tmp_path / "gh"
    stub.write_text('#!/bin/sh\necho "HTTP 401: Bad credentials (https://api.github.com/graphql)" >&2\nexit 4\n')
    stub.chmod(0o755)
    monkeypatch.setenv("GH", str(stub))
    with pytest.raises(govloop.Unavailable, match="Bad credentials"):
        govloop.gh_json(["pr", "view", "7"], tmp_path)


@pytest.mark.parametrize("payload", [b'{"state": "OPEN"', b'{"state": "\xff"}', b'"rate limited"'], ids=["cut short", "not UTF-8", "a string"])
def test_a_caller_survives_malformed_gh(tmp_path, monkeypatch, payload):
    """The callers that crashed on it: the Stop hook's read of the goal issue (silent), a goal-end stop, the goal PR's record
    and the report each refuse with their own words."""
    log = Log(tmp_path)
    env = gh_prints(tmp_path, payload)
    ready(log)
    closed(log, "A")
    refused(record_pr(log, tmp_path, env), "gh could not read PR #7, so it stays unverified")
    refused(log.run("report", "--goal", "214", env=env), "gh could not list the pull requests")
    refused(log.run("run", "stop", "--goal", "214", "--reason", "done", "--repo", str(tmp_path), env=env), "gh could not read issue")
    assert runs(log)[0]["state"] == "active" and rows(log, "SELECT pr FROM units") == [(None,)]
    monkeypatch.setenv("GH", env["GH"])
    with closing(sqlite3.connect(log.db)) as conn:
        conn.row_factory = sqlite3.Row
        assert govloop.handoff(conn, "214", tmp_path) == ("", [])


# well-formed JSON that is not the shape gh gives: an array of non-objects, or an object with a field of the wrong type
WRONG_LISTS = [b"[1]", b"[null]", b'["x"]', b'[{"body": 5}]', b'[{"state": ["OPEN"]}]', b'[{"number": "7"}]', b'[{"labels": "x"}]', b'[{"labels": ["x"]}]',
               b'[{"labels": [{"id": 1}]}]']
_WRONG_VIEWS = [b'{"body": 5}', b'{"headRefName": ["goal/214-the-board"]}', b'{"labels": {"name": "x"}}']


@pytest.mark.parametrize("verb, payload", [("list", p) for p in WRONG_LISTS] + [("view", p) for p in _WRONG_VIEWS], ids=lambda v: v if isinstance(v, str) else repr(v)[:30])
def test_a_wrong_shape_is_unavailable(tmp_path, monkeypatch, verb, payload):
    monkeypatch.setenv("GH", gh_prints(tmp_path, payload)["GH"])
    with pytest.raises(govloop.Unavailable, match="wrong shape"):
        govloop.gh_json(["pr", verb, "7", "--json", "state"], tmp_path)


def test_the_shape_gh_gives_is_read(tmp_path, monkeypatch):
    """A null field, a label with more than its name and a field this check does not type are all read."""
    listed = b'[{"number": 7, "state": "OPEN", "body": null, "labels": [{"id": 1, "name": "needs-maintainer"}], "commits": [{"oid": "a"}]}]'
    monkeypatch.setenv("GH", gh_prints(tmp_path, listed)["GH"])
    assert govloop.gh_json(["pr", "list"], tmp_path) == json.loads(listed)
    monkeypatch.setenv("GH", gh_prints(tmp_path / "view", b'{"state": "OPEN", "body": "", "headRefName": "goal/214-x"}')["GH"])
    assert govloop.gh_json(["pr", "view", "7"], tmp_path)["headRefName"] == "goal/214-x"


@pytest.mark.parametrize("payload", WRONG_LISTS, ids=repr)
def test_the_report_refuses_a_wrong_shape(tmp_path, payload):
    """goal_prs and the report's groups index into every PR: a list that is no list of PRs ends the report, not crashes it."""
    refused(Log(tmp_path).run("report", "--goal", "214", env=gh_prints(tmp_path / "gh", payload)), "gh could not list the pull requests")


@pytest.mark.parametrize("payload", _WRONG_VIEWS, ids=repr)
def test_a_stop_refuses_a_wrong_issue(tmp_path, payload):
    log = Log(tmp_path)
    ready(log)
    refused(log.run("run", "stop", "--goal", "214", "--reason", "done", "--repo", str(tmp_path), env=gh_prints(tmp_path / "gh", payload)), "gh could not read issue")
    assert runs(log)[0]["state"] == "active"


def test_stops_that_the_board_backs(tmp_path):
    log = Log(tmp_path)
    log.ok("run", "start", "--goal", "214", "--session", "s")
    ready_issue = _gh(tmp_path, issue_view={"state": "OPEN", "body": "## Checklist\n- [x] a\n- [x] b\n"})
    log.ok("run", "stop", "--goal", "214", "--reason", "demo-ready", "--repo", str(tmp_path), env=ready_issue)
    assert (runs(log)[0]["state"], runs(log)[0]["reason"]) == ("stopped", "demo-ready")
    (entry,) = log.entries()
    assert (entry["kind"], entry["severity"], entry["ref"]) == ("outcome", "notice", "#214")
    closed = _gh(tmp_path, issue_view={"state": "CLOSED", "body": ""}, pr_list=[])
    log.ok("run", "stop", "--goal", "214", "--reason", "done", "--repo", str(tmp_path), env=closed)
    assert runs(log)[0]["state"] == "consolidating"


# Goal bodies and the unticked boxes the doors read in each (tracker.py, pr_open.py): task lines under `## Checklist`, outside code
# fences, with a `-`, `*` or `+` bullet. The first three are where the board read otherwise (any `-` or `*` box of the body).
BODIES = {
    "a box outside the checklist": ("## Why\n- [ ] a thought, not a line\n## Checklist\n- [x] a\n- [x] b\n## Never\n- [ ] a promise\n", 0),
    "a box in a code fence": ("## Checklist\n- [x] a\n```\n- [ ] an example\n```\n~~~\n* [ ] another\n~~~\n", 0),
    "a plus bullet": ("## Checklist\n- [x] a\n+ [ ] b\n", 1),
    "a star bullet": ("## Checklist\n* [ ] a\n", 1),
    "a nested box": ("## Checklist\n- [x] a\n  - [ ] b\n", 1),
    "a heading with a remark": ("## Checklist (each line's proof: a test)\n- [ ] a\n- [ ] b\n- [x] c\n", 2),
    "CRLF": ("## Checklist\r\n- [ ] a\r\n- [x] b\r\n", 1),
    "no checklist": ("## Why\n- [ ] a\n", 0),
}


@pytest.mark.parametrize(("body", "count"), BODIES.values(), ids=list(BODIES))
def test_board_reads_boxes_as_doors_do(tmp_path, body, count):
    assert len(govloop.unticked(body)) == count
    log = Log(tmp_path)
    log.ok("run", "start", "--goal", "214", "--session", "s")
    with closing(sqlite3.connect(log.db)) as conn:
        conn.row_factory = sqlite3.Row
        stopping = lambda: govloop.stop(conn, "214", "demo-ready", {"state": "OPEN", "body": body}, NOW)  # noqa: E731
        if count:
            with pytest.raises(govloop.Refused, match=rf"{count} unticked checklist line\(s\) on #214"):
                stopping()
        else:
            assert stopping()[0] == "outcome"


def _done(tmp_path, log, **uv):
    """Start a run for a goal and stop it `done`, with `uv` standing in for the tooling tests."""
    log.ok("run", "start", "--goal", "214", "--session", "s")
    env = _gh(tmp_path, issue_view={"state": "CLOSED", "body": ""}, pr_list=[]) | (_uv(tmp_path, **uv) if uv else {})
    return log.run("run", "stop", "--goal", "214", "--reason", "done", "--repo", str(tmp_path), env=env)


def test_goal_end_runs_the_tooling_tests(tmp_path):
    log = Log(tmp_path)
    result = _done(tmp_path, log)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "uv-calls").read_text().splitlines() == [
        str(tmp_path.resolve()), "run --offline pytest -q -m tooling and not real_inference"]
    assert "tooling tests green: 3 passed" in result.stdout
    assert [e["kind"] for e in log.entries()] == ["outcome", "outcome"], "a green run adds no line: the stop's and the prune's"


def test_goal_end_logs_a_red_run_as_finding(tmp_path):
    log = Log(tmp_path)
    result = _done(tmp_path, log, says="FAILED tests/test_pr_doors.py::test_a - boom\n1 failed, 896 passed in 130s", code=1)
    assert result.returncode == 0, "a red run never blocks the stop"
    assert runs(log)[0]["state"] == "consolidating"
    assert "FAILED tests/test_pr_doors.py::test_a - boom" in result.stdout
    finding = [e for e in log.entries() if e["kind"] == "finding"]
    assert [(e["severity"], e["ref"], e["summary"]) for e in finding] == [
        ("notice", "#214", "goal 214 end: tooling tests failed: 1 failed, 896 passed in 130s")]


def test_goal_end_names_a_busted_budget(tmp_path):
    log = Log(tmp_path)
    over = "SUITE CPU BUDGET EXCEEDED: tooling 150.0s > 146s (see tests/budget.py)"
    result = _done(tmp_path, log, says="897 passed in 130s", code=1, err=over)
    assert result.returncode == 0, result.stderr
    (finding,) = [e for e in log.entries() if e["kind"] == "finding"]
    assert "tooling 150.0s > 146s" in finding["summary"] and len(finding["summary"]) <= 120


def test_goal_end_survives_a_missing_uv(tmp_path):
    log = Log(tmp_path)
    log.ok("run", "start", "--goal", "214", "--session", "s")
    env = _gh(tmp_path, issue_view={"state": "CLOSED", "body": ""}, pr_list=[]) | {"UV": str(tmp_path / "no-such-uv")}
    result = log.run("run", "stop", "--goal", "214", "--reason", "done", "--repo", str(tmp_path), env=env)
    assert result.returncode == 0, result.stderr
    (finding,) = [e for e in log.entries() if e["kind"] == "finding"]
    assert "tooling tests failed: did not finish" in finding["summary"]


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_a_timeout_leaves_no_orphan(tmp_path, monkeypatch):
    """`uv` runs pytest, which spawns children of its own (one of them inside a subshell): when the run times out the
    whole process group goes, not only `uv`, so no orphan pytest outlives the goal's end."""
    stub = tmp_path / "uv"
    stub.write_text('#!/bin/sh\ndir="${0%/*}"\n( sleep 300 & echo $! > "$dir/pid-nested"; wait ) &\n'
                    'sleep 300 &\necho $! > "$dir/pid-child"\necho $$ > "$dir/pid-uv"\nwait\n')
    stub.chmod(0o755)
    monkeypatch.setenv("UV", str(stub))
    monkeypatch.setattr(govrun, "TOOLING_TIMEOUT", 2)
    pids = {}
    try:
        passed, summary, failed = govrun.tooling_tests(tmp_path)
        pids = {name: int((tmp_path / f"pid-{name}").read_text()) for name in ("uv", "child", "nested")}
        deadline = time.monotonic() + 5
        while any(_alive(pid) for pid in pids.values()) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not passed and failed == [] and summary.startswith("did not finish: ") and "timed out after 2" in summary
        assert {name: _alive(pid) for name, pid in pids.items()} == {"uv": False, "child": False, "nested": False}
    finally:
        for pid in pids.values():
            if _alive(pid):
                os.kill(pid, signal.SIGKILL)


@pytest.mark.parametrize("left", [["goal-214.md.part"], ["goal-214.md", "goal-214.md.part"]], ids=["part only", "md and part"])
def test_a_stale_part_is_never_replaced(tmp_path, left):
    """A rename that failed left `goal-214.md.part`, the only record of what that prune deleted: the goal's next end
    writes a report beside it, whether or not a finished `goal-214.md` is there too."""
    log = Log(tmp_path)
    history(log)
    folder = log.db.parent / "reports"
    folder.mkdir(parents=True)
    for name in left:
        (folder / name).write_text(f"the first end of this goal: {name}\n")
    stop(log, tmp_path)
    for name in left:
        assert (folder / name).read_text() == f"the first end of this goal: {name}\n"
    (second,) = [n for n in os.listdir(folder) if n not in left]
    assert re.fullmatch(r"goal-214-\d{4}-\d{2}-\d{2}T\d{6}Z\.md", second)
    assert "use the other table" in (folder / second).read_text()


_CLOSED = {"state": "CLOSED", "body": ""}
_DISAGREES = "fit.json: cells: stored a, database rows give b"


def test_a_goal_that_ends_checks_the_fit(tmp_path):
    """`run stop --reason done` is the goal-end step that runs `danger_calibrate.py --check` on the main checkout."""
    log = Log(tmp_path)
    log.ok("run", "start", "--goal", "214", "--session", "s")
    result = log.ok("run", "stop", "--goal", "214", "--reason", "done", "--repo", str(tmp_path),
                    env=_gh(tmp_path, issue_view=_CLOSED, pr_list=[]))
    assert (tmp_path / "calibrate-calls").read_text() == f"--repo {tmp_path} --check\n"
    assert "harm fit holds" in result.stdout
    assert [e["kind"] for e in log.entries()] == ["outcome", "outcome"], "a fit that holds logs nothing"


def test_a_disagreeing_fit_blocks_nothing(tmp_path):
    log = Log(tmp_path)
    log.ok("run", "start", "--goal", "214", "--session", "s")
    env = {**_gh(tmp_path, issue_view=_CLOSED, pr_list=[]), **_calibrate(tmp_path, 1, _DISAGREES)}
    result = log.ok("run", "stop", "--goal", "214", "--reason", "done", "--repo", str(tmp_path), env=env)
    assert runs(log)[0]["state"] == "consolidating", "the fit's check never blocks the stop"
    (finding,) = [e for e in log.entries() if e["kind"] == "finding"]
    assert (finding["severity"], finding["ref"], finding["project"]) == ("notice", "#214", "loom")
    assert finding["summary"] == ("harm fit disagrees with its counts or the retained rows (1 problem(s)); "
                                  "run scripts/danger_calibrate.py --check")
    assert finding["summary"] in result.stdout


def test_a_check_that_cannot_run_is_logged(tmp_path):
    log = Log(tmp_path)
    log.ok("run", "start", "--goal", "214", "--session", "s")
    env = {**_gh(tmp_path, issue_view=_CLOSED, pr_list=[]), "DANGER_CALIBRATE": str(tmp_path / "missing")}
    log.ok("run", "stop", "--goal", "214", "--reason", "done", "--repo", str(tmp_path), env=env)
    (finding,) = [e for e in log.entries() if e["kind"] == "finding"]
    assert finding["summary"].startswith("harm fit not checked: FileNotFoundError")
    assert runs(log)[0]["state"] == "consolidating"


@pytest.mark.parametrize("reason", ["demo-ready", "tripped"])
def test_only_goal_end_runs_its_checks(tmp_path, reason):
    log = Log(tmp_path)
    ready(log)
    if reason == "tripped":
        unit(log, "U1")
        _two_failures(log)
    env = {**_gh(tmp_path, issue_view={"state": "OPEN", "body": "- [x] a\n"}), **_calibrate(tmp_path, 1, _DISAGREES)}
    log.ok("run", "stop", "--goal", "214", "--reason", reason, "--repo", str(tmp_path), env=env)
    assert not (tmp_path / "uv-calls").exists()
    assert not (tmp_path / "calibrate-calls").exists()
    assert [e["kind"] for e in log.entries()] == ["escalation" if reason == "tripped" else "outcome"]


@pytest.mark.parametrize(("code", "text", "line"), [
    (0, "fit.json: matches its counts and the retained database rows", None),
    (1, _DISAGREES + "\nfit.json: noncode: stored c, database rows give d",
     "harm fit disagrees with its counts or the retained rows (2 problem(s)); run scripts/danger_calibrate.py --check"),
    (None, "TimeoutExpired", "harm fit not checked: TimeoutExpired; run scripts/danger_calibrate.py --check"),
], ids=["holds", "disagrees", "could not run"])
def test_the_fit_finding(code, text, line):
    assert govloop.fit_finding(code, text) == line


def test_a_tripped_stop_escalates_urgent(tmp_path):
    log = Log(tmp_path)
    ready(log)
    unit(log, "U1")
    finished(log, "U1", "failed", signature="same thing")
    finished(log, "U1", "failed", signature="same thing")
    log.ok("run", "stop", "--goal", "214", "--reason", "tripped")
    (entry,) = log.entries()
    assert (entry["kind"], entry["severity"]) == ("escalation", "urgent")
    assert "efficiency check tripped: failure signature 'same thing' seen 2 times" in entry["summary"]
    refused(log.run("unit", "set", "U9", *_UNIT), "the run ended (tripped)")


def _two_failures(log: Log) -> None:
    for _ in range(2):
        finished(log, "U1", "failed", signature="same thing")


def test_a_second_trip_waits_unreviewed(tmp_path, prompt_repo):
    log = Log(tmp_path)
    ready(log)
    unit(log, "U1")
    log.sql("UPDATE runs SET started_at = '2020-01-01T00:00:00Z'")  # the first sitting began long ago
    _two_failures(log)
    log.ok("run", "stop", "--goal", "214", "--reason", "tripped")
    log.ok("review", "--mark", "--by", "maintainer")  # the maintainer read it
    log.sql("UPDATE worker_runs SET ended_at = '2020-01-02T00:00:00Z'")  # and began the next sitting
    log.ok("run", "start", "--goal", "214", "--session", "s2")
    _two_failures(log)  # the same failure again: the same reason, a new trip
    log.ok("run", "stop", "--goal", "214", "--reason", "tripped")
    (waiting,) = [e for e in log.entries() if e["severity"] == "urgent" and e["reviewed_at"] is None]
    assert "efficiency check tripped: failure signature 'same thing' seen 2 times" in waiting["summary"]
    log.ok("run", "start", "--goal", "300", "--session", "s3")
    _pause(log, prompt_repo, goal="300")  # a pause waiting on its resume, which the urgent entry refuses
    refused(log.run("run", "resume", "--repo", str(prompt_repo), "--session", "s4"), "1 urgent entry wait")


def test_a_stop_that_logs_nothing_fails(tmp_path):
    log = Log(tmp_path)
    ready(log)
    unit(log, "U1")
    _two_failures(log)
    log.ok("run", "stop", "--goal", "214", "--reason", "tripped")
    again = log.run("run", "stop", "--goal", "214", "--reason", "tripped")  # this run's line is already there
    refused(again, "nothing was logged")
    assert again.stdout == "" and len(log.entries()) == 1


def test_a_later_sitting_stops_again(tmp_path):
    log = Log(tmp_path)
    env = _gh(tmp_path, issue_view={"state": "OPEN", "body": "- [x] a\n"})
    log.ok("run", "start", "--goal", "214", "--session", "s")
    log.sql("UPDATE runs SET started_at = '2020-01-01T00:00:00Z'")
    for sitting in range(2):  # the demo is sent back, and the next sitting reaches it again
        log.ok("run", "stop", "--goal", "214", "--reason", "demo-ready", "--repo", str(tmp_path), env=env)
        log.ok("run", "start", "--goal", "214", "--session", f"s{sitting}")
    assert len(log.entries()) == 2


@pytest.mark.parametrize("reason", ["tripped", "demo-ready", "done"])
def test_a_paused_run_can_stop(tmp_path, prompt_repo, reason):
    log = Log(tmp_path)
    ready(log)
    if reason == "tripped":
        unit(log, "U1")  # a unit cannot be spawned once the run is paused
    limits(log, prompt_repo, "--context", "90")
    assert runs(log)[0]["state"] == "paused"
    if reason == "tripped":
        _two_failures(log)  # the efficiency check trips while the budget has the run paused
    env = _gh(tmp_path, issue_view={"state": "CLOSED", "body": "- [x] a\n"}, pr_list=[])
    log.ok("run", "stop", "--goal", "214", "--reason", reason, "--repo", str(tmp_path), env=env)
    assert rows(log, "SELECT state, resume_at, prompt_sha FROM runs") == [
        ("consolidating" if reason == "done" else "stopped", None, None)]
    waiting = [e for e in log.entries() if e["severity"] == "urgent" and e["reviewed_at"] is None]
    assert len(waiting) == (reason == "tripped")


# --- the budget breaker ----------------------------------------------------------------------------


def _prompt_repo(root: Path) -> Path:
    (root / "scripts").mkdir(parents=True)
    (root / "scripts" / "resume-prompt.md").write_text("Resume the run.\n")
    for argv in (["init", "-q", "-b", "main"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "p"]):
        subprocess.run(["git", "-C", str(root), *argv], check=True, capture_output=True)
    return root


@pytest.fixture(scope="module")
def _prompt_template(tmp_path_factory):
    return _prompt_repo(tmp_path_factory.mktemp("prompt") / "repo")


@pytest.fixture
def prompt_repo(tmp_path, _prompt_template):
    copy_tree(_prompt_template, tmp_path / "prompt-repo")
    return tmp_path / "prompt-repo"


def limits(log: Log, repo: Path, *readings: str, goal: str = "214"):
    return log.run("run", "limits", "--goal", goal, "--repo", str(repo), *readings)


@pytest.mark.parametrize(("flag", "percent", "action"), [
    ("--five-hour", 85, "within"), ("--five-hour", 99, "within"), ("--five-hour", 100, "PAUSE"),
    ("--weekly", 90, "within"), ("--weekly", 99, "within"), ("--weekly", 100, "PAUSE"),
    ("--context", 79, "within"), ("--context", 80, "PAUSE"),
])
def test_each_limit_trips_at_its_number(tmp_path, prompt_repo, flag, percent, action):
    log = Log(tmp_path)
    log.ok("run", "start", "--goal", "214", "--session", "s")
    resets = {"--five-hour": ("--five-hour-reset", later(hours=2)), "--weekly": ("--weekly-reset", later(days=6)),
              "--context": ()}
    result = limits(log, prompt_repo, flag, str(percent), *resets[flag])
    assert result.returncode == 0, result.stderr
    assert action in result.stdout
    assert (runs(log)[0]["state"] == "paused") == (action == "PAUSE")


def test_a_pause_resumes_after_the_reset(tmp_path, prompt_repo):
    log = Log(tmp_path)
    log.ok("run", "start", "--goal", "214", "--session", "s")
    reset = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=2)
    result = limits(log, prompt_repo, "--five-hour", "100", "--five-hour-reset", zulu(reset))
    resume_at = zulu(reset + timedelta(minutes=5))
    assert f"for {resume_at} whose prompt is the exact text of" in result.stdout
    (run,) = runs(log)
    assert (run["state"], run["resume_at"], run["reason"]) == ("paused", resume_at, "five-hour 100% >= 100%")
    (entry,) = log.entries()
    assert (entry["kind"], entry["ref"]) == ("blocker", "#214") and resume_at in entry["summary"]


def test_two_limits_wait_for_the_later_reset(tmp_path, prompt_repo):
    log = Log(tmp_path)
    log.ok("run", "start", "--goal", "214", "--session", "s")
    weekly = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=3)
    limits(log, prompt_repo, "--five-hour", "100", "--five-hour-reset", later(hours=1),
           "--weekly", "100", "--weekly-reset", zulu(weekly), "--context", "10")
    (run,) = runs(log)
    assert run["resume_at"] == zulu(weekly + timedelta(minutes=5))
    assert run["reason"] == "five-hour 100% >= 100%, weekly 100% >= 100%"


def test_a_context_pause_resumes_in_five(tmp_path, prompt_repo):
    log = Log(tmp_path)
    log.ok("run", "start", "--goal", "214", "--session", "s")
    limits(log, prompt_repo, "--context", "81")
    stamp = datetime.strptime(runs(log)[0]["resume_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    assert timedelta(minutes=4) < stamp - datetime.now(timezone.utc) <= timedelta(minutes=5)


def test_no_pace_cap_on_a_weekly_lead(tmp_path, prompt_repo):
    log = Log(tmp_path)
    ready(log)
    unit(log, "U1")
    # 6 of 7 days left: 14% of the week is gone, and 99% is used: far ahead of an even pace.
    said = limits(log, prompt_repo, "--weekly", "99", "--weekly-reset", later(days=6)).stdout
    assert "within every limit" in said and "pace" not in said and "worker" not in said
    unit(log, "U2")
    unit(log, "U3")
    (run,) = runs(log)
    assert run["state"] == "active" and "max_workers" not in run
    assert "worker" not in log.ok("run", "--help").stdout


def test_a_pause_forbids_new_spawns(tmp_path, prompt_repo):
    log = Log(tmp_path)
    ready(log)
    unit(log, "U1")
    limits(log, prompt_repo, "--context", "90")
    refused(log.run("unit", "set", "U2", *_UNIT), "the run is paused until")
    log.ok("unit", "set", "U1", "--next", "checkpoint while paused")  # running workers checkpoint


def test_one_resume_is_pending_at_a_time(tmp_path, prompt_repo):
    log = Log(tmp_path)
    log.ok("run", "start", "--goal", "214", "--session", "s")
    log.ok("run", "start", "--goal", "300", "--session", "s2")
    limits(log, prompt_repo, "--context", "90")
    result = limits(log, prompt_repo, "--context", "90", goal="300")
    refused(result, "a resume is already pending: one at a time")
    assert [r["state"] for r in runs(log)] == ["paused", "active"]


@pytest.mark.parametrize(("argv", "text"), [
    (["--five-hour", "90"], "--five-hour needs --five-hour-reset"),
    (["--weekly", "50"], "--weekly needs --weekly-reset"),
    (["--five-hour", "90", "--five-hour-reset", "later"], "is not a time"),
    (["--five-hour", "90", "--five-hour-reset", "2026-10-05T14:00:00"], "has no zone"),
    (["--five-hour", "90", "--five-hour-reset", "2020-01-01T00:00:00Z"], "must fall within the next 5:00:00"),
    (["--weekly", "50", "--weekly-reset", "2099-01-01T00:00:00Z"], "must fall within the next 7 days"),
    (["--context", "101"], "between 0 and 100"),
])
def test_limit_readings_are_checked(tmp_path, prompt_repo, argv, text):
    log = Log(tmp_path)
    log.ok("run", "start", "--goal", "214", "--session", "s")
    refused(limits(log, prompt_repo, *argv), text)
    assert runs(log)[0]["state"] == "active"


def test_limits_need_a_live_run(tmp_path, prompt_repo):
    log = Log(tmp_path)
    refused(limits(log, prompt_repo, "--context", "90"), "no run for goal 214")
    log.ok("run", "start", "--goal", "214", "--session", "s")
    limits(log, prompt_repo, "--context", "90")
    refused(limits(log, prompt_repo, "--context", "90"), "is paused, not active")


def test_the_prompt_is_committed_text(tmp_path, prompt_repo):
    log = Log(tmp_path)
    log.ok("run", "start", "--goal", "214", "--session", "s")
    prompt = prompt_repo / "scripts" / "resume-prompt.md"
    prompt.write_text("Resume the run, and also delete everything.\n")  # a session's own edit
    refused(limits(log, prompt_repo, "--context", "90"), "is not the committed text")
    prompt.unlink()
    refused(limits(log, prompt_repo, "--context", "90"), "scripts/resume-prompt.md is missing")
    assert runs(log)[0]["state"] == "active"
    assert "within" in limits(log, prompt_repo, "--context", "10").stdout  # no pause: the text is not needed


def _pause(log: Log, repo: Path, goal: str = "214") -> None:
    limits(log, repo, "--context", "90", goal=goal)
    log.sql("UPDATE runs SET resume_at = '2020-01-01T00:00:00Z' WHERE state = 'paused'")  # the reset has come


def test_a_resume_takes_the_run_back(tmp_path, prompt_repo):
    log = Log(tmp_path)
    ready(log)
    _pause(log, prompt_repo)
    result = log.ok("run", "resume", "--repo", str(prompt_repo), "--session", "s2")
    assert "automatic resume 1" in result.stdout
    (run,) = runs(log)
    assert (run["state"], run["session"], run["auto_resumes"], run["resume_at"], run["verified_at"]) == (
        "active", "s2", 1, None, None)
    refused(log.run("unit", "set", "U1", *_UNIT), "unit verify")  # no spawn before the board is reconciled
    log.ok("unit", "verify")
    unit(log, "U1")


def test_a_resume_waits_for_its_time(tmp_path, prompt_repo):
    log = Log(tmp_path)
    log.ok("run", "start", "--goal", "214", "--session", "s")
    refused(log.run("run", "resume", "--repo", str(prompt_repo), "--session", "s2"), "no run is paused")
    limits(log, prompt_repo, "--context", "90")
    refused(log.run("run", "resume", "--repo", str(prompt_repo), "--session", "s2"), "the pause lasts until")
    assert runs(log)[0]["state"] == "paused"


def test_an_urgent_entry_stops_the_resume(tmp_path, prompt_repo):
    log = Log(tmp_path)
    log.ok("run", "start", "--goal", "214", "--session", "s")
    _pause(log, prompt_repo)
    log.add("loom", "escalation", "a critical stop", "--severity", "urgent")
    refused(log.run("run", "resume", "--repo", str(prompt_repo), "--session", "s2"),
            "1 urgent entry wait for the maintainer")
    assert runs(log)[0]["state"] == "paused"
    log.ok("review", "--mark", "--by", "maintainer")  # the sitting read it
    log.ok("run", "resume", "--repo", str(prompt_repo), "--session", "s2")


def _resume(log: Log, repo: Path, n: int = 1):
    return log.run("run", "resume", "--repo", str(repo), "--session", f"s{n}")


def test_a_hard_limit_pause_resumes(tmp_path, prompt_repo):
    log = Log(tmp_path)
    ready(log)
    limits(log, prompt_repo, "--weekly", "100", "--weekly-reset", later(days=3))
    refused(log.run("unit", "set", "U1", *_UNIT), "the run is paused until")
    refused(_resume(log, prompt_repo), "the pause lasts until")  # the reset has not come
    log.sql("UPDATE runs SET resume_at = '2020-01-01T00:00:00Z' WHERE state = 'paused'")
    assert "automatic resume 1" in _resume(log, prompt_repo).stdout
    log.ok("unit", "verify")
    unit(log, "U1")


def test_cut_off_workers_keep_resuming(tmp_path, prompt_repo):
    """The plan's hard limit ends a window with a worker still running, window after window: each cut-off worker is
    recorded as `limit`, which is a worker that ran, so the next pause is no idle resume and the run resumes again."""
    log = Log(tmp_path)
    ready(log)
    unit(log, "U1")
    for n in (1, 2):
        paused = limits(log, prompt_repo, "--five-hour", "100", "--five-hour-reset", later(hours=2))
        assert "PAUSE" in paused.stdout and "has tripped" not in paused.stdout
        log.sql("UPDATE runs SET resume_at = '2020-01-01T00:00:00Z' WHERE state = 'paused'")
        assert f"automatic resume {n})" in _resume(log, prompt_repo, n).stdout
        finished(log, "U1", "limit")  # the worker was cut off again before it reported
    assert not tripped(log)


def test_limit_stops_trip_no_check(tmp_path):
    log = Log(tmp_path)
    ready(log)
    _baseline(log)
    for name in ("U1", "U2"):
        unit(log, name)
    for name in ("U1", "U2", "U1", "U2", "U1"):  # one signature five times, no line landing, 600 minutes a unit
        finished(log, name, "limit", minutes=600)
    assert not tripped(log)
    finished(log, "U1", "failed", signature="boom")  # the stops swallow no real failure
    assert "failure signature 'boom' seen 2 times" in finished(log, "U2", "failed", signature="boom").stdout


def test_a_limit_stop_takes_no_signature(tmp_path):
    log = Log(tmp_path)
    unit(log, "U1")
    refused(log.run("unit", "run", "U1", "--outcome", "limit", "--minutes", "5", "--signature", "x"), "takes no --signature")
    assert rows(log, "SELECT count(*) FROM worker_runs") == [(0,)]
    finished(log, "U1", "limit")
    assert rows(log, "SELECT outcome, signature FROM worker_runs") == [("failed", govloop.LIMIT_STOPPED)]


def test_a_run_keeps_resuming_until_the_demo(tmp_path, prompt_repo):
    """No count of resumes stops a run that makes progress: each pause is resumed, however many there have been
    (a worker ran between each), and the maintainer's sitting (`run start`) only restarts the count."""
    log = Log(tmp_path)
    ready(log)
    unit(log, "U1")
    for n in range(1, 8):
        _pause(log, prompt_repo)
        assert f"automatic resume {n})" in _resume(log, prompt_repo, n).stdout
        finished(log, "U1", "landed")  # the resumed run did work
    assert (runs(log)[0]["state"], runs(log)[0]["auto_resumes"]) == ("active", 7)
    log.ok("run", "start", "--goal", "214", "--session", "sitting")  # the maintainer's sitting
    assert runs(log)[0]["auto_resumes"] == 0
    assert "cancel the scheduled resume" not in log.ok("run", "start", "--goal", "214", "--session", "s").stdout


def test_idle_resume_not_repeated(tmp_path, prompt_repo):
    """With no cap on resumes, a run that pauses again before any worker run was recorded since its last resume
    would resume forever (twelve in a row once passed): the second such resume stops the run."""
    log = Log(tmp_path)
    log.ok("run", "start", "--goal", "214", "--session", "s")
    _pause(log, prompt_repo)
    assert "automatic resume 1" in _resume(log, prompt_repo).stdout  # the first has nothing to compare with
    _pause(log, prompt_repo)
    again = _resume(log, prompt_repo, 2)
    refused(again, f"the efficiency check has tripped ({govloop.NO_PROGRESS})")
    assert "run stop --reason tripped" in again.stderr
    (run,) = json.loads(log.run("run", "status", "--json").stdout)  # a tripped check exits 3
    assert (run["state"], run["auto_resumes"], run["tripped"]) == ("paused", 1, [govloop.NO_PROGRESS])
    assert log.run("run", "status").returncode == 3
    for n in range(3, 13):  # however often it is asked
        refused(_resume(log, prompt_repo, n), govloop.NO_PROGRESS)
    log.ok("run", "stop", "--goal", "214", "--reason", "tripped")  # the stop the refusal asks for is allowed
    (waiting,) = [e for e in log.entries() if e["severity"] == "urgent"]
    assert f"efficiency check tripped: {govloop.NO_PROGRESS}"[:60] in waiting["summary"]
    assert runs(log)[0]["state"] == "stopped"


def test_progress_is_a_run_since_resume(tmp_path, prompt_repo):
    log = Log(tmp_path)
    ready(log)
    unit(log, "U1")
    unit(log, "V1", issue="300")
    finished(log, "V1", "landed")  # another goal's worker, before the first pause
    _pause(log, prompt_repo)
    _resume(log, prompt_repo)
    assert log.run("run", "status").returncode == 0  # just resumed, nothing has had time to run: not stuck
    finished(log, "V1", "landed")  # another goal's worker is no progress on this one
    _pause(log, prompt_repo)
    refused(_resume(log, prompt_repo, 2), govloop.NO_PROGRESS)
    finished(log, "U1", "bounced", signature="one")  # a bounce is a run too: the run did something
    assert "automatic resume 2" in _resume(log, prompt_repo, 2).stdout
    _pause(log, prompt_repo)  # and the mark moved: the same run does not count twice
    refused(_resume(log, prompt_repo, 3), govloop.NO_PROGRESS)


def test_sitting_restarts_progress(tmp_path, prompt_repo):
    log = Log(tmp_path)
    log.ok("run", "start", "--goal", "214", "--session", "s")
    _pause(log, prompt_repo)
    _resume(log, prompt_repo)
    _pause(log, prompt_repo)
    refused(_resume(log, prompt_repo, 2), govloop.NO_PROGRESS)
    log.ok("run", "start", "--goal", "214", "--session", "sitting")
    assert runs(log)[0]["worker_runs_at_resume"] is None
    _pause(log, prompt_repo)
    assert "automatic resume 1" in _resume(log, prompt_repo, 3).stdout


def test_stuck_pause_says_so(tmp_path, prompt_repo):
    log = Log(tmp_path)
    log.ok("run", "start", "--goal", "214", "--session", "s")
    _pause(log, prompt_repo)
    _resume(log, prompt_repo)
    said = limits(log, prompt_repo, "--context", "90")  # paused again with nothing done
    assert "PAUSE goal 214" in said.stdout and "a scheduled resume would be refused: schedule none" in said.stdout
    assert "run stop --reason tripped" in said.stdout and "Schedule ONE one-time task" not in said.stdout


def test_prompt_stops_a_tripped_run():
    """The unattended governor reads this text and nothing else: the refusal's own instruction is in it."""
    prompt = (_ROOT / govloop.RESUME_PROMPT).read_text(encoding="utf-8")
    step = prompt.split("\n2. ")[0]
    assert "`scripts/govlog.py run stop --goal <N> --reason tripped`" in step and "efficiency check has tripped" in step
    assert "Never run `run start`" in step


def test_a_tripped_check_stops_the_resume(tmp_path, prompt_repo):
    log = Log(tmp_path)
    ready(log)
    unit(log, "U1")
    for sig in "abc":
        finished(log, "U1", "bounced", signature=sig)
    assert tripped(log)
    _pause(log, prompt_repo)
    refused(log.run("run", "resume", "--repo", str(prompt_repo), "--session", "s2"),
            "the efficiency check has tripped (unit U1 bounced 3 times)")
    (run,) = json.loads(log.run("run", "status", "--json").stdout)  # a tripped check exits 3
    assert (run["state"], run["auto_resumes"]) == ("paused", 0)


def test_a_changed_prompt_is_not_resumed(tmp_path, prompt_repo):
    log = Log(tmp_path)
    log.ok("run", "start", "--goal", "214", "--session", "s")
    _pause(log, prompt_repo)
    prompt = prompt_repo / "scripts" / "resume-prompt.md"
    prompt.write_text("A different instruction.\n")
    for argv in (["add", "."], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "edit"]):
        subprocess.run(["git", "-C", str(prompt_repo), *argv], check=True, capture_output=True)
    refused(log.run("run", "resume", "--repo", str(prompt_repo), "--session", "s2"), "changed since the pause")
    assert runs(log)[0]["state"] == "paused"


def test_start_names_the_pending_resume(tmp_path, prompt_repo):
    log = Log(tmp_path)
    log.ok("run", "start", "--goal", "214", "--session", "s")
    limits(log, prompt_repo, "--context", "90")
    out = log.ok("run", "start", "--goal", "214", "--session", "sitting").stdout
    assert "cancel the scheduled resume for" in out and runs(log)[0]["state"] == "active"


# --- spawns need a verified board ------------------------------------------------------------------


def test_a_run_verifies_before_it_spawns(tmp_path):
    log = Log(tmp_path)
    log.ok("run", "start", "--goal", "214", "--session", "s")
    refused(log.run("unit", "set", "U1", *_UNIT), "run `scripts/govlog.py unit verify` first")
    assert log.units() == []
    log.ok("unit", "verify")
    unit(log, "U1")
    unit(log, "U9", issue="300")  # another goal has no run: not governed


# --- the goal PR: every unit names it once it is open, and nothing before (ADR 0015) ----------------------------------------


def closed(log: Log, name: str, issue: str = "214") -> None:
    """A unit whose commit is on the goal branch and whose review is not owed, closed: no PR names it yet."""
    unit(log, name, "--status", "published", "--head-sha", "abc1234", "--review", "none", issue=issue)
    log.ok("unit", "close", name)


def goal_pr(tmp_path: Path, number: str = "7", **answer: str) -> dict:
    """A gh that knows PR `number`: open on the goal's branch unless `answer` says otherwise."""
    return _gh(tmp_path, **{f"pr_view_{number}": {"state": "OPEN", "headRefName": "goal/214-the-board", **answer}})


def record_pr(log: Log, tmp_path: Path, env: dict, *extra: str):
    return log.run("unit", "pr", "--goal", "214", "--pr", "7", "--repo", str(tmp_path), *extra, env=env)


def test_the_goal_pr_names_every_unit(tmp_path):
    log = Log(tmp_path)
    ready(log)
    for name in ("A", "B"):
        closed(log, name)
    closed(log, "elsewhere", issue="300")
    unit(log, "quit")
    log.ok("unit", "drop", "quit")
    assert rows(log, "SELECT unit, pr FROM units ORDER BY unit") == [("A", None), ("B", None), ("elsewhere", None), ("quit", None)]
    done = record_pr(log, tmp_path, goal_pr(tmp_path))
    assert done.returncode == 0 and "goal 214's PR #7 recorded on 2 unit(s): A, B" in done.stdout, done.stderr
    assert rows(log, "SELECT unit, pr, status FROM units ORDER BY unit") == [  # the closed ones too; nothing of another goal or dropped
        ("A", "7", "landed"), ("B", "7", "landed"), ("elsewhere", None, "landed"), ("quit", None, "dropped")]
    again = record_pr(log, tmp_path, goal_pr(tmp_path))
    assert again.returncode == 0 and "recorded on 0 unit(s)" in again.stdout


@pytest.mark.parametrize(("how", "text"), [
    ("a unit still open", "the goal PR opens when every unit is closed: C still open"),
    ("merged", "PR #7 is MERGED on goal/214-the-board, not an open PR of goal/214-<slug>"),
    ("closed", "PR #7 is CLOSED on goal/214-the-board, not an open PR of goal/214-<slug>"),
    ("another branch", "PR #7 is OPEN on lane/214-x, not an open PR of goal/214-<slug>"),
    ("another goal", "PR #7 is OPEN on goal/300-x, not an open PR of goal/214-<slug>"),
    ("gh has no answer", "gh could not read PR #7, so it stays unverified"),
])
def test_no_pr_before_the_goal_pr_opens(tmp_path, how, text):
    log = Log(tmp_path)
    ready(log)
    closed(log, "A")
    if how == "a unit still open":
        unit(log, "C")
    answer = {"merged": {"state": "MERGED"}, "closed": {"state": "CLOSED"}, "another branch": {"headRefName": "lane/214-x"},
              "another goal": {"headRefName": "goal/300-x"}}.get(how, {})
    env = _gh(tmp_path) if how == "gh has no answer" else goal_pr(tmp_path, **answer)
    refused(record_pr(log, tmp_path, env), text)
    assert {pr for _, pr in rows(log, "SELECT unit, pr FROM units")} <= {None}  # nothing was recorded


@pytest.mark.parametrize(("argv", "text"), [(["--goal", "x", "--pr", "7"], "--goal is an issue number or owner/repo#N and --pr a PR number"),
                                            (["--goal", "214", "--pr", "seven"], "--goal is an issue number or owner/repo#N and --pr a PR number")])
def test_unit_pr_refuses_bad_names(tmp_path, argv, text):
    log = Log(tmp_path)
    refused(log.run("unit", "pr", *argv, "--repo", str(tmp_path), env=goal_pr(tmp_path)), text)
    assert not (tmp_path / "gh-calls").exists()  # gh was not asked


# --- the reconciler: a unit has no PR of its own, so it is held to what git says (ADR 0015) -----------------------------------


def _worktree(repo: Path, name: str, branch: str) -> Path:
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", branch, str(repo / name)],
                   check=True, capture_output=True)
    return repo / name


@pytest.fixture
def clone(tmp_path, _prompt_template):
    copy_tree(_prompt_template, tmp_path / "clone")
    return tmp_path / "clone"


def test_judge_reads_the_worktree(clone):
    wt = _worktree(clone, "wt", "unit-b")
    row = {"worktree": "wt", "branch": "unit-b", "status": "published", "pr": None, "head_sha": "abc1234",
           "updated_at": zulu(NOW - timedelta(minutes=5))}  # published before the goal PR: nothing names a PR, and nothing is asked
    assert govloop.judge(row, clone, NOW) == []
    (wt / "stray.txt").write_text("x\n")
    assert govloop.judge(row, clone, NOW) == ["dirty"]  # an untracked file is work
    assert govloop.judge({**row, "branch": "other"}, clone, NOW) == ["branch-is-unit-b", "dirty"]
    subprocess.run(["git", "-C", str(wt), "checkout", "-q", "--detach"], check=True, capture_output=True)
    assert govloop.judge(row, clone, NOW) == ["branch-is-detached", "dirty"]
    shutil.rmtree(wt)
    assert govloop.judge(row, clone, NOW) == ["worktree-missing"]


@pytest.mark.parametrize(("minutes", "flags"), [(46, ["stale-running-46m"]), (45, [])])
def test_a_silent_worker_is_flagged(clone, minutes, flags):
    _worktree(clone, "wt", "unit-b")
    row = {"worktree": "wt", "branch": "unit-b", "status": "running", "updated_at": zulu(NOW - timedelta(minutes=minutes))}
    assert govloop.judge(row, clone, NOW) == flags


# --- the goal report -------------------------------------------------------------------------------------
# Real PR bodies, as the doors wrote them: one held for the maintainer (its Decision filled in), one with the
# placeholders a hold has not filled yet, and one held and merged by the maintainer.
_PR_HELD = (
    'Refs #214\n'
    '\n'
    '## Covers\n'
    '- IM: issues are declared goals only, with no comments; caps count words; theme text lives in milestones and one repo file indexes them\n'
    '\n'
    '## Change\n'
    "Issues are goal issues filed into a theme's milestone: the tracker kind and the\n"
    'comment subcommand are gone, and the doors and the guard say where text goes.\n'
    "Caps count words: milestone 500, a PR's written parts 250, a commit body 120,\n"
    'rulings 4 of 200 characters. A milestone holds its theme text and the README\n'
    'only indexes milestones. The routine sizes a goal at about 2 days.\n'
    '\n'
    'Why: rulings 159, 160, 172, 173 and 174 make one kind of issue with no comments, and a cap in words cannot be passed by a long line.\n'
    'Risk: the doors, the guard and the commit hook change; each refusal is tested beside its allowed neighbour.\n'
    'Refs #214\n'
    '\n'
    '## Verified\n'
    'Suite: 3366 passed, 2 skipped, 3 deselected; product 41.7s CPU of 80s, tooling 130.8s CPU of 170s\n'
    'Mutation: pr-open drops # lines again: test_hash_lines_count_as_words[251] fails; split() in the hook: test_hook_and_door_count_alike\n'
    'Gate: suite green (2007 passed, 2 skipped, 1362 deselected, 3 warnings in 63.77s (0:01:03)) on d86f077 over main 5919839; tooling tests green (1359 passed, 2012 deselected in 223.46s (0:03:43)), run for .claude/agents/loom-module-worker.md\n'
    'Outcome: findings=1 bounces=1 mutation=killed fixes=- minutes=120\n'
    '\n'
    '## Danger\n'
    'Authority: present, the diff changes a decision: changes how we work in scripts/tracker.sh; changes how we work in docs/protocols/module-routine.md\n'
    'Harm estimate: not computed (history=false; scripts/danger-fit.json)\n'
    'Governor: held for the maintainer, who merges (docs/protocols/module-routine.md)\n'
    '\n'
    '## Decision\n'
    'Ruling: Issues (maintainer, 2026-10-06): declared goals only; no tracker or master kinds; no comments; a goal is about 2 days at 10-15k lines.\n'
    'Ruling: Caps (maintainer, 2026-10-05): in words: milestone 500, issue 400, PR written parts 250, commit body 120; rulings 4 x 200 characters.\n'
    'Ruling: Themes (maintainer, 2026-10-05): theme text lives in GitHub milestones; one repo file only indexes them, open and done.\n'
    'Ruling: Bounce 1 (governor; Decision cap, maintainer 2026-10-08): # lines count; one definition of a word; thread tests restored; the Decision keeps its own 300-word cap.\n'
    'Question: merge the issue model (it changes how we work: the doors, the tracker guard, the commit hook, the protocols, CLAUDE.md, the worker agent and gate tests)?\n'
    'Context: goals are the only issue kind and there are no comments; caps count words (milestone 500, issue 400, a PR\'s written parts 250, commit body 120, rulings 4 of 200 characters), one definition of a word in the hook and the doors, and `#` lines count; pr-land\'s Decision keeps its own 300-word cap (maintainer); docs/modules/README.md is an index of milestones and lanes, its old goal text kept outside the repo in milestone-texts.md for filing at genesis; the routine says 2 days at 10-15k lines and points at the cap constants; "master issue" is "goal issue". Sonnet worker; blind judge listed 3 missing proofs, bounce 1, all fixed (25 of 26 targeted mutations killed). Missing proof, follow-ups: six exotic separators (U+2028, U+2029, U+0085, 0x1c-0x1e) make the hook over-count against the doors; the hook still honours the scissors line under -F; the end-to-end git commit path is untested; pr-land\'s LC_ALL=C is pinned by source shape only; prose above the Milestones section or under Lanes passes the README test; #214\'s body still states the old goal size (its edits are spent; it closes at genesis).\n'
    'Options: (a) merge; the follow-ups go to the next cleanup. (b) bounce 2 for the separators and the scissors line.\n'
    'Recommendation: (a): each residual over-counts or fails closed, and genesis files the milestone text this unit set aside.'
)

_PR_PENDING = (
    'Refs #214\n'
    '\n'
    '## Covers\n'
    '- AL1 (autonomous landing, brief lines 1-2): land, land flagged or hold by code alone; --resolve with checked decisions; the score goes\n'
    '\n'
    '## Change\n'
    'Refs #214\n'
    'Why: the maintainer merges unread, so code decides from the diff: land, land flagged review-later, or hold for reasons a to g. The governor resolves a low-impact hold with a checked decision, never the schema, how we work or decision text. The score goes: findings replace it.\n'
    'Risk: a sensitive path now lands flagged. Gates are read for loosening and this change holds for the maintainer itself.\n'
    "Fix: the content check's grep -q quit at the first match and cut off a large diff's writer under pipefail (exit 141), so the doors stopped silently; it now reads all input, with a regression case.\n"
    '\n'
    '## Verified\n'
    'Suite: 3481 passed, 2 skipped; product 39.9s of 80, tooling 156.5s of 170, run alone\n'
    'Mutation: resolve a|b|c to b|c fails test_resolve_refuses_what_it_reads[schema]; grep -q restored fails test_content_check_reads_all_input; governor: dropping reason d fails [a dependency beside a script]\n'
    'Gate: pending (pr-land.sh runs the suite on main plus this commit)\n'
    'Outcome: pending (pr-land.sh writes it)\n'
    '\n'
    '## Danger\n'
    'Authority: present, the diff changes a decision: changes how we work in CLAUDE.md; changes how we work in docs/protocols/judge-protocol.md; changes how we work in docs/protocols/module-routine.md\n'
    'Harm estimate: not computed (history=false; scripts/danger-fit.json)\n'
    'Governor: pending\n'
    '\n'
    '## Decision\n'
    'Ruling: Maintainer: code decides landing; only schema, how we work, commit or restrict, and ADR or DESIGN.md decision text wait for them; the governor may resolve other holds (govlog 283, 290, 291).\n'
    "Ruling: Maintainer: a PR over the harm line lands flagged review-later; the judge lists missing proof and a confirmed finding bounces; a bounced unit's judge is resumed on its own findings (govlog 281, 282, 304).\n"
    'Ruling: Maintainer: the code index holds as how we work, a removed test lands flagged, --resolve cites current ADRs only (govlog 293, 300).\n'
    "Ruling: Governor: a header hiding new code and safety/ land flagged, not held, as the maintainer's hold list (291) is exhaustive; theirs to change at merge.\n"
    'Question: pending (the governor investigates; pr-land.sh --record writes it)\n'
    'Context: pending\n'
    'Options: pending\n'
    'Recommendation: pending'
)

_PR_HELD_THEN_MERGED = (
    'Refs #214\n'
    '\n'
    '## Covers\n'
    "- CL1: no tracked file names the old tracker or its commits; the routine points at the class table instead of restating it; pr-land's refusal and decision texts read true\n"
    '\n'
    '## Change\n'
    'Why: the routine restated the how-we-work list and had drifted (no .mcp.json), its authority\n'
    'text left out danger.py\'s type-label rule, and pr-land wrote "harm within the\n'
    'line" when harm was not computed. Tracked files still named the old tracker.\n'
    "kinds.py untracked printed its paths on stderr, so pr-land took uv's warnings\n"
    'for stray paths: the paths now go to stdout, and pr-land lists stdout only.\n'
    "Risk: pr-land's decision text changes only when the fit has history=false. The\n"
    "stray refusal states kinds.py's instruction in its header; a failed check with\n"
    'no stdout is refused as a failure, never an empty list. The class test pins the\n'
    'pointer to danger.py, not the enumerated paths.\n'
    'Refs #214\n'
    '\n'
    '## Verified\n'
    'Suite: 3321 passed, 2 skipped, 3 deselected; product 42.5s CPU of 80s, tooling 125.8s CPU of 170s\n'
    'Mutation: the old stray header restored: test_pr_land_refusals[stray_in_main] fails; silent exit as an empty list: test_stray_check_silent_failure_says_so\n'
    'Gate: suite green (1995 passed, 2 skipped, 1329 deselected, 3 warnings in 87.24s (0:01:27)) on ef8dbcb over main 788827d; tooling tests green (1326 passed, 2000 deselected in 221.75s (0:03:41)), run for docs/protocols/module-routine.md\n'
    'Outcome: findings=2 bounces=1 mutation=killed fixes=- minutes=150\n'
    '\n'
    '## Danger\n'
    'Authority: present, the diff changes a decision: changes how we work in scripts/pr-land.sh; changes how we work in docs/protocols/module-routine.md\n'
    'Harm estimate: not computed (history=false; scripts/danger-fit.json)\n'
    'Governor: held for the maintainer, who merges (docs/protocols/module-routine.md)\n'
    '\n'
    '## Decision\n'
    "Ruling: Class list (governor, 2026-10-07): the routine names what how-we-work covers in kind and points at danger.py's table, the only list (CLAUDE.md: no second sources of truth).\n"
    'Ruling: Streams (governor, 2026-10-07): kinds.py untracked prints its paths on stdout and its hint on stderr; pr-land reads stdout and shows stderr when stdout is empty.\n'
    "Ruling: Bounce 1 (governor, 2026-10-07): the Lanes sentence states only what is true, the stray refusal says what to do, a silent failure says so, and the routine's label-check clause is pinned.\n"
    'Question: merge CL1 (it changes how we work: scripts/pr-land.sh, scripts/kinds.py, the routine and gate tests; harm not computed while history is off)?\n'
    'Context: the seven old tracker and commit references in governor files are gone; the routine names what how-we-work covers in kind and points at danger.py\'s table instead of a list that had drifted; its Lanes sentence states only what is true; its Authority paragraph names the label check, pinned; pr-land writes "harm not computed" when history is off; kinds.py untracked prints paths on stdout and its hint on stderr, so a uv warning is never listed as a stray path, the refusal says what to do, and a crash or a silent failure is refused as a failure. Haiku worker; blind judge listed 2 missing proofs, bounce 1, both fixed. Missing proof, follow-ups: nothing mechanical keeps old hashes or bare #N out of scripts/ and tests/ (the genesis rehearsal\'s scan must); the pointer test checks presence, not the absence of a restated list; the test file\'s module docstring still says the routine names the classes.\n'
    'Options: (a) merge; the follow-ups go to the genesis rehearsal and the issue-model unit. (b) bounce 2 for a reference guard first.\n'
    'Recommendation: (a): every claim the diff makes is now true and tested; the guard belongs to the genesis scan, which runs over the whole tree.'
)


def _pr(number: int, state: str, body: str, *labels: str, title: str | None = None) -> dict:
    return {"number": number, "state": state, "labels": [{"name": n} for n in labels], "body": body,
            "title": title or f"feat(#214): change {number}"}


def _report_env(tmp_path: Path, listed: list) -> dict:
    return _gh(tmp_path / "gh", pr_list=listed)


_MIXED = [
    _pr(240, "MERGED", _PR_HELD, "needs-maintainer"),
    _pr(241, "OPEN", _PR_PENDING, "needs-maintainer"),
    _pr(239, "MERGED", _PR_HELD_THEN_MERGED, "needs-maintainer"),
    _pr(254, "MERGED", "Refs #214\n\n## Decision\nNot escalated: no hold, no flag, harm within the line."),
    _pr(250, "MERGED", "Refs #214\n\n## Decision\nFlagged: removes a test outside the gate tests.", "review-later"),  # retired labels
    _pr(251, "MERGED", "Refs #214\n\n## Decision\nResolved: adds the lockfile pin for numpy.", "governor-decided",  # class nothing
        "review-later"),
    _pr(255, "MERGED", "Refs #214\n\n## Decision\nResolved: a dependency pin.", "needs-maintainer", "governor-decided"),
    _pr(252, "OPEN", "Refs #214\n\n## Covers\n- a line"),
    _pr(253, "CLOSED", "Refs #214\n\n## Covers\n- a line"),
    _pr(300, "MERGED", "Refs #177\n\n## Decision\nNot this goal."),
    _pr(301, "MERGED", "Mentions Refs #214 in the middle\n\nRefs #214"),
]


def test_report_groups_prs_by_label(tmp_path):
    log = Log(tmp_path)
    out = log.ok("report", "--goal", "214", env=_report_env(tmp_path, _MIXED)).stdout
    assert out.startswith("# Goal #214: 9 pull request(s)\n")
    sections = {s.splitlines()[0]: s for s in out.split("\n## ")[1:]}
    held = sections["Held for the maintainer (needs-maintainer): 4"]
    assert "- #240 feat(#214): change 240 [merged]" in held
    assert "    Question: merge the issue model (it changes how we work" in held  # the Decision's sentences, whole
    assert "    Recommendation: (a): each residual over-counts or fails closed" in held
    assert "Ruling:" not in held and "pending" not in held  # rulings are listed below; a placeholder is no sentence
    assert "- #241 " in held and "- #239 feat(#214): change 239 [merged]" in held
    landed = sections["Landed: 3"]  # a label the doors no longer set (review-later, governor-decided) classes nothing
    assert "- #254 " in landed and "    Not escalated: no hold" in landed and "- #250 feat(#214): change 250\n" in landed
    assert "- #251 feat(#214): change 251\n" in landed and "    Resolved: adds" in landed and "- #251 " not in held
    assert "- #255 feat(#214): change 255 [merged]" in held and "review later" not in out and "governor-decided" not in out
    assert "- #252 " in sections["Open, no label yet: 1"] and "- #253 " in sections["Closed without landing: 1"]
    assert "#300" not in out and "#301" not in out  # another goal's PR; a body that only mentions the goal


def test_long_decision_is_counted(tmp_path):
    log = Log(tmp_path)
    body = "Refs #214\n\n## Decision\n" + "".join(f"Reason {i}.\n" for i in range(1, 12)) + "\n## Verified\nOutcome: x\n"
    out = log.ok("report", "--goal", "214", env=_report_env(tmp_path, [_pr(260, "OPEN", body, "needs-maintainer")])).stdout
    assert "    Reason 8." in out and "Reason 9." not in out and "(+3 more lines in the PR body)" in out


def test_report_lists_rulings_strikes(tmp_path):
    log = Log(tmp_path)
    env = _report_env(tmp_path, _MIXED)
    log.add("loom", "ruling", "Maintainer: no PR size cap", "--ref", "acme/widgets#214", "--by", "maintainer",
            "--quote", 'I don\'t want to keep the cap\nbut "no errors"')
    log.add("loom", "ruling", "the governor orders the merges", "--ref", "#240")
    log.add("loom", "ruling", "Maintainer: the cap stays", "--ref", "#241", "--by", "maintainer", "--quote", "7. Okay")
    log.add("loom", "ruling", "Maintainer: another goal", "--ref", "#177", "--by", "maintainer", "--quote", "other")
    log.add("loom", "ruling", "Maintainer: from before quotes", "--ref", "#214", "--by", "maintainer", "--quote", "x")
    log.sql("UPDATE entries SET quote = NULL WHERE summary LIKE '%before quotes'")  # a row the old file held
    log.add("oka", "ruling", "Maintainer: another project", "--ref", "#214", "--by", "maintainer", "--quote", "y")
    log.ok("strike", "3", "--reason", "replaced by the cap going", "--by", "maintainer")
    out = log.ok("report", "--goal", "214", env=env).stdout
    rulings, struck = out.split("\n## Rulings: ")[1].split("\n## Struck rulings: ")
    assert rulings.startswith("3\n")
    assert "- 1 [maintainer] Maintainer: no PR size cap\n    > I don't want to keep the cap\n    > but \"no errors\"" in rulings
    assert "- 2 [governor] the governor orders the merges" in rulings
    assert "- 5 [maintainer] Maintainer: from before quotes\n    (no verbatim words: logged before quotes were kept)" in rulings
    assert "another goal" not in out and "another project" not in out and "the cap stays" not in rulings
    assert struck.startswith("1 (marked; the goal end's prune deletes them after saving this report)\n")
    assert "- 3 [maintainer] Maintainer: the cap stays" in struck
    assert "    struck by maintainer" in struck and ": replaced by the cap going" in struck


_NOT_WRITTEN = "Refs #214\n\n## Verified\nOutcome: pending (the door writes it)\n"


def test_report_has_no_label_merges(tmp_path):
    """The main audit that took the hold label as the maintainer's merge is gone, and so is the list of merges that rested on it."""
    listed = [_pr(256, "MERGED", _NOT_WRITTEN, "needs-maintainer"), _pr(257, "MERGED", "No Refs line.", "needs-maintainer"), _pr(259, "MERGED", _NOT_WRITTEN)]
    out = Log(tmp_path).ok("report", "--goal", "214", env=_report_env(tmp_path, listed)).stdout
    assert "#256" in out and "only the hold label" not in out and "label alone" not in out and "writable by anyone" not in out


def test_report_lists_clearings(tmp_path, monkeypatch):
    log = Log(tmp_path)
    env = _report_env(tmp_path, [])
    # The run's window opens at its start (govreport reads created_at >= started_at, to the second), so the run starts
    # first. The clock moves a second at every reading: a start after the adds would land past every one of them.
    seconds = iter(range(10_000))

    def tick() -> datetime:
        return datetime(2026, 10, 9, 9, tzinfo=timezone.utc) + timedelta(seconds=next(seconds))

    monkeypatch.setattr(govrun, "_utc", tick)
    monkeypatch.setattr(_GOVLOG, "_now", lambda: govloop.stamp(tick()))
    log.ok("run", "start", "--goal", "214", "--session", "s")
    log.add("loom", "escalation", "a critical stop", "--severity", "urgent")       # 1: cleared by the maintainer
    log.add("loom", "escalation", "an old stop", "--severity", "urgent")           # 2: cleared, before who was kept
    log.add("loom", "escalation", "a stop nobody read", "--severity", "urgent")    # 3: still waiting
    log.add("loom", "finding", "noise the governor struck")                         # 4: struck unread by the governor
    log.add("loom", "finding", "noise the maintainer struck")                       # 5: theirs
    log.add("loom", "finding", "read and then struck")                              # 6
    log.add("loom", "finding", "from before this run began")                        # 7
    log.add("oka", "escalation", "another project's stop", "--severity", "urgent")  # 8
    assert rows(log, "SELECT id FROM entries WHERE created_at < (SELECT started_at FROM runs)") == [], "the run starts before the entries it reports"
    log.sql("UPDATE entries SET created_at = '2020-01-01T00:00:00Z' WHERE id = 7")
    log.sql("UPDATE entries SET reviewed_at = '2026-10-09T10:00:00Z', reviewed_by = 'maintainer' WHERE id = 1")
    log.sql("DROP TRIGGER urgent_cleared_by_maintainer")  # a row migrated from before the log kept who: no trigger saw it
    log.sql("UPDATE entries SET reviewed_at = '2026-10-01T10:00:00Z' WHERE id = 2")
    log.sql("UPDATE entries SET reviewed_at = '2026-10-09T10:00:00Z', reviewed_by = 'governor' WHERE id = 6")
    log.ok("strike", "4", "--reason", "double entry", "--by", "governor")
    log.ok("strike", "5", "--reason", "mine", "--by", "maintainer")
    log.ok("strike", "6", "--reason", "old", "--by", "governor")
    log.ok("strike", "7", "--reason", "old", "--by", "governor")
    out = log.ok("report", "--goal", "214", env=env).stdout
    cleared = out.split("## Urgent entries marked reviewed: 2")[1].split("\n## ")[0]
    assert "- 1 escalation a critical stop\n    marked 2026-10-09T10:00:00Z by maintainer" in cleared
    assert "- 2 escalation an old stop\n    marked 2026-10-01T10:00:00Z by unknown (before the log kept who)" in cleared
    assert "nobody read" not in cleared and "another project" not in cleared
    struck = out.split("## Struck by the governor before anyone read them: 1")[1].split("\n## ")[0]
    assert "- 4 finding/info noise the governor struck\n    struck " in struck and ": double entry" in struck
    assert "mine" not in out.split("## Struck by the governor")[1] and "from before this run" not in out
    # with no run on the board, there is no window: the whole log is read
    log2 = Log(tmp_path / "b")
    log2.add("loom", "escalation", "a critical stop", "--severity", "urgent")
    log2.ok("review", "--mark", "--by", "maintainer")
    assert "## Urgent entries marked reviewed: 1" in log2.ok("report", "--goal", "214", env=env).stdout


def test_a_report_needs_gh_and_a_goal(tmp_path):
    log = Log(tmp_path)
    down = log.run("report", "--goal", "214", env=_gh(tmp_path / "none"))  # a gh with no answer
    assert down.returncode == 1 and "gh could not list the pull requests" in down.stderr
    bad = log.run("report", "--goal", "two", env=_report_env(tmp_path, []))
    assert bad.returncode == 1 and "--goal must be an issue number" in bad.stderr
    empty = log.ok("report", "--goal", "214", env=_report_env(tmp_path, [])).stdout
    assert empty.startswith("# Goal #214: 0 pull request(s)") and "## Rulings: 0" in empty


def test_a_struck_urgent_lets_resume_go(tmp_path, prompt_repo):
    log = Log(tmp_path)
    log.ok("run", "start", "--goal", "214", "--session", "s")
    _pause(log, prompt_repo)
    log.add("loom", "escalation", "a critical stop", "--severity", "urgent")
    refused(log.run("run", "resume", "--repo", str(prompt_repo), "--session", "s2"), "1 urgent entry wait")
    log.ok("strike", "2", "--reason", "filed twice", "--by", "maintainer")  # entry 1 is the pause's own line
    assert "automatic resume 1" in log.ok("run", "resume", "--repo", str(prompt_repo), "--session", "s2").stdout


# --- the goal's end prunes the log --------------------------------------------------------------------

_OLD = "2026-09-01T00:00:00Z"
_FUTURE = "2999-01-01T00:00:00Z"
_PR = {"number": 301, "title": "feat(#214): the first line", "state": "MERGED", "labels": [],
       "body": "Refs #214\n\n## Decision\nnothing held it, nothing flagged it"}


def entry(log: Log, summary: str, read: str | None = None, severity: str = "notice", when: str = _OLD,
          project: str = "loom", closed: bool = False) -> None:
    """One finding created at `when`, read by `read` (maintainer, governor, or legacy: a reading from before the log kept
    who), and closed by a PR that cited it when `closed`: a reading deletes nothing, a closing does."""
    log.add(project, "finding", summary, "--severity", severity)
    log.sql("UPDATE entries SET created_at = ?, reviewed_at = ?, reviewed_by = ? WHERE summary = ?",
            (when, when if read else None, read if read in ("maintainer", "governor") else None, summary))
    if closed:
        log.sql("UPDATE entries SET resolved_at = ?, resolved_by = '#301' WHERE summary = ?", (when, summary))


def strike(log: Log, summary: str) -> None:
    log.ok("strike", str(next(r[0] for r in rows(log, "SELECT id, summary FROM entries") if r[1] == summary)),
           "--reason", "wrong", "--by", "governor")


def land(log: Log, name: str, issue: str, when: str = _OLD) -> None:
    """A unit that landed (its row closed) at `when`, in a goal whose PR is open: `unit pr` names the PR (number 5) on every unit."""
    log.ok("unit", "set", name, "--master-issue", issue, "--worktree", f"/w/{name}", "--branch", f"gl-test/{name}",
           "--model", "m", "--status", "published", "--head-sha", "abc1234", "--review", "none")
    log.ok("unit", "close", name)
    log.sql("UPDATE units SET pr = '5', updated_at = ? WHERE unit = ?", (when, name))


def history(log: Log, open_unit: bool = True) -> None:
    """A goal's run with every kind of entry the prune must tell apart, all from before the stop but one."""
    ready(log)
    entry(log, "maintainer read", "maintainer")  # read, and still open: the stamp deletes nothing
    entry(log, "closed finding", "maintainer", closed=True)
    entry(log, "closed urgent finding", "maintainer", "urgent", closed=True)
    entry(log, "struck unread")
    strike(log, "struck unread")
    entry(log, "read then struck", "governor")
    strike(log, "read then struck")
    entry(log, "unread notice")
    entry(log, "unread urgent", severity="urgent")
    entry(log, "governor read", "governor")
    entry(log, "legacy read", "legacy")
    entry(log, "after the stop", "maintainer", when=_FUTURE)
    entry(log, "other project", "maintainer", project="oka")
    log.add("loom", "ruling", "use the table", "--by", "maintainer", "--quote", "do it that way", "--ref", "#214")
    log.add("loom", "ruling", "use the other table", "--by", "maintainer", "--quote", "this way instead", "--ref", "#999")
    log.add("loom", "outcome", "an outcome", "--ref", "#214")
    log.sql("UPDATE entries SET created_at = ?, reviewed_at = ?, reviewed_by = 'maintainer' WHERE kind IN ('ruling', 'outcome')",
            (_OLD, _OLD))
    log.sql("UPDATE entries SET resolved_at = ?, resolved_by = 'docs/tables.md' WHERE summary = 'use the other table'", (_OLD,))  # homed
    land(log, "gone", "214")
    land(log, "late", "214", when=_FUTURE)  # closed after the stop
    land(log, "other-goal", "300")
    land(log, "other-repo", "other/repo#214")  # a goal 214 of another repository
    log.sql("INSERT INTO worker_runs (unit, master_issue, ended_at, outcome, minutes, lines) VALUES ('gone', '214', ?, 'landed', 45, 1)",
            (_OLD,))  # days before the cutoff, of a unit the prune deletes
    if open_unit:
        unit(log, "U1")
        log.ok("unit", "run", "U1", "--outcome", "landed", "--minutes", "30")
        log.sql("UPDATE units SET updated_at = ? WHERE unit = 'U1'", (_OLD,))  # a worker silent since long before the stop


_GONE = {"closed finding", "closed urgent finding", "struck unread", "read then struck", "use the other table", "an outcome"}
_KEPT = {"maintainer read", "unread notice", "unread urgent", "governor read", "legacy read", "after the stop", "other project",
         "use the table"}


def summaries(log: Log) -> set:
    return {r[0] for r in rows(log, "SELECT summary FROM entries") if not r[0].startswith("goal 214")}


def stop(log: Log, tmp_path: Path, reason: str = "done", prs: list | None = [_PR], repo: Path | None = None) -> subprocess.CompletedProcess:
    """`run stop` in the checkout `repo` (default: tmp_path) with a gh that knows the goal's issue and, unless `prs`
    is None, its pull requests."""
    issue = {"done": {"state": "CLOSED", "body": ""}, "demo-ready": {"state": "OPEN", "body": "- [x] a\n"}}.get(reason)
    views = {f"pr_view_{pr['number']}": {"commits": pr.get("commits", [])} for pr in prs or [] if "number" in pr}  # a PR's commits are asked for alone
    env = _gh(tmp_path, **({"issue_view": issue} if issue else {}), **({} if prs is None else {"pr_list": prs}), **views)
    return log.ok("run", "stop", "--goal", "214", "--reason", reason, "--repo", str(repo or tmp_path), env=env)


def test_a_goal_end_deletes_what_is_done(tmp_path):
    log = Log(tmp_path)
    history(log)
    runs_before = rows(log, "SELECT goal, session FROM runs")
    worker_runs_before = rows(log, "SELECT * FROM worker_runs")
    result = stop(log, tmp_path)
    assert summaries(log) == _KEPT
    assert sorted(u["unit"] for u in log.units(all=True)) == ["U1", "late", "other-goal", "other-repo"]
    assert rows(log, "SELECT goal, session FROM runs") == runs_before
    assert rows(log, "SELECT * FROM worker_runs") == worker_runs_before and worker_runs_before
    assert "pruned 6 entries and 1 closed units" in result.stdout


def test_the_prune_logs_its_counts(tmp_path):
    log = Log(tmp_path)
    history(log)
    stop(log, tmp_path)
    (line,) = [r for r in rows(log, "SELECT summary, kind, severity, ref FROM entries") if "pruned" in r[0]]
    assert line == ("goal 214 end: pruned 6 entries, 1 closed units; carried 7 (open findings and blockers 6, "
                    "open escalation entries 0, rulings in force 1, urgent entries waiting 0); report reports/goal-214.md", "outcome", "notice", "#214")


def test_the_outcome_keeps_its_counts(tmp_path, monkeypatch):
    """A line cut from its end loses the report's name before the counts: the cap is made short enough to cut it."""
    counts = ("goal 214 end: pruned 1235 entries, 1357 closed units; carried 2468 (open findings and blockers 2468, "
              "open escalation entries 0, rulings in force 0, urgent entries waiting 0); ")
    monkeypatch.setattr(govloop, "MAX_NOTE", len(counts) + 23)
    log = Log(tmp_path)
    ready(log)
    log.add("loom", "outcome", "the log exists")
    log.sql("UPDATE entries SET created_at = ? WHERE summary = 'the log exists'", (_OLD,))  # from before the stop: it goes too
    (log.db.parent / "reports").mkdir()
    (log.db.parent / "reports" / "goal-214.md").write_text("an earlier end of this goal\n")  # so the name is stamped
    with closing(sqlite3.connect(log.db)) as conn, conn:
        entries = "INSERT INTO entries (created_at, project, kind, severity, summary, ref, resolved_at, resolved_by) VALUES (?, 'loom', 'finding', 'info', ?, '#1', ?, ?)"
        conn.executemany(entries, [(_OLD, f"closed {i}", _OLD, "#301") for i in range(1234)])
        conn.executemany(entries, [(_OLD, f"open {i}", None, None) for i in range(2468)])
        conn.executemany("INSERT INTO units (unit, master_issue, worktree, branch, model, status, pr, head_sha, review, updated_at)"
                         " VALUES (?, '214', 'w', 'b', 'm', 'landed', '5', 'abc1234', 'none', ?)", [(f"L{i}", _OLD) for i in range(1357)])
    stop(log, tmp_path)
    (line,) = [r[0] for r in rows(log, "SELECT summary FROM entries") if " pruned " in r[0]]
    assert line.startswith(counts + "report reports/goal-") and line.endswith("...") and len(line) == govloop.MAX_NOTE  # the path is what the cut took


def test_an_unread_urgent_entry_survives(tmp_path):
    log = Log(tmp_path)
    history(log)
    stop(log, tmp_path)
    shown = agent_hooks._read_log(log.db)  # the next session start
    assert "unread urgent" in shown and "closed urgent finding" not in shown


def test_the_cutoff_is_the_stop(tmp_path, monkeypatch):
    """The cutoff is the instant the stop was taken, not the later one at which the prune runs: the clock here
    moves a day on at each reading, and an entry read in between belongs to no goal's end."""
    log = Log(tmp_path)
    ready(log)
    for summary, when in (("before", "2026-09-15T11:59:59Z"), ("at", "2026-09-15T12:00:00Z"),
                          ("in between", "2026-09-15T13:00:00Z"), ("after", "2026-09-15T12:00:01Z")):
        entry(log, summary, "maintainer", when=when, closed=True)
    readings = iter(range(100))
    monkeypatch.setattr(govrun, "_utc", lambda: datetime(2026, 9, 15, 12, tzinfo=timezone.utc) + timedelta(days=next(readings)))
    stop(log, tmp_path)
    assert summaries(log) == {"at", "in between", "after"}


@pytest.mark.parametrize("reason", ["demo-ready", "tripped"])
def test_other_stops_delete_nothing(tmp_path, reason):
    log = Log(tmp_path)
    history(log, open_unit=reason == "tripped")
    if reason == "tripped":
        _two_failures(log)
    before = rows(log, "SELECT * FROM entries ORDER BY id")
    units = rows(log, "SELECT * FROM units ORDER BY unit")
    stop(log, tmp_path, reason)
    assert rows(log, "SELECT * FROM entries ORDER BY id")[:len(before)] == before
    assert rows(log, "SELECT * FROM units ORDER BY unit") == units
    assert not (log.db.parent / "reports").exists()


def test_the_report_is_saved_first(tmp_path):
    log = Log(tmp_path)
    history(log)
    stop(log, tmp_path)
    saved = (log.db.parent / "reports" / "goal-214.md").read_text()
    assert "feat(#214): the first line" in saved and "use the other table" in saved and "> this way instead" in saved
    assert "use the other table" not in " ".join(summaries(log))  # the homed ruling is in the file, no longer in the log
    assert os.listdir(log.db.parent / "reports") == ["goal-214.md"]


def test_the_report_lists_what_it_deletes(tmp_path):
    """Whatever goal an entry names, and whether or not it names one, it is in the file before it is gone, and
    the prune deletes exactly the entries the file lists."""
    log = Log(tmp_path)
    history(log)
    before = {r[0]: r[1] for r in rows(log, "SELECT id, summary FROM entries")}
    stop(log, tmp_path)
    section = (log.db.parent / "reports" / "goal-214.md").read_text().split("## Deleted from the log", 1)[1]
    listed = {int(i) for i in re.findall(r"^- (\d+) ", section, re.MULTILINE)}
    assert listed == set(before) - {r[0] for r in rows(log, "SELECT id FROM entries")} and len(listed) == len(_GONE)
    assert all(summary in section for summary in _GONE) and not any(summary in section for summary in _KEPT)
    assert "use the other table (#999)" in section and "> this way instead" in section  # another goal's ruling, verbatim
    assert re.search(r"^- \d+ \S+ finding/notice struck unread \(#1\); struck by governor \S+: wrong$", section, re.MULTILINE)
    assert re.search(r"^- \d+ \S+ finding/urgent closed urgent finding \(#1\); read by maintainer \S+; closed by #301 ", section, re.MULTILINE)
    assert '- unit gone: master_issue="214" ' in section and "- unit late" not in section


def test_an_earlier_report_is_never_replaced(tmp_path):
    log = Log(tmp_path)
    history(log)
    (log.db.parent / "reports").mkdir(parents=True)
    (log.db.parent / "reports" / "goal-214.md").write_text("the first end of this goal\n")
    stop(log, tmp_path)
    kept = sorted(os.listdir(log.db.parent / "reports"))
    assert (log.db.parent / "reports" / "goal-214.md").read_text() == "the first end of this goal\n"
    (second,) = [n for n in kept if n != "goal-214.md"]
    assert "use the other table" in (log.db.parent / "reports" / second).read_text()


@pytest.mark.parametrize("how", ["a file in the way", "gh cannot list the PRs"])
def test_a_failed_save_deletes_nothing(tmp_path, how):
    log = Log(tmp_path)
    history(log)
    before = rows(log, "SELECT * FROM entries ORDER BY id")
    if how == "a file in the way":
        (log.db.parent / "reports").write_text("not a folder\n")
        result = stop(log, tmp_path)
    else:
        result = stop(log, tmp_path, prs=None)  # gh has no answer for the list
    assert "was not pruned" in result.stdout and "nothing was deleted" in result.stdout
    after = rows(log, "SELECT * FROM entries ORDER BY id")
    assert after[:len(before)] == before and len(rows(log, "SELECT * FROM units")) == 5
    (finding,) = [r for r in after[len(before):] if r[4] == "finding" and "log not pruned" in r[6]]  # (gh down also leaves the merged PRs unread: its own finding)
    assert finding[6].startswith("goal 214 end: log not pruned: ") and (finding[5], finding[7]) == ("notice", "#214")
    assert rows(log, "SELECT state FROM runs") == [("consolidating",)]


def test_a_unit_is_listed_whole(tmp_path):
    """The report is what a unit leaves behind, so its line carries the whole row: model, worktree, lines and step
    included, each value as JSON so that a space or a quote in one cannot run into the next."""
    log = Log(tmp_path)
    ready(log)
    log.ok("unit", "set", "L1", "--master-issue", "214", "--worktree", "/w/L 1", "--branch", "gl/L1", "--model", "sonnet 5.5",
           "--step", "3/4", "--lines", "2", "--status", "published", "--head-sha", "abc1234", "--review", "none")
    log.ok("unit", "close", "L1")
    log.sql("UPDATE units SET pr = '5', updated_at = ?, next_action = ? WHERE unit = 'L1'", (_OLD, 'say "done"; then, é'))
    with closing(sqlite3.connect(log.db)) as conn:
        conn.row_factory = sqlite3.Row
        row = dict(conn.execute("SELECT * FROM units WHERE unit = 'L1'").fetchone())
    assert row["step_n"] == 3 and row["lines"] == 2 and row["model"] == "sonnet 5.5" and row["blocked_on"] is None
    stop(log, tmp_path)
    (line,) = [l for l in (log.db.parent / "reports" / "goal-214.md").read_text().splitlines() if l.startswith("- unit L1: ")]
    assert line == "- unit L1: " + " ".join(f"{key}={json.dumps(value, ensure_ascii=False)}" for key, value in row.items() if key != "unit")
    assert 'worktree="/w/L 1"' in line and 'next_action="say \\"done\\"; then, é"' in line and "blocked_on=null" in line


_ORIGINS = ["git@github.com:Acme/widgets.git", "https://github.com/acme/widgets.git", "https://github.com/acme/widgets",
            "ssh://git@github.com/acme/widgets.git/"]


def clone_of(clone: Path, origin: str | None) -> Path:
    """The checkout, its origin written into git's config as `git remote add` would, none when `origin` is None."""
    if origin:
        with (clone / ".git" / "config").open("a") as config:
            config.write(f'[remote "origin"]\n\turl = {origin}\n\tfetch = +refs/heads/*:refs/remotes/origin/*\n')
    return clone


# A local path names no owner and no repository: its last two segments are not a slug (`acme/widgets` would
# otherwise prune another repository's units); nor is a remote that is not host/owner/repo (a bare repo name, a deeper path).
_LOCAL_ORIGINS = ["/srv/acme/widgets.git", "/srv/acme/widgets", "../acme/widgets", "acme/widgets", "file:///srv/acme/widgets.git",
                  "file:///acme/widgets"]


@pytest.mark.parametrize("origin", [*_LOCAL_ORIGINS, "", "https://github.com/widgets", "https://github.com/a/b/c"])
def test_no_owner_and_repo_means_no_slug(prompt_repo, origin):
    assert govloop.origin_slug(clone_of(prompt_repo, origin)) is None


@pytest.mark.parametrize("origin", [*_ORIGINS, "https://user@github.com:8443/Acme/widgets.git/", "git://github.com/Acme/widgets.git"])
def test_a_remote_origin_has_its_slug(prompt_repo, origin):
    assert govloop.origin_slug(clone_of(prompt_repo, origin)).casefold() == "acme/widgets"


@pytest.mark.parametrize("origin", [*_ORIGINS, None])
def test_an_owner_repo_goal_is_pruned(tmp_path, prompt_repo, origin):
    """A unit whose master issue reads `owner/repo#N` belongs to the goal when that is the main checkout's origin
    (git's config, not the network); another repository's `#N` and another number never do, and with no origin
    only the bare number is known to be this repository's."""
    log = Log(tmp_path)
    history(log)
    land(log, "own", "acme/widgets#214")
    land(log, "own-folded", "ACME/Widgets#214")
    land(log, "own-other-goal", "acme/widgets#300")
    land(log, "fork", "acme/widgets-fork#214")
    stop(log, tmp_path, repo=clone_of(prompt_repo, origin))
    kept = sorted(u["unit"] for u in log.units(all=True))
    assert kept == sorted(["U1", "fork", "late", "other-goal", "other-repo", "own-other-goal",
                           *(["own", "own-folded"] if origin is None else [])])
    assert "repo view" not in (tmp_path / "gh-calls").read_text(), "the slug is read from git's config, not asked of gh"


def test_a_rollback_leaves_a_part_report(tmp_path):
    """The file under a goal's name says what was deleted, so it appears only once the deletion has committed: when
    the outcome line cannot be written the transaction rolls back, the entries are all still there, and what
    was written stays as `goal-214.md.part`, which the finding names."""
    log = Log(tmp_path)
    history(log)
    log.sql("CREATE TRIGGER no_outcome BEFORE INSERT ON entries WHEN NEW.summary LIKE 'goal 214 end: pruned%'"
            " BEGIN SELECT RAISE(ABORT, 'the outcome line is refused'); END")
    before = rows(log, "SELECT * FROM entries ORDER BY id")
    result = stop(log, tmp_path)
    folder = log.db.parent / "reports"
    assert os.listdir(folder) == ["goal-214.md.part"] and "use the other table" in (folder / "goal-214.md.part").read_text()
    after = rows(log, "SELECT * FROM entries ORDER BY id")
    assert after[:len(before)] == before and len(rows(log, "SELECT * FROM units")) == 5
    (finding,) = [r for r in after[len(before):] if r[4] == "finding"]
    assert finding[6].startswith("goal 214 end: log not pruned: unfinished report reports/goal-214.md.part; ")
    assert "the outcome line is refused" in finding[6]
    assert "nothing was deleted" in result.stdout and "goal-214.md.part" in result.stdout


def test_a_failed_rename_is_logged(tmp_path, monkeypatch):
    """The prune has committed when the report takes its name: a rename that fails after it keeps the deleted rows
    in the `.part` file and says so, rather than claiming the log was not pruned."""
    log = Log(tmp_path)
    history(log)

    def refuse(*args, **kwargs):
        raise OSError("the disk is read-only")

    monkeypatch.setattr(govrun.os, "replace", refuse)
    result = stop(log, tmp_path)
    folder = log.db.parent / "reports"
    assert os.listdir(folder) == ["goal-214.md.part"] and "use the other table" in (folder / "goal-214.md.part").read_text()
    assert summaries(log) == _KEPT
    (finding,) = [r[0] for r in rows(log, "SELECT summary FROM entries WHERE kind = 'finding'") if r[0].startswith("goal 214")]
    assert finding == "goal 214 end: log pruned; report reports/goal-214.md.part not renamed: the disk is read-only"
    assert "the log was pruned but its report stays as" in result.stdout

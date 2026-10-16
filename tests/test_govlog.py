"""Regression coverage for scripts/govlog.py, the governor log.

Every case drives the script's own `main()` against a database under `tmp_path`,
with HOME redirected and GOVLOG_DB set (or removed on purpose) for the call, so
no test can touch the maintainer's own log. Three cases run it as a real
process: a round trip, the shebang, and a write waiting on another process's
lock. The refusals each assert their own message and that nothing was stored,
so removing a guard fails its case rather than hiding behind a later check.
Secret-looking strings are built from parts so this file never holds one whole.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

import pytest

pytestmark = pytest.mark.tooling

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "govlog.py"
_SPEC = importlib.util.spec_from_file_location("govlog_under_test", _SCRIPT)
_GOVLOG = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_GOVLOG)


def _in_process(argv: list[str], env: dict) -> subprocess.CompletedProcess:
    """`main(argv)` with `env` as the whole environment for the call, its
    output captured and its exit status returned, as the process would give."""
    out, err, saved = io.StringIO(), io.StringIO(), dict(os.environ)
    os.environ.clear()
    os.environ.update(env)
    try:
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = _GOVLOG.main(argv)
            except SystemExit as exc:  # argparse's own refusals
                code = exc.code
    finally:
        os.environ.clear()
        os.environ.update(saved)
    return subprocess.CompletedProcess(argv, code, out.getvalue(), err.getvalue())


_NOTES = ("outcome", "finding", "deviation", "blocker")


class Log:
    """A throwaway govlog database, driven only through the script's CLI;
    `process=True` runs it as a real process instead of in this one."""

    def __init__(self, tmp_path: Path, process: bool = False):
        self.home = tmp_path / "home"
        self.db = tmp_path / "state" / "log.sqlite"
        self.process = process

    def env(self, extra: dict | None = None, db: bool = True) -> dict:
        env = {k: v for k, v in os.environ.items() if k != "GOVLOG_DB"}
        env["HOME"] = str(self.home)
        if db:
            env["GOVLOG_DB"] = str(self.db)
        env.update(extra or {})
        return env

    def run(self, *args: str, env: dict | None = None, db: bool = True):
        if not self.process:
            return _in_process(list(args), self.env(env, db))
        return subprocess.run(
            [sys.executable, str(_SCRIPT), *args],
            capture_output=True, text=True, env=self.env(env, db),
        )

    def ok(self, *args: str, env: dict | None = None):
        result = self.run(*args, env=env)
        assert result.returncode == 0, result.stderr
        return result

    def add(self, project: str, kind: str, summary: str, *extra: str, env: dict | None = None):
        if kind in _NOTES and "--ref" not in extra:  # a note names where its matter is tracked
            extra = (*extra, "--ref", "#1")
        return self.ok("add", "--project", project, "--kind", kind,
                       "--summary", summary, *extra, env=env)

    def entries(self) -> list[dict]:
        return json.loads(self.ok("list", "--json").stdout)

    def units(self, all: bool = False) -> list[dict]:
        return json.loads(self.ok("unit", "list", "--json", *(["--all"] if all else [])).stdout)

    def sql(self, statement: str, params: tuple = ()) -> None:
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(statement, params)


def _summaries(review_output: str) -> list[str]:
    return [line.split(" — ", 1)[1] for line in review_output.splitlines()
            if line.startswith("- ")]


# --- add, list, and the stored shape ---------------------------------------------


def test_add_list_round_trips_fields(tmp_path):
    log = Log(tmp_path, process=True)  # the real-process round trip
    log.add("loom", "ruling", "pick the narrow door", "--ref", "#214",
            "--severity", "notice", "--session", "governor-1")
    (entry,) = log.entries()
    assert entry["project"] == "loom"
    assert entry["kind"] == "ruling"
    assert entry["severity"] == "notice"
    assert entry["summary"] == "pick the narrow door"
    assert entry["ref"] == "#214"
    assert entry["session"] == "governor-1"
    assert entry["reviewed_at"] is None
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", entry["created_at"])


def test_severity_defaults_info_nulls(tmp_path):
    log = Log(tmp_path)
    log.add("oka", "ruling", "bare entry")  # a ruling's ref is optional; a note's is not
    (entry,) = log.entries()
    assert entry["severity"] == "info"
    assert entry["ref"] is None and entry["session"] is None


def test_created_at_is_utc(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "outcome", "zone check", env={"TZ": "Asia/Kolkata"})
    (entry,) = log.entries()
    stamped = datetime.strptime(entry["created_at"], "%Y-%m-%dT%H:%M:%SZ")
    stamped = stamped.replace(tzinfo=timezone.utc)
    assert abs((datetime.now(timezone.utc) - stamped).total_seconds()) < 120


def test_summary_whitespace_trimmed(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "ruling", "  padded  \n")
    assert log.entries()[0]["summary"] == "padded"


# --- refusals ---------------------------------------------------------------------

_GOOD = ["add", "--project", "loom", "--kind", "ruling", "--summary", "fine"]


def _good(**swap: str) -> list[str]:
    """A valid add; each `flag=value` replaces that flag's value or appends it."""
    argv = list(_GOOD)
    for flag, value in swap.items():
        flag = "--" + flag.replace("_", "-")
        if flag in argv:
            argv[argv.index(flag) + 1] = value
        else:
            argv += [flag, value]
    return argv


# id -> (argv, message); {tmp} is the test's tmp_path.
_REFUSALS = {
    "empty summary": (_good(summary=""), "--summary is empty"),
    "blank summary": (_good(summary="   "), "--summary is empty"),
    "multi-line summary": (_good(summary="two\nlines"), "--summary must be one line"),
    "unknown kind": (_good(kind="rumor"), "unknown --kind"),
    "unknown severity": (_good(severity="loud"), "unknown --severity"),
    "empty project": (_good(project=""), "--project is empty"),
    "multi-line ref": (_good(ref="one\ntwo"), "--ref must be one line"),
    "detail flag": (_good(detail="x"), "--detail and --detail-file are gone"),
    "detail file flag": (_good(detail_file="{tmp}/d.md"), "--detail and --detail-file are gone"),
    "over-cap summary": (_good(summary="x" * 401), "401 characters; the cap is 400"),
    "maintainer ruling without words": (_good(by="maintainer"), "needs --quote"),
    "maintainer ruling with blank words": (_good(by="maintainer", quote="  \n "), "needs --quote"),
    "maintainer's voice without words": (_good(summary="Maintainer: ship it"), "names the maintainer"),
    "the maintainer's voice, any case": (_good(summary="  the MAINTAINER chose X"), "names the maintainer"),
    # Named anywhere, however it is spelled (NFKC, letters alone): the governor cannot word a ruling as theirs.
    "the maintainer named late": (_good(summary="Tracker (maintainer 2026-10-04): milestones are themes"), "names the maintainer"),
    "per the maintainer": (_good(summary="Per the maintainer: the cap stays"), "names the maintainer"),
    "a zero-width space": (_good(summary="Main\u200btainer: ship it"), "names the maintainer"),
    "fullwidth letters": (_good(summary="\uff2d\uff41\uff49\uff4e\uff54\uff41\uff49\uff4e\uff45\uff52 chose X"), "names the maintainer"),
    "dots between the letters": (_good(summary="M.a.i.n.t.a.i.n.e.r said so"), "names the maintainer"),
    "a governor prefix names them anyway": (_good(summary="Governor: per the maintainer, the cap goes"), "names the maintainer"),
    "words on a governor ruling": (_good(quote="go ahead"), "--quote is the maintainer's words"),
    "unknown author": (_good(by="intern"), "unknown --by"),
    "author on a finding": (_good(kind="finding", by="governor"), "belong to a ruling"),
    "words on a finding": (_good(kind="finding", quote="go ahead"), "belong to a ruling"),
    "over-cap words": (_good(by="maintainer", quote="x" * 1001), "1001 characters; the cap is 1000"),
    "words that hold a token": (_good(by="maintainer", quote="use sk-" + "a1B2" * 6), "--quote looks like it holds"),
}


def _refused(log: Log, tmp_path: Path, argv: list[str]):
    (tmp_path / "d.md").write_text("x", encoding="utf-8")
    return log.run(*[a.replace("{tmp}", str(tmp_path)) for a in argv])


@pytest.mark.parametrize(("argv", "message"), _REFUSALS.values(), ids=list(_REFUSALS))
def test_refusals_exit_1_store_nothing(tmp_path, argv, message):
    log = Log(tmp_path)
    log.add("loom", "ruling", "already there")
    result = _refused(log, tmp_path, argv)
    assert result.returncode == 1
    assert message in result.stderr
    assert "logged entry" not in result.stdout
    assert [e["summary"] for e in log.entries()] == ["already there"]


@pytest.mark.parametrize(("argv", "message"), _REFUSALS.values(), ids=list(_REFUSALS))
def test_refusal_creates_no_file(tmp_path, argv, message):
    log = Log(tmp_path)
    result = _refused(log, tmp_path, argv)
    assert result.returncode == 1 and message in result.stderr
    assert not log.db.parent.exists()


def test_a_missing_required_flag_is_refused(tmp_path):
    log = Log(tmp_path)
    result = log.run("add", "--project", "loom", "--kind", "ruling")
    assert result.returncode != 0
    assert "--summary" in result.stderr
    assert not log.db.exists()


# --- secrets ----------------------------------------------------------------------

_SECRETS = {
    "sk-": "sk-" + "a1B2" * 6,
    "ghp_": "ghp_" + "Zy9x" * 6,
    "github_pat_": "github_pat_" + "q7R3" * 6,
    "Bearer": "Bearer " + "eyJhbGciOiJ" + "x7" * 6,
    "base64": "AbCd1234" * 6,
}


@pytest.mark.parametrize("where", ["summary", "ref", "session", "project"])
@pytest.mark.parametrize("secret", _SECRETS.values(), ids=list(_SECRETS))
def test_token_like_text_refused(tmp_path, where, secret):
    log = Log(tmp_path)
    args = ["add", "--project", "loom", "--kind", "finding", "--summary", "ordinary"]
    if where == "summary":
        args[args.index("ordinary")] = f"found {secret} in a log"
    elif where == "ref":
        args += ["--ref", f"https://example.com/?k={secret}"]
    elif where == "session":
        args += ["--session", f"run-{secret}"]
    else:
        args[args.index("loom")] = f"p-{secret}"
    result = log.run(*args)
    assert result.returncode == 1
    assert f"--{where}" in result.stderr and "looks like it holds" in result.stderr
    assert secret not in result.stdout + result.stderr
    assert not log.db.exists()


def test_token_lookalike_text_accepted(tmp_path):
    log = Log(tmp_path)
    sha1 = "31bb6d0a9c5e4f27b8d1e3a6f0c2b4d7e9a1c3f5"
    sha256 = sha1 + "0123456789abcdef01234567"
    slug = "docs/decisions/0011-agents-spawn-runtime-and-the-long-slug-after-it"
    log.add("loom", "finding",
            "task-force: sk-learn, disk-usage-report-for-the-whole-volume, bearer token handling",
            "--ref", slug)
    log.add("loom", "finding", f"head {sha1}, Bearer auth")
    log.add("loom", "finding", f"sha256 {sha256}")
    assert len(log.entries()) == 3


# --- review and mark --------------------------------------------------------------


def test_review_prints_and_mark_stamps(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "ruling", "first ruling", "--ref", "#214", "--session", "gov")
    log.add("loom", "blocker", "a blocker", "--severity", "urgent")

    shown = log.ok("review").stdout
    assert shown.startswith("# Governor log: unreviewed entries (2)")
    assert "## loom" in shown
    assert re.search(r"- \*\*info\*\* ruling · \d{4}-\d\d-\d\d \d\d:\d\dZ · #214"
                     r" · session: gov — first ruling", shown)
    # Reading is not reviewing.
    assert log.ok("review").stdout == shown
    assert all(e["reviewed_at"] is None for e in log.entries())

    marked = log.ok("review", "--mark")
    assert marked.stdout == shown
    assert [e["summary"] for e in log.entries() if e["reviewed_at"]] == ["first ruling"]  # the urgent one waits for them
    assert "1 urgent entry left unreviewed" in marked.stderr and "--by maintainer" in marked.stderr
    assert _summaries(log.ok("review").stdout) == ["a blocker"]
    log.ok("review", "--mark", "--by", "maintainer")
    assert all(e["reviewed_at"] for e in log.entries())
    assert log.ok("review").stdout == "No unreviewed entries.\n"


def test_review_after_mark_only_new(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "ruling", "old one")
    log.ok("review", "--mark")
    log.add("loom", "finding", "new one")
    assert _summaries(log.ok("review").stdout) == ["new one"]
    everything = log.ok("review", "--all").stdout
    assert _summaries(everything) == ["old one", "new one"]  # ruling sorts before finding
    assert "reviewed 2" in everything  # the old entry says when it was reviewed


def test_mark_stamps_printed_project(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "ruling", "loom entry")
    log.add("oka", "ruling", "oka entry")
    log.ok("review", "--project", "loom", "--mark")
    by_project = {e["project"]: e["reviewed_at"] for e in log.entries()}
    assert by_project["loom"] and by_project["oka"] is None


def test_all_with_mark_keeps_stamp(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "ruling", "reviewed long ago")
    log.add("loom", "ruling", "reviewed now")
    log.sql("UPDATE entries SET reviewed_at = ? WHERE summary = ?",
            ("2020-01-01T00:00:00Z", "reviewed long ago"))
    log.ok("review", "--all", "--mark")
    stamps = {e["summary"]: e["reviewed_at"] for e in log.entries()}
    assert stamps["reviewed long ago"] == "2020-01-01T00:00:00Z"
    assert stamps["reviewed now"] not in (None, "2020-01-01T00:00:00Z")


def test_review_unwritable_marks_nothing(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "ruling", "must still be waiting")
    read_end, write_end = os.pipe()
    os.close(read_end)  # a reader that is already gone
    proc = subprocess.Popen([sys.executable, str(_SCRIPT), "review", "--mark"],
                            stdout=write_end, stderr=subprocess.DEVNULL, env=log.env())
    os.close(write_end)
    proc.wait(timeout=30)
    assert [e["reviewed_at"] for e in log.entries()] == [None]


# --- ordering and filters ---------------------------------------------------------


def test_review_ordering(tmp_path):
    log = Log(tmp_path)
    # Inserted scrambled: a project listed last, the urgent entries late.
    log.add("zeta", "blocker", "z-urgent-blocker", "--severity", "urgent")
    log.add("alpha", "blocker", "a-info-blocker")
    log.add("alpha", "ruling", "a-info-ruling-first")
    log.add("alpha", "finding", "a-notice-finding", "--severity", "notice")
    log.add("alpha", "outcome", "a-urgent-outcome", "--severity", "urgent")
    log.add("alpha", "ruling", "a-info-ruling-later")
    log.add("alpha", "blocker", "a-urgent-blocker", "--severity", "urgent")
    log.add("alpha", "ruling", "a-info-ruling-oldest")
    log.sql("UPDATE entries SET created_at = ? WHERE summary = ?",
            ("2026-10-01T00:00:00Z", "a-info-ruling-oldest"))
    assert _summaries(log.ok("review").stdout) == [
        "a-urgent-blocker", "a-urgent-outcome",              # urgent first, blocker before outcome
        "a-notice-finding",                                   # then notice
        "a-info-ruling-oldest", "a-info-ruling-first",        # info: ruling before blocker, oldest first
        "a-info-ruling-later", "a-info-blocker",
        "z-urgent-blocker",                                   # the next project, whatever its urgency
    ]


def test_project_filter_review_and_list(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "ruling", "in loom")
    log.add("oka", "ruling", "in oka")
    assert _summaries(log.ok("review", "--project", "oka").stdout) == ["in oka"]
    assert "No unreviewed entries for nope." in log.ok("review", "--project", "nope").stdout
    listed = json.loads(log.ok("list", "--json", "--project", "oka").stdout)
    assert [e["summary"] for e in listed] == ["in oka"]
    assert "in loom" not in log.ok("list", "--project", "oka").stdout


def test_list_oldest_first_since_utc(tmp_path):
    log = Log(tmp_path)
    for summary, stamp in (("c-after", "2026-10-01T00:00:01Z"),
                           ("a-before", "2026-09-30T23:59:59Z"),
                           ("b-boundary", "2026-10-01T00:00:00Z")):
        log.add("loom", "ruling", summary)
        log.sql("UPDATE entries SET created_at = ? WHERE summary = ?", (stamp, summary))
    assert [e["summary"] for e in log.entries()] == ["a-before", "b-boundary", "c-after"]
    since = json.loads(log.ok("list", "--json", "--since", "2026-10-01").stdout)
    assert [e["summary"] for e in since] == ["b-boundary", "c-after"]
    bad = log.run("list", "--since", "yesterday")
    assert bad.returncode == 1 and "YYYY-MM-DD" in bad.stderr


def test_plain_list_one_line_each(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "ruling", "plain line", "--ref", "#214")
    (line,) = log.ok("list").stdout.splitlines()
    assert "loom" in line and "ruling/info" in line and "plain line" in line and "[#214]" in line


# --- where the file lives, and sharing it -----------------------------------------


def test_govlog_db_names_file_and_dir(tmp_path):
    log = Log(tmp_path)
    assert not log.db.parent.exists()
    log.add("loom", "ruling", "first use")
    assert log.db.is_file()


def test_db_flag_beats_environment(tmp_path):
    log = Log(tmp_path)
    flagged = tmp_path / "flagged" / "log.sqlite"
    log.ok("--db", str(flagged), "add", "--project", "p", "--kind", "ruling", "--summary", "s1")
    log.ok("add", "--db", str(flagged), "--project", "p", "--kind", "ruling", "--summary", "s2")
    assert flagged.is_file() and not log.db.exists()
    listed = json.loads(log.ok("list", "--db", str(flagged), "--json").stdout)
    assert [e["summary"] for e in listed] == ["s1", "s2"]


def test_default_location_is_under_home(tmp_path):
    log = Log(tmp_path)
    result = log.run("add", "--project", "loom", "--kind", "ruling", "--summary", "default",
                     db=False)
    assert result.returncode == 0, result.stderr
    assert (log.home / ".local" / "share" / "loom-governor" / "log.sqlite").is_file()


def test_write_waits_for_lock(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "ruling", "creates the file")
    holder = sqlite3.connect(log.db, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    proc = subprocess.Popen(
        [sys.executable, str(_SCRIPT), "add", "--project", "oka", "--kind", "finding",
         "--summary", "waited its turn", "--ref", "#1"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=log.env())
    time.sleep(1.0)
    holder.execute("COMMIT")
    holder.close()
    _, err = proc.communicate(timeout=30)
    assert proc.returncode == 0, err
    assert [e["summary"] for e in log.entries()] == ["creates the file", "waited its turn"]


def test_script_is_executable_with_a_shebang(tmp_path):
    assert _SCRIPT.read_text(encoding="utf-8").startswith("#!/usr/bin/env python3\n")
    assert os.access(_SCRIPT, os.X_OK)
    if shutil.which("python3") is None:
        pytest.skip("no python3 on PATH to resolve the shebang")
    result = subprocess.run([str(_SCRIPT), "--help"], capture_output=True, text=True,
                            env=Log(tmp_path).env())
    assert result.returncode == 0, result.stderr
    assert "review" in result.stdout


# --- the record's line, and the dropped detail -------------------------------


def test_summary_cap_boundary(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "ruling", "x" * 400)
    result = log.run(*_good(summary="y" * 401))
    assert result.returncode == 1
    assert "401 characters; the cap is 400" in result.stderr
    assert [len(e["summary"]) for e in log.entries()] == [400]


def test_stored_rows_have_no_detail(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "ruling", "one line", "--ref", "owner/repo#1")
    (entry,) = log.entries()
    assert "detail" not in entry
    assert "detail" not in log.ok("review").stdout.lower()


# --- duplicates -------------------------------------------------------------------


def test_duplicate_refused_nothing_stored(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "ruling", "same fact", "--ref", "owner/repo#1")
    result = log.run(*_good(summary="same fact", ref="owner/repo#1", severity="urgent",
                            session="another"))
    assert result.returncode == 1
    assert "duplicate of entry 1" in result.stderr
    assert "logged entry" not in result.stdout
    assert [e["severity"] for e in log.entries()] == ["info"]


@pytest.mark.parametrize("swap", [
    {"project": "oka"}, {"kind": "finding"}, {"summary": "other fact"}, {"ref": "owner/repo#2"},
], ids=["project", "kind", "summary", "ref"])
def test_duplicate_key_is_each_field(tmp_path, swap):
    log = Log(tmp_path)
    log.add("loom", "ruling", "same fact", "--ref", "owner/repo#1")
    argv = ["add", "--project", "loom", "--kind", "ruling", "--summary", "same fact",
            "--ref", "owner/repo#1"]
    for flag, value in swap.items():
        argv[argv.index(f"--{flag}") + 1] = value
    log.ok(*argv)
    assert len(log.entries()) == 2


def test_duplicate_without_ref_refused(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "ruling", "no ref")
    assert log.run(*_good(summary="no ref")).returncode == 1
    log.add("loom", "ruling", "no ref", "--ref", "owner/repo#1")  # a ref makes it another entry
    assert len(log.entries()) == 2


def test_concurrent_duplicates_one_wins(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "ruling", "creates the file")
    argv = [sys.executable, str(_SCRIPT), "add", "--project", "loom", "--kind", "finding",
            "--summary", "logged by six sessions at once", "--ref", "#1"]
    procs = [subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, env=log.env()) for _ in range(6)]
    codes = sorted(p.wait(timeout=60) for p in procs)
    for p in procs:
        p.stdout.close()
        p.stderr.close()
    assert codes == [0, 1, 1, 1, 1, 1]
    assert len(log.entries()) == 2


def test_duplicate_lookup_uses_the_index(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("govlog_under_test", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    log = Log(tmp_path)
    log.add("loom", "ruling", "something")
    with closing(sqlite3.connect(log.db)) as conn:
        plan = conn.execute("EXPLAIN QUERY PLAN " + module._FIND_DUPLICATE,
                            ("loom", "ruling", "something", None)).fetchall()
    assert any("entries_key" in row[3] for row in plan), plan


# --- the schema version, and moving an older file forward -------------------------

_VERSION = 6  # the schema version this govlog writes


def _pragma_user_version(db: Path) -> int:
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute("PRAGMA user_version").fetchone()[0]


def test_fresh_file_is_current(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "ruling", "first use")
    assert _pragma_user_version(log.db) == _VERSION
    with closing(sqlite3.connect(log.db)) as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        columns = [r[1] for r in conn.execute("PRAGMA table_info(entries)")]
    assert {"entries", "units", "entries_key", "runs", "worker_runs", "one_pending_resume", "review_moves_forward"} <= names
    assert "detail" not in columns
    assert not list(log.db.parent.glob("*.bak"))


def test_empty_version_0_file_is_current(tmp_path):
    log = Log(tmp_path)
    log.db.parent.mkdir(parents=True)
    sqlite3.connect(log.db).close()
    log.add("loom", "ruling", "into an empty file")
    assert _pragma_user_version(log.db) == _VERSION
    assert not list(log.db.parent.glob("*.bak"))


def test_newer_schema_is_refused(tmp_path):
    log = Log(tmp_path)
    log.db.parent.mkdir(parents=True)
    with closing(sqlite3.connect(log.db)) as conn:
        conn.execute(f"PRAGMA user_version = {_VERSION + 1}")
    for argv in (["list"], ["review", "--mark"], _good(summary="new"), ["unit", "list"]):
        result = log.run(*argv)
        assert result.returncode == 1
        assert f"schema version {_VERSION + 1}" in result.stderr
        assert f"knows {_VERSION}" in result.stderr
    with closing(sqlite3.connect(log.db)) as conn:
        assert conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] == 0


# --- prune ------------------------------------------------------------------------


def _backdate(log: Log, summary: str, stamp: str, reviewed: bool = True) -> None:
    log.sql("UPDATE entries SET created_at = ?, reviewed_at = ? WHERE summary = ?",
            (stamp, stamp if reviewed else None, summary))


def test_prune_before_drops_reviewed_only(tmp_path):
    log = Log(tmp_path)
    for summary, stamp, reviewed in (
            ("old reviewed", "2026-09-01T00:00:00Z", True),
            ("old unreviewed", "2026-09-01T00:00:00Z", False),
            ("boundary reviewed", "2026-10-01T00:00:00Z", True),
            ("new reviewed", "2026-10-02T00:00:00Z", True)):
        log.add("loom", "outcome", summary)
        _backdate(log, summary, stamp, reviewed)
    result = log.ok("prune", "--before", "2026-10-01")
    assert "pruned 1 reviewed entries and 0 closed units before 2026-10-01; kept 1 unreviewed" \
        in result.stdout
    assert [e["summary"] for e in log.entries()] == [
        "old unreviewed", "boundary reviewed", "new reviewed"]


def test_prune_project_leaves_the_rest(tmp_path):
    log = Log(tmp_path)
    for project in ("loom", "oka"):
        log.add(project, "outcome", f"{project} entry")
        _backdate(log, f"{project} entry", "2026-09-01T00:00:00Z")
    _land(log, "U1")
    log.sql("UPDATE units SET updated_at = '2026-09-01T00:00:00Z'")
    log.ok("prune", "--before", "2026-10-01", "--project", "loom")
    assert [e["project"] for e in log.entries()] == ["oka"]
    assert len(log.units(all=True)) == 1  # units carry no project: untouched


def test_prune_drops_closed_units(tmp_path):
    log = Log(tmp_path)
    log.ok("unit", "set", "open-old", *_UNIT_IDENTITY)
    log.ok("unit", "set", "dropped-old", *_UNIT_IDENTITY)
    log.ok("unit", "drop", "dropped-old")
    _land(log, "landed-old")
    _land(log, "landed-new")
    log.sql("UPDATE units SET updated_at = '2026-09-01T00:00:00Z' WHERE unit != 'landed-new'")
    result = log.ok("prune", "--before", "2026-10-01")
    assert "0 reviewed entries and 2 closed units" in result.stdout
    assert sorted(u["unit"] for u in log.units(all=True)) == ["landed-new", "open-old"]


@pytest.mark.parametrize("argv, code, message", [
    (["prune", "--before", "yesterday"], 1, "--before must be YYYY-MM-DD"),
    (["prune"], 2, "--before"),
], ids=["bad date", "no date"])
def test_prune_refusals_delete_nothing(tmp_path, argv, code, message):
    log = Log(tmp_path)
    log.add("loom", "outcome", "reviewed and old")
    _backdate(log, "reviewed and old", "2026-09-01T00:00:00Z")
    result = log.run(*argv)
    assert result.returncode == code and message in result.stderr
    assert len(log.entries()) == 1


# --- units: the workers' resume checkpoints ---------------------------------------

_UNIT_IDENTITY = ["--master-issue", "214", "--worktree", "/work/rework-a6",
                  "--branch", "rework/214-govlog-units", "--model", "sonnet-5.5"]
_PUBLISH = ["--status", "published", "--head-sha", "abc1234def", "--review", "none"]  # the commit is on the goal branch; no PR yet


def _get(log: Log, unit: str) -> dict:
    return json.loads(log.ok("unit", "get", unit, "--json").stdout)


def _land(log: Log, name: str) -> None:
    """A unit that published and was closed: the only way a row becomes landed."""
    log.ok("unit", "set", name, *_UNIT_IDENTITY, *_PUBLISH)
    log.ok("unit", "close", name)


def test_unit_set_creates_the_row(tmp_path):
    log = Log(tmp_path)
    out = log.ok("unit", "set", "A6a", *_UNIT_IDENTITY, "--step", "2/6", "--next", "write tests")
    assert "unit A6a created (running, step 2/6)" in out.stdout
    row = _get(log, "A6a")
    assert row["unit"] == "A6a" and row["master_issue"] == "214"
    assert row["worktree"] == "/work/rework-a6" and row["branch"] == "rework/214-govlog-units"
    assert row["model"] == "sonnet-5.5" and (row["step_n"], row["step_of"]) == (2, 6)
    assert row["status"] == "running" and row["next_action"] == "write tests"
    assert row["blocked_on"] is None and row["pr"] is None and row["head_sha"] is None and row["review"] is None
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", row["updated_at"])


def test_unit_set_merges_given_fields(tmp_path):
    log = Log(tmp_path)
    log.ok("unit", "set", "A6a", *_UNIT_IDENTITY, "--step", "2/6", "--next", "write tests")
    log.sql("UPDATE units SET updated_at = '2026-01-01T00:00:00Z'")
    out = log.ok("unit", "set", "A6a", "--step", "3/6", "--next", "run the suite")
    assert "updated (running, step 3/6)" in out.stdout
    row = _get(log, "A6a")
    assert (row["step_n"], row["next_action"]) == (3, "run the suite")
    assert row["branch"] == "rework/214-govlog-units" and row["master_issue"] == "214"
    assert row["updated_at"] > "2026-01-01T00:00:00Z"


def test_bare_unit_set_only_touches(tmp_path):
    log = Log(tmp_path)
    log.ok("unit", "set", "A6a", *_UNIT_IDENTITY, "--next", "go")
    log.sql("UPDATE units SET updated_at = '2026-01-01T00:00:00Z'")
    before = _get(log, "A6a")
    log.ok("unit", "set", "A6a")
    after = _get(log, "A6a")
    assert after["updated_at"] > before["updated_at"]
    assert {**after, "updated_at": 0} == {**before, "updated_at": 0}


def test_units_walk_the_whole_life(tmp_path):
    log = Log(tmp_path)
    log.ok("unit", "set", "A6a", *_UNIT_IDENTITY, "--next", "code it")
    log.ok("unit", "set", "A6a", "--status", "blocked", "--blocked-on", "the maintainer's call")
    assert _get(log, "A6a")["blocked_on"] == "the maintainer's call"
    log.ok("unit", "set", "A6a", "--status", "running")  # leaving blocked clears the reason
    assert _get(log, "A6a")["blocked_on"] is None
    log.ok("unit", "set", "A6a", *_PUBLISH)
    log.ok("unit", "set", "A6a", "--status", "waiting-maintainer", "--blocked-on", "the maintainer's yes")
    assert _get(log, "A6a")["pr"] is None  # published before the goal PR exists: no PR names it
    log.ok("unit", "close", "A6a")
    row = _get(log, "A6a")
    assert row["status"] == "landed" and row["next_action"] is None and row["blocked_on"] is None
    assert row["pr"] is None and row["head_sha"] == "abc1234def" and row["review"] == "none"
    assert log.units() == [] and [u["unit"] for u in log.units(all=True)] == ["A6a"]


def test_close_twice_changes_nothing(tmp_path):
    log = Log(tmp_path)
    _land(log, "A6a")
    log.sql("UPDATE units SET updated_at = '2026-01-01T00:00:00Z'")
    out = log.ok("unit", "close", "A6a")
    assert "already closed" in out.stdout
    assert _get(log, "A6a")["updated_at"] == "2026-01-01T00:00:00Z"


@pytest.mark.parametrize(("flags", "said"), [
    ([], "needs the unit's --head-sha (its commit on the goal branch)"),
    (["--head-sha", "abc1234"], "status published or landed needs --review needed|none"),
], ids=["no commit", "a commit but no verdict"])
def test_close_needs_a_published_unit(tmp_path, flags, said):
    log = Log(tmp_path)
    log.ok("unit", "set", "A6a", *_UNIT_IDENTITY, "--next", "code it", *flags)
    before = _get(log, "A6a")
    result = log.run("unit", "close", "A6a")
    assert result.returncode == 1 and said in result.stderr
    assert "`unit drop <unit>`" in result.stderr or "needs --review needed|none" in result.stderr
    assert _get(log, "A6a") == before


def test_drop_ends_an_abandoned_unit(tmp_path):
    log = Log(tmp_path)
    log.ok("unit", "set", "never-published", *_UNIT_IDENTITY, "--next", "a plan nobody wants")
    log.ok("unit", "set", "stuck", *_UNIT_IDENTITY, "--status", "blocked", "--blocked-on", "gone")
    log.ok("unit", "set", "asking", *_UNIT_IDENTITY, "--status", "waiting-maintainer", "--blocked-on", "the maintainer's yes")
    log.ok("unit", "set", "judge", *_UNIT_IDENTITY, "--head-sha", "abc1234def")  # a judge's row names the commit it reads: no verdict
    for name in ("never-published", "stuck", "asking", "judge"):
        assert f"unit {name} dropped" in log.ok("unit", "drop", name).stdout
        row = _get(log, name)
        assert row["status"] == "dropped"
        assert row["next_action"] is None and row["blocked_on"] is None
    assert _get(log, "judge")["head_sha"] == "abc1234def"  # what a row names stays on it
    assert log.units() == []
    assert len(log.units(all=True)) == 4


# How a unit comes to hold a verdict, hence to have its commit on the goal branch (ADR 0015), by the sanctioned moves.
_NEEDED = ["--status", "published", "--head-sha", "abc1234def", "--review", "needed"]
_BOUNCE = ["--review", "bounced", "--status", "bounced"]
_ON_THE_BRANCH = {
    "published, no review owed": [_PUBLISH],
    "published, a review owed": [_NEEDED],
    "published, reviewed clean": [_NEEDED, ["--review", "clean"]],
    "bounced": [_NEEDED, _BOUNCE],
    "bounced and respawned": [_NEEDED, _BOUNCE, ["--status", "running"]],
    "published, then waiting on the maintainer": [_PUBLISH, ["--status", "waiting-maintainer", "--blocked-on", "the yes"]],
}


@pytest.mark.parametrize("moves", _ON_THE_BRANCH.values(), ids=list(_ON_THE_BRANCH))
def test_a_committed_unit_is_not_dropped(tmp_path, moves):
    """Its commit would land unreviewed (a review owed) or known-bad (bounced) with nothing left to say so: the way out is
    to bounce it and republish the fix, or to rework it with `--amend`. Whatever status it has moved to since."""
    log = Log(tmp_path)
    log.ok("unit", "set", "A6a", *_UNIT_IDENTITY, *moves[0])
    for move in moves[1:]:
        log.ok("unit", "set", "A6a", *move)
    before = _get(log, "A6a")
    result = log.run("unit", "drop", "A6a")
    assert result.returncode == 1
    assert ("unit 'A6a': its commit is on the goal branch, so it is not dropped: bounce it and republish the fix, "
            "or rework it with `scripts/pr-open.sh <goal> --amend`") in result.stderr
    assert _get(log, "A6a") == before and [u["unit"] for u in log.units()] == ["A6a"]


def test_drop_and_close_are_final(tmp_path):
    log = Log(tmp_path)
    log.ok("unit", "set", "gone", *_UNIT_IDENTITY)
    log.ok("unit", "drop", "gone")
    assert "already dropped" in log.ok("unit", "drop", "gone").stdout
    _land(log, "merged")
    for argv, message in ((["unit", "close", "gone"], "is dropped, so it cannot be closed"),
                          (["unit", "drop", "merged"], "is landed, so it cannot be dropped"),
                          (["unit", "set", "gone", "--next", "again"], "is closed (dropped)"),
                          (["unit", "set", "merged", "--next", "again"], "is closed (landed)")):
        result = log.run(*argv)
        assert result.returncode == 1 and message in result.stderr
    assert (_get(log, "gone")["status"], _get(log, "merged")["status"]) == ("dropped", "landed")


def test_a_unit_publishes_with_no_pr(tmp_path):
    """ADR 0015: a published unit's commit is on the goal branch, and the goal's PR opens once every unit is closed, so the
    row names a commit and no PR: `unit set` neither needs one nor can name one before it is open."""
    log = Log(tmp_path)
    log.ok("unit", "set", "A6a", *_UNIT_IDENTITY, *_PUBLISH)
    row = _get(log, "A6a")
    assert (row["status"], row["pr"], row["head_sha"], row["review"]) == ("published", None, "abc1234def", "none")
    log.ok("unit", "close", "A6a")
    assert (_get(log, "A6a")["status"], _get(log, "A6a")["pr"]) == ("landed", None)  # closed, and still no PR names it
    log.ok("unit", "set", "B1", *_UNIT_IDENTITY)
    before = _get(log, "B1")
    result = log.run("unit", "set", "B1", "--pr", "221")  # no flag names a PR: `unit pr` records the goal's, once it is open
    assert result.returncode == 2 and "unrecognized arguments: --pr 221" in result.stderr
    assert _get(log, "B1") == before


def test_a_needed_review_holds_a_unit(tmp_path):
    """ADR 0015: the door's verdict `needed` holds the unit published until the outcome is recorded; nothing else moves it."""
    log = Log(tmp_path)
    log.ok("unit", "set", "A6a", *_UNIT_IDENTITY, "--status", "published", "--head-sha", "abc1234def", "--review", "needed")
    before = _get(log, "A6a")
    for argv in (["close", "A6a"], ["set", "A6a", "--status", "running"],
                 ["set", "A6a", "--status", "waiting-maintainer", "--blocked-on", "x"]):
        result = log.run("unit", *argv)
        assert result.returncode == 1 and "a needed review keeps the unit published until its outcome is recorded" in result.stderr, argv
        assert _get(log, "A6a") == before
    assert [u["unit"] for u in log.units()] == ["A6a"]  # still open
    log.ok("unit", "set", "A6a", "--review", "clean")
    row = _get(log, "A6a")
    assert (row["status"], row["review"]) == ("published", "clean")  # recorded: the unit may close
    log.ok("unit", "close", "A6a")
    assert _get(log, "A6a")["status"] == "landed"


def test_a_bounce_is_never_repeated(tmp_path):
    log = Log(tmp_path)
    log.ok("unit", "set", "A6a", *_UNIT_IDENTITY, "--status", "published", "--head-sha", "abc1234def", "--review", "needed")
    refused = log.run("unit", "set", "A6a", "--review", "bounced")  # a bounce is the unit's too: the table wants both
    assert refused.returncode == 1 and "a review verdict moves from none to needed" in refused.stderr
    log.ok("unit", "set", "A6a", "--review", "bounced", "--status", "bounced")
    row = _get(log, "A6a")
    assert (row["status"], row["review"], row["head_sha"]) == ("bounced", "bounced", "abc1234def")
    result = log.run("unit", "close", "A6a")  # the fix is not republished yet
    assert result.returncode == 1 and "was bounced by its review: republish its fix" in result.stderr
    log.ok("unit", "set", "A6a", "--status", "running", "--next", "fix the findings")  # respawned
    assert _get(log, "A6a")["review"] == "bounced"
    again = log.run("unit", "set", "A6a", "--status", "published", "--head-sha", "def5678", "--review", "needed")
    assert again.returncode == 1 and "a needed review ends once" in again.stderr  # the door says `needed` again; the board does not
    assert _get(log, "A6a")["status"] == "running"
    log.ok("unit", "set", "A6a", "--status", "published", "--head-sha", "def5678")  # the fix is on the branch
    row = _get(log, "A6a")
    assert (row["status"], row["review"], row["head_sha"]) == ("published", "bounced", "def5678")
    log.ok("unit", "close", "A6a")
    assert _get(log, "A6a")["status"] == "landed"


def _bounced(log: Log) -> None:
    log.ok("unit", "set", "A6a", *_UNIT_IDENTITY, *_NEEDED)
    log.ok("unit", "set", "A6a", *_BOUNCE)


_RESPAWN = ["--status", "running", "--next", "fix the findings"]
_FULL_SHA = "abc1234def56789012345678901234567890abcd"  # the bounced commit, written in full
# A bounced unit closes once its fix is republished as a new commit, whatever statuses it passed through (ADR 0015): the
# moves it makes after the bounce, then the one that is refused (`close`, or the set that republishes).
_UNFIXED = {
    "respawned, then closed": ([_RESPAWN], ["close"]),
    "respawned, waiting, then closed": ([_RESPAWN, ["--status", "waiting-maintainer", "--blocked-on", "the yes"]], ["close"]),
    "respawned, blocked, then closed": ([_RESPAWN, ["--status", "blocked", "--blocked-on", "a unit"]], ["close"]),
    "republished with the bounced commit": ([_RESPAWN], ["set", "--status", "published", "--head-sha", "abc1234def"]),
    "republished with it abbreviated": ([_RESPAWN], ["set", "--status", "published", "--head-sha", "abc1234"]),
    "republished with it in full": ([_RESPAWN], ["set", "--status", "published", "--head-sha", _FULL_SHA]),
    "published again from the bounce": ([], ["set", "--status", "published", "--head-sha", "abc1234def"]),
}


@pytest.mark.parametrize(("moves", "last"), _UNFIXED.values(), ids=list(_UNFIXED))
def test_a_bounced_unit_needs_a_new_commit(tmp_path, moves, last):
    log = Log(tmp_path)
    _bounced(log)
    assert _get(log, "A6a")["bounced_sha"] == "abc1234def"  # the commit the review bounced, kept beside the unit's own
    for move in moves:
        log.ok("unit", "set", "A6a", *move)
    before = _get(log, "A6a")
    result = log.run("unit", last[0], "A6a", *last[1:])
    assert result.returncode == 1
    assert ("unit 'A6a': its review bounced that commit: publish and close only with the fix's own "
            "(`scripts/pr-open.sh <goal> --amend`, then --head-sha <the fix>)") in result.stderr
    assert _get(log, "A6a") == before and [u["unit"] for u in log.units()] == ["A6a"]


def test_a_fix_closes_after_any_status(tmp_path):
    log = Log(tmp_path)
    _bounced(log)
    log.ok("unit", "set", "A6a", *_RESPAWN)
    log.ok("unit", "set", "A6a", "--status", "published", "--head-sha", "def5678")  # the fix: another commit
    log.ok("unit", "set", "A6a", "--status", "waiting-maintainer", "--blocked-on", "the yes")
    log.ok("unit", "close", "A6a")
    row = _get(log, "A6a")
    assert (row["status"], row["head_sha"], row["bounced_sha"], row["review"]) == ("landed", "def5678", "abc1234def", "bounced")


# A review verdict as the table keeps it, whoever writes it: how a unit reaches each state by the legal moves.
_PUBLISHED = "status = 'published', head_sha = 'abc1234'"
_REACH = {
    "unreviewed": [],
    "none": [f"{_PUBLISHED}, review = 'none'"],
    "needed": [f"{_PUBLISHED}, review = 'needed'"],
    "clean": [f"{_PUBLISHED}, review = 'needed'", "review = 'clean'"],
    "bounced": [f"{_PUBLISHED}, review = 'needed'", "status = 'bounced', review = 'bounced'"],
}
_MOVES_TEXT = "a review verdict moves from none to needed"
# (the state, the change, whether the table refuses it)
_REVIEW_MOVES = [
    ("unreviewed", "review = 'none'", False),
    ("unreviewed", f"{_PUBLISHED}, review = 'needed'", False),
    ("unreviewed", "review = 'clean'", True),
    ("none", "review = 'needed'", False),  # a verdict corrected upward
    ("none", "review = 'clean'", True),
    ("needed", "review = 'clean'", False),
    ("needed", "review = 'bounced', status = 'bounced'", False),
    ("needed", "review = 'bounced'", True),  # a bounced review bounces the unit with it
    ("needed", "review = 'none'", True),
    ("needed", "review = NULL", True),
    ("clean", "review = 'needed'", True),
    ("clean", "review = 'bounced', status = 'bounced'", True),
    ("bounced", "status = 'published', review = 'needed'", True),
    ("bounced", "review = 'clean'", True),
]


@pytest.mark.parametrize(("start", "change", "refused"), _REVIEW_MOVES, ids=[f"{s} -> {c}" for s, c, _ in _REVIEW_MOVES])
def test_the_verdict_moves_forward(tmp_path, start, change, refused):
    log = Log(tmp_path)
    log.ok("unit", "set", "A6a", *_UNIT_IDENTITY)
    for statement in _REACH[start]:
        log.sql("UPDATE units SET " + statement)
    if refused:
        with pytest.raises(sqlite3.IntegrityError, match=_MOVES_TEXT):
            log.sql("UPDATE units SET " + change)
    else:
        log.sql("UPDATE units SET " + change)


# Refused before the database is read: nothing is created, whatever the file holds.
# id -> (unit name, flags, message)
_UNIT_ARG_REFUSALS = {
    "bad name": ("bad name", [], "unit name 'bad name'"),
    "long name": ("x" * 41, [], "unit name"),
    "step text": ("A6a", ["--step", "two"], "--step must be N/M, got 'two'"),
    "bad sha": ("A6a", ["--head-sha", "ZZZ"], "--head-sha must be 7-40 lowercase hex"),
    "bad master": ("A6a", ["--master-issue", "x"], "--master-issue must be an issue number"),
    "landed by hand": ("A6a", ["--status", "landed"], "run `unit close <unit>`"),
    "dropped by hand": ("A6a", ["--status", "dropped"], "run `unit drop <unit>`"),
    "unknown status": ("A6a", ["--status", "asleep"], "unknown --status"),
    "long next": ("A6a", ["--next", "n" * 121], "121 characters; the cap is 120"),
    "long blocked-on": ("A6a", ["--blocked-on", "b" * 121], "--blocked-on is 121 characters"),
    "multi-line next": ("A6a", ["--next", "a\nb"], "--next must be one line"),
    "empty next": ("A6a", ["--next", ""], "--next is empty"),
    "spaced branch": ("A6a", ["--branch", "a b"], "--branch must not contain whitespace"),
    "secret next": ("A6a", ["--next", "use sk-" + "a1B2" * 6], "--next looks like it holds"),
    "base64 next": ("A6a", ["--next", "pasted " + "AbCd1234" * 6],
                    "--next looks like it holds a long base64-like run"),
    "token in path": ("A6a", ["--worktree", "/work/sk-" + "a1B2" * 6],
                      "--worktree looks like it holds an sk- API key"),
}


@pytest.mark.parametrize(("name", "extra", "message"), _UNIT_ARG_REFUSALS.values(),
                         ids=list(_UNIT_ARG_REFUSALS))
def test_unit_arg_refusals_touch_nothing(tmp_path, name, extra, message):
    log = Log(tmp_path)
    result = log.run("unit", "set", name, *_UNIT_IDENTITY, *extra)
    assert result.returncode == 1 and message in result.stderr
    assert not log.db.parent.exists()


# Refused by the table, and translated into the flags' words: the row stays as it was.
_UNIT_STATE_REFUSALS = {
    "blocked without reason": (["--status", "blocked"],
                               "needs --blocked-on (what it waits for)"),
    "waiting without reason": (["--status", "waiting-maintainer"],
                               "needs --blocked-on (what it waits for)"),
    "reason while running": (["--blocked-on", "x"], "no other status takes one"),
    "published without a verdict": (["--status", "published", "--head-sha", "abc1234"],
                                    "needs --review needed|none"),
    "published without sha": (["--status", "published", "--review", "none"],
                              "needs the unit's --head-sha (its commit on the goal branch)"),
    "published without both": (["--status", "published"], "needs the unit's --head-sha"),
    "a needed review on a running unit": (["--review", "needed"], "a needed review keeps the unit published"),
    "step past its total": (["--step", "5/3"], "--step must be N/M with 0 <= N <= M and M >= 1"),
    "zero total": (["--step", "0/0"], "--step must be N/M with 0 <= N <= M and M >= 1"),
}


@pytest.mark.parametrize(("extra", "message"), _UNIT_STATE_REFUSALS.values(),
                         ids=list(_UNIT_STATE_REFUSALS))
def test_unit_state_refusals_keep_the_row(tmp_path, extra, message):
    log = Log(tmp_path)
    log.ok("unit", "set", "A6a", *_UNIT_IDENTITY, "--next", "code it")
    before = _get(log, "A6a")
    result = log.run("unit", "set", "A6a", *extra)
    assert result.returncode == 1 and message in result.stderr
    assert result.stderr.startswith("govlog: refused: unit 'A6a': ")
    assert _get(log, "A6a") == before


@pytest.mark.parametrize("missing", ["--master-issue", "--worktree", "--branch", "--model"])
def test_new_unit_needs_its_identity(tmp_path, missing):
    log = Log(tmp_path)
    argv = list(_UNIT_IDENTITY)
    at = argv.index(missing)
    del argv[at:at + 2]
    result = log.run("unit", "set", "A6a", *argv)
    assert result.returncode == 1
    assert f"new unit 'A6a' needs {missing}" in result.stderr
    assert log.units(all=True) == []


def test_unknown_unit_refused(tmp_path):
    log = Log(tmp_path)
    for verb in ("get", "close", "drop"):
        result = log.run("unit", verb, "ghost")
        assert result.returncode == 1 and "no unit 'ghost'" in result.stderr


def test_unit_list_is_the_resume_view(tmp_path):
    log = Log(tmp_path)
    log.ok("unit", "set", "second", *_UNIT_IDENTITY, "--step", "1/4", "--next", "start")
    log.ok("unit", "set", "first", *_UNIT_IDENTITY, "--step", "4/4", "--next", "publish")
    log.ok("unit", "set", "first", *_PUBLISH)
    _land(log, "done")
    log.ok("unit", "set", "quit", *_UNIT_IDENTITY)
    log.ok("unit", "drop", "quit")
    log.sql("UPDATE units SET updated_at = '2026-10-01T00:00:00Z' WHERE unit = 'first'")
    lines = log.ok("unit", "list").stdout.splitlines()
    assert [line.split()[0] for line in lines] == ["first", "second"]  # oldest update first
    assert "published" in lines[0] and "4/4" in lines[0] and "commit abc1234" in lines[0] and "pr " not in lines[0]
    assert "rework/214-govlog-units" in lines[0] and "/work/rework-a6" in lines[0]
    assert "next: start" in lines[1] and "1/4" in lines[1]
    everything = log.ok("unit", "list", "--all").stdout
    assert "done" in everything and "quit" in everything


def test_unit_list_empty_says_so(tmp_path):
    log = Log(tmp_path)
    assert log.ok("unit", "list").stdout == "No open units.\n"
    assert json.loads(log.ok("unit", "list", "--json").stdout) == []


def test_unit_get_prints_every_field(tmp_path):
    log = Log(tmp_path)
    log.ok("unit", "set", "A6a", *_UNIT_IDENTITY, "--next", "go")
    shown = log.ok("unit", "get", "A6a").stdout
    for key in ("unit: A6a", "master_issue: 214", "branch: rework/214-govlog-units",
                "status: running", "next_action: go", "blocked_on: ", "updated_at: "):
        assert key in shown


def test_unit_db_flag_after_the_verb(tmp_path):
    log = Log(tmp_path)
    flagged = tmp_path / "flagged" / "log.sqlite"
    log.ok("unit", "set", "A6a", "--db", str(flagged), *_UNIT_IDENTITY)
    assert flagged.is_file() and not log.db.exists()
    assert "A6a" in log.ok("unit", "list", "--db", str(flagged)).stdout


def test_unit_paths_pass_the_secret_scan(tmp_path):
    """Long dot-free paths hold letters and digits legitimately; only token prefixes refuse."""
    log = Log(tmp_path)
    worktree = "/Users/dev/Projects/LoomWorkspace/AgentWorktrees/Sprint42/RefactorTheBigModuleNow"
    branch = "feature/Add-OAuth2-Flow-For-GmailAdapter-With-Retry-Logic-and-Backoff-123"
    model = "claude-Sonnet-5-5-Preview-20261004-ExtraLongVariantName-XYZ123"
    for run in (worktree, branch, model):
        assert len(run) > 40
    log.ok("unit", "set", "A6a", "--master-issue", "214", "--worktree", worktree,
           "--branch", branch, "--model", model)
    row = _get(log, "A6a")
    assert (row["worktree"], row["branch"], row["model"]) == (worktree, branch, model)


# What the table itself refuses, whoever writes the row: each rule is named in its error.
_UNIT_DB_REFUSALS = {
    "blocked without reason": ("UPDATE units SET status = 'blocked', blocked_on = NULL",
                               "blocked_on_matches_status"),
    "waiting without reason": ("UPDATE units SET status = 'waiting-maintainer'",
                               "blocked_on_matches_status"),
    "reason while running": ("UPDATE units SET blocked_on = 'x'", "blocked_on_matches_status"),
    "published without sha": ("UPDATE units SET status = 'published', review = 'none'", "commit_on_the_branch"),
    "published with a PR but no sha": ("UPDATE units SET status = 'published', review = 'none', pr = '221'",
                                       "commit_on_the_branch"),
    "landed without sha": ("UPDATE units SET status = 'landed', pr = '221'", "commit_on_the_branch"),
    "published without a verdict": ("UPDATE units SET status = 'published', head_sha = 'abc1234'", "verdict_is_recorded"),
    "landed without a verdict": ("UPDATE units SET status = 'landed', head_sha = 'abc1234'", "verdict_is_recorded"),
    "unknown verdict": ("INSERT INTO units (unit, master_issue, worktree, branch, model, status, review, updated_at)"
                        " VALUES ('B', '214', 'w', 'b', 'm', 'running', 'maybe', 'now')", "known_review"),
    "landed with a review owed": ("UPDATE units SET status = 'landed', head_sha = 'abc1234', review = 'needed'",
                                  "review_owed_stays_published"),
    "a review owed on a running unit": ("UPDATE units SET review = 'needed'", "review_owed_stays_published"),
    "dropped after it published": ("UPDATE units SET status = 'dropped', head_sha = 'abc1234', review = 'none'", "commit_is_not_dropped"),
    "dropped with a review owed": ("UPDATE units SET status = 'dropped', head_sha = 'abc1234', review = 'needed'", "commit_is_not_dropped"),
    "published with the bounced commit": ("UPDATE units SET status = 'published', head_sha = 'abc1234', bounced_sha = 'abc1234def',"
                                          " review = 'none'", "fix_is_a_new_commit"),
    "landed with the bounced commit": ("UPDATE units SET status = 'landed', head_sha = 'abc1234def', bounced_sha = 'abc1234',"
                                       " review = 'none'", "fix_is_a_new_commit"),
    "bounced with no findings": ("UPDATE units SET status = 'bounced', review = 'none'", "bounced_has_findings"),
    "step past its total": ("UPDATE units SET step_n = 5, step_of = 3", "step_range"),
    "negative step": ("UPDATE units SET step_n = -1, step_of = 3", "step_range"),
    "zero total": ("UPDATE units SET step_n = 0, step_of = 0", "step_range"),
    "half a step": ("UPDATE units SET step_n = 1", "step_pair"),
    "unknown status": ("UPDATE units SET status = 'asleep'", "known_status"),
}


@pytest.mark.parametrize(("statement", "rule"), _UNIT_DB_REFUSALS.values(),
                         ids=list(_UNIT_DB_REFUSALS))
def test_unit_table_refuses_bad_rows(tmp_path, statement, rule):
    log = Log(tmp_path)
    log.ok("unit", "set", "A6a", *_UNIT_IDENTITY)
    with pytest.raises(sqlite3.IntegrityError, match=rule):
        log.sql(statement)
    assert _get(log, "A6a")["status"] == "running"


@pytest.mark.parametrize("statement", [
    "UPDATE units SET status = 'dropped'",
    "UPDATE units SET step_n = 0, step_of = 1",
    "UPDATE units SET status = 'published', head_sha = 'abc1234', review = 'none'",
    "UPDATE units SET status = 'published', head_sha = 'abc1234', review = 'needed'",
    "UPDATE units SET status = 'published', head_sha = 'abc1234', review = 'needed', pr = '221'",
    "UPDATE units SET status = 'dropped', head_sha = 'abc1234'",
    "UPDATE units SET status = 'published', head_sha = 'def5678', bounced_sha = 'abc1234', review = 'none'",
    "UPDATE units SET status = 'waiting-maintainer', blocked_on = 'merge it'",
], ids=["dropped unpublished", "step 0 of 1", "published", "published, a review owed", "published, named by the goal PR",
        "dropped with a judge's commit", "published with a fix", "waiting with a reason"])
def test_unit_table_allows_legal_rows(tmp_path, statement):
    log = Log(tmp_path)
    log.ok("unit", "set", "A6a", *_UNIT_IDENTITY)
    log.sql(statement)


# --- a ruling's author and the maintainer's words ----------------------------------------


def test_maintainer_words_are_kept(tmp_path):
    log = Log(tmp_path)
    words = 'He said "go ahead",\nthen: it\'s fine \\ really'  # quotes, a newline, a backslash
    log.add("loom", "ruling", "the cap goes", "--by", "maintainer", "--quote", f"  {words}\n")
    log.add("loom", "ruling", "the governor decides a mechanism")
    log.add("loom", "finding", "not a ruling")
    by_summary = {e["summary"]: e for e in log.entries()}
    ruling = by_summary["the cap goes"]
    assert (ruling["attributed_to"], ruling["quote"]) == ("maintainer", words)
    assert (by_summary["the governor decides a mechanism"]["attributed_to"],
            by_summary["the governor decides a mechanism"]["quote"]) == ("governor", None)
    assert by_summary["not a ruling"]["attributed_to"] is None
    shown = log.ok("review", "--all").stdout
    assert '  > He said "go ahead",\n  > then: it\'s fine \\ really\n' in shown


@pytest.mark.parametrize("statement, rule", [
    ("UPDATE entries SET attributed_to = 'governor' WHERE kind = 'finding'", "ruling_has_author"),
    ("UPDATE entries SET attributed_to = NULL WHERE kind = 'ruling'", "ruling_has_author"),
    ("UPDATE entries SET attributed_to = 'intern' WHERE kind = 'ruling'", "known_author"),
    ("UPDATE entries SET quote = 'words' WHERE attributed_to = 'governor'", "quote_is_the_maintainers"),
    ("UPDATE entries SET struck_at = 'now' WHERE kind = 'finding'", "strike_is_whole"),
    ("UPDATE entries SET struck_at = 'now', struck_by = 'governor' WHERE kind = 'finding'", "strike_is_whole"),
    ("UPDATE entries SET struck_at = 'now', struck_by = 'intern', struck_reason = 'x' WHERE kind = 'finding'",
     "known_striker"),
    ("UPDATE entries SET struck_at = 'now', struck_by = 'governor', struck_reason = 'x'"
     " WHERE attributed_to = 'maintainer'", "maintainer_strikes_their_own"),
], ids=["author on a finding", "ruling with no author", "unknown author", "words on a governor ruling",
        "half a strike", "strike with no reason", "unknown striker", "governor strikes the maintainer"])
def test_entry_table_refuses_bad_rows(tmp_path, statement, rule):
    log = Log(tmp_path)
    log.add("loom", "ruling", "a maintainer ruling", "--by", "maintainer", "--quote", "their words")
    log.add("loom", "ruling", "a governor ruling")
    log.add("loom", "finding", "a finding")
    with pytest.raises(sqlite3.IntegrityError, match=rule):
        log.sql(statement)


# --- strike: mark, never delete ------------------------------------------------------------


def _ids(log: Log) -> dict:
    return {e["summary"]: e["id"] for e in json.loads(log.ok("list", "--json", "--all").stdout)}


def test_a_strike_marks_and_deletes_nothing(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "ruling", "void ruling")
    log.add("loom", "ruling", "standing ruling")
    ids = _ids(log)
    done = log.ok("strike", str(ids["void ruling"]), "--reason", "replaced by the next one", "--by", "governor")
    assert "struck by governor: replaced by the next one" in done.stdout
    assert [e["summary"] for e in log.entries()] == ["standing ruling"]  # hidden unless --all
    assert "void ruling" not in log.ok("list").stdout
    assert "void ruling" not in log.ok("review").stdout
    (row,) = [e for e in json.loads(log.ok("list", "--json", "--all").stdout) if e["summary"] == "void ruling"]
    assert (row["struck_by"], row["struck_reason"]) == ("governor", "replaced by the next one")
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", row["struck_at"])
    listed = log.ok("list", "--all").stdout
    assert "void ruling" in listed and "STRUCK by governor" in listed and "replaced by the next one" in listed
    marked = log.ok("review", "--all").stdout
    assert "void ruling" in marked and "STRUCK by governor" in marked and "replaced by the next one" in marked
    with closing(sqlite3.connect(log.db)) as conn:  # nothing was deleted
        assert conn.execute("SELECT count(*) FROM entries").fetchone()[0] == 2


def test_an_unknown_id_is_refused(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "ruling", "the only entry")
    result = log.run("strike", "99", "--reason", "gone", "--by", "governor")
    assert result.returncode == 1 and "no entry 99" in result.stderr
    assert [e["struck_at"] for e in json.loads(log.ok("list", "--json", "--all").stdout)] == [None]


def test_second_strike_keeps_first_reason(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "ruling", "struck once")
    log.ok("strike", "1", "--reason", "first reason", "--by", "governor")
    again = log.run("strike", "1", "--reason", "second reason", "--by", "maintainer")
    assert again.returncode == 1 and "first strike stands" in again.stderr and "first reason" in again.stderr
    (row,) = json.loads(log.ok("list", "--json", "--all").stdout)
    assert (row["struck_by"], row["struck_reason"]) == ("governor", "first reason")
    with pytest.raises(sqlite3.IntegrityError, match="entry already struck"):  # the table keeps it too
        log.sql("UPDATE entries SET struck_reason = 'rewritten'")


@pytest.mark.parametrize("reason, message", [("x" * 121, "121 characters; the cap is 120"), ("  ", "--reason is empty"),
                                              ("two\nlines", "--reason must be one line")])
def test_a_reason_is_one_short_line(tmp_path, reason, message):
    log = Log(tmp_path)
    log.add("loom", "ruling", "keep me")
    result = log.run("strike", "1", "--reason", reason, "--by", "governor")
    assert result.returncode == 1 and message in result.stderr
    assert log.entries()[0]["struck_at"] is None


@pytest.mark.parametrize("argv", [["strike", "1", "--by", "governor"], ["strike", "1", "--reason", "x"],
                                  ["strike", "1", "--reason", "x", "--by", "intern"], ["strike", "one", "--reason", "x",
                                                                                      "--by", "governor"]],
                         ids=["no reason", "no author", "unknown author", "no id"])
def test_a_strike_names_who_and_why(tmp_path, argv):
    log = Log(tmp_path)
    log.add("loom", "ruling", "keep me")
    assert log.run(*argv).returncode == 2
    assert log.entries()[0]["summary"] == "keep me"


def test_maintainer_ruling_struck_by_them(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "ruling", "Maintainer: no cap", "--by", "maintainer", "--quote", "no cap, please")
    log.add("loom", "ruling", "the governor's call")
    refused = log.run("strike", "1", "--reason", "not theirs", "--by", "governor")
    assert refused.returncode == 1 and "struck only with --by maintainer" in refused.stderr
    assert log.entries()[0]["summary"] == "Maintainer: no cap"
    log.ok("strike", "1", "--reason", "replaced by their later words", "--by", "maintainer")
    log.ok("strike", "2", "--reason", "they overruled it", "--by", "maintainer")  # theirs to strike too
    assert log.entries() == []


def test_urgent_strike_is_the_maintainers(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "escalation", "a critical stop", "--severity", "urgent")
    refused = log.run("strike", "1", "--reason", "mine to clear", "--by", "governor")
    assert refused.returncode == 1 and "urgent and unreviewed" in refused.stderr
    assert log.entries()[0]["struck_at"] is None
    log.ok("review", "--mark")  # the governor's reading leaves an urgent entry as it was
    refused = log.run("strike", "1", "--reason", "cleared by me", "--by", "governor")
    assert refused.returncode == 1 and "urgent and unreviewed" in refused.stderr and "--by maintainer" in refused.stderr
    log.ok("review", "--mark", "--by", "maintainer")  # read at a sitting: now it is only history
    log.ok("strike", "1", "--reason", "handled", "--by", "governor")
    log.add("loom", "escalation", "another stop", "--severity", "urgent")
    log.ok("strike", "2", "--reason", "void: filed twice", "--by", "maintainer")


def test_prune_counts_a_strike_as_a_review(tmp_path):
    log = Log(tmp_path)
    for summary, reviewed, struck in (("old struck", False, True), ("old reviewed", True, False),
                                      ("old unreviewed", False, False), ("new struck", False, True)):
        log.add("loom", "outcome", summary)
        _backdate(log, summary, "2026-10-02T00:00:00Z" if summary.startswith("new") else "2026-09-01T00:00:00Z", reviewed)
        if struck:
            log.sql("UPDATE entries SET struck_at = created_at, struck_by = 'governor', struck_reason = 'void' "
                    "WHERE summary = ?", (summary,))
    result = log.ok("prune", "--before", "2026-10-01")
    assert "pruned 2 reviewed entries and 0 closed units before 2026-10-01; kept 1 unreviewed" in result.stdout
    assert [e["summary"] for e in json.loads(log.ok("list", "--json", "--all").stdout)] == ["old unreviewed", "new struck"]


# --- migrating version 5 (a unit per PR; no review verdict) --------------------------------------------------------------

# The units table as version 5 wrote it (a unit per PR: a published or landed unit named its PR).
_V5_UNITS_DDL = """
CREATE TABLE units (
    unit TEXT PRIMARY KEY, master_issue TEXT NOT NULL, worktree TEXT NOT NULL, branch TEXT NOT NULL, model TEXT NOT NULL,
    step_n INTEGER, step_of INTEGER, lines INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL CONSTRAINT known_status CHECK (status IN ('running', 'blocked', 'waiting-maintainer', 'published', 'landed', 'dropped')),
    next_action TEXT, blocked_on TEXT, pr TEXT, head_sha TEXT, updated_at TEXT NOT NULL,
    CONSTRAINT step_pair CHECK ((step_n IS NULL) = (step_of IS NULL)),
    CONSTRAINT step_range CHECK (step_n IS NULL OR (step_n >= 0 AND step_of >= 1 AND step_n <= step_of)),
    CONSTRAINT blocked_on_matches_status CHECK ((status IN ('blocked', 'waiting-maintainer')) = (blocked_on IS NOT NULL)),
    CONSTRAINT pr_and_sha CHECK (status NOT IN ('published', 'landed') OR (pr IS NOT NULL AND head_sha IS NOT NULL)),
    CONSTRAINT lines_positive CHECK (lines >= 1)
)"""
# (unit, status, step, lines, next_action, blocked_on, pr, head_sha): units as the live log holds them, the published ones
# each naming the PR of their own, which is how a unit ended before the goal had one PR (ADR 0015).
_V5_UNITS = [
    ("pub-open", "published", (4, 4), 2, "land it", None, "231", "abc1234def"),
    ("pub-held", "published", None, 1, None, None, "232", "def5678abc"),
    ("done", "landed", (5, 5), 1, None, None, "219", "1234567"),
    ("working", "running", (2, 5), 3, "keep going", None, None, None),
    ("asking", "waiting-maintainer", None, 1, None, "the maintainer's call", None, None),
    ("quit", "dropped", None, 1, None, None, None, None),
]
_V5_UNIT_COLUMNS = ("unit, master_issue, worktree, branch, model, step_n, step_of, lines, status, next_action, blocked_on,"
                    " pr, head_sha, updated_at")


def _make_v5(log: Log) -> None:
    """A version-5 file as the live log is: this schema but for `units.review`, and a unit published for each PR it opened."""
    log.db.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(log.db)) as conn, conn:
        conn.execute(_GOVLOG._ENTRIES)
        _GOVLOG._entry_extras(conn)
        conn.execute(_V5_UNITS_DDL)
        for ddl in _GOVLOG.govloop.SCHEMA:
            conn.execute(ddl)
        conn.execute("INSERT INTO entries (created_at, project, kind, severity, summary, ref, attributed_to, quote)"
                     " VALUES ('2026-10-04T00:00:00Z', 'loom', 'ruling', 'info', 'kept', '#214', 'maintainer', 'their words')")
        for unit, status, step, lines, nxt, blocked, pr, sha in _V5_UNITS:
            conn.execute(f"INSERT INTO units ({_V5_UNIT_COLUMNS}) VALUES (?, '214', '/gone/' || ?, 'branch-' || ?, 'm', ?, ?, ?, ?,"
                         " ?, ?, ?, ?, '2026-10-04T00:00:00Z')",
                         (unit, unit, unit, *(step or (None, None)), lines, status, nxt, blocked, pr, sha))
        conn.execute("INSERT INTO runs (goal, session, state, started_at, updated_at) VALUES ('214', 's1', 'active', ?, ?)",
                     ("2026-10-04T00:00:00Z",) * 2)
        conn.execute("INSERT INTO worker_runs (unit, master_issue, ended_at, outcome, minutes, lines)"
                     " VALUES ('done', '214', '2026-10-04T01:00:00Z', 'landed', 30, 1)")
        conn.execute("PRAGMA user_version = 5")


def test_v5_published_rows_survive_migration(tmp_path):
    """The live log is schema 5 with units that named a PR each: the move keeps every row and value, adds the review verdict
    (`none` for a published unit, whose review the older flow ran by its own rules) and keeps the file as it was."""
    log = Log(tmp_path)
    _make_v5(log)
    before = log.db.read_bytes()
    notice = log.ok("unit", "list").stderr
    assert f"from schema 5 to {_VERSION}" in notice and "\n" not in notice.strip()
    backup = log.db.with_name(log.db.name + ".v5.bak")
    assert backup.read_bytes() == before and str(backup) in notice
    with closing(sqlite3.connect(log.db)) as new, closing(sqlite3.connect(backup)) as old:
        assert new.execute("PRAGMA user_version").fetchone() == (_VERSION,)
        assert new.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        ordered = f"SELECT {_V5_UNIT_COLUMNS} FROM units ORDER BY unit"
        assert new.execute(ordered).fetchall() == old.execute(ordered).fetchall()  # every row, every value, the PRs too
        assert dict(new.execute("SELECT unit, review FROM units")) == {
            "pub-open": "none", "pub-held": "none", "done": "none", "working": None, "asking": None, "quit": None}
        for table in ("entries", "runs", "worker_runs"):
            assert new.execute(f"SELECT * FROM {table}").fetchall() == old.execute(f"SELECT * FROM {table}").fetchall()
        triggers = {r[0] for r in new.execute("SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'units'")}
        assert triggers == {"review_moves_forward", "bounce_keeps_its_commit"}
    assert log.ok("unit", "list").stderr == ""  # once
    assert sorted(u["unit"] for u in log.units()) == ["asking", "pub-held", "pub-open", "working"]  # the closed ones stay closed
    # the migrated table is under the new rules: a unit publishes with no PR, a published one needs its commit
    log.ok("unit", "set", "fresh", "--master-issue", "300", "--worktree", "w", "--branch", "b", "--model", "m", *_PUBLISH)
    assert _get(log, "fresh")["pr"] is None
    with pytest.raises(sqlite3.IntegrityError, match="commit_on_the_branch"):
        log.sql("UPDATE units SET head_sha = NULL WHERE unit = 'pub-open'")
    assert "its commit is on the goal branch, so it is not dropped" in log.run("unit", "drop", "pub-open").stderr  # a migrated published unit too
    refused = log.run("unit", "set", "pub-open", "--review", "clean")  # its verdict is none: no outcome is owed
    assert refused.returncode == 1 and "a review verdict moves from none to needed" in refused.stderr


def test_a_migration_runs_once(tmp_path):
    log = Log(tmp_path)
    _make_v5(log)
    duplicate = ("add", "--project", "loom", "--kind", "ruling", "--summary", "kept", "--ref", "#214",
                 "--by", "maintainer", "--quote", "their words")
    result = log.run(*duplicate)  # the move shares the command's transaction: a refusal undoes it, and says nothing
    assert result.returncode == 1 and "duplicate of entry 1" in result.stderr and "migrated" not in result.stderr
    assert _pragma_user_version(log.db) == 5
    log.ok("unit", "list")
    backup = log.db.with_name(log.db.name + ".v5.bak")
    backup.unlink()
    log.ok("unit", "list")
    assert _pragma_user_version(log.db) == _VERSION and not backup.exists()


@pytest.mark.parametrize("version", [0, 3, 4])
def test_an_older_file_is_refused_whole(tmp_path, version):
    """Only the live schema (5) moves forward: an older file with tables is left exactly as it was."""
    log = Log(tmp_path)
    log.db.parent.mkdir(parents=True)
    with closing(sqlite3.connect(log.db)) as conn, conn:
        conn.execute("CREATE TABLE entries (id INTEGER PRIMARY KEY, summary TEXT)")
        conn.execute("INSERT INTO entries VALUES (1, 'kept')")
        conn.execute(f"PRAGMA user_version = {version}")
    before = log.db.read_bytes()
    result = log.run("list")
    assert result.returncode == 1 and f"is schema version {version}: this govlog moves version 5 to 6" in result.stderr
    assert log.db.read_bytes() == before and not list(log.db.parent.glob("*.bak"))


# --- what the governor cannot clear or call the maintainer's (RR-H, RR-I, RR-J, RR-M) ------------------------


def test_maintainer_named_by_letters():
    named = ["Maintainer: x", "per the maintainer", "MAINTAINER", "Main​tainer", "m a i n t a i n e r",
             "ｍａｉｎｔａｉｎｅｒ", "(the maintainer, 2026-10-04)", "maintainers' call",
             "Main­tainer"]
    unnamed = ["the governor decides a mechanism", "main trainer", "retain er", "Governor: #232 lowers a floor",
               "the owner of the repo"]
    assert all(_GOVLOG.names_the_maintainer(t) for t in named)
    assert not any(_GOVLOG.names_the_maintainer(t) for t in unnamed)


def test_a_governor_ruling_logs(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "ruling", "Governor: the lock sits beside the log, a mechanism")
    assert log.entries()[0]["attributed_to"] == "governor"


def test_governor_cannot_clear_urgent(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "escalation", "a critical stop", "--severity", "urgent")
    log.add("loom", "finding", "a small one")
    for argv in (["review", "--mark"], ["review", "--mark", "--by", "governor"], ["review", "--all", "--mark"]):
        log.ok(*argv)
    by = {e["summary"]: (e["reviewed_at"] is not None, e["reviewed_by"]) for e in log.entries()}
    assert by == {"a critical stop": (False, None), "a small one": (True, "governor")}
    log.ok("review", "--mark", "--by", "maintainer")
    by = {e["summary"]: (e["reviewed_at"] is not None, e["reviewed_by"]) for e in log.entries()}
    assert by == {"a critical stop": (True, "maintainer"), "a small one": (True, "governor")}  # theirs, and written down


@pytest.mark.parametrize("statement, rule", [
    ("UPDATE entries SET reviewed_at = 'now', reviewed_by = 'governor' WHERE severity = 'urgent'",
     "an urgent entry is cleared only by the maintainer"),
    ("UPDATE entries SET reviewed_at = 'now' WHERE severity = 'urgent'", "an urgent entry is cleared only by the maintainer"),
    ("UPDATE entries SET reviewed_by = 'maintainer' WHERE reviewed_at IS NULL", "reviewer_has_a_review"),
    ("UPDATE entries SET reviewed_at = 'now', reviewed_by = 'intern' WHERE severity = 'info'", "known_reviewer"),
], ids=["governor clears urgent", "nobody says who clears urgent", "a reader with no review", "unknown reader"])
def test_table_refuses_other_clearing(tmp_path, statement, rule):
    log = Log(tmp_path)
    log.add("loom", "escalation", "a critical stop", "--severity", "urgent")
    log.add("loom", "finding", "a small one")
    with pytest.raises(sqlite3.IntegrityError, match=rule):
        log.sql(statement)
    log.sql("UPDATE entries SET reviewed_at = 'now', reviewed_by = 'maintainer' WHERE severity = 'urgent'")  # theirs: fine


def test_review_counts_unread_strikes(tmp_path):
    log = Log(tmp_path)
    for summary in ("read later", "struck unread", "read then struck", "theirs, struck unread"):
        log.add("loom", "finding", summary)
    ids = _ids(log)
    log.ok("strike", str(ids["struck unread"]), "--reason", "noise", "--by", "governor")
    log.ok("strike", str(ids["theirs, struck unread"]), "--reason", "noise", "--by", "maintainer")
    log.sql("UPDATE entries SET reviewed_at = created_at WHERE summary = 'read then struck'")
    log.ok("strike", str(ids["read then struck"]), "--reason", "old", "--by", "governor")
    shown = log.ok("review").stdout
    assert _summaries(shown) == ["read later"]
    note = "Struck by the governor before anyone read them, not listed here: 1 (`review --all` shows them)."
    assert note in shown
    assert note not in log.ok("review", "--all").stdout  # --all lists them, marked
    log.ok("review", "--mark")
    assert log.ok("review").stdout == f"No unreviewed entries.\n\n{note}\n"
    assert "not listed here" not in log.ok("review", "--project", "oka").stdout  # another project's strikes are not this one's


def test_strike_reason_secret_scan(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "finding", "keep me")
    secret = "ghp_" + "Zy9x" * 6
    result = log.run("strike", "1", "--reason", f"leaked {secret}", "--by", "governor")
    assert result.returncode == 1 and "--reason looks like it holds a GitHub token" in result.stderr
    assert secret not in result.stdout + result.stderr
    assert log.entries()[0]["struck_at"] is None


# Rulings from a file that kept no author: (summary, whose it counts as).

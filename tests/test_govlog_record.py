"""The governor log's two classes and what resolves an entry: scripts/govlog.py, govrecord.py, govrun.py.

The record (a ruling, an escalation) and the notes (an outcome, finding, deviation, blocker) differ in length and in
what a note needs; a ruling is in force until struck or homed, an escalation open until answered, a finding or blocker
open until struck or cited by a landed PR; a goal's end deletes what is done and carries what is open. Every case
drives `govlog.main` in this process against a log under `tmp_path` (the live log is never opened); `gh` is a fake
`govloop.gh_json`. One case runs a door as a process: pr-land.sh closing what its PR cites.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from .test_agent_hooks import git
from .test_govlog import _GOVLOG, _V5_UNITS_DDL, Log
from .test_govloop import _OLD, WRONG_LISTS, _calibrate, _pause, _prompt_template, _uv, prompt_repo, ready, rows, stop, unit  # noqa: F401  (the fixtures)
from .test_pr_doors import _BODY_SIGNALS, land, land_template  # noqa: F401  (the fixtures)
from .test_worktrees import _template, branches, commit, put_on, repo, tip, tree  # noqa: F401  (the fixtures)

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
import agent_hooks  # noqa: E402
import govloop  # noqa: E402
import govrecord  # noqa: E402
import govrun  # noqa: E402
import worktrees  # noqa: E402

pytestmark = pytest.mark.tooling

NOTES = govloop.NOTES
RECORD = govloop.RECORD


@pytest.fixture(autouse=True)
def _green_uv(tmp_path, monkeypatch):
    """No stop here runs the real tooling tests."""
    monkeypatch.setenv("UV", _uv(tmp_path)["UV"])


def gh_says(monkeypatch, **answers):
    """`gh` answers `<noun> <verb> [<number>]` from {"noun-verb[-number]": answer}; a question it has no answer to is gh failing."""
    calls = []

    def gh(args, cwd):
        calls.append(list(args))
        key = "-".join(args[:3]) if args[1] == "view" else "-".join(args[:2])
        if key not in answers:
            raise govloop.Unavailable(f"no answer for {key}")
        return answers[key]
    monkeypatch.setattr(govloop, "gh_json", gh)
    return calls


def every(log: Log) -> list:
    """All entries, a struck one too."""
    return json.loads(log.ok("list", "--all", "--json").stdout)


def by_summary(log: Log) -> dict:
    return {e["summary"]: e for e in every(log)}


def refused(result, text: str) -> None:
    assert result.returncode == 1 and text in result.stderr, result.stderr


def added(result) -> int:
    """The id `add` printed."""
    return int(re.search(r"logged entry (\d+)", result.stdout)[1])


def maintainer(log: Log, summary: str, quote: str = "their words", *extra: str) -> int:
    return added(log.add("loom", "ruling", summary, "--by", "maintainer", "--quote", quote, *extra))


# --- the two classes: length, and the ref a note needs -----------------------------------------------------------


@pytest.mark.parametrize("kind, cap", [*((k, 400) for k in RECORD), *((k, 300) for k in NOTES)])
def test_a_class_sets_the_length(tmp_path, kind, cap):
    log = Log(tmp_path)
    log.ok("add", "--project", "loom", "--kind", kind, "--summary", "x" * cap, "--ref", "#9")
    over = log.run("add", "--project", "loom", "--kind", kind, "--summary", "y" * (cap + 1), "--ref", "#9")
    refused(over, f"{cap + 1} characters; the cap is {cap}")
    assert [len(e["summary"]) for e in log.entries()] == [cap]


@pytest.mark.parametrize("kind", NOTES)
def test_a_note_needs_its_ref(tmp_path, kind):
    log = Log(tmp_path)
    refused(log.run("add", "--project", "loom", "--kind", kind, "--summary", "a plain sentence"), "needs --ref")
    assert not log.db.exists()  # nothing was stored


@pytest.mark.parametrize("kind", RECORD)
def test_a_record_entry_needs_no_ref(tmp_path, kind):
    log = Log(tmp_path)
    log.add("loom", kind, "a plain sentence", *(["--by", "governor"] if kind == "ruling" else []))
    assert log.entries()[0]["ref"] is None


def test_the_loop_cuts_to_the_class(tmp_path):
    log = Log(tmp_path)
    with _GOVLOG.transaction(log.db) as conn:
        assert _GOVLOG.log_line(conn, "loom", "escalation", "urgent", "e" * 500, "#1")
        assert _GOVLOG.log_line(conn, "loom", "finding", "notice", "f" * 500, "#1")
        with pytest.raises(ValueError, match="needs its ref"):  # the loop's own bug, never a silent drop
            _GOVLOG.log_line(conn, "loom", "finding", "notice", "no ref")
    assert sorted(len(e["summary"]) for e in log.entries()) == [300, 400]


# --- the table: a resolution is whole, belongs to four kinds, and stands ------------------------------------------


def test_the_table_holds_the_rules(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "outcome", "done")
    log.add("loom", "finding", "a problem")
    log.add("loom", "escalation", "a question")
    log.add("oka", "escalation", "oka question")
    theirs = maintainer(log, "theirs")
    voided = maintainer(log, "voided")
    log.ok("strike", str(voided), "--reason", "void", "--by", "maintainer")
    log.add("loom", "ruling", "mine", "--by", "governor")
    mine = by_summary(log)["mine"]["id"]
    log.sql("UPDATE entries SET resolved_at = 'then', resolved_by = '#5' WHERE summary = 'a problem'")
    answer = "UPDATE entries SET resolved_at = 'x', resolved_by = '{}' WHERE summary = '{}'"
    for statement, rule in [
        ("UPDATE entries SET resolved_at = 'x' WHERE summary = 'theirs'", "resolution_is_whole"),
        ("UPDATE entries SET resolved_by = 'x' WHERE summary = 'theirs'", "resolution_is_whole"),
        ("UPDATE entries SET resolved_at = 'x', resolved_by = 'y' WHERE summary = 'done'", "only_these_resolve"),
        ("UPDATE entries SET resolved_by = '#6' WHERE summary = 'a problem'", "entry already resolved"),
        ("UPDATE entries SET resolved_at = 'later' WHERE summary = 'a problem'", "entry already resolved"),
        (answer.format(mine, "a question"), "answered only by a ruling of the maintainer"),  # the governor's
        (answer.format("nine", "a question"), "answered only by a ruling of the maintainer"),  # none at all
        (answer.format(theirs, "oka question"), "answered only by a ruling of the maintainer"),  # another project's
        (answer.format(voided, "a question"), "answered only by a ruling of the maintainer"),  # struck
    ]:
        with pytest.raises(sqlite3.IntegrityError, match=rule):
            log.sql(statement)
    log.sql(answer.format(theirs, "a question"))


# --- home: where a ruling now lives -------------------------------------------------------------------------------


def checkout(tmp_path: Path, **files: str) -> Path:
    """A git checkout whose HEAD commits `files` (name -> text)."""
    root = tmp_path / "checkout"
    root.mkdir()
    git(root, "init", "-q")
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    git(root, "add", *files)
    git(root, "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "words")
    return root


def home(log: Log, entry_id: int, to: str, root: Path | None = None, *extra: str):
    return log.run("home", str(entry_id), "--to", to, "--repo", str(root or log.home), *extra)


def state(log: Log, summary: str) -> tuple:
    entry = by_summary(log)[summary]
    return entry["resolved_by"], entry["quote"]


def test_a_governor_ruling_needs_a_ref(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "ruling", "the lock sits beside the log", "--by", "governor")
    refused(home(log, 1, "docs/x.md", None, "--quote", "q"), "takes none")
    assert state(log, "the lock sits beside the log") == (None, None)
    assert "ruling 1 homed in docs/x.md" in home(log, 1, "docs/x.md").stdout  # no file read: the ref suffices
    assert state(log, "the lock sits beside the log") == ("docs/x.md", None)


WORDS = 'He said "ship the narrow door",\nthen "stop"'


_HOMES = {
    "file verbatim": ("file", f"Decided: {WORDS}.", True),
    "file blockquote": ("file", '> He said "ship the narrow door",\n> then "stop"\n', True),  # wrapped differently
    "file rewrapped": ("file", 'He said   "ship the narrow door", then\n\n"stop" in the thread', True),
    "file one word changed": ("file", 'He said "ship the wide door", then "stop"', False),
    "file paraphrased": ("file", "Decided to ship the narrow door.", False),
    "file empty": ("file", "", False),
    "issue verbatim": ("issue", f"Decided: {WORDS}.", True),
    "issue paraphrased": ("issue", "Decided to ship the narrow door.", False),
    "pr verbatim": ("pr", f"Decided: {WORDS}.", True),
}


@pytest.mark.parametrize("where, home_text, homed", _HOMES.values(), ids=list(_HOMES))
def test_their_words_must_be_in_the_home(tmp_path, monkeypatch, where, home_text, homed):
    log = Log(tmp_path)
    ruling = maintainer(log, "narrow door", WORDS)
    root = checkout(tmp_path, **{"docs.md": home_text}) if where == "file" else None
    calls = gh_says(monkeypatch, **({"issue-view-12": {"body": home_text}} if where == "issue" else {}),
                    **({"pr-view-12": {"body": home_text, "state": "MERGED"}} if where == "pr" else {}))
    result = home(log, ruling, "docs.md" if where == "file" else "#12", root)
    assert calls == {"file": [], "issue": [["issue", "view", "12", "--json", "body"]],
                     "pr": [["issue", "view", "12", "--json", "body"], ["pr", "view", "12", "--json", "body"]]}[where]
    assert (result.returncode == 0) is homed, result.stderr
    if homed:
        assert state(log, "narrow door") == ("docs.md" if where == "file" else "#12", WORDS)
    else:
        assert "does not contain the maintainer's words" in result.stderr
        assert state(log, "narrow door") == (None, WORDS)  # still in force


def test_a_closed_issue_still_holds_words(tmp_path, monkeypatch):
    log = Log(tmp_path)
    ruling = maintainer(log, "narrow door", WORDS)
    calls = gh_says(monkeypatch, **{"issue-view-5": {"body": WORDS, "state": "CLOSED"}})
    assert home(log, ruling, "owner/repo#5").returncode == 0
    assert calls == [["issue", "view", "5", "--repo", "owner/repo", "--json", "body"]]  # another repository is asked by name
    assert state(log, "narrow door")[0] == "owner/repo#5"


def test_gh_down_homes_nothing(tmp_path, monkeypatch):
    log = Log(tmp_path)
    ruling = maintainer(log, "narrow door", WORDS)
    gh_says(monkeypatch)
    refused(home(log, ruling, "#12"), "gh could not read #12")
    assert state(log, "narrow door") == (None, WORDS)


def test_a_home_is_committed_text(tmp_path):
    log = Log(tmp_path)
    ruling = maintainer(log, "narrow door", "ship the narrow door")
    root = checkout(tmp_path, **{"docs.md": "x", "edited.md": "nothing yet", "sub/inner.md": "x"})
    for name in ("loose.md", "staged.md", "edited.md"):  # untracked, staged and not committed, edited since it was committed
        (root / name).write_text("ship the narrow door", encoding="utf-8")
    git(root, "add", "staged.md")
    for to, why in [("loose.md", "is not a file committed at HEAD"), ("staged.md", "is not a file committed at HEAD"),
                    ("gone.md", "is not a file committed at HEAD"), ("sub", "is not a file committed at HEAD"),
                    ("edited.md", "does not contain the maintainer's words"), ("docs.md", "does not contain the maintainer's words"),
                    ("../outside.md", "neither an issue or PR number nor a path"), ("/etc/hosts", "neither"), ("docs/..", "neither")]:
        refused(home(log, ruling, to, root), why)
    assert state(log, "narrow door") == (None, "ship the narrow door")


def legacy(log: Log, summary: str = "an old ruling") -> int:
    """A ruling of the maintainer from before quotes were kept."""
    ident = maintainer(log, summary)
    log.sql("UPDATE entries SET quote = NULL WHERE id = ?", (ident,))
    return ident


def test_a_legacy_ruling_is_homed_by_them(tmp_path, monkeypatch):
    log = Log(tmp_path)
    ruling = legacy(log)
    gh_says(monkeypatch, **{"issue-view-3": {"body": "The words: do it that way."}})
    refused(home(log, ruling, "#3"), "holds no words")
    for extra in (("--by", "governor"), ("--by", "governor", "--quote", "do it that way")):  # the governor cannot give their words
        refused(home(log, ruling, "#3", None, *extra), "the maintainer homes it")
    refused(home(log, ruling, "#3", None, "--by", "maintainer"), "needs --quote")
    refused(home(log, ruling, "#3", None, "--by", "maintainer", "--quote", "do it the other way"), "does not contain")
    assert state(log, "an old ruling") == (None, None)
    assert home(log, ruling, "#3", None, "--by", "maintainer", "--quote", "do it that way").returncode == 0
    assert state(log, "an old ruling") == ("#3", "do it that way")  # the words are kept with it


def test_their_words_are_checked_first(tmp_path):
    log = Log(tmp_path)
    kept, short, old = maintainer(log, "has words", "ship the narrow door"), maintainer(log, "one word", "yes"), legacy(log)
    secret = "ghp_" + "Zy9x" * 6
    for ident, extra, why in [
            (kept, ("--by", "maintainer", "--quote", "ship the narrow door"), "already holds their words"),
            (short, (), "under 3 words"), (old, ("--by", "maintainer", "--quote", "ok then"), "under 3 words"),
            (old, ("--by", "maintainer", "--quote", "> >"), "under 3 words"),  # nothing is left once quote marks and spacing fold
            (old, ("--by", "maintainer", "--quote", "word " * 201), "the cap is 1000"),
            (old, ("--by", "maintainer", "--quote", f"use {secret} to go"), "--quote looks like it holds")]:
        refused(home(log, ident, "docs/a.md", None, *extra), why)
    assert [e["resolved_by"] for e in every(log)] == [None, None, None]


@pytest.mark.parametrize("text, parsed", [
    ("5", ("issue", None, "5", "#5")), ("#0012", ("issue", None, "12", "#12")), ("owner/repo#7", ("issue", "owner/repo", "7", "owner/repo#7")),
    ("docs/./a.md", ("file", None, "docs/a.md", "docs/a.md")), ("d/" + "x" * 298, ("file", None, "d/" + "x" * 298, "d/" + "x" * 298)),
])
def test_a_home_is_named_plainly(text, parsed):
    assert govrecord.home_ref(text) == parsed


@pytest.mark.parametrize("text", ["", "   ", "a\nb", "x" * 301, ".", "docs/..", "/etc/hosts", "a\0b"])
def test_a_home_must_be_one_clear_name(text):
    with pytest.raises(govloop.Refused):
        govrecord.home_ref(text)


def test_a_line_is_cut_whole():
    assert govrecord.printable("x" * 400) == "x" * 400 and govrecord.printable("x" * 401) == "x" * 397 + "..."
    assert govrecord.printable("a\x1b[0m\u202eb\n c", 50) == "a [0mb c"


def test_a_ruling_struck_mid_read(tmp_path, monkeypatch):
    """The home is read outside the log's lock; a ruling struck meanwhile is not homed."""
    log = Log(tmp_path)
    ruling = maintainer(log, "narrow door", WORDS)

    def reads(where, repo):
        log.ok("strike", str(ruling), "--reason", "void", "--by", "maintainer")  # this would wait out a lock held across the read
        return WORDS
    monkeypatch.setattr(govrecord, "read_home", reads)
    refused(home(log, ruling, "#12"), "was struck or homed while its home was read")


def test_only_a_ruling_in_force_is_homed(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "finding", "a problem")
    log.add("loom", "ruling", "struck one", "--by", "governor")
    log.add("loom", "ruling", "homed one", "--by", "governor")
    log.ok("strike", "2", "--reason", "void", "--by", "governor")
    log.ok("home", "3", "--to", "docs/a.md")
    refused(home(log, 1, "docs/a.md"), "is a finding")
    refused(home(log, 2, "docs/a.md"), "no longer in force")
    refused(home(log, 3, "docs/b.md"), "first home stands")
    refused(home(log, 9, "docs/b.md"), "no entry 9")
    assert state(log, "homed one")[0] == "docs/a.md"


# --- answer: an escalation is answered by the maintainer's ruling ------------------------------------------------------


def test_an_answer_links_the_ruling(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "escalation", "which door?", "--severity", "urgent")
    ruling = maintainer(log, "the narrow door")
    assert "escalation 1 answered by ruling 2" in log.ok("answer", "1", "--by", str(ruling)).stdout
    assert state(log, "which door?")[0] == "2"
    assert "ANSWERED BY RULING 2" in log.ok("list").stdout
    refused(log.run("answer", "1", "--by", str(ruling)), "first answer stands")


def test_who_may_answer_what(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "escalation", "which door?")                                    # 1
    log.add("loom", "ruling", "the governor decides", "--by", "governor")           # 2
    log.add("loom", "finding", "a problem")                                         # 3
    maintainer(log, "theirs")                                                       # 4
    log.add("oka", "escalation", "another project's question")                      # 5
    maintainer(log, "struck ruling")                                                # 6
    log.ok("strike", "6", "--reason", "void", "--by", "maintainer")
    log.add("loom", "escalation", "struck question")                                # 7
    log.ok("strike", "7", "--reason", "void", "--by", "governor")
    for argv, why in [(["1", "--by", "2"], "the governor's"), (["1", "--by", "3"], "is a finding"),
                      (["3", "--by", "4"], "only an escalation"), (["5", "--by", "4"], "belongs to project"),
                      (["1", "--by", "6"], "was struck"), (["7", "--by", "4"], "needs no answer"), (["1", "--by", "99"], "no entry 99")]:
        refused(log.run("answer", *argv), why)
    assert state(log, "which door?")[0] is None


# --- cite: a landed PR closes the findings and blockers it names ---------------------------------------------------------


@pytest.mark.parametrize("text, found", [
    ("Fixes govlog 12.", [12]), ("closes `govlog 7` and govlog 9", [7, 9]), ("(govlog 3)", [3]), ("- govlog 4", [4]),
    ("govlog 5, govlog 5 again", [5]), ("**govlog 8**", [8]), ("govlog   14", [14]), ("govlog\t15", [15]),
    ("see\n```\ngovlog 12\n```\nthen govlog 13", [13]),                         # a code block is an example
    ("~~~sh\ngovlog 12\n~~~", []), ("```\ngovlog 12\nnever closed", []), ("```py\nx\n```\ngovlog 6\n````\ngovlog 7\n````", [6]),
    ("https://example.com/govlog 12", []), ("scripts/govlog 12", []), ("a?q=govlog 12", []), ("ungovlog 12", []),
    ("see https://example.com/x govlog 12", [12]),                              # the URL is another token
    ("govlog 12abc", []), ("govlog 1.5", []), ("govlog 12-13", []), ("govlog12", []), ("govlog #12", []), ("Govlog 12", []),
    ("govlog.py strike 12", []), ("govlog 1234567890", []),
    ("  ```\n  govlog 12\n  ```", []), ("      ~~~\ngovlog 12\n      ~~~\ngovlog 13", [13]),   # a fence at any indent
    ("> ```\n> govlog 12\n> ```\ngovlog 13", [13]), ("> ~~~\n> govlog 12\n", []),            # a fence in a quote
    ("para\n\n    govlog 12", []), ("para\n\n\tgovlog 12", []), ("para\n\n    one\n\n    govlog 12", []),   # an indented block
    ("para\n    govlog 12", [12]),                                                              # a continued paragraph is prose
    ("<!-- govlog 12 -->\ngovlog 13", [13]), ("<!--\ngovlog 12\n-->", []), ("<!-- never closed\ngovlog 12", []),   # a comment
], ids=lambda value: repr(value)[:30])
def test_a_text_cites_by_its_words(text, found):
    assert govrecord.cited_ids(text) == found


def test_a_citation_closes_with_the_pr(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "finding", "a finding")                    # 1
    log.add("loom", "blocker", "a blocker")                    # 2
    log.add("loom", "finding", "a struck finding")             # 3
    log.add("loom", "outcome", "an outcome")                   # 4
    log.add("loom", "ruling", "a ruling", "--by", "governor")  # 5
    log.add("oka", "finding", "another project's")             # 6
    log.ok("strike", "3", "--reason", "void", "--by", "governor")
    said = log.ok("cite", "--pr", "7", "--text", " ".join(f"govlog {i}" for i in (1, 2, 3, 4, 5, 6, 99))).stdout
    assert {e["id"]: e["resolved_by"] for e in every(log)} == {1: "#7", 2: "#7", 3: None, 4: None, 5: None, 6: None}
    for line in ("govlog 1: finding closed by #7", "govlog 2: blocker closed by #7", "govlog 3: was struck",
                 "govlog 4: is an entry of kind outcome, and a citation closes a finding or a blocker only", "govlog 5: is an entry of kind ruling",
                 "govlog 6: belongs to project oka, not loom", "govlog 99: no such entry"):
        assert f"govlog: {line}" in said


def test_the_first_citation_stands(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "finding", "a problem")
    log.ok("cite", "--pr", "7", "--text", "govlog 1")
    again = log.ok("cite", "--pr", "#9", "--text", "also govlog 1")
    assert "was already closed by #7; the first citation stands" in again.stdout
    assert state(log, "a problem")[0] == "#7"
    refused(log.run("cite", "--pr", "seven", "--text", "govlog 1"), "--pr must be a PR number")


def test_a_text_citing_nothing_opens_no_log(tmp_path):
    log = Log(tmp_path)
    assert "cites no entry" in log.ok("cite", "--pr", "7", "--text", "```\ngovlog 1\n```").stdout
    assert not log.db.exists()  # a landing that cites nothing touches nothing


def test_a_file_is_read_whole(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "finding", "in the body")
    log.add("loom", "finding", "in the message")
    (tmp_path / "body.md").write_text("Refs #214\n\n```\ngovlog 1\n```\n", encoding="utf-8")
    (tmp_path / "msg.txt").write_text("fix(#214): the second\r\n\r\nFixes govlog 2\r\n", encoding="utf-8")
    log.ok("cite", "--pr", "7", "--file", str(tmp_path / "body.md"), "--file", str(tmp_path / "msg.txt"))
    assert [e["resolved_by"] for e in log.entries()] == [None, "#7"]
    refused(log.run("cite", "--pr", "7", "--file", str(tmp_path / "gone.md")), "cannot read")
    assert "No such file" in log.run("cite", "--pr", "7", "--file", str(tmp_path / "gone.md")).stderr


def test_a_recurrence_is_logged_after_close(tmp_path):
    log = Log(tmp_path)
    twin = ("add", "--project", "loom", "--kind", "finding", "--summary", "the cache is stale", "--ref", "#9")
    log.ok(*twin)
    refused(log.run(*twin), "duplicate of entry 1")  # while it is open
    log.ok("cite", "--pr", "7", "--text", "govlog 1")
    assert "logged entry 2" in log.ok(*twin).stdout  # closed: this is a new occurrence
    refused(log.run(*twin), "duplicate of entry 2")
    log.ok("strike", "2", "--reason", "void", "--by", "governor")
    assert "logged entry 3" in log.ok(*twin).stdout  # struck: the same


def test_an_open_fence_ends_with_its_text(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "finding", "in the example")
    log.add("loom", "finding", "in the message")
    (tmp_path / "body.md").write_text("Refs #214\n\n```\nan example never closed\ngovlog 1\n", encoding="utf-8")
    (tmp_path / "msg.txt").write_text("fix(#214): the second, govlog 2\n", encoding="utf-8")
    log.ok("cite", "--pr", "7", "--file", str(tmp_path / "body.md"), "--file", str(tmp_path / "msg.txt"))
    assert [e["resolved_by"] for e in log.entries()] == [None, "#7"]


def test_a_landing_closes_what_it_cites(land, tmp_path):
    """pr-land.sh as a process: after the merge, the PR's body and its commit message are read, each alone; a log it cannot
    write leaves the landing done, with a warning; a dry run closes nothing."""
    log = Log(tmp_path / "gl")
    for summary in ("fixed by the message", "fixed by the body", "left open"):
        log.add("loom", "finding", summary)
    land.push_head(subject="feat(#7): the fix for govlog 1")
    land.set_view(body=_BODY_SIGNALS + "\nAlso govlog 2.\n```\nan example left open")  # a fence open to the end of the body
    held_back = land.run("7", "--dry-run", env={"GOVLOG_DB": str(log.db)})
    assert held_back.returncode == 0 and [e["resolved_by"] for e in log.entries()] == [None, None, None]  # nothing merged
    (tmp_path / "file").write_text("not a folder")
    broken = land.run("7", env={"GOVLOG_DB": str(tmp_path / "file" / "log.sqlite")})  # a log that cannot be written
    assert broken.returncode == 0, broken.stderr
    assert "PR #7 landed, but the entries it cites were not closed" in broken.stderr and "PR #7 landed" in broken.stdout
    assert ("pr", "merge") in land.stub.verbs()
    done = land.run("7", env={"GOVLOG_DB": str(log.db)})
    assert done.returncode == 0, done.stderr
    assert "govlog 1: finding closed by #7" in done.stdout and "govlog 2: finding closed by #7" in done.stdout
    assert [e["resolved_by"] for e in log.entries()] == ["#7", "#7", None]


# --- a goal's end: what is done goes, what is open stays ---------------------------------------------------------------


def make(log: Log, kind: str, summary: str, how: str | None, *extra: str, project: str = "loom") -> None:
    """One entry from before the stop, ended as `how`: closed, homed, answered, struck, or None for open."""
    governor = kind == "ruling" and "governor" in summary
    ident = added(log.add(project, kind, summary, *(["--by", "governor"] if governor else ["--by", "maintainer", "--quote", "their words"] if kind == "ruling" else []), *extra))
    log.sql("UPDATE entries SET created_at = ? WHERE id = ?", (_OLD, ident))
    if how == "struck":
        log.ok("strike", str(ident), "--reason", "void", "--by", "maintainer" if kind == "ruling" and not governor else "governor")
    elif how:
        log.sql("UPDATE entries SET resolved_at = ?, resolved_by = ? WHERE id = ?", (_OLD, how, ident))


_DONE = {"a closed finding", "a closed blocker", "a struck finding", "a struck blocker", "a homed ruling", "a homed governor ruling",
         "a struck ruling", "an answered escalation", "a struck escalation", "an outcome",
         "a read outcome", "a deviation", "a struck outcome", "a read urgent outcome", "a struck urgent outcome"}
_OPEN = {"an open finding", "a read open finding", "an open blocker", "a second open blocker", "a ruling in force", "a governor ruling in force",
         "an open escalation", "after the stop", "the answering ruling"}


_WAITING = {"an unread urgent outcome", "an urgent closed finding"}  # done, but the maintainer has not read or struck them
_OKA = {"another project's finding", "another project's outcome", "another project's closed finding"}  # not this goal's to delete


def history(log: Log) -> None:
    ready(log)
    maintainer_ruling = maintainer(log, "the answering ruling")
    log.sql("UPDATE entries SET created_at = ? WHERE id = ?", (_OLD, maintainer_ruling))
    for kind, summary, how in [
            ("finding", "a closed finding", "#301"), ("blocker", "a closed blocker", "#302"), ("finding", "a struck finding", "struck"),
            ("blocker", "a struck blocker", "struck"), ("ruling", "a homed ruling", "docs/a.md"),
            ("ruling", "a homed governor ruling", "#9"), ("ruling", "a struck ruling", "struck"),
            ("escalation", "an answered escalation", str(maintainer_ruling)), ("escalation", "a struck escalation", "struck"),
            ("outcome", "an outcome", None), ("deviation", "a deviation", None), ("outcome", "a struck outcome", "struck"),
            ("finding", "an open finding", None), ("blocker", "an open blocker", None), ("blocker", "a second open blocker", None),
            ("ruling", "a ruling in force", None),
            ("ruling", "a governor ruling in force", None), ("escalation", "an open escalation", None)]:
        make(log, kind, summary, how, *(["--ref", "#214"] if kind in NOTES else []), *(["--session", "gov-7"] if summary == "an outcome" else []))
    make(log, "outcome", "an unread urgent outcome", None, "--ref", "#1", "--severity", "urgent")
    make(log, "finding", "an urgent closed finding", "#303", "--ref", "#1", "--severity", "urgent")
    make(log, "outcome", "a read urgent outcome", None, "--ref", "#1", "--severity", "urgent")
    make(log, "outcome", "a struck urgent outcome", None, "--ref", "#1", "--severity", "urgent")
    log.sql("UPDATE entries SET struck_at = ?, struck_by = 'maintainer', struck_reason = 'void' WHERE summary = 'a struck urgent outcome'", (_OLD,))
    make(log, "outcome", "a read outcome", None, "--ref", "#1")
    make(log, "finding", "a read open finding", None, "--ref", "#1")
    log.sql("UPDATE entries SET reviewed_at = ?, reviewed_by = 'maintainer' WHERE summary LIKE 'a read%'", (_OLD,))
    log.sql("UPDATE entries SET reviewed_by = NULL WHERE summary = 'a read outcome'")  # read before the log kept who
    make(log, "finding", "after the stop", None, "--ref", "#1")
    log.sql("UPDATE entries SET created_at = '2999-01-01T00:00:00Z' WHERE summary = 'after the stop'")
    make(log, "finding", "another project's finding", None, "--ref", "oka#1", project="oka")
    make(log, "outcome", "another project's outcome", None, "--ref", "oka#1", project="oka")
    make(log, "finding", "another project's closed finding", "#4", "--ref", "oka#1", project="oka")


def ended(log: Log, tmp_path: Path):
    return stop(log, tmp_path), (log.db.parent / "reports" / "goal-214.md").read_text(encoding="utf-8")


def test_a_goal_end_deletes_what_is_done(tmp_path):
    log = Log(tmp_path)
    history(log)
    before = {r[0]: r[1] for r in rows(log, "SELECT id, summary FROM entries")}
    runs, worker_runs = rows(log, "SELECT * FROM runs"), rows(log, "SELECT * FROM worker_runs")
    result, report = ended(log, tmp_path)
    left = {s for s in by_summary(log) if not s.startswith("goal 214")}
    assert left == _OPEN | _OKA | _WAITING and set(before.values()) - left == _DONE
    assert [r[:2] for r in rows(log, "SELECT * FROM runs")] == [r[:2] for r in runs] and rows(log, "SELECT * FROM worker_runs") == worker_runs
    counts = "carried 11 (open findings and blockers 5, open escalation entries 1, rulings in force 3, urgent entries waiting 2)"
    assert "pruned 15 entries and 0 closed units from before " in result.stdout and counts in result.stdout
    kept, gone = report.split("## Carried in the log")[1].split("## Deleted from the log")  # carried first, then deleted
    assert kept.startswith(f": {counts[len('carried '):]}") and "> their words" in kept  # a maintainer ruling is carried with its words
    assert all(summary in kept for summary in _OPEN | _WAITING) and not any(summary in kept for summary in _DONE | _OKA)
    assert all(summary in gone for summary in _DONE) and not any(summary in gone for summary in _OPEN | _WAITING)
    group = {"finding": 0, "blocker": 0, "escalation": 1, "ruling": 2}  # once each, findings and blockers first, then the question, then the rulings
    lines = [line for line in kept.splitlines() if line.startswith("- ")]
    assert [group[line.split()[3].split("/")[0]] for line in lines[:9]] == [0, 0, 0, 0, 0, 1, 2, 2, 2]
    assert len(lines) == 11 and all(any(name in line for line in lines[9:]) for name in _WAITING)  # then the ones that only wait
    day = "2026-09-01T00:00:00Z"  # how each kind of entry is written in the saved report, whole
    for text, line in [
            (gone, rf"- \d+ {day} finding/\w+ a closed finding \(#214\); closed by #301 {day}"),
            (gone, rf"- \d+ {day} finding/\w+ a struck finding \(#214\); struck by governor \S+: void"),
            (gone, rf"- \d+ {day} outcome/\w+ an outcome \(#214\) session gov-7"),
            (gone, rf"- \d+ {day} outcome/\w+ a read outcome \(#1\); read by unknown \(before the log kept who\) {day}"),
            (gone, rf"- \d+ {day} ruling/\w+ \[governor\] a homed governor ruling; homed in #9 {day}"),
            (kept, rf"- \d+ {day} finding/\w+ a read open finding \(#1\); read by maintainer {day}"),
            (kept, rf"- \d+ \S+ ruling/\w+ \[maintainer\] a ruling in force"),
            (kept, rf"- \d+ {day} finding/urgent an urgent closed finding \(#1\); closed by #303 {day}")]:
        assert re.search(f"^{line}$", text, re.M), line


def test_a_run_with_no_outcomes_ends(tmp_path):
    log = Log(tmp_path)
    ready(log)
    result, report = ended(log, tmp_path)
    assert "pruned 0 entries and 0 closed units from before " in result.stdout and "carried 0 (" in result.stdout
    assert "## Deleted from the log: 0 entries, 0 closed units" in report and "## Carried in the log: 0 (" in report


def test_prune_keeps_what_a_goal_end_carries(tmp_path):
    log = Log(tmp_path)
    make(log, "ruling", "a ruling in force", None)
    answer = str(by_summary(log)["a ruling in force"]["id"])
    for kind, summary, how in [
            ("ruling", "a governor ruling in force", None), ("finding", "an open finding", None), ("blocker", "an open blocker", None),
            ("escalation", "an open escalation", None), ("outcome", "an outcome", None), ("deviation", "a deviation", None),
            ("finding", "a closed finding", "#9"), ("ruling", "a homed ruling", "docs/a.md"), ("escalation", "an answered escalation", answer),
            ("finding", "a struck finding", "struck")]:
        make(log, kind, summary, how, *(["--ref", "#214"] if kind in NOTES else []))
    log.sql("UPDATE entries SET reviewed_at = ?, reviewed_by = 'maintainer'", (_OLD,))  # every one of them was read
    for kind, summary, how in [("outcome", "an unread urgent outcome", None), ("finding", "an urgent closed finding", "#303")]:  # not read
        make(log, kind, summary, how, "--ref", "#214", "--severity", "urgent")
    said = log.ok("prune", "--before", "2026-10-01").stdout
    assert set(by_summary(log)) == {"a ruling in force", "a governor ruling in force", "an open finding", "an open blocker", "an open escalation",
                                    "an unread urgent outcome", "an urgent closed finding"}
    assert "pruned 6 reviewed entries" in said and "every ruling in force and open finding, blocker or escalation entry" in said


# --- a goal's end closes what a hand-merged PR cites, and cleans up after the goal --------------------------------------


def merged_pr(number: int, body: str, *commits: tuple) -> dict:
    return {"number": number, "title": f"feat(#214): change {number}", "state": "MERGED", "labels": [], "body": body,
            "commits": [{"messageHeadline": head, "messageBody": rest} for head, rest in commits]}


def aged(log: Log) -> None:
    """Every entry and unit so far is from before the stop, so the goal end's prune deletes it once it is done."""
    log.sql("UPDATE entries SET created_at = ?", (_OLD,))
    log.sql("UPDATE units SET updated_at = ?", (_OLD,))


def test_a_goal_end_closes_a_held_merge(tmp_path):
    """The maintainer merges a held PR by hand, so no landing closed what it cites: the goal end reads the goal's merged PRs,
    their bodies and their commits' messages, and the first citation stands. (The report lists what the prune deleted.)"""
    log = Log(tmp_path)
    for summary in ("fixed by the hold", "fixed by its commit", "fixed by a landing", "left open", "cited by another goal", "cited as code"):
        log.add("loom", "finding", summary)
    ready(log)
    log.ok("cite", "--pr", "7", "--text", "govlog 3")  # the landing closed this one
    held = merged_pr(301, "Refs #214\n\nFixes govlog 1 and govlog 3.\n\n```\ngovlog 6\n```\n", ("feat(#214): a", "Unit: gates/214-a\n\nFixes govlog 2."))
    aged(log)
    result = stop(log, tmp_path, prs=[held, merged_pr(302, "Refs #999\n\nFixes govlog 5.\n")])
    assert "govlog 1: finding closed by #301" in result.stdout and "govlog 2: finding closed by #301" in result.stdout
    assert "govlog 3" not in result.stdout, "the landing's close is not news"
    assert {e["summary"]: e["resolved_by"] for e in log.entries() if e["kind"] == "finding"} == {s_: None for s_ in ("left open", "cited by another goal", "cited as code")}
    report = (log.db.parent / "reports" / "goal-214.md").read_text(encoding="utf-8")
    assert re.search(r"fixed by the hold .*; closed by #301 ", report) and re.search(r"fixed by its commit .*; closed by #301 ", report)
    assert re.search(r"fixed by a landing .*; closed by #7 ", report), "the first citation stands"


_GH_FAILS = {"an error": 'echo "no answer for $*" >&2; exit 1', "a revoked credential": 'echo "HTTP 401: Bad credentials" >&2; exit 4',
             "malformed JSON": "echo '[{\"number\": 1'", "not a list": "echo '{\"message\": \"Bad credentials\"}'"}


@pytest.mark.parametrize("how", _GH_FAILS)
def test_a_goal_end_gh_down_leaves_open(tmp_path, how):
    """gh down (or its answer unreadable): what the merged PRs cite stays open and a notice-level finding says so; the stop stands."""
    log = Log(tmp_path)
    log.add("loom", "finding", "cited by a hold")
    ready(log)
    stub = tmp_path / "gh-stub"
    stub.write_text(f'#!/bin/sh\ncase "$1 $2" in\n"issue view") echo \'{{"state": "CLOSED", "body": ""}}\';;\n*) {_GH_FAILS[how]};;\nesac\n')
    stub.chmod(0o755)
    done = log.run("run", "stop", "--goal", "214", "--reason", "done", "--repo", str(tmp_path), env={"GH": str(stub), **_calibrate(tmp_path)})
    assert done.returncode == 0, done.stderr
    assert "the merged PRs were not read for citations, so what they cite stays open" in done.stdout
    assert [e["resolved_by"] for e in log.entries() if e["summary"] == "cited by a hold"] == [None]
    (finding,) = [e for e in log.entries() if e["kind"] == "finding" and "not read for citations" in e["summary"]]
    assert (finding["severity"], finding["ref"]) == ("notice", "#214") and rows(log, "SELECT state FROM runs") == [("consolidating",)]


def node_limited_gh(tmp_path: Path, listed: list, view: str) -> dict:
    """A gh that holds GitHub's node limit: a `pr list` that asks for commits costs --limit x 100 commits x 50 authors, and past 500,000
    it fails with the refusal the goal end met (govlog 570: 200 PRs came to 1,000,000). The goal's issue is closed; `view` is the shell
    that answers a `pr view`."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "pr-list.json").write_text(json.dumps(listed))
    stub = tmp_path / "gh"
    stub.write_text(
        '#!/bin/sh\necho "$*" >> "${0%/*}/gh-calls"\ncase "$1 $2" in\n'
        '"issue view") echo \'{"state": "CLOSED", "body": ""}\'; exit 0;;\n'
        '"pr list")\n  case "$*" in *commits*)\n    nodes=$(( $(echo "$*" | sed -n \'s/.*--limit \\([0-9]*\\).*/\\1/p\') * 100 * 50 ))\n'
        '    if [ "$nodes" -gt 500000 ]; then\n      echo "GraphQL: By the time this query traverses to the authors connection, it is requesting up to $nodes possible nodes'
        ' which exceeds the maximum limit of 500,000." >&2; exit 1\n    fi;;\n  esac\n  exec cat "${0%/*}/pr-list.json";;\n'
        f'"pr view") {view}; exit $?;;\nesac\necho "no answer for $*" >&2\nexit 1\n')
    stub.chmod(0o755)
    return {"GH": str(stub), **_calibrate(tmp_path)}


_NOT_THE_GOALS = [{"number": n, "body": f"Refs #{900 + n}\n\nFixes govlog 5."} for n in range(1, 150)]
_THE_GOALS = {"number": 301, "body": "Refs #214\n\nFixes govlog 1.\n"}
_ITS_COMMIT = '{"commits": [{"messageHeadline": "feat(#214): a", "messageBody": "Fixes govlog 2."}]}'


def test_the_stub_holds_the_node_limit(tmp_path):
    """The fake is honest: the query the goal end used to send (200 PRs with their commits) fails as govlog 570 recorded."""
    env = node_limited_gh(tmp_path, [], "true")
    old = subprocess.run([env["GH"], "pr", "list", "--state", "merged", "--limit", "200", "--json", "number,body,commits"], capture_output=True, text=True)
    assert old.returncode == 1 and "traverses to the authors connection, it is requesting up to 1000000 possible nodes" in old.stderr
    assert subprocess.run([env["GH"], "pr", "list", "--limit", "500", "--json", "number,body"], capture_output=True, text=True).returncode == 0


def test_goal_end_stays_in_the_node_limit(tmp_path):
    """149 PRs of other goals and one of this goal's: the goal end lists bodies only and asks the goal's own PR for its commits, so a
    citation in the PR's body and in its commit message both close."""
    log = Log(tmp_path)
    for summary in ("fixed by the hold", "fixed by its commit", "cited by another goal"):
        log.add("loom", "finding", summary)
    ready(log)
    aged(log)
    env = node_limited_gh(tmp_path, [*_NOT_THE_GOALS, _THE_GOALS], f"echo '{_ITS_COMMIT}'")
    done = log.ok("run", "stop", "--goal", "214", "--reason", "done", "--repo", str(tmp_path), env=env)
    assert "govlog 1: finding closed by #301" in done.stdout and "govlog 2: finding closed by #301" in done.stdout, done.stdout
    assert "not read for citations" not in done.stdout
    calls = (tmp_path / "gh-calls").read_text().splitlines()
    assert [c for c in calls if c.startswith("pr view")] == ["pr view 301 --json commits"], "only the goal's own PR is read for commits"
    assert not [c for c in calls if c.startswith("pr list") and "commits" in c]


_VIEW_FAILS = {"an error": 'echo "no answer for $*" >&2; exit 1', "a revoked credential": 'echo "HTTP 401: Bad credentials" >&2; exit 4',
               "malformed JSON": "echo '{\"commits\": [{\"messageHeadline\": '", "not an object": "echo '[]'",
               "no commit list": "echo '{\"commits\": \"none\"}'", "non-UTF-8 output": "printf '{\"commits\": \"\\377\"}'"}


@pytest.mark.parametrize("how", _VIEW_FAILS)
def test_unread_commits_leave_citations_open(tmp_path, how):
    """The goal's PR is listed but its commits cannot be read: nothing it cites closes, a notice-level finding says so, the stop stands."""
    log = Log(tmp_path)
    log.add("loom", "finding", "fixed by the hold")
    ready(log)
    done = log.run("run", "stop", "--goal", "214", "--reason", "done", "--repo", str(tmp_path),
                   env=node_limited_gh(tmp_path, [_THE_GOALS], _VIEW_FAILS[how]))
    assert done.returncode == 0, done.stderr
    assert "the merged PRs were not read for citations, so what they cite stays open" in done.stdout
    assert [e["resolved_by"] for e in log.entries() if e["summary"] == "fixed by the hold"] == [None]
    assert rows(log, "SELECT state FROM runs") == [("consolidating",)]


@pytest.mark.parametrize("listed", [json.loads(p) for p in WRONG_LISTS], ids=repr)
def test_a_wrong_list_leaves_citations_open(tmp_path, listed):
    """A PR list that is no list of PRs reads as gh not answering: the goal end closes nothing and the stop stands."""
    log = Log(tmp_path)
    log.add("loom", "finding", "fixed by the hold")
    ready(log)
    done = log.run("run", "stop", "--goal", "214", "--reason", "done", "--repo", str(tmp_path), env=node_limited_gh(tmp_path, listed, "true"))
    assert done.returncode == 0, done.stderr
    assert "the merged PRs were not read for citations, so what they cite stays open" in done.stdout
    assert [e["resolved_by"] for e in log.entries() if e["summary"] == "fixed by the hold"] == [None]


@pytest.mark.parametrize("listed", [json.loads(p) for p in WRONG_LISTS], ids=repr)
def test_the_brief_counts_no_wrong_pr_list(tmp_path, listed):
    """The sitting brief's count of a run's PRs indexes into each one: a list that is no list of PRs is `not counted`, never a crash."""
    log = Log(tmp_path)
    ready(log)
    brief = log.ok("review", "--for", "maintainer", env=node_limited_gh(tmp_path, listed, "true")).stdout
    assert "Its pull requests: not counted (gh gave an answer of the wrong shape)" in brief


def unit_row(log: Log, name: str, path: Path, branch: str, goal: str = "214") -> None:
    """A unit of `goal` whose worktree is `path`, closed (dropped): nothing holds the tree any more."""
    log.ok("unit", "set", name, "--master-issue", "214", "--worktree", str(path), "--branch", branch, "--model", "m")
    log.sql("UPDATE units SET master_issue = ? WHERE unit = ?", (goal, name))
    log.ok("unit", "drop", name)


def cleaned_goal(repo: Path, log: Log) -> dict:
    """Goal 214 ended: a finished unit, a dirty one, its local goal branch; goal 215's finished unit beside them."""
    ready(log)
    own, dirty, other = tree(repo, "a", "gates/214-a"), tree(repo, "dirty", "gates/214-dirty"), tree(repo, "b", "gates/215-b")
    commit(own, "a")
    commit(other, "b")
    put_on(repo, "goal/214-x", "gates/214-a")
    put_on(repo, "goal/215-y", "gates/215-b")
    git(repo, "branch", "goal/214-x", "origin/goal/214-x")  # the door's own copy
    git(repo, "branch", "goal/215-y", "origin/goal/215-y")
    (dirty / "stray.txt").write_text("x\n")
    for name, path, branch, goal in (("A", own, "gates/214-a", "214"), ("D", dirty, "gates/214-dirty", "214"), ("B", other, "gates/215-b", "215")):
        unit_row(log, name, path, branch, goal)
    return {"own": own, "dirty": dirty, "other": other}


def cleanup_of(log: Log) -> str:
    """The saved report's last section."""
    text = (log.db.parent / "reports" / "goal-214.md").read_text(encoding="utf-8")
    assert text.rstrip().split("\n## ")[-1].startswith("Cleanup\n"), "the Cleanup section ends the report"
    return text.rstrip().split("\n## ")[-1]


def test_a_goal_end_cleans_up_after_it(repo, tmp_path):
    """`run stop --reason done` removes goal 214's finished unit and its local goal branch, leaves goal 215's and a dirty tree,
    writes nothing of it to the log, and ends its report with what it removed, what it kept and the one step for the maintainer."""
    log = Log(tmp_path)
    trees = cleaned_goal(repo, log)
    aged(log)
    result = stop(log, tmp_path, prs=[], repo=repo)
    assert "govlog: cleanup: removed worktree a and branch gates/214-a" in result.stdout and "govlog: cleanup: removed branch goal/214-x" in result.stdout
    assert not trees["own"].exists() and trees["dirty"].is_dir() and trees["other"].is_dir()
    assert branches(repo) == {"main", "gates/214-dirty", "gates/215-b", "goal/215-y"}, "goal 215's own are none of this goal's"
    assert git(repo, "ls-remote", "--heads", "origin", "goal/214-x").strip(), "origin's goal branch stays"
    assert not [e for e in log.entries() if "worktree" in e["summary"] or "branch" in e["summary"]], "the cleanup logs nothing"
    pruned = re.search(r"pruned (\d+) entries and (\d+) closed units", result.stdout)
    last = cleanup_of(log)
    assert "- Removed (2): worktree a and branch gates/214-a; branch goal/214-x\n" in last
    assert f"- Kept, not deleted (1): worktree dirty {worktrees.DIRTY}\n" in last
    assert f"- Log: pruned {pruned[1]} entries (closed or struck) and {pruned[2]} closed units.\n" in last and pruned[2] == "2"
    step = last.split("- Waits on you: one step:\n\n")[1]
    assert "decide on the dirty or unpublished work kept above; the cleanup never deletes it." in step
    assert "delete this goal's session s1: the session that started it deletes it, through the app's approval card." in step
    assert "```" not in step, "nothing was refused, so there is no command"


def test_a_session_is_named_only_when_known():
    assert "delete this goal's session s1: the session that started it deletes it" in govrun.cleanup_section([], 0, 0, ["s1"])
    for none in ([""], [None], []):
        said = govrun.cleanup_section([], 0, 0, none)
        assert "session" not in said and said.endswith("- Waits on you: nothing.\n")


def test_a_goal_end_tells_what_was_refused(repo, tmp_path, monkeypatch):
    """The sandbox refuses a delete under .git or .claude/worktrees: the work stays, the report keeps it, and one ready command
    removes exactly that (never forced, and naming no dirty work)."""
    log = Log(tmp_path)
    trees = cleaned_goal(repo, log)
    aged(log)
    refusing = tmp_path / "bin"
    refusing.mkdir()
    (refusing / "git").write_text(f'#!/bin/sh\ncase "$*" in *"worktree remove"*"/worktrees/a") echo "fatal: failed to delete: Operation not permitted" >&2; exit 128;; esac\n'
                                  f'exec {shutil.which("git")} "$@"\n')
    (refusing / "git").chmod(0o755)
    with monkeypatch.context() as sandboxed:
        sandboxed.setenv("PATH", f"{refusing}:{os.environ['PATH']}")
        result = stop(log, tmp_path, prs=[], repo=repo)
    assert result.returncode == 0 and trees["own"].is_dir()
    last = cleanup_of(log)
    assert "- Removed (1): branch goal/214-x\n" in last
    assert f"- Kept, not deleted (2): worktree dirty {worktrees.DIRTY}; worktree a could not be removed: fatal: failed to delete: Operation not permitted\n" in last
    command = re.search(r"```\n(.*)\n```", last)[1]
    assert command == f"git -C {repo} worktree remove {trees['own']} && git -C {repo} branch -D gates/214-a"
    assert "--force" not in command and "dirty" not in command
    assert subprocess.run(command, shell=True, capture_output=True).returncode == 0
    assert not trees["own"].exists() and "gates/214-a" not in branches(repo) and trees["dirty"].is_dir()


def test_a_goal_end_without_origin(repo, tmp_path):
    log = Log(tmp_path)
    trees = cleaned_goal(repo, log)
    shutil.rmtree(tmp_path / "origin.git")
    result = stop(log, tmp_path, prs=[], repo=repo)
    assert result.returncode == 0 and "govlog: cleanup: note: origin gave no answer (" in result.stdout and trees["own"].is_dir()
    last = cleanup_of(log)
    assert "- Removed (0): none\n" in last and "- note: origin gave no answer (" in last


@pytest.mark.parametrize(("code", "seconds", "note"), [
    ("import sys; sys.exit('boom')", 60, "failed (1: boom)"), ("import time; time.sleep(5)", 0.05, "did not finish (TimeoutExpired)")],
    ids=["a crash", "a hang"])
def test_a_cleanup_that_cannot_run_is_a_note(tmp_path, monkeypatch, code, seconds, note):
    """Whatever the sweep process does, the stop stands and the report says the cleanup did not run."""
    log = Log(tmp_path)
    ready(log)
    monkeypatch.setattr(govrun, "_python311", lambda: [sys.executable, "-c", code, "--"])
    monkeypatch.setattr(govrun, "CLEANUP_SECONDS", seconds)
    result = stop(log, tmp_path)
    assert result.returncode == 0 and f"govlog: cleanup: note: the worktree cleanup {note}" in result.stdout
    assert f"- note: the worktree cleanup {note}\n" in cleanup_of(log)


# --- the sitting brief --------------------------------------------------------------------------------------------------

_PRS = [{"number": 301, "title": "feat(#214): a", "state": "MERGED", "labels": [], "body": "Refs #214\n", "createdAt": "2999-01-02T00:00:00Z"},
        {"number": 302, "title": "feat(#214): b", "state": "OPEN", "labels": [{"name": "needs-maintainer"}], "body": "Refs #214\n",
         "createdAt": "2999-01-02T00:00:00Z"},
        {"number": 303, "title": "feat(#214): older", "state": "MERGED", "labels": [], "body": "Refs #214\n", "createdAt": "2000-01-01T00:00:00Z"},
        {"number": 304, "title": "feat(#214): c", "state": "MERGED", "labels": [{"name": "review-later"}], "body": "Refs #214\n",  # a retired label
         "createdAt": "2999-01-02T00:00:00Z"},
        {"number": 305, "title": "feat(#214): d", "state": "OPEN", "labels": [], "body": "Refs #214\n", "createdAt": "2999-01-02T00:00:00Z"},
        {"number": 306, "title": "feat(#214): e", "state": "CLOSED", "labels": [], "body": "Refs #214\n", "createdAt": "2999-01-02T00:00:00Z"},
        {"number": 307, "title": "feat(#214): f", "state": "CLOSED", "labels": [], "body": "Refs #214\n", "createdAt": "2999-01-02T00:00:00Z"}]


def test_the_brief_has_four_sections(tmp_path, monkeypatch):
    log = Log(tmp_path)
    gh_says(monkeypatch, **{"pr-list": _PRS})
    root = checkout(tmp_path, **{"t.md": "do it that way"})
    log.add("loom", "ruling", "the governor chose", "--by", "governor")                          # 1
    maintainer(log, "keep the lock beside the log", 'Keep it "beside"\nthe log.')               # 2
    homed = maintainer(log, "use the table", "do it that way")                                  # 3
    assert home(log, homed, "t.md", root).returncode == 0
    log.add("loom", "escalation", "pick a door", "--severity", "urgent", "--ref", "oka#29")    # 4
    log.add("loom", "escalation", "a quiet question")                                           # 5
    log.add("loom", "finding", "the cache is stale", "--ref", "#240")                           # 6
    log.add("loom", "blocker", "gh is down", "--ref", "unit GR")                                # 7
    log.add("loom", "finding", "fixed already", "--ref", "#241")                                # 8
    log.ok("cite", "--pr", "5", "--text", "govlog 8")
    unit(log, "U1")
    log.ok("unit", "set", "U1", "--status", "waiting-maintainer", "--blocked-on", "a decision on the cap")
    log.ok("run", "start", "--goal", "214", "--session", "s1")
    log.sql("UPDATE runs SET started_at = '2026-10-01T00:00:00Z'")
    text = log.ok("review", "--for", "maintainer", "--project", "loom").stdout
    needs, force, problems, since = [part.split("\n", 1)[1] for part in text.split("\n## ")[1:]]
    assert text.startswith("# Sitting brief: the governor log at ") and "## Needs you (3)" in text
    assert "- loom urgent escalation 4 (" in needs and ", oka#29): pick a door Status: open." in needs and text.count("pick a door") == 1
    assert "- loom open escalation 5 (" in needs and "- unit U1 (issue 214) is waiting for you: a decision on the cap" in needs
    assert 'Your words: "Keep it "beside" the log."' in force and "- loom ruling 2 (" in force
    assert "use the table" not in text and "the governor chose" not in text  # homed, and not theirs
    assert "## Your rulings in force (1)" in text and "## Open problems (2)" in text
    assert "- loom finding 6 (" in problems and "- loom blocker 7 (" in problems and "fixed already" not in text
    assert "0 outcomes, 2 findings, 0 deviations, 1 blocker, 3 rulings, 2 escalations" in since
    assert since.strip().endswith("Its pull requests: 2 landed, 1 held for you, 1 still open, 2 closed without landing.") and "older" not in since
    assert text.splitlines()[0].endswith("Z (loom)") and re.search(r"urgent escalation 4 \(\d{4}-\d\d-\d\d, oka#29\)", needs)
    assert all(not e["reviewed_at"] for e in log.entries())  # it marks nothing


def test_one_meaning_of_waiting(tmp_path, monkeypatch):
    """An urgent entry waits until the maintainer reads or strikes it, whatever its resolution: the session start and the
    sitting read govloop.waiting, as the resume gate does."""
    log = Log(tmp_path)
    gh_says(monkeypatch)
    log.add("loom", "finding", "read already", "--severity", "urgent")                       # 1
    log.ok("review", "--mark", "--by", "maintainer")                                         # they read what is there
    log.add("loom", "outcome", "struck by them", "--severity", "urgent")                     # 2
    log.ok("strike", "2", "--reason", "void", "--by", "maintainer")
    log.add("loom", "escalation", "pick a door", "--severity", "urgent")                     # 3: open
    log.add("loom", "finding", "stale cache", "--severity", "urgent")                        # 4: closed by a PR
    log.add("loom", "escalation", "which cap", "--severity", "urgent")                       # 5: answered
    ruling = maintainer(log, "the cap is three hundred")                                     # 6
    log.ok("cite", "--pr", "7", "--text", "govlog 4")
    log.ok("answer", "5", "--by", str(ruling))
    with _GOVLOG.transaction(log.db) as conn:
        assert [r["id"] for r in govloop.waiting(conn)] == [3, 4, 5] and govloop.waiting(conn, "oka") == []
    hook, brief = agent_hooks._read_log(log.db), log.ok("review", "--for", "maintainer").stdout
    for line in ("3 urgent escalation [open]: pick a door", "4 urgent finding [closed by #7]: stale cache",
                 "5 urgent escalation [answered by ruling 6]: which cap"):
        assert line in hook
    for line in ("urgent escalation 3 (", "pick a door Status: open.", "urgent finding 4 (", "stale cache Status: closed by #7.",
                 "urgent escalation 5 (", "which cap Status: answered by ruling 6."):
        assert line in brief
    assert "## Needs you (3)" in brief and "open escalation" not in brief  # an answered one is never open
    needs = brief.split("## Needs you")[1].split("## Your rulings")[0]
    assert "read already" not in hook + needs and "struck by them" not in hook + brief  # (the read finding is still an open problem)


def test_urgent_entries_are_never_cut(tmp_path):
    log = Log(tmp_path)
    log.ok("list")  # the file and its schema
    with closing(sqlite3.connect(log.db)) as conn, conn:
        columns = "(created_at, project, kind, severity, summary, ref) VALUES (?, 'loom', ?, ?, ?, '#1')"
        conn.executemany(f"INSERT INTO entries {columns}", [(f"2026-10-01T00:00:{i:02}Z", "finding", "urgent", f"alarm {i}")
                                                           for i in range(govrecord.SHOWN + 5)])
        conn.executemany(f"INSERT INTO entries {columns}", [(f"2026-10-02T00:00:{i:02}Z", "escalation", "notice", f"quiet {i}") for i in range(4)])
    text = log.ok("review", "--for", "maintainer").stdout
    assert all(f"alarm {i} " in text for i in range(govrecord.SHOWN + 5))  # none of them is cut
    assert f"## Needs you ({govrecord.SHOWN + 9})" in text and "quiet 0" not in text and "(and 4 more; " in text  # the rest is


def test_a_citation_never_clears_the_stop(tmp_path, prompt_repo):
    log = Log(tmp_path)
    log.ok("run", "start", "--goal", "214", "--session", "s")
    _pause(log, prompt_repo)
    log.add("loom", "finding", "a critical finding", "--severity", "urgent")  # entry 1 is the pause's own line
    log.ok("cite", "--pr", "7", "--text", "govlog 2")
    resume = ("run", "resume", "--repo", str(prompt_repo), "--session", "s2")
    refused(log.run(*resume), "1 urgent entry wait")  # closed, and still unread by the maintainer
    log.ok("review", "--mark", "--by", "maintainer")
    assert "automatic resume 1" in log.ok(*resume).stdout


def test_the_brief_counts_the_live_run(tmp_path, monkeypatch):
    log = Log(tmp_path)
    gh_says(monkeypatch, **{"pr-list": []})
    log.ok("run", "start", "--goal", "100", "--session", "s")
    log.ok("run", "start", "--goal", "214", "--session", "s")
    log.sql("UPDATE runs SET state = 'stopped', started_at = '2026-09-01T00:00:00Z' WHERE goal = '100'")
    log.sql("UPDATE runs SET started_at = '2026-10-01T00:00:00Z' WHERE goal = '214'")

    def counted() -> str:
        return " ".join(re.findall(r"The run for goal (\d+)", log.ok("review", "--for", "maintainer").stdout))
    assert counted() == "214"  # the one that is live
    log.sql("UPDATE runs SET state = 'stopped' WHERE goal = '214'")
    assert counted() == "214"  # none live: the latest
    log.sql("UPDATE runs SET state = 'consolidating' WHERE goal = '100'")
    assert counted() == "100"  # a run that is winding down is live


def test_the_brief_is_bounded(tmp_path, monkeypatch):
    log = Log(tmp_path)
    gh_says(monkeypatch)
    assert govrecord.SHOWN == agent_hooks._LOG_SHOWN  # bounded like the session start
    log.ok("list")  # the file and its schema
    with closing(sqlite3.connect(log.db)) as conn, conn:
        conn.executemany("INSERT INTO entries (created_at, project, kind, severity, summary, attributed_to, quote)"
                         " VALUES (?, 'loom', 'ruling', 'info', ?, 'maintainer', 'their words')",
                         [(f"2026-10-01T00:00:{i:02}Z", f"ruling number {i}") for i in range(govrecord.SHOWN + 15)])
    text = log.ok("review", "--for", "maintainer").stdout
    assert f"## Your rulings in force ({govrecord.SHOWN + 15})" in text
    assert text.count("\n- loom ruling ") == govrecord.SHOWN and "(and 15 more; the oldest are shown" in text
    assert "ruling number 0" in text and f"ruling number {govrecord.SHOWN}" not in text  # oldest first
    assert "No run has started" in text


def test_the_brief_says_when_gh_is_down(tmp_path, monkeypatch):
    log = Log(tmp_path)
    ready(log)
    gh_says(monkeypatch)
    assert "Its pull requests: not counted (no answer for pr-list)" in log.ok("review", "--for", "maintainer").stdout

    def down(args, cwd):
        raise govloop.Unavailable("e" * 300)
    monkeypatch.setattr(govloop, "gh_json", down)
    assert "not counted (" + "e" * 117 + "...)" in log.ok("review", "--for", "maintainer").stdout  # what gh said, cut
    quiet = Log(tmp_path / "quiet").ok("review", "--for", "maintainer").stdout
    assert "Nothing waits for you." in quiet and "No ruling of yours is in force." in quiet and "No finding or blocker is open." in quiet


@pytest.mark.parametrize("flag", ["--mark", "--all"])
def test_the_brief_takes_no_stamp_flags(tmp_path, flag):
    log = Log(tmp_path)
    refused(log.run("review", "--for", "maintainer", flag), "marks nothing")


def test_the_brief_cuts_hostile_text(tmp_path, monkeypatch):
    log = Log(tmp_path)
    gh_says(monkeypatch)
    maintainer(log, "line one\x1b[31m red", "an \u202eevil\u200b\tquote")
    log.add("pro\u202eject\x1b[31m", "ruling", "from another project", "--by", "maintainer", "--quote", "their own words")
    text = log.ok("review", "--for", "maintainer").stdout
    assert "\x1b" not in text and "\u202e" not in text and "\u200b" not in text and "an evil quote" in text
    assert "- project [31m ruling 2 (" in text  # the project is cut like the rest
    log.add("p" * 50, "ruling", "from a wide project", "--by", "maintainer", "--quote", "their own words")
    log.add("loom", "finding", "a long ref", "--ref", "r" * 100)
    text = log.ok("review", "--for", "maintainer").stdout
    assert "- " + "p" * 37 + "... ruling" in text and re.search(r"finding \d+ \(\d{4}-\d\d-\d\d, " + "r" * 77 + r"\.\.\.\)", text)


# --- the session start --------------------------------------------------------------------------------------------------


def test_the_hook_says_where_entries_stand(tmp_path):
    log = Log(tmp_path)
    log.add("loom", "finding", "still open", "--severity", "notice")
    log.add("loom", "finding", "closed by a PR", "--severity", "notice")
    log.add("loom", "escalation", "answered", "--severity", "notice")
    log.add("loom", "ruling", "homed", "--by", "governor", "--severity", "notice")
    log.add("loom", "ruling", "in force", "--by", "governor", "--severity", "notice")
    log.add("loom", "outcome", "noted", "--severity", "notice")
    log.add("loom", "finding", "a long ref", "--severity", "notice", "--ref", "r" * 70)
    ruling = maintainer(log, "theirs")
    log.ok("cite", "--pr", "7", "--text", "govlog 2")
    log.ok("answer", "3", "--by", str(ruling))
    log.ok("home", "4", "--to", "docs/h.md")
    text = agent_hooks._read_log(log.db)
    lines = text.splitlines()
    assert "  1 notice finding [open]: still open (#1)" in lines and "  5 notice ruling [in force]: in force" in lines  # no ref, no brackets
    assert "  6 notice outcome: noted (#1)" in lines  # an outcome has no standing to state
    assert f"  7 notice finding [open]: a long ref ({'r' * 57}...)" in lines  # a ref is cut at 60
    for gone in ("closed by a PR", "answered", "homed"):
        assert gone not in text
    long = "z" * 400
    log.add("loom", "escalation", long, "--severity", "urgent")
    assert long in agent_hooks._read_log(log.db)  # a record entry's whole text


# --- the schema moves forward with every row ---------------------------------------------------------------------------------

_COLUMNS = ("id, created_at, project, session, kind, severity, summary, ref, reviewed_at, reviewed_by, attributed_to, quote,"
            " struck_at, struck_by, struck_reason")


def live_shaped_rows() -> list:
    """The shape of the live log at version 4: 102 rulings (88 of the maintainer's in loom, 6 with their words, 12 in oka,
    2 of the governor's), summaries up to 280 characters, notes with a ref, a strike, read marks, gaps in the ids."""
    out = []

    def row(kind, severity, summary, ref, project="loom", whose=None, quote=None, struck=False, read=False):
        ident = (out[-1][0] if out else 0) + 1 + (len(out) % 3 == 0)
        out.append((ident, f"2026-10-0{4 + ident % 5}T0{ident % 10}:00:00Z", project, "s1", kind, severity, summary, ref,
                    "2026-10-06T09:00:00Z" if read else None, "maintainer" if read else None, whose, quote,
                    "2026-10-07T09:00:00Z" if struck else None, ("maintainer" if whose == "maintainer" else "governor") if struck else None,
                    "void" if struck else None))
    for i in range(88):
        row("ruling", "info", f"Maintainer: ruling {i} " + "w" * (i * 3), "#214" if i % 4 else None, whose="maintainer",
            quote=f"their words {i}" if i < 6 else None, struck=i == 40, read=i % 7 == 0)
    for i in range(12):
        row("ruling", "info", f"Oka ruling {i}", f"oka#{i}", project="oka", whose="maintainer")
    row("ruling", "info", "Governor: a mechanism", None, whose="governor")
    row("ruling", "info", "Governor: another", "#9", project="oka", whose="governor")
    for i, kind in enumerate(["outcome"] * 25 + ["blocker"] * 3 + ["escalation"] * 6 + ["finding"] * 2 + ["deviation"]):
        row(kind, "urgent" if i == 29 else "notice", f"{kind} {i}", f"#{i}", project="oka" if i % 3 else "loom")
    return out


def v5_log(tmp_path: Path, rows_: list) -> Log:
    log = Log(tmp_path)
    log.db.parent.mkdir(parents=True)
    with closing(sqlite3.connect(log.db)) as conn, conn:
        conn.execute(_GOVLOG._ENTRIES)  # this schema's entries table is version 5's
        _GOVLOG._entry_extras(conn)
        conn.execute(_V5_UNITS_DDL)
        for ddl in govloop.SCHEMA:
            conn.execute(ddl)
        conn.executemany(f"INSERT INTO entries ({_COLUMNS}) VALUES ({', '.join('?' * 15)})", rows_)
        conn.execute("UPDATE sqlite_sequence SET seq = ? WHERE name = 'entries'", (rows_[-1][0] + 5,))
        conn.execute("INSERT INTO runs (goal, session, state, started_at, updated_at) VALUES ('214', 's1', 'active', ?, ?)",
                     (_OLD, _OLD))
        conn.execute("INSERT INTO worker_runs (unit, master_issue, ended_at, outcome, minutes, lines)"
                     " VALUES ('U1', '214', ?, 'landed', 30, 2)", (_OLD,))
        conn.execute("PRAGMA user_version = 5")
    return log


def test_version_five_moves_to_six(tmp_path):
    shaped = live_shaped_rows()
    assert sum(r[4] == "ruling" for r in shaped) == 102 and max(len(r[6]) for r in shaped) > 250
    log = v5_log(tmp_path, shaped)
    before = log.db.read_bytes()
    notice = log.ok("list").stderr
    assert "from schema 5 to 6" in notice and "\n" not in notice.strip()
    backup = log.db.with_name(log.db.name + ".v5.bak")
    assert backup.read_bytes() == before and str(backup) in notice  # the file as it was, kept
    with closing(sqlite3.connect(log.db)) as new, closing(sqlite3.connect(backup)) as old:
        assert new.execute("PRAGMA user_version").fetchone() == (6,) and new.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert new.execute(f"SELECT {_COLUMNS} FROM entries ORDER BY id").fetchall() == shaped  # every row, every value
        assert new.execute("SELECT count(*) FROM entries WHERE resolved_at IS NOT NULL OR resolved_by IS NOT NULL").fetchone() == (0,)
        for table in ("entries", "units", "runs", "worker_runs"):
            assert new.execute(f"SELECT * FROM {table}").fetchall() == old.execute(f"SELECT * FROM {table}").fetchall()
        names = {r[0] for r in new.execute("SELECT name FROM sqlite_master WHERE type IN ('index', 'trigger') AND tbl_name = 'entries'")}
        assert names == {"entries_key", "struck_stays_struck", "urgent_cleared_by_maintainer", "resolved_stays_resolved",
                         "answered_by_a_maintainer_ruling"}
    assert "logged entry %d " % (shaped[-1][0] + 6) in log.add("loom", "finding", "after the move").stdout  # no id is reused
    assert log.ok("list").stderr == ""  # once


def test_a_migrated_ruling_is_homed(tmp_path):
    shaped = live_shaped_rows()
    log = v5_log(tmp_path, shaped)
    old = next(r[0] for r in shaped if r[4] == "ruling" and r[2] == "loom" and r[10] == "maintainer" and r[11] is None and not r[12])
    refused(home(log, old, "docs/old.md"), "holds no words")  # logged before quotes were kept
    quoted = next(r[0] for r in shaped if r[11] == "their words 0")
    root = checkout(tmp_path, **{"w.md": "they said: their words 0 and more"})
    assert home(log, quoted, "w.md", root).returncode == 0
    assert state_of(log, quoted) == ("w.md", "their words 0")
    assert home(log, old, "w.md", root, "--by", "maintainer", "--quote", "their words 0").returncode == 0  # the maintainer gives theirs
    governor = next(r[0] for r in shaped if r[10] == "governor" and r[2] == "loom")
    assert home(log, governor, "docs/gov.md").returncode == 0 and state_of(log, governor)[0] == "docs/gov.md"


def state_of(log: Log, ident: int) -> tuple:
    entry = next(e for e in log.entries() if e["id"] == ident)
    return entry["resolved_by"], entry["quote"]


# --- the text says it --------------------------------------------------------------------------------------------------


_LOOP = (_ROOT / "docs" / "protocols" / "goal-loop.md").read_text(encoding="utf-8")
_ROUTINE = (_ROOT / "docs" / "protocols" / "module-routine.md").read_text(encoding="utf-8")


def section(text: str, heading: str) -> str:
    inside, out = False, []
    for line in text.splitlines():
        if line.startswith("## "):
            inside = line.strip() == f"## {heading}"
        elif inside:
            out.append(line)
    return " ".join(" ".join(out).split())


def test_the_loop_text_says_the_cycle():
    said = section(_LOOP, "The record and the notes")
    for needle in ("The record is what the maintainer decided or must decide (a `ruling`, an `escalation`)",
                   "the notes are the governor's working log (an `outcome`, `finding`, `deviation`, `blocker`)",
                   f"up to {govloop.MAX_RECORD} characters in the record and {govloop.MAX_NOTE} in a note", "a note needs `--ref`",
                   "no model reads anything", "`govlog.py home <id> --to <ref>`", "must hold at least 3 of their words, which code reads (gh, or the file as committed",
                   "line breaks, spacing and a blockquote's `>` do not matter", "is homed only by the maintainer, giving them (`--by maintainer --quote`)",
                   "needs the ref alone", "urgent entries, never cut, which wait until the maintainer reads or strikes them whatever their status",
                   "`govlog.py answer <id> --by <ruling id>`", "open until struck or cited", "every `govlog <id>`",
                   "naming the PR", "the goal end does the same for a hold the maintainer merged", "The first citation stands",
                   "a fenced code block, a URL and a path cite nothing", "`govlog.py review --for maintainer`",
                   f"each section cut at {govrecord.SHOWN} lines", "open escalation entries; units waiting on the maintainer); Your rulings in force",
                   "Your rulings in force (each with its quote, oldest first)", "Open problems (open findings and blockers, with their refs)",
                   "Since the run started (counts by kind, the goal's PRs landed or held)", "`review --mark` stamps entries read as before"):
        assert needle in said, f"goal-loop.md no longer says '{needle}'"
    end = section(_LOOP, "Goal end")
    for needle in ("a \"Carried\" section", "every outcome and deviation", "a finding or blocker closed or struck",
                   "a ruling homed or struck", "an escalation answered or struck", "stays, whoever read it, as does any urgent entry the maintainer has not read or struck",
                   "the report lists those as **Carried**", "the `runs` and `worker_runs` tables",
                   "`govlog.py prune` never deletes what the goal end carries"):
        assert needle in end, f"goal-loop.md's Goal end no longer says '{needle}'"
    assert "maintainer read it" not in end and "unstruck" not in end, "the read stamp gates no deletion"
    assert "where it stands" in section(_LOOP, "Session start") and "a resolved entry is not listed unless it is urgent" in section(_LOOP, "Session start")


def test_the_routine_points_at_the_cycle():
    said = section(_ROUTINE, "Sittings and runs")
    for needle in ("a plain sentence, 400 characters at most (a note, 300) and a note needs `--ref`", "`review --for maintainer` is the sitting's brief",
                   "`goal-loop.md` holds the rest of the log: the record and the notes, how an entry is closed",
                   "(`review --mark --by maintainer`)", "`review` counts the unreviewed entries the governor struck"):
        assert needle in said, f"the routine's Sittings and runs no longer says '{needle}'"
    assert "120 characters" not in said and "an entry the maintainer read or anyone struck goes" not in said


def test_the_resume_prompt_logs_with_a_ref():
    prompt = (_ROOT / govloop.RESUME_PROMPT).read_text(encoding="utf-8")
    assert "add --kind blocker --severity notice --ref" in prompt  # a blocker is a note, and a note needs one

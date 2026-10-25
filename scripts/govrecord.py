#!/usr/bin/env python3
"""govrecord -- what resolves an entry of the governor log, and the maintainer's sitting brief.

`home` (a ruling now lives in an issue, a PR or a tracked file; the maintainer's own must be there in their words),
`answer` (a ruling of the maintainer answers an escalation), `cite` (a landed PR names the findings and blockers it
fixed; the landing door calls it) and `review --for maintainer`: docs/protocols/goal-loop.md, The record and the notes.
Code decides, no model reads anything. govlog.py hands over `kit`. Stdlib only, Python 3.9+ (govlog runs by its shebang).
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import subprocess
import unicodedata
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

import govloop
import govreport
import govrun
from govloop import Refused

SHOWN = 30   # lines of one section of the sitting brief before it counts the rest (the session start's bound)
LINE = govloop.MAX_RECORD  # the longest text of an entry a line quotes
QUOTE_LINE = 1000  # their words, whole (the cap `add` holds them to)
CITABLE = ("finding", "blocker")  # what a citation closes


def printable(text: object, cap: int = LINE) -> str:
    """Log text as one printable line, cut at `cap`: earlier sessions wrote it, so no control or format character may hide text."""
    clean = "".join(" " if unicodedata.category(c) in ("Zl", "Zp", "Cc") else c
                    for c in str(text) if unicodedata.category(c) not in ("Cf", "Co", "Cn", "Cs"))
    clean = " ".join(clean.split())
    return clean if len(clean) <= cap else clean[:cap - 3] + "..."


def _entry(conn: sqlite3.Connection, entry_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
    if row is None:
        raise Refused(f"no entry {entry_id}")
    return row


# --- home: a ruling now lives elsewhere ---------------------------------------------------------------------------

_NUMBER = re.compile(r"^(?:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#|#)?([0-9]{1,9})$")  # N, #N or owner/repo#N


def home_ref(text: str) -> tuple:
    """("issue", repo or None, number, stored) for an issue or a PR, or ("file", None, path, stored) for a path inside the checkout."""
    text = (text or "").strip()
    if not text or len(text.splitlines()) > 1 or len(text) > govloop.MAX_NOTE:
        raise Refused("--to is one line: an issue or PR (N, #N or owner/repo#N) or a tracked file path")
    found = _NUMBER.match(text)
    if found:
        repo, number = found[1], str(int(found[2]))
        return "issue", repo, number, f"{repo}#{number}" if repo else f"#{number}"
    path = PurePosixPath(text)
    if path.is_absolute() or ".." in path.parts or "\0" in text or str(path) in ("", "."):
        raise Refused(f"--to {text!r} is neither an issue or PR number nor a path inside the checkout")
    return "file", None, str(path), str(path)


def flat(text: str) -> str:
    """Words as a reader takes them: one Unicode form, no blockquote `>`, one space for any whitespace: a rewrapped copy still holds them."""
    lines = (re.sub(r"^\s*(?:>\s?)+", "", line) for line in unicodedata.normalize("NFC", text).splitlines())
    return " ".join(" ".join(lines).split())


def read_home(where: tuple, repo: Path) -> str:
    """The body of an issue or PR (gh, whatever its state: a closed one keeps its words) or a file as committed at HEAD
    (a staged or edited copy is not a home yet); else Refused."""
    kind, slug, ref, stored = where
    if kind == "file":
        done = subprocess.run(["git", "-C", str(repo), "cat-file", "blob", f"HEAD:{ref}"], capture_output=True)
        if done.returncode:
            raise Refused(f"{stored} is not a file committed at HEAD of {repo}: a ruling is homed in text the repository keeps")
        return done.stdout[:4_000_000].decode("utf-8", "replace")  # read for its words, cut at 4 MB
    extra = ["--repo", slug] if slug else []
    for noun in ("issue", "pr"):  # a number is either, and gh asks for each by its own noun
        try:
            return (govloop.gh_json([noun, "view", ref, *extra, "--json", "body"], repo) or {}).get("body") or ""
        except govloop.Unavailable as exc:
            last = exc
    raise Refused(f"gh could not read {stored} ({last}), so the words stay unverified and nothing was changed")


MIN_WORDS = 3  # a home must hold at least this many of their words: one token is in any text


def _words_to_check(row: sqlite3.Row, given: str | None, by: str, kit) -> str | None:
    """The maintainer's words the home must hold, None for a governor's ruling. One logged before quotes were kept is homed
    only by the maintainer (--by maintainer), who gives their own words now; the governor cannot."""
    if row["attributed_to"] == "governor":
        if given is not None:
            raise Refused("--quote is the maintainer's words: a governor ruling takes none")
        return None
    if row["quote"]:
        if given is not None:
            raise Refused(f"ruling {row['id']} already holds their words; --quote is for a ruling logged before quotes were kept")
        words = row["quote"]
    else:
        if by != "maintainer":
            raise Refused(f"ruling {row['id']} is the maintainer's and holds no words (logged before quotes were kept): the "
                          f"maintainer homes it, giving their own (`home {row['id']} --to REF --by maintainer --quote \"<their words>\"`), "
                          "or strikes it. Nothing was changed.")
        words = (given or "").strip()
        if not words:
            raise Refused("--by maintainer needs --quote \"<their words, verbatim>\" for a ruling that holds none; the home must contain them")
        if len(words) > kit.max_quote:
            raise Refused(f"--quote is {len(words)} characters; the cap is {kit.max_quote}. Quote the words that decide.")
        kit.no_secrets({"quote": words})
    if len(flat(words).split()) < MIN_WORDS:
        raise Refused(f"ruling {row['id']}'s words are under {MIN_WORDS} words, too few for a home to prove: the maintainer strikes it, "
                      "or logs it again with more of their words")
    return words


def cmd_home(args: argparse.Namespace, kit) -> int:
    """The home is read before anything is written, outside the log's lock (gh may be slow): their words must be there."""
    where = home_ref(args.to)
    with kit.transaction(kit.db_path(args)) as conn:
        row = _entry(conn, args.id)
    if row["kind"] != "ruling":
        raise Refused(f"entry {args.id} is a {row['kind']}: only a ruling is homed (a finding or blocker is closed by a "
                      "PR that cites it, an escalation is answered by a ruling)")
    if row["struck_at"]:
        raise Refused(f"ruling {args.id} was struck by {row['struck_by']}: it is no longer in force, so it has no home to record")
    if row["resolved_at"]:
        raise Refused(f"ruling {args.id} is already {govloop.resolution(row)}; the first home stands")
    words = _words_to_check(row, args.quote, args.by, kit)
    if words is not None and flat(words) not in flat(read_home(where, govrun.repo(args))):
        raise Refused(f"{where[3]} does not contain the maintainer's words of ruling {args.id}, so it stays in force. Put "
                      "their words there verbatim (line breaks, spacing and a quote's `>` do not matter), then home it again.")
    with kit.transaction(kit.db_path(args)) as conn:
        if not conn.execute("UPDATE entries SET resolved_at = ?, resolved_by = ?, quote = coalesce(quote, ?)"
                            " WHERE id = ? AND resolved_at IS NULL AND struck_at IS NULL",
                            (kit.now(), where[3], words if row["quote"] is None else None, args.id)).rowcount:
            raise Refused(f"ruling {args.id} was struck or homed while its home was read; nothing was changed")
    print(f"govlog: ruling {args.id} homed in {where[3]}")
    return 0


# --- answer: an escalation is answered by the maintainer's ruling ------------------------------------------------------


def cmd_answer(args: argparse.Namespace, kit) -> int:
    with kit.transaction(kit.db_path(args)) as conn:
        esc, ruling = _entry(conn, args.id), _entry(conn, args.by)
        if esc["kind"] != "escalation":
            raise Refused(f"entry {args.id} is a {esc['kind']}: only an escalation is answered")
        if esc["struck_at"]:
            raise Refused(f"escalation {args.id} was struck by {esc['struck_by']}: it needs no answer")
        if esc["resolved_at"]:
            raise Refused(f"escalation {args.id} is already {govloop.resolution(esc)}; the first answer stands")
        if ruling["kind"] != "ruling":
            raise Refused(f"entry {args.by} is a {ruling['kind']}: an escalation is answered by a ruling (--by RULING_ID)")
        if ruling["attributed_to"] != "maintainer":
            raise Refused(f"ruling {args.by} is the governor's: an escalation is the maintainer's question, so only a ruling "
                          "of theirs answers it (log their words with `add --kind ruling --by maintainer --quote`)")
        if ruling["struck_at"]:
            raise Refused(f"ruling {args.by} was struck by {ruling['struck_by']}: it answers nothing")
        if ruling["project"] != esc["project"]:
            raise Refused(f"ruling {args.by} belongs to project {ruling['project']}, escalation {args.id} to {esc['project']}")
        conn.execute("UPDATE entries SET resolved_at = ?, resolved_by = ? WHERE id = ?", (kit.now(), str(args.by), args.id))  # the table checks it again
    print(f"govlog: escalation {args.id} answered by ruling {args.by}")
    return 0


# --- cite: a landed PR names the findings and blockers it fixed -----------------------------------------------------------

# `govlog <id>` opens a token (a path, a URL or a longer word ending in it cites nothing) and the id ends a word. Code is
# an example, not a citation: a fenced block at any indent or in a `>` quote, an indented block, an HTML comment; an inline
# code span is how a citation is written, so it counts.
_CITATION = re.compile(r"(?<![^\s(\[{\"'`*_>])govlog[ \t]+([0-9]{1,9})(?![\w])(?![.-][0-9])")
_FENCE = re.compile(r"^[ \t>]*(`{3,}|~{3,})")
_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.S)


def prose(text: str) -> str:
    """The text without its code: HTML comments, fenced blocks (one never closed runs to the end, as a reader takes it)
    and indented blocks (four spaces or a tab after a blank line)."""
    out, fence, blank, code = [], None, True, False
    for line in _COMMENT.sub("", text.replace("\r\n", "\n")).split("\n"):
        mark = _FENCE.match(line)
        if fence:
            fence = None if mark and mark[1][0] == fence[0] and len(mark[1]) >= len(fence) and not line.strip(" \t>`~") else fence
            continue
        code = line.startswith(("    ", "\t")) and (blank or code)
        blank = not line.strip()
        if mark:
            fence = mark[1]
        elif not code:
            out.append(line)
    return "\n".join(out)


def cited_ids(text: str) -> list:
    """The entry ids a PR body or commit message cites as `govlog <id>`, in order, once each."""
    return list(dict.fromkeys(int(i) for i in _CITATION.findall(prose(text))))


def close_cited(conn: sqlite3.Connection, project: str, pr: str, ids: list, now: str) -> list:
    """Close each cited finding or blocker of the project, naming the PR; the first citation stands. One line per id."""
    lines = []
    for entry_id in ids:
        row = conn.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
        if row is None:
            lines.append(f"govlog {entry_id}: no such entry")
        elif row["project"] != project:
            lines.append(f"govlog {entry_id}: belongs to project {row['project']}, not {project}; left alone")
        elif row["kind"] not in CITABLE:
            lines.append(f"govlog {entry_id}: is an entry of kind {row['kind']}, and a citation closes a finding or a blocker only")
        elif row["struck_at"]:
            lines.append(f"govlog {entry_id}: was struck; nothing to close")
        elif row["resolved_at"]:
            lines.append(f"govlog {entry_id}: was already {govloop.resolution(row)}; the first citation stands")
        else:
            conn.execute("UPDATE entries SET resolved_at = ?, resolved_by = ? WHERE id = ?", (now, pr, entry_id))
            lines.append(f"govlog {entry_id}: {row['kind']} closed by {pr}")
    return lines


def close_merged(args: argparse.Namespace, kit, goal: str) -> list:
    """`run stop --reason done` (goal-loop.md, Goal end): the findings and blockers the goal's merged PRs cite in their body or their
    commits' messages close, naming the PR. A landing closed its own (the first citation stands), so this is for a hold the
    maintainer merged. gh not answering leaves them open and is a notice-level `finding`. Returns the lines to print.
    The list carries bodies only: GitHub refuses many PRs with their commits in one query (its node limit), so each of the goal's own PRs is asked for its commits alone."""
    repo, commits = govrun.repo(args), {}
    try:
        listed = govloop.gh_json(["pr", "list", "--state", "merged", "--limit", "500", "--json", "number,body"], repo)
        own = [p for p in govreport.goal_prs(listed, goal) if isinstance(p.get("number"), int)]
        for pr in own:
            found = govloop.gh_json(["pr", "view", str(pr["number"]), "--json", "commits"], repo).get("commits")
            if not isinstance(found, list):
                raise govloop.Unavailable(f"gh gave no commits for PR #{pr['number']}")
            commits[pr["number"]] = [c for c in found if isinstance(c, dict)]
    except govloop.Unavailable as exc:
        said = f"goal {goal} end: the merged PRs were not read for citations, so what they cite stays open: {printable(exc, 120)}"
        with kit.transaction(kit.db_path(args)) as conn:
            kit.log_line(conn, args.project, "finding", "notice", said, f"#{goal}")
        return [said]
    out = []
    with kit.transaction(kit.db_path(args)) as conn:
        for pr in own:
            texts = [pr.get("body") or "", *(f"{c.get('messageHeadline') or ''}\n\n{c.get('messageBody') or ''}" for c in commits[pr["number"]])]
            ids = list(dict.fromkeys(i for text in texts for i in cited_ids(text)))  # each text alone: an unclosed fence ends with its text
            pr_ref = f"#{pr['number']}"
            out += [line for line in close_cited(conn, args.project, pr_ref, ids, kit.now()) if line.endswith(f"closed by {pr_ref}")]  # news only
    return out


def cmd_cite(args: argparse.Namespace, kit) -> int:
    found = re.fullmatch(r"#?([0-9]{1,9})", (args.pr or "").strip())
    if not found:
        raise Refused(f"--pr must be a PR number, got {args.pr!r}")
    pr, texts = f"#{int(found[1])}", [args.text or ""]
    for name in args.file or []:
        try:
            texts.append(Path(name).read_text(encoding="utf-8", errors="replace"))
        except OSError as exc:
            raise Refused(f"cannot read {name}: {exc.strerror}")
    ids = list(dict.fromkeys(i for text in texts for i in cited_ids(text)))  # each text alone: an unclosed fence ends with its text
    if not ids:  # nothing to close: the log is not even opened, so a landing that cites nothing touches nothing
        print(f"govlog: {pr} cites no entry")
        return 0
    with kit.transaction(kit.db_path(args)) as conn:
        lines = close_cited(conn, args.project, pr, ids, kit.now())
    for line in lines:
        print(f"govlog: {line}")
    return 0


# --- the sitting brief ---------------------------------------------------------------------------------------------------


def _shown(lines: list, more: str, keep: int = 0) -> list:
    """At most SHOWN lines of a section, then how many more there are; the first `keep` lines are never cut."""
    top = max(SHOWN, keep)
    return lines[:top] + ([f"(and {len(lines) - top} more; {more})"] if len(lines) > top else [])


def _lead(row: sqlite3.Row, what: str) -> str:
    ref = f", {printable(row['ref'], 80)}" if row["ref"] else ""
    return f"{printable(row['project'], 40)} {what} {row['id']} ({row['created_at'][:10]}{ref})"


def _since(conn: sqlite3.Connection, run: sqlite3.Row, scope: str, params: list, prs: list | str) -> str:
    """One line on a run: its entries since it started, counted by kind (zero counted too), and its pull requests, as the
    doors' label classes the goal's, created since."""
    counts = dict(conn.execute(f"SELECT kind, count(*) FROM entries WHERE created_at >= ?{scope} GROUP BY kind",
                               [run["started_at"], *params]).fetchall())
    said = ", ".join(f"{counts.get(kind, 0)} {kind}{'' if counts.get(kind, 0) == 1 else 's'}" for kind in govloop.NOTES + govloop.RECORD)
    if isinstance(prs, list):
        mine = [p for p in govreport.goal_prs(prs, run["goal"]) if p.get("createdAt", run["started_at"]) >= run["started_at"]]
        n = {key: sum(govreport.classify(p) == key for p in mine) for key, _ in govreport.GROUPS}
        prs = f"{n['landed']} landed, {n['held']} held for you, {n['open']} still open, {n['closed']} closed without landing"
    else:
        prs = f"not counted ({prs})"
    return f"- The run for goal {run['goal']} started {run['started_at']} and is {run['state']}. Entries since: {said}. Its pull requests: {prs}."


def brief(conn: sqlite3.Connection, project: str | None, prs: list | str, now: datetime) -> str:
    """The sitting brief in plain sentences, four sections, each bounded. `prs` is gh's list, or why it could not be read."""
    scope, params = (" AND project = ?", [project]) if project else ("", [])

    def entries(where: str) -> list:
        return conn.execute(f"SELECT * FROM entries WHERE {where}{scope} ORDER BY created_at, id", params).fetchall()

    waiting = govloop.waiting(conn, project)  # an urgent entry is listed until the maintainer reads or strikes it, whatever its state
    needs = [f"- {_lead(row, 'urgent ' + row['kind'])}: {printable(row['summary'])} Status: {govloop.standing(row)}." for row in waiting]
    shown = {w["id"] for w in waiting}
    needs += [f"- {_lead(row, 'open escalation')}: {printable(row['summary'])}"
              for row in entries(f"kind = 'escalation' AND {govloop.CARRIED}") if row["id"] not in shown]
    needs += [f"- unit {r['unit']} (issue {r['master_issue']}) is waiting for you: {printable(r['blocked_on'])}"
              for r in conn.execute("SELECT * FROM units WHERE status = 'waiting-maintainer' ORDER BY updated_at, unit")]
    force = []
    for row in entries(f"kind = 'ruling' AND attributed_to = 'maintainer' AND {govloop.CARRIED}"):
        words = printable(" ".join((row["quote"] or "").split()), QUOTE_LINE)
        said = f' Your words: "{words}"' if words else " No words were kept for it (it was logged before quotes were)."
        force.append(f"- {_lead(row, 'ruling')}: {printable(row['summary'])}.{said}")
    problems = [f"- {_lead(row, row['kind'])}: {printable(row['summary'])}"
                for row in entries(f"kind IN ('finding', 'blocker') AND {govloop.CARRIED}")]
    runs = conn.execute("SELECT * FROM runs ORDER BY started_at DESC").fetchall()
    went = [_since(conn, run, scope, params, prs) for run in
            ([r for r in runs if r["state"] in ("active", "paused", "consolidating")] or runs[:1])]

    out = [f"# Sitting brief: the governor log at {now.strftime('%Y-%m-%d %H:%M')}Z" + (f" ({project})" if project else ""), ""]
    for title, lines, none, more, keep in (
            ("Needs you", needs, "Nothing waits for you.", "handle these, then `govlog.py review --for maintainer` shows the rest", len(waiting)),
            ("Your rulings in force", force, "No ruling of yours is in force.",
             "the oldest are shown; `govlog.py home` or `strike` the ones above to reach the rest", 0),
            ("Open problems", problems, "No finding or blocker is open.", "the oldest are shown; `govlog.py list` has every entry", 0)):
        out += [f"## {title} ({len(lines)})", *(_shown(lines, more, keep) if lines else [none]), ""]
    out += ["## Since the run started", *(went or ["No run has started, so nothing is counted since."]), ""]
    return "\n".join(out)


def cmd_sitting(args: argparse.Namespace, kit) -> int:
    """`review --for maintainer`: reads the log in one transaction, asks gh for the pull requests outside it."""
    with kit.transaction(kit.db_path(args)) as conn:
        counted = conn.execute("SELECT count(*) FROM runs").fetchone()[0]
    prs: list | str = []
    if counted:
        try:
            prs = govloop.gh_json(["pr", "list", "--state", "all", "--limit", "500", "--json",
                                   "number,title,state,labels,body,createdAt"], govrun.repo(args))
        except govloop.Unavailable as exc:
            prs = printable(exc, 120) or "gh did not answer"
    with kit.transaction(kit.db_path(args)) as conn:
        text = brief(conn, args.project, prs, datetime.now(timezone.utc))
    print(text, end="")
    return 0


def register(sub, db_flag: argparse.ArgumentParser, kit) -> None:
    """Add `home`, `answer` and `cite` to govlog's parser."""
    home = sub.add_parser("home", parents=[db_flag, govrun.repo_flag()],
                          help="a ruling now lives elsewhere (an issue, a PR or a tracked file): it is no longer in force")
    home.add_argument("id", type=int, help="the ruling's id (`list` prints it)")
    home.add_argument("--to", required=True, metavar="REF",
                      help="N, #N or owner/repo#N (an issue or PR body), or a tracked file's path")
    home.add_argument("--by", choices=("maintainer", "governor"), default="governor",
                      help="who homes it (default governor): a maintainer ruling that holds no words is homed only by them")
    home.add_argument("--quote", metavar="WORDS",
                      help="their words, only with --by maintainer for a ruling logged before quotes were kept; the home must hold them")
    home.set_defaults(func=lambda args: cmd_home(args, kit))
    answer = sub.add_parser("answer", parents=[db_flag], help="an escalation is answered by a ruling of the maintainer")
    answer.add_argument("id", type=int, help="the escalation's id")
    answer.add_argument("--by", required=True, type=int, metavar="RULING_ID", help="the maintainer's ruling that answers it")
    answer.set_defaults(func=lambda args: cmd_answer(args, kit))
    cite = sub.add_parser("cite", parents=[db_flag],
                          help="close the findings and blockers a landed PR names as `govlog <id>` (pr-land.sh runs it)")
    cite.add_argument("--pr", required=True, metavar="N", help="the PR that landed")
    cite.add_argument("--file", action="append", metavar="FILE", help="a text to read (the PR body, the commit message); repeatable")
    cite.add_argument("--text", help="a text to read")
    cite.add_argument("--project", default="loom", help="the project whose entries it may close (default loom)")
    cite.set_defaults(func=lambda args: cmd_cite(args, kit))

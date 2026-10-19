#!/usr/bin/env python3
"""govlog -- the governor log: one SQLite file shared by every governor session.

A governor on a run logs anything unusual as a plain sentence: the record (a ruling, an escalation: up to 400
characters) is what the maintainer decided or must decide, the notes (an outcome, finding, deviation, blocker: up to
300, with a --ref) are the governor's working log. The same file holds `units` and the goal loop's state.

  govlog.py add --project P --kind K --summary "<text>" [--ref R] [--by maintainer --quote "<words>"]
  govlog.py strike ID --reason "<=120 chars" --by maintainer|governor    (marks; a goal end's prune deletes it)
  govlog.py home ID --to REF | answer ID --by RULING | cite --pr N --file F      (resolve an entry)
  govlog.py review [--for maintainer | --mark [--by maintainer|governor]] [--all] | list [--all] | report --goal N
  govlog.py prune --before YYYY-MM-DD | unit set|get|list|pr|run|verify|close|drop ... | run start|stop|limits|resume|status ...
The file is ~/.local/share/loom-governor/log.sqlite, $GOVLOG_DB or --db; PRAGMA user_version is its schema, and
a schema 5 file migrates on first use (an older one is refused). A field that looks like a secret is refused. Stdlib only, Python 3.9+.
Process: docs/protocols/goal-loop.md.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import sys
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import govloop  # noqa: E402
import govrecord  # noqa: E402
import govreport  # noqa: E402
import govrun  # noqa: E402
from govloop import BLOCKING, CLOSED, UNIT_STATUSES, Refused, quoted  # noqa: E402

KINDS = ("ruling", "finding", "deviation", "blocker", "escalation", "outcome")
SEVERITIES = ("info", "notice", "urgent")  # ascending; review prints urgent first

SCHEMA_VERSION = 6
MAX_LINE = 120   # a unit's next action, what it is blocked on, a strike's reason (an entry's text: govloop.entry_cap)
MAX_FIELD = 300  # a path, a branch, a model name
MAX_QUOTE = 1000  # the maintainer's own words behind a ruling: any lines, quotes allowed
AUTHORS = ("maintainer", "governor")  # who a ruling is attributed to; who strikes an entry

# The current schema (version 6; the loop's tables are govloop.SCHEMA). The caps on an entry's text and the ref a note needs are
# `add`'s, not a CHECK's: migrated rows keep their text (the maintainer's log must survive). `entries_key` serves the duplicate
# lookup and the per-project review filter. A ruling is the maintainer's or the governor's, and the maintainer's carries their
# words. A strike stands once made (a goal end's prune deletes it, after saving it in the report), as does a resolution (a
# finding or blocker closed by a PR, a ruling homed, an escalation answered by the maintainer's ruling). Only the maintainer
# clears an urgent entry (`reviewed_by`), so the resume gate cannot be opened by the party it holds back.
_ENTRY_RULES = (
    ("ruling_has_author", "(kind = 'ruling') = (attributed_to IS NOT NULL)",
     "only a ruling is attributed (--by maintainer|governor)"),
    ("quote_is_the_maintainers", "quote IS NULL OR attributed_to = 'maintainer'",
     "only a ruling attributed to the maintainer holds their words"),
    ("strike_is_whole", "(struck_at IS NULL) = (struck_by IS NULL) AND (struck_at IS NULL) = (struck_reason IS NULL)",
     "a strike records when, by whom and why"),
    ("maintainer_strikes_their_own", "attributed_to IS NOT 'maintainer' OR struck_by IS NULL OR struck_by = 'maintainer'",
     "a ruling attributed to the maintainer is struck only with --by maintainer"),
    ("reviewer_has_a_review", "reviewed_by IS NULL OR reviewed_at IS NOT NULL", "only a reviewed entry records who read it"),
    ("resolution_is_whole", "(resolved_at IS NULL) = (resolved_by IS NULL)", "a resolution records when and by what"),
    ("only_these_resolve", "resolved_at IS NULL OR kind IN ('ruling', 'escalation', 'finding', 'blocker')",
     "only a ruling, an escalation, a finding or a blocker is resolved"),
)
_ENTRY_MESSAGES = {name: message for name, _, message in _ENTRY_RULES}
_ENTRIES = """
CREATE TABLE entries (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at    TEXT NOT NULL,
    project       TEXT NOT NULL,
    session       TEXT,
    kind          TEXT NOT NULL CHECK (kind IN ({kinds})),
    severity      TEXT NOT NULL CHECK (severity IN ({severities})),
    summary       TEXT NOT NULL,
    ref           TEXT,
    reviewed_at   TEXT,
    reviewed_by   TEXT CONSTRAINT known_reviewer CHECK (reviewed_by IN ({authors})),
    attributed_to TEXT CONSTRAINT known_author CHECK (attributed_to IN ({authors})),
    quote         TEXT,
    struck_at     TEXT,
    struck_by     TEXT CONSTRAINT known_striker CHECK (struck_by IN ({authors})),
    struck_reason TEXT,
    resolved_at   TEXT,
    resolved_by   TEXT{rules}
)
""".format(
    kinds=", ".join(repr(k) for k in KINDS),
    severities=", ".join(repr(s) for s in SEVERITIES),
    authors=", ".join(repr(a) for a in AUTHORS),
    rules="".join(f",\n    CONSTRAINT {name} CHECK ({sql})" for name, sql, _ in _ENTRY_RULES),
)
_ENTRIES_TRIGGERS = ("""
CREATE TRIGGER struck_stays_struck BEFORE UPDATE OF struck_at, struck_by, struck_reason ON entries
WHEN OLD.struck_at IS NOT NULL BEGIN SELECT RAISE(ABORT, 'entry already struck'); END
""", """
CREATE TRIGGER urgent_cleared_by_maintainer BEFORE UPDATE OF reviewed_at ON entries
WHEN NEW.severity = 'urgent' AND OLD.reviewed_at IS NULL AND NEW.reviewed_at IS NOT NULL
     AND NEW.reviewed_by IS NOT 'maintainer'
BEGIN SELECT RAISE(ABORT, 'an urgent entry is cleared only by the maintainer'); END
""", """
CREATE TRIGGER resolved_stays_resolved BEFORE UPDATE OF resolved_at, resolved_by ON entries
WHEN OLD.resolved_at IS NOT NULL BEGIN SELECT RAISE(ABORT, 'entry already resolved'); END
""", """
CREATE TRIGGER answered_by_a_maintainer_ruling BEFORE UPDATE OF resolved_at ON entries
WHEN NEW.kind = 'escalation' AND NEW.resolved_at IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM entries WHERE id = CAST(NEW.resolved_by AS INTEGER) AND project = NEW.project
    AND kind = 'ruling' AND attributed_to = 'maintainer' AND struck_at IS NULL)
BEGIN SELECT RAISE(ABORT, 'an escalation is answered only by a ruling of the maintainer'); END
""")
_ENTRIES_INDEX = "CREATE INDEX entries_key ON entries (project, kind, summary, ref)"


# The rules a unit row must satisfy, each with the message `unit set` prints when the
# table refuses it. The table is the one place they are stated (illegal rows are
# unspellable); the CLI only translates its error, never restates a rule.
_UNIT_RULES = (
    ("step_pair", "(step_n IS NULL) = (step_of IS NULL)",
     "a step needs both its number and its total"),
    ("step_range", "step_n IS NULL OR (step_n >= 0 AND step_of >= 1 AND step_n <= step_of)",
     "--step must be N/M with 0 <= N <= M and M >= 1"),
    ("blocked_on_matches_status", f"(status IN ({quoted(BLOCKING)})) = (blocked_on IS NOT NULL)",
     "status blocked or waiting-maintainer needs --blocked-on (what it waits for), "
     "and no other status takes one"),
    # A goal has one PR, opened once every unit is closed (ADR 0015): a published unit needs its commit, not a PR.
    ("commit_on_the_branch", "status NOT IN ('published', 'landed') OR head_sha IS NOT NULL",
     "status published or landed needs the unit's --head-sha (its commit on the goal branch); an unpublished unit "
     "that is abandoned is dropped (`unit drop <unit>`)"),
    ("verdict_is_recorded", "status NOT IN ('published', 'landed') OR review IS NOT NULL",
     "status published or landed needs --review needed|none, the verdict the door prints beside the unit's commit"),
    # ADR 0015: a verdict means the unit's commit is on the goal branch, and a drop would let it land unreviewed or known-bad.
    ("commit_is_not_dropped", "status != 'dropped' OR review IS NULL",
     "its commit is on the goal branch, so it is not dropped: bounce it and republish the fix, or rework it with "
     "`scripts/pr-open.sh <goal> --amend`"),
    ("review_owed_stays_published", "review IS NOT 'needed' OR status = 'published'",
     "a needed review keeps the unit published until its outcome is recorded (--review clean, or --review bounced with "
     "--status bounced)"),
    # The bounced commit is kept (bounce_keeps_its_commit); abbreviations of one commit agree on their first 7 digits.
    ("fix_is_a_new_commit", "status NOT IN ('published', 'landed') OR substr(head_sha, 1, 7) != substr(bounced_sha, 1, 7)",
     "its review bounced that commit: publish and close only with the fix's own (`scripts/pr-open.sh <goal> --amend`, "
     "then --head-sha <the fix>)"),
    ("bounced_has_findings", "status != 'bounced' OR review = 'bounced'", "status bounced needs --review bounced"),
    ("lines_positive", "lines >= 1", "--lines must be at least 1: a unit covers a checklist line"),
)

# One row per work unit; the worker rewrites it after every step. Losing the table
# loses no work: that lives on the branch and in the worktree.
_UNITS = """
CREATE TABLE units (
    unit         TEXT PRIMARY KEY,
    master_issue TEXT NOT NULL,
    worktree     TEXT NOT NULL,
    branch       TEXT NOT NULL,
    model        TEXT NOT NULL,
    step_n       INTEGER,
    step_of      INTEGER,
    lines        INTEGER NOT NULL DEFAULT 1,
    status       TEXT NOT NULL CONSTRAINT known_status CHECK (status IN ({statuses})),
    next_action  TEXT,
    blocked_on   TEXT,
    pr           TEXT,
    head_sha     TEXT,
    bounced_sha  TEXT,
    review       TEXT CONSTRAINT known_review CHECK (review IN ({reviews})),
    updated_at   TEXT NOT NULL{rules}
)
""".format(
    statuses=quoted(UNIT_STATUSES),
    reviews=quoted(govloop.REVIEWS),
    rules="".join(f",\n    CONSTRAINT {name} CHECK ({sql})" for name, sql, _ in _UNIT_RULES),
)
# A verdict moves forward only: none to needed, and a needed review to its outcome once, clean or bounced (which bounces the
# unit too). A reviewed unit is not reviewed again: the door's `needed` on a republished fix is refused (ADR 0015).
_UNIT_TRIGGERS = ("""
CREATE TRIGGER review_moves_forward BEFORE UPDATE OF review ON units
WHEN OLD.review IS NOT NEW.review AND NOT (
    ifnull(OLD.review, '') || '>' || ifnull(NEW.review, '') IN ('>none', '>needed', 'none>needed', 'needed>clean')
    OR (OLD.review IS 'needed' AND NEW.review IS 'bounced' AND NEW.status IS 'bounced'))
BEGIN SELECT RAISE(ABORT, 'a review verdict moves from none to needed, and a needed review ends once, clean or bounced'); END
""", """
CREATE TRIGGER bounce_keeps_its_commit AFTER UPDATE OF review ON units WHEN NEW.review IS 'bounced' AND OLD.review IS NOT 'bounced'
BEGIN UPDATE units SET bounced_sha = NEW.head_sha WHERE unit = NEW.unit; END
""")

# Token-like text is refused, never stored. A prefix family needs a long enough
# tail that prose ("sk-learn", "bearer token") passes; the base64 rule needs all
# three character classes so a lowercase slug, path or hex SHA does not trip it.
_SECRET_PREFIXES = (
    ("an sk- API key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}")),
    ("a GitHub token", re.compile(r"\b(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{16,}")),
    ("a Bearer credential", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}", re.I)),
)
_LONG_RUN = re.compile(r"[A-Za-z0-9+/_=-]{40,}")

_UNIT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
_ISSUE_REF = re.compile(r"^(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#)?[0-9]+$")  # N or owner/repo#N
_SHA = re.compile(r"^[0-9a-f]{7,40}$")
_STEP = re.compile(r"^([0-9]+)/([0-9]+)$")

# The duplicate lookup. `ref IS ?` is NULL-safe, and SQLite serves it from entries_key.
_FIND_DUPLICATE = ("SELECT id FROM entries WHERE project = ? AND kind = ? AND summary = ?"
                   " AND ref IS ? AND struck_at IS NULL AND resolved_at IS NULL ORDER BY id LIMIT 1")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _secret_looking(text: str, prose: bool = True) -> str | None:
    """A label for token-like text, else None. The base64 rule is for prose: a path-shaped
    field (a worktree, a branch) holds long dot-free runs of letters and digits legitimately."""
    for label, pattern in _SECRET_PREFIXES:
        if pattern.search(text):
            return label
    for run in _LONG_RUN.findall(text) if prose else ():
        if re.search(r"[A-Z]", run) and re.search(r"[a-z]", run) and re.search(r"\d", run):
            return "a long base64-like run"
    return None


def _one_line(field: str, value: str | None, required: bool, cap: int | None = None) -> str | None:
    value = (value or "").strip()
    if not value:
        if required:
            raise Refused(f"--{field} is empty")
        return None
    if len(value.splitlines()) > 1:
        raise Refused(f"--{field} must be one line")
    if cap is not None and len(value) > cap:
        raise Refused(f"--{field} is {len(value)} characters; the cap is {cap}. Say what and why in a plain "
                      "sentence: longer text goes in the issue or PR body, named by --ref.")
    return value


def _no_secrets(fields: dict, flags: dict | None = None, paths: tuple = ()) -> None:
    """Refuse a field that holds token-like text. `flags` maps a column to its flag name;
    `paths` names the path-shaped columns, which skip the base64 rule."""
    for field, value in fields.items():
        found = _secret_looking(value, prose=field not in paths) if isinstance(value, str) else None
        if found:
            flag = (flags or {}).get(field, field.replace("_", "-"))
            raise Refused(f"--{flag} looks like it holds {found}; nothing was stored. "
                          "Name where the secret lives, never its value.")


def names_the_maintainer(text: str) -> bool:
    """Does the text name the maintainer anywhere? It is read as letters and digits alone after Unicode
    compatibility folding (NFKC) and case folding, so case, punctuation, a zero-width character or a fullwidth
    letter hides nothing. A lookalike from another script is a limit: this keeps an accident out, not an adversary."""
    folded = unicodedata.normalize("NFKC", text).casefold()
    return "maintainer" in "".join(c for c in folded if c.isalnum())


def _validate_entry(args: argparse.Namespace) -> dict:
    """Everything add refuses, checked before the database is touched."""
    if args.detail is not None or args.detail_file is not None:
        raise Refused("--detail and --detail-file are gone: an entry is one summary, a plain sentence; longer text goes "
                      "in the issue or PR body, named by --ref")
    if args.kind not in KINDS:
        raise Refused(f"unknown --kind {args.kind!r}; one of {', '.join(KINDS)}")
    if args.severity not in SEVERITIES:
        raise Refused(f"unknown --severity {args.severity!r}; one of {', '.join(SEVERITIES)}")
    entry = {
        "project": _one_line("project", args.project, required=True),
        "session": _one_line("session", args.session, required=False),
        "kind": args.kind,
        "severity": args.severity,
        "summary": _one_line("summary", args.summary, required=True, cap=govloop.entry_cap(args.kind)),
        "ref": _one_line("ref", args.ref, required=False),
        "attributed_to": None,
        "quote": None,
    }
    _no_secrets({k: entry[k] for k in ("project", "session", "summary", "ref")})
    _attribute(entry, args.by, args.quote)
    if args.kind in govloop.NOTES and not entry["ref"]:
        raise Refused(f"a {args.kind} is a note and needs --ref: where its matter is tracked (a PR, an issue, a unit or a file)")
    return entry


def _attribute(entry: dict, by: str | None, quote: str | None) -> None:
    """A ruling says whose it is. One attributed to the maintainer carries their words, verbatim:
    a log line the governor wrote in its own voice is not their ruling."""
    if entry["kind"] != "ruling":
        if by is not None or quote is not None:
            raise Refused("--by and --quote belong to a ruling (--kind ruling)")
        return
    if by is not None and by not in AUTHORS:
        raise Refused(f"unknown --by {by!r}; one of {', '.join(AUTHORS)}")
    entry["attributed_to"] = by or "governor"
    if entry["attributed_to"] == "governor":
        if quote is not None:
            raise Refused("--quote is the maintainer's words: a governor ruling takes none (--by maintainer)")
        if names_the_maintainer(entry["summary"]):
            raise Refused("the summary names the maintainer, so it would read as theirs: log it --by maintainer with "
                          "--quote \"<their words>\", or word it as the governor's ruling without naming them")
        return
    text = (quote or "").strip()
    if not text:
        raise Refused("a ruling attributed to the maintainer needs --quote \"<their words, verbatim>\"; "
                      "nothing was stored")
    if len(text) > MAX_QUOTE:
        raise Refused(f"--quote is {len(text)} characters; the cap is {MAX_QUOTE}. Quote the words that decide.")
    _no_secrets({"quote": text})
    entry["quote"] = text


def db_file(chosen: str | None = None) -> Path:
    """The log file: --db, else $GOVLOG_DB, else the default under ~/.local/share."""
    chosen = chosen or os.environ.get("GOVLOG_DB")
    if not chosen:
        chosen = Path.home() / ".local" / "share" / "loom-governor" / "log.sqlite"
    return Path(chosen).expanduser()


def _db_path(args: argparse.Namespace) -> Path:
    return db_file(getattr(args, "db", None))


def _entry_extras(conn: sqlite3.Connection) -> None:
    """The index and triggers `entries` carries beside its columns."""
    conn.execute(_ENTRIES_INDEX)
    for trigger in _ENTRIES_TRIGGERS:
        conn.execute(trigger)


def _ensure_schema(conn: sqlite3.Connection, db: Path) -> str | None:
    """Bring the file to SCHEMA_VERSION inside the caller's write transaction. Returns a one-line notice for the caller to print
    once the transaction commits, else None. The schema before this one is the only older one that exists (the live log), so
    it is the only one that moves forward; an older file is refused, never guessed at."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise Refused(f"{db} is schema version {version}; this govlog knows {SCHEMA_VERSION}. "
                      "Update scripts/govlog.py, never edit the file by hand.")
    if version == SCHEMA_VERSION:
        return None
    notice, tables = None, conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'").fetchone()
    if tables and version != SCHEMA_VERSION - 1:
        raise Refused(f"{db} is schema version {version}: this govlog moves version {SCHEMA_VERSION - 1} to {SCHEMA_VERSION}, "
                      "so move it with the govlog that wrote it first.")
    if tables:
        # A file copy, not sqlite's backup(): that waits forever on the lock this connection
        # holds. Our IMMEDIATE lock keeps every other writer out, so the copy is consistent.
        backup = db.with_name(f"{db.name}.v{version}.bak")
        shutil.copyfile(db, backup)
        notice = f"govlog: migrated {db} from schema {version} to {SCHEMA_VERSION}; the file as it was is {backup}"
        # Units gain `review`: a published or landed unit holds the verdict `none`, and the PR it names stays (an older flow's).
        conn.execute("ALTER TABLE units RENAME TO units_old")
        conn.execute(_UNITS)
        cols = "unit, master_issue, worktree, branch, model, step_n, step_of, lines, next_action, blocked_on, pr, head_sha, updated_at"
        conn.execute(f"INSERT INTO units ({cols}, status, review) SELECT {cols}, status, CASE WHEN status IN"
                     " ('published', 'landed') THEN 'none' END FROM units_old")
        conn.execute("DROP TABLE units_old")
    else:
        conn.execute(_ENTRIES)
        _entry_extras(conn)
        conn.execute(_UNITS)
        for ddl in govloop.SCHEMA:
            conn.execute(ddl)
    for trigger in _UNIT_TRIGGERS:
        conn.execute(trigger)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    return notice


@contextmanager
def transaction(db: Path):
    """One transaction per command; first use creates the directory and tables."""
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        notice = _ensure_schema(conn, db)
        yield conn
        conn.execute("COMMIT")
        if notice:  # said once the move is committed, never for one that rolled back
            print(notice, file=sys.stderr)
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _where(args: argparse.Namespace, unreviewed: bool = False,
           since: str | None = None, struck: bool = True) -> tuple[str, list]:
    """The filter `review`, `list` and `prune` share; a struck entry is hidden unless `struck`."""
    clauses, params = [], []
    if unreviewed:
        clauses.append("reviewed_at IS NULL")
    if not struck:
        clauses.append("struck_at IS NULL")
    if since:
        clauses.append("created_at >= ?")
        params.append(f"{since}T00:00:00Z")
    if args.project:
        clauses.append("project = ?")
        params.append(args.project)
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def _utc_date(flag: str, value: str) -> str:
    try:
        return datetime.strptime(value, "%Y-%m-%d").date().isoformat()
    except ValueError:
        raise Refused(f"{flag} must be YYYY-MM-DD (UTC), got {value!r}")


# --- add -----------------------------------------------------------------------


def add_entry(conn: sqlite3.Connection, entry: dict) -> int:
    """Insert one validated entry inside the caller's transaction, so two sessions cannot both
    pass the duplicate check. A line already on the board is refused."""
    twin = conn.execute(_FIND_DUPLICATE, (entry["project"], entry["kind"],
                                          entry["summary"], entry["ref"])).fetchone()
    if twin:
        raise Refused(f"duplicate of entry {twin['id']} (same project, kind, summary and "
                      "ref); nothing was stored")
    return conn.execute(
        "INSERT INTO entries (created_at, project, session, kind, severity,"
        " summary, ref, attributed_to, quote) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (_now(), entry["project"], entry.get("session"), entry["kind"],
         entry["severity"], entry["summary"], entry["ref"], entry.get("attributed_to"), entry.get("quote")),
    ).lastrowid


def log_line(conn: sqlite3.Connection, project: str, kind: str, severity: str, summary: str,
             ref: str | None = None) -> bool:
    """A line the loop writes itself (a pause, a stop, a flag): cut to its class's length, and quiet when
    the same line is already there (False: it was not news). A note without its ref is a bug in the caller."""
    if kind in govloop.NOTES and not ref:
        raise ValueError(f"a {kind} line needs its ref: {summary!r}")
    cap = govloop.entry_cap(kind)
    entry = {"project": project, "kind": kind, "severity": severity, "ref": ref,
             "summary": summary if len(summary) <= cap else summary[:cap - 3] + "..."}
    try:
        add_entry(conn, entry)
    except Refused:
        return False
    return True


def cmd_add(args: argparse.Namespace) -> int:
    entry = _validate_entry(args)
    with transaction(_db_path(args)) as conn:
        entry_id = add_entry(conn, entry)
    print(f"govlog: logged entry {entry_id} "
          f"({entry['project']} / {entry['kind']} / {entry['severity']})")
    return 0


# --- review --------------------------------------------------------------------


def _review_order(row: sqlite3.Row) -> tuple:
    """Project, then urgent first, then kind (declared order), then oldest first."""
    return (row["project"], SEVERITIES[::-1].index(row["severity"]),
            KINDS.index(row["kind"]), row["created_at"], row["id"])


def _stamp(created_at: str) -> str:
    return created_at[:16].replace("T", " ") + "Z"


def _render_review(rows: list[sqlite3.Row], args: argparse.Namespace, hidden: int = 0) -> str:
    """`hidden` counts the unreviewed entries the governor struck: struck entries are not listed, so they are counted."""
    scope = "entries, struck ones marked" if args.all else "unreviewed entries"
    where = f" for {args.project}" if args.project else ""
    note = (f"\nStruck by the governor before anyone read them, not listed here: {hidden} "
            "(`review --all` shows them).\n") if hidden and not args.all else ""
    if not rows:
        return f"No {scope}{where}.\n{note}"
    out = [f"# Governor log: {scope}{where} ({len(rows)})"]
    current = None
    for row in rows:
        if row["project"] != current:
            current = row["project"]
            out += ["", f"## {current}", ""]
        meta = [_stamp(row["created_at"])]
        if row["ref"]:
            meta.append(row["ref"])
        if row["session"]:
            meta.append(f"session: {row['session']}")
        if row["reviewed_at"]:
            meta.append(f"reviewed {_stamp(row['reviewed_at'])}")
        out.append(f"- **{row['severity']}** {row['kind']} · {' · '.join(meta)}"
                   f" — {row['summary']}")
        out += [f"  > {line}" for line in (row["quote"] or "").splitlines()]
        if row["struck_at"]:
            out.append(f"  STRUCK by {row['struck_by']} {_stamp(row['struck_at'])}: {row['struck_reason']}")
        if row["resolved_at"]:
            out.append(f"  {govloop.resolution(row).upper()} {_stamp(row['resolved_at'])}")
    return "\n".join(out) + "\n" + note


def cmd_review(args: argparse.Namespace) -> int:
    if args.for_:
        if args.mark or args.all:
            raise Refused("the sitting brief marks nothing and lists what is open: it takes neither --mark nor --all")
        return govrecord.cmd_sitting(args, _KIT)
    where, params = _where(args, unreviewed=not args.all, struck=args.all)
    unread, unread_params = _where(args, unreviewed=True)
    held_back = 0
    with transaction(_db_path(args)) as conn:
        rows = sorted(conn.execute(f"SELECT * FROM entries{where}", params),
                      key=_review_order)
        hidden = conn.execute(f"SELECT count(*) FROM entries{unread}{' AND' if unread else ' WHERE'}"
                              " struck_by = 'governor'", unread_params).fetchone()[0]
        # Printed inside the transaction: if the write fails (a closed pipe),
        # nothing is stamped, so an entry is never marked without being shown.
        sys.stdout.write(_render_review(rows, args, hidden))
        sys.stdout.flush()
        if args.mark:
            # An urgent entry is the maintainer's to clear: the governor's reading leaves it unreviewed, so the
            # resume gate and the Stop hook still see it (the table refuses any other stamp).
            clear = [row for row in rows if row["severity"] != "urgent" or args.by == "maintainer"]
            held_back = sum(1 for row in rows if row not in clear and row["reviewed_at"] is None)
            conn.executemany(
                "UPDATE entries SET reviewed_at = ?, reviewed_by = ? WHERE id = ? AND reviewed_at IS NULL",
                [(_now(), args.by, row["id"]) for row in clear],
            )
    if held_back:
        print(f"govlog: {held_back} urgent entr{'y' if held_back == 1 else 'ies'} left unreviewed: only the "
              "maintainer clears one (`review --mark --by maintainer`, once they have read it)", file=sys.stderr)
    return 0


# --- list ----------------------------------------------------------------------


def cmd_list(args: argparse.Namespace) -> int:
    since = _utc_date("--since", args.since) if args.since else None
    where, params = _where(args, since=since, struck=args.all)
    with transaction(_db_path(args)) as conn:
        rows = [dict(r) for r in conn.execute(
            f"SELECT * FROM entries{where} ORDER BY created_at, id", params)]
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0
    for row in rows:
        ref = f"  [{row['ref']}]" if row["ref"] else ""
        struck = f"  STRUCK by {row['struck_by']} {row['struck_at']}: {row['struck_reason']}" if row["struck_at"] else ""
        done = f"  {govloop.resolution(row).upper()}" if row["resolved_at"] else ""
        print(f"{row['id']:>4}  {row['created_at']}  {row['project']}  "
              f"{row['kind']}/{row['severity']}  {row['summary']}{ref}{struck}{done}")
    return 0


# --- strike --------------------------------------------------------------------


def _strike_refusal(exc: sqlite3.IntegrityError) -> Exception:
    """The table refused a strike: say why in the flags' words. An error we cannot read stays itself."""
    text = str(exc)
    for name, message in _ENTRY_MESSAGES.items():
        if f"CHECK constraint failed: {name}" in text:
            return Refused(message)
    return Refused("the entry is already struck") if "entry already struck" in text else exc


def cmd_strike(args: argparse.Namespace) -> int:
    """Mark one entry struck: who, when and why. The first strike stands; the goal end's prune deletes it."""
    reason = _one_line("reason", args.reason, required=True, cap=MAX_LINE)
    _no_secrets({"reason": reason})
    with transaction(_db_path(args)) as conn:
        row = conn.execute("SELECT * FROM entries WHERE id = ?", (args.id,)).fetchone()
        if row is None:
            raise Refused(f"no entry {args.id}")
        if row["struck_at"]:
            raise Refused(f"entry {args.id} was struck by {row['struck_by']} on {row['struck_at']}: "
                          f"{row['struck_reason']}. The first strike stands; nothing changed.")
        if args.by == "governor" and row["severity"] == "urgent" and row["reviewed_at"] is None:
            raise Refused(f"entry {args.id} is urgent and unreviewed: the maintainer clears it, by reading it "
                          "(`review --mark --by maintainer`) or by striking it (--by maintainer)")
        try:
            conn.execute("UPDATE entries SET struck_at = ?, struck_by = ?, struck_reason = ? WHERE id = ?",
                         (_now(), args.by, reason, args.id))
        except sqlite3.IntegrityError as exc:
            raise _strike_refusal(exc) from exc
    print(f"govlog: entry {args.id} struck by {args.by}: {reason}")
    return 0


# --- prune ---------------------------------------------------------------------


def cmd_prune(args: argparse.Namespace) -> int:
    """Delete REVIEWED or STRUCK entries and closed units from before a date; never unread ones, nor what a goal end carries."""
    cutoff = f"{_utc_date('--before', args.before)}T00:00:00Z"
    where, params = _where(args)
    joiner = " AND" if where else " WHERE"
    with transaction(_db_path(args)) as conn:
        kept = conn.execute(f"SELECT count(*) FROM entries{where}{joiner} created_at < ?"
                            " AND reviewed_at IS NULL AND struck_at IS NULL", [*params, cutoff]).fetchone()[0]
        entries = conn.execute(f"DELETE FROM entries{where}{joiner} created_at < ?"
                               f" AND (reviewed_at IS NOT NULL OR struck_at IS NOT NULL) AND NOT {govloop.KEPT}",
                               [*params, cutoff]).rowcount
        # Units carry no project, so a --project prune leaves them alone.
        units = 0 if args.project else conn.execute(
            f"DELETE FROM units WHERE status IN ({quoted(CLOSED)}) AND updated_at < ?",
            (cutoff,)).rowcount
    print(f"govlog: pruned {entries} reviewed entries and {units} closed units before "
          f"{cutoff[:10]}; kept {kept} unreviewed and every ruling in force and open finding, blocker or escalation entry")
    return 0


# --- units ---------------------------------------------------------------------

_UNIT_COLUMNS = ("master_issue", "worktree", "branch", "model", "step_n", "step_of", "lines", "status",
                 "next_action", "blocked_on", "pr", "head_sha", "review")


def _unit_name(value: str) -> str:
    if not _UNIT_NAME.match(value or ""):
        raise Refused(f"unit name {value!r} must be 1-40 letters, digits, '.', '_' or '-', "
                      "starting with a letter or digit")
    return value


def _unit_changes(args: argparse.Namespace) -> dict:
    """The fields `unit set` was given, each validated; nothing here reads the database."""
    changes: dict = {}
    if args.master_issue is not None:
        changes["master_issue"] = _one_line("master-issue", args.master_issue, True)
        if not _ISSUE_REF.match(changes["master_issue"]):
            raise Refused(f"--master-issue must be an issue number or owner/repo#N, got "
                          f"{args.master_issue!r}")
    if args.head_sha is not None:
        changes["head_sha"] = _one_line("head-sha", args.head_sha, True)
        if not _SHA.match(changes["head_sha"]):
            raise Refused(f"--head-sha must be 7-40 lowercase hex digits, got {args.head_sha!r}")
    if args.lines is not None:
        changes["lines"] = args.lines  # the range is the table's rule
    if args.step is not None:
        match = _STEP.match(args.step.strip())  # the range is the table's rule, not ours
        if not match:
            raise Refused(f"--step must be N/M, got {args.step!r}")
        changes["step_n"], changes["step_of"] = int(match[1]), int(match[2])
    if args.review is not None:
        changes["review"] = args.review  # the table decides which moves are legal
    if args.status is not None:
        if args.status in CLOSED:
            raise Refused(f"--status {args.status} is not set by hand: run "
                          f"`unit {'close' if args.status == 'landed' else 'drop'} <unit>`")
        if args.status not in UNIT_STATUSES:
            raise Refused(f"unknown --status {args.status!r}; one of "
                          f"{', '.join(s for s in UNIT_STATUSES if s not in CLOSED)}")
        changes["status"] = args.status
    for flag, column, cap in (("worktree", "worktree", MAX_FIELD), ("branch", "branch", MAX_FIELD),
                              ("model", "model", MAX_FIELD), ("next", "next_action", MAX_LINE),
                              ("blocked-on", "blocked_on", MAX_LINE)):
        value = getattr(args, flag.replace("-", "_"))
        if value is not None:
            changes[column] = _one_line(flag, value, True, cap)
    if "branch" in changes and re.search(r"\s", changes["branch"]):
        raise Refused("--branch must not contain whitespace")
    _no_secrets(changes, {"next_action": "next"}, paths=("worktree", "branch", "model"))
    return changes


def _merge_unit(unit: str, current: sqlite3.Row | None, changes: dict) -> dict:
    """The row `unit set` would write. What makes a row legal is the table's business."""
    if current is None:
        row = {c: None for c in _UNIT_COLUMNS}
        row.update(status="running", lines=1)
    else:
        if current["status"] in CLOSED:
            raise Refused(f"unit {unit!r} is closed ({current['status']}); start a new unit name")
        row = {c: current[c] for c in _UNIT_COLUMNS}
    row.update(changes)
    if row["status"] not in BLOCKING and "blocked_on" not in changes:
        row["blocked_on"] = None  # leaving a blocked status clears what it waited on
    return row


_UNIT_MESSAGES = {name: message for name, _, message in _UNIT_RULES}


def _table_refusal(unit: str, exc: sqlite3.IntegrityError) -> Exception:
    """The table refused a row: say why in the flags' words. An error we cannot read stays itself."""
    rule = re.match(r"CHECK constraint failed: (\w+)", str(exc))
    if rule and rule[1] in _UNIT_MESSAGES:
        return Refused(f"unit {unit!r}: {_UNIT_MESSAGES[rule[1]]}")
    column = re.match(r"NOT NULL constraint failed: units\.(\w+)", str(exc))
    if column:
        return Refused(f"new unit {unit!r} needs --{column[1].replace('_', '-')}")
    return exc


def _step_text(row) -> str:
    return f"{row['step_n']}/{row['step_of']}" if row["step_n"] is not None else "-"


def unit_line(row: sqlite3.Row) -> str:
    """One unit as `unit list` prints it (the session-start hook shows the same line)."""
    parts = [f"{row['unit']:<12}", f"{row['status']:<18}", f"{_step_text(row):<5}",
             f"issue {row['master_issue']}", row["branch"], row["worktree"]]
    if row["pr"]:
        parts.append(f"pr {row['pr']}")
    if row["head_sha"]:
        parts.append(f"commit {row['head_sha'][:7]}")
    if row["review"] in ("needed", "bounced"):
        parts.append(f"review {row['review']}")
    if row["blocked_on"]:
        parts.append(f"blocked on: {row['blocked_on']}")
    if row["next_action"]:
        parts.append(f"next: {row['next_action']}")
    return "  ".join(parts)


def cmd_unit_set(args: argparse.Namespace) -> int:
    unit = _unit_name(args.unit)
    changes = _unit_changes(args)
    with transaction(_db_path(args)) as conn:
        current = conn.execute("SELECT * FROM units WHERE unit = ?", (unit,)).fetchone()
        row = _merge_unit(unit, current, changes)
        if current is None and row["master_issue"]:  # a spawn: the run for its goal may forbid it
            why = govloop.admit(conn, govloop.issue_number(row["master_issue"]), datetime.now(timezone.utc))
            if why:
                raise Refused(f"new unit {unit!r}: {why}")
        try:
            if current is None:
                conn.execute(f"INSERT INTO units (unit, {', '.join(_UNIT_COLUMNS)}, updated_at)"
                             f" VALUES (?, {', '.join('?' for _ in _UNIT_COLUMNS)}, ?)",
                             (unit, *(row[c] for c in _UNIT_COLUMNS), _now()))
            else:
                conn.execute(f"UPDATE units SET {', '.join(c + ' = ?' for c in _UNIT_COLUMNS)},"
                             " updated_at = ? WHERE unit = ?",
                             (*(row[c] for c in _UNIT_COLUMNS), _now(), unit))
        except sqlite3.IntegrityError as exc:
            raise _table_refusal(unit, exc) from exc
    print(f"govlog: unit {unit} {'created' if current is None else 'updated'} "
          f"({row['status']}, step {_step_text(row)})")
    return 0


def cmd_unit_get(args: argparse.Namespace) -> int:
    with transaction(_db_path(args)) as conn:
        row = conn.execute("SELECT * FROM units WHERE unit = ?", (args.unit,)).fetchone()
    if row is None:
        raise Refused(f"no unit {args.unit!r}")
    if args.json:
        print(json.dumps(dict(row), indent=2, ensure_ascii=False))
    else:
        for key, value in dict(row).items():
            print(f"{key}: {'' if value is None else value}")
    return 0


def cmd_unit_list(args: argparse.Namespace) -> int:
    where = "" if args.all else f" WHERE status NOT IN ({quoted(CLOSED)})"
    with transaction(_db_path(args)) as conn:
        rows = conn.execute(f"SELECT * FROM units{where} ORDER BY updated_at, unit").fetchall()
    if args.json:
        print(json.dumps([dict(r) for r in rows], indent=2, ensure_ascii=False))
        return 0
    if not rows:
        print("No open units." if not args.all else "No units.")
    for row in rows:
        print(unit_line(row))
    return 0


def _finish_unit(args: argparse.Namespace, status: str) -> int:
    """Close a unit as `status` (landed or dropped); its row stays until a prune drops it."""
    verb = "closed" if status == "landed" else "dropped"
    with transaction(_db_path(args)) as conn:
        row = conn.execute("SELECT status FROM units WHERE unit = ?", (args.unit,)).fetchone()
        if row is None:
            raise Refused(f"no unit {args.unit!r}")
        if row["status"] == status:
            print(f"govlog: unit {args.unit} was already {verb}")
            return 0
        if row["status"] in CLOSED:
            raise Refused(f"unit {args.unit!r} is {row['status']}, so it cannot be {verb}")
        if status == "landed" and row["status"] == "bounced":
            raise Refused(f"unit {args.unit!r} was bounced by its review: republish its fix before it closes")
        try:
            conn.execute("UPDATE units SET status = ?, next_action = NULL, blocked_on = NULL,"
                         " updated_at = ? WHERE unit = ?", (status, _now(), args.unit))
        except sqlite3.IntegrityError as exc:
            raise _table_refusal(args.unit, exc) from exc
    print(f"govlog: unit {args.unit} {verb}")
    return 0


def cmd_unit_pr(args: argparse.Namespace) -> int:
    """The goal PR is open: gh says so, and every unit of the goal then names it (govloop.opened)."""
    goal, number = govloop.issue_number(args.goal), args.pr.lstrip("#")
    if not _ISSUE_REF.match(args.goal) or not number.isdigit():
        raise Refused(f"--goal is an issue number or owner/repo#N and --pr a PR number, got {args.goal!r} and {args.pr!r}")
    try:  # outside the log's lock: gh may be slow
        found = govloop.gh_json(["pr", "view", number, "--json", "state,headRefName"], govrun.repo(args)) or {}
    except govloop.Unavailable as exc:
        raise Refused(f"gh could not read PR #{number}, so it stays unverified and nothing was recorded: {exc}")
    if found.get("state") != "OPEN" or not str(found.get("headRefName")).startswith(f"goal/{goal}-"):
        raise Refused(f"PR #{number} is {found.get('state')} on {found.get('headRefName')}, not an open PR of goal/{goal}-<slug>")
    with transaction(_db_path(args)) as conn:
        stamped = govloop.opened(conn, goal, number, datetime.now(timezone.utc))
    print(f"govlog: goal {goal}'s PR #{number} recorded on {len(stamped)} unit(s): {', '.join(stamped)}")
    return 0


# --- CLI -----------------------------------------------------------------------


_KIT = SimpleNamespace(transaction=transaction, db_path=_db_path, one_line=_one_line, no_secrets=_no_secrets,
                       log_line=log_line, now=_now, report=govreport.report, max_quote=MAX_QUOTE,
                       close_merged=govrecord.close_merged)


def _build_parser() -> argparse.ArgumentParser:
    # --db is accepted before or after the subcommand; SUPPRESS keeps a
    # subparser's absent --db from overwriting one given up front.
    db_flag = argparse.ArgumentParser(add_help=False)
    db_flag.add_argument("--db", default=argparse.SUPPRESS, metavar="FILE",
                         help="log file (default: $GOVLOG_DB, else "
                              "~/.local/share/loom-governor/log.sqlite)")
    parser = argparse.ArgumentParser(
        prog="govlog.py", parents=[db_flag], description=__doc__.split("\n\n")[0],
        epilog="Process and why: docs/protocols/module-routine.md, Sittings and runs.")
    sub = parser.add_subparsers(dest="command", required=True)

    add = sub.add_parser("add", parents=[db_flag], help="log one entry")
    add.add_argument("--project", required=True, help="the session's project, e.g. loom, oka")
    add.add_argument("--kind", required=True, metavar="KIND", help="|".join(KINDS))
    add.add_argument("--summary", required=True,
                     help=f"a plain sentence on one line, no secrets: up to {govloop.MAX_RECORD} characters for a ruling or "
                          f"an escalation (the record), {govloop.MAX_NOTE} for an outcome, finding, deviation or blocker (a note)")
    add.add_argument("--ref", help="a PR, issue, unit or file: where the matter is tracked (required for a note)")
    add.add_argument("--severity", default="info", metavar="SEVERITY",
                     help="|".join(SEVERITIES) + " (default info)")
    add.add_argument("--session", help="which session logged it")
    add.add_argument("--by", metavar="AUTHOR", help="a ruling's author: " + "|".join(AUTHORS) + " (default governor)")
    add.add_argument("--quote", metavar="WORDS", help=f"the maintainer's own words, verbatim (up to {MAX_QUOTE} "
                                                       "characters; required with --by maintainer)")
    # Dropped flags stay parseable so a stale habit gets a pointer, not a usage dump.
    add.add_argument("--detail", help=argparse.SUPPRESS)
    add.add_argument("--detail-file", help=argparse.SUPPRESS)
    add.set_defaults(func=cmd_add)

    review = sub.add_parser("review", parents=[db_flag],
                            help="print unreviewed entries as Markdown")
    review.add_argument("--project")
    review.add_argument("--for", dest="for_", choices=("maintainer",),
                        help="the sitting's brief in plain sentences: what needs the maintainer, their rulings in force, open problems")
    review.add_argument("--repo", metavar="DIR", help="the main checkout, for --for maintainer (default: this script's)")
    review.add_argument("--all", action="store_true", help="include reviewed and struck entries")
    review.add_argument("--mark", action="store_true",
                        help="stamp reviewed_at on the unreviewed entries printed (an urgent one only with --by maintainer)")
    review.add_argument("--by", choices=AUTHORS, default="governor",
                        help="who read them, with --mark (default governor): only the maintainer clears an urgent entry")
    review.set_defaults(func=cmd_review)

    lst = sub.add_parser("list", parents=[db_flag], help="list entries, oldest first")
    lst.add_argument("--project")
    lst.add_argument("--since", metavar="YYYY-MM-DD", help="entries from this UTC date on")
    lst.add_argument("--json", action="store_true")
    lst.add_argument("--all", action="store_true", help="include struck entries, marked")
    lst.set_defaults(func=cmd_list)

    strike = sub.add_parser("strike", parents=[db_flag], help="mark one entry struck (a goal end's prune deletes it, after saving it in the report)")
    strike.add_argument("id", type=int, help="the entry's id (`list` prints it)")
    strike.add_argument("--reason", required=True, help=f"why, one line of {MAX_LINE} characters or fewer")
    strike.add_argument("--by", required=True, choices=AUTHORS,
                        help="who strikes; a ruling attributed to the maintainer takes only their strike")
    strike.set_defaults(func=cmd_strike)

    prune = sub.add_parser("prune", parents=[db_flag],
                           help="delete reviewed or struck entries and closed units from before a date")
    prune.add_argument("--before", required=True, metavar="YYYY-MM-DD",
                       help="UTC date; unreviewed entries are always kept")
    prune.add_argument("--project", help="entries of this project only (units are left alone)")
    prune.set_defaults(func=cmd_prune)

    unit = sub.add_parser("unit", help="a worker's resume checkpoint: set, get, list, pr, run, verify, close, drop")
    usub = unit.add_subparsers(dest="unit_command", required=True)

    uset = usub.add_parser("set", parents=[db_flag],
                           help="create a unit, or update the fields given (a bare set touches it)")
    uset.add_argument("unit", help="the unit's name, unique across projects, e.g. A6a")
    uset.add_argument("--master-issue", help="its master issue: N or owner/repo#N")
    uset.add_argument("--worktree", help="the worktree path")
    uset.add_argument("--branch")
    uset.add_argument("--model", help="the worker's model, e.g. sonnet-5.5")
    uset.add_argument("--step", metavar="N/M", help="step N of M")
    uset.add_argument("--lines", type=int, help="the checklist lines it covers (default 1): the cost baseline")
    uset.add_argument("--status", metavar="STATUS",
                      help="|".join(s for s in UNIT_STATUSES if s not in CLOSED)
                           + " (default running; `unit close` and `unit drop` end a unit)")
    uset.add_argument("--next", help=f"the next action, one line of {MAX_LINE} characters or fewer")
    uset.add_argument("--blocked-on", help="what a blocked or waiting-maintainer unit waits for")
    uset.add_argument("--head-sha", help="the unit's commit on the goal branch, 7-40 hex digits (a judge's row: the commit it reads)")
    uset.add_argument("--review", choices=govloop.REVIEWS, help="the door's verdict (none|needed), required with --status published; "
                      "a needed review ends with clean, or with bounced and --status bounced")
    uset.set_defaults(func=cmd_unit_set)

    uget = usub.add_parser("get", parents=[db_flag], help="print one unit")
    uget.add_argument("unit")
    uget.add_argument("--json", action="store_true")
    uget.set_defaults(func=cmd_unit_get)

    ulist = usub.add_parser("list", parents=[db_flag], help="list open units, oldest update first")
    ulist.add_argument("--all", action="store_true", help="include closed units")
    ulist.add_argument("--json", action="store_true")
    ulist.set_defaults(func=cmd_unit_list)

    uclose = usub.add_parser("close", parents=[db_flag],
                             help="the unit's commit is on the goal branch and nothing is owed (needs its --head-sha and its review done)")
    uclose.add_argument("unit")
    uclose.set_defaults(func=lambda args: _finish_unit(args, "landed"))

    upr = usub.add_parser("pr", parents=[db_flag, govrun.repo_flag()],
                          help="the goal PR is open (gh must say so): every unit of the goal names it")
    upr.add_argument("--goal", required=True, help="the goal issue: N or owner/repo#N")
    upr.add_argument("--pr", required=True, metavar="N", help="the goal PR's number")
    upr.set_defaults(func=cmd_unit_pr)

    udrop = usub.add_parser("drop", parents=[db_flag],
                            help="the unit is abandoned before its commit reaches the goal branch")
    udrop.add_argument("unit")
    udrop.set_defaults(func=lambda args: _finish_unit(args, "dropped"))

    govrun.register(sub, usub, db_flag, _KIT)
    govreport.register(sub, db_flag, _KIT)
    govrecord.register(sub, db_flag, _KIT)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        return args.func(args)
    except Refused as exc:
        print(f"govlog: refused: {exc}", file=sys.stderr)
        return 1
    except (sqlite3.Error, OSError) as exc:
        print(f"govlog: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

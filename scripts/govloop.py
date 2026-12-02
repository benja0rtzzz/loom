#!/usr/bin/env python3
"""govloop -- the goal loop's rules, over govlog's SQLite file (docs/protocols/goal-loop.md).

govlog.py owns the file, its schema version and the CLI; this module is what the loop
adds: the `runs` marker the Stop hook reads (`stop_reason`), `worker_runs` and the
efficiency check, the budget breaker (`limits`, `resume`) with its tracked resume
prompt, and the reconciler behind `unit verify` (`inspect`, `judge`). It takes a
sqlite3 connection, opens no database, and keeps no state between calls. Stdlib only,
Python 3.9+: govlog runs by its shebang under the system python3.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median

import tracker  # the doors' reading of a goal body; stdlib only, so it runs under the system python3 too

# A goal lands as one local commit once every unit is closed (ADR 0015). published: a unit's commit is on the goal branch. bounced: its review found something.
UNIT_STATUSES = ("running", "blocked", "waiting-maintainer", "published", "bounced", "landed", "dropped")
CLOSED = ("landed", "dropped")  # landed: its commit is on the goal branch and nothing is owed. dropped: abandoned
BLOCKING = ("blocked", "waiting-maintainer")  # the statuses that name what they wait on
REVIEWS = ("none", "needed", "clean", "bounced")  # the door's verdict on a published unit's commit, then a needed review's outcome

# The log's two classes, by kind (goal-loop.md, The record and the notes). A record entry is what the maintainer decided
# or must decide; a note is the governor's working log. The class sets the length of an entry's text and whether it
# needs a ref: the table does not (rows migrated from before the classes keep their text), `add` does.
RECORD = ("ruling", "escalation")
NOTES = ("outcome", "finding", "deviation", "blocker")
MAX_RECORD, MAX_NOTE = 400, 300  # characters of an entry's text, by class
# What outlives a goal's end: a finding, blocker or escalation not yet struck or resolved is open, and a ruling not
# yet struck or resolved (homed) is in force. An urgent entry the maintainer has neither read nor struck waits, whatever
# its kind or resolution (`waiting`). Everything else is deleted there, after the report saves it. Three predicates over
# entries: CARRIED (open or in force), WAITING, and KEPT, which the prunes and the report's Carried section read.
CARRIED = "struck_at IS NULL AND resolved_at IS NULL AND kind IN ('finding', 'blocker', 'escalation', 'ruling')"
WAITING = "severity = 'urgent' AND reviewed_at IS NULL AND struck_at IS NULL"
KEPT = f"(({CARRIED}) OR ({WAITING}))"

# The maintainer's numbers (goal-loop.md); tests/test_goal_docs.py keeps that text in step.
BOUNCES, SAME_SIGNATURE, DRY_RUNS, COST_FACTOR, BASELINE = 3, 2, 4, 3, 3  # the efficiency check
LIMITS = {"five-hour": 100, "weekly": 100, "context": 80}  # percent used that pauses a run: a plan window's is its hard limit
WINDOWS = {"five-hour": timedelta(hours=5), "weekly": timedelta(days=7)}  # a plan window's length
RESUME_DELAY = timedelta(minutes=5)  # a resume is the window's reset plus this
FRESH = timedelta(minutes=45)  # a running unit silent for longer may have lost its worker to a restart
CHAIN = 5  # Stop-hook continuations in a row before the turn is allowed to end
RESUME_PROMPT = "scripts/resume-prompt.md"
LIMIT_STOPPED = "stopped by the plan's hard limit"  # the signature of a failed worker run the plan, not its work, ended
STOP_REASONS = ("demo-ready", "tripped", "done")
NO_PROGRESS = "no worker ran since the last automatic resume: another would only repeat it"
FIT_CHECK_SECONDS = 600  # a bound on the goal-end check of the harm fit, which reads rows from the code-index database


class Refused(Exception):
    """A request the loop will not carry out; govlog's main() prints it and exits 1."""


class Unavailable(Exception):
    """gh could not answer: a claim that needs it stays unverified."""


def quoted(values) -> str:
    return ", ".join(repr(v) for v in values)


def entry_cap(kind: str) -> int:
    """The longest text an entry of this kind holds."""
    return MAX_RECORD if kind in RECORD else MAX_NOTE


def status(row) -> str:
    """Where an entry stands: struck, or resolved (a finding or blocker closed, a ruling homed, an escalation
    answered), or still open (a finding, blocker or escalation) or in force (a ruling); an outcome or deviation is
    only noted. Read from the row's columns alone."""
    if row["struck_at"]:
        return "struck"
    if row["resolved_at"]:
        return {"ruling": "homed", "escalation": "answered"}.get(row["kind"], "closed")
    return {"ruling": "in force", "outcome": "noted", "deviation": "noted"}.get(row["kind"], "open")


def resolution(row) -> str:
    """A resolved entry's line: "closed by #N", "homed in docs/x.md", "answered by ruling 91"."""
    return {"ruling": "homed in", "escalation": "answered by ruling"}.get(row["kind"], "closed by") + f" {row['resolved_by']}"


def standing(row) -> str:
    """`status`, and for a resolved entry what resolved it: how the session start and the sitting show an urgent one."""
    return resolution(row) if row["resolved_at"] and not row["struck_at"] else status(row)


def waiting(conn, project: str | None = None) -> list:
    """The urgent entries that wait for the maintainer: unread and unstruck, whatever their resolution. A citation or an
    answer never clears one, so the governor cannot clear its own stop: only the maintainer's reading or strike does. The
    resume gate, the session start and the sitting all read this one definition. Oldest first."""
    return conn.execute(f"SELECT * FROM entries WHERE {WAITING}" + (" AND project = ?" if project else "")
                        + " ORDER BY created_at, id", [project] if project else []).fetchall()


# The rules a row must satisfy, each with the message the CLI prints when the table refuses
# it (the table states a rule once; the CLI only translates its error).
_RULES = (
    ("paused_has_resume", "(state = 'paused') = (resume_at IS NOT NULL AND prompt_sha IS NOT NULL)",
     "a paused run records its resume time and the resume prompt's hash"),
    ("signature_iff_failed", "(outcome = 'landed') = (signature IS NULL)",
     "a bounced or failed run needs --signature (what went wrong, a few words), and a landed run takes none"),
    ("lines_positive", "lines >= 1", "a unit covers at least one checklist line"),
    ("minutes_nonnegative", "minutes >= 0", "--minutes must be 0 or more"),
)
_MESSAGES = {name: message for name, _, message in _RULES}
_SQL = {name: sql for name, sql, _ in _RULES}

# One row per goal: the run marker the Stop hook reads. `one_pending_resume` makes a
# second pending resume unspellable. `auto_resumes` counts the resumes since the last
# sitting, a statistic and no cap: a run keeps resuming until its goal is ready to demo, and
# stops on its breakers, one of them being no progress (`worker_runs_at_resume`: how many worker
# runs the goal had when the last resume happened, null before the first).
RUNS = f"""
CREATE TABLE runs (
    goal         TEXT PRIMARY KEY,
    session      TEXT NOT NULL,
    state        TEXT NOT NULL CONSTRAINT known_state CHECK (state IN ('active', 'paused', 'stopped', 'consolidating')),
    reason       TEXT,
    started_at   TEXT NOT NULL,
    resume_at    TEXT,
    prompt_sha   TEXT,
    auto_resumes INTEGER NOT NULL DEFAULT 0,
    worker_runs_at_resume INTEGER,
    verified_at  TEXT,
    chain        INTEGER NOT NULL DEFAULT 0,
    last_digest  TEXT,
    updated_at   TEXT NOT NULL,
    CONSTRAINT paused_has_resume CHECK ({_SQL['paused_has_resume']})
)"""
# What a worker run cost and how it ended: the efficiency check reads only this table.
WORKER_RUNS = f"""
CREATE TABLE worker_runs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    unit         TEXT NOT NULL,
    master_issue TEXT NOT NULL,
    ended_at     TEXT NOT NULL,
    outcome      TEXT NOT NULL CONSTRAINT known_outcome CHECK (outcome IN ('landed', 'bounced', 'failed')),
    minutes      INTEGER NOT NULL CONSTRAINT minutes_nonnegative CHECK ({_SQL['minutes_nonnegative']}),
    lines        INTEGER NOT NULL CONSTRAINT lines_positive CHECK ({_SQL['lines_positive']}),
    signature    TEXT,
    CONSTRAINT signature_iff_failed CHECK ({_SQL['signature_iff_failed']})
)"""
RUNS_INDEX = "CREATE UNIQUE INDEX one_pending_resume ON runs (state) WHERE state = 'paused'"
SCHEMA = (RUNS, RUNS_INDEX, WORKER_RUNS, "CREATE INDEX worker_runs_goal ON worker_runs (master_issue, id)")


def refusal(exc: sqlite3.IntegrityError, who: str = "") -> Exception:
    """The table refused a row: say why in the flags' words. An error we cannot read stays itself."""
    text = str(exc)
    for name, message in _MESSAGES.items():
        if f"CHECK constraint failed: {name}" in text:
            return Refused(f"{who}{message}")
    if "UNIQUE constraint failed: runs.state" in text:
        return Refused("a resume is already pending: one at a time (`run status` says when)")
    return exc


# --- times and names ---------------------------------------------------------------------


def stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(text: str) -> datetime:
    """An instant with a Z or an offset; a naive time would be a guess about the zone."""
    try:
        moment = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        raise Refused(f"{text!r} is not a time: give it as 2026-10-05T14:00:00Z, or with an offset")
    if moment.tzinfo is None:
        raise Refused(f"{text!r} has no zone: end it with Z or an offset such as +02:00")
    return moment.astimezone(timezone.utc)


def issue_number(ref: str) -> str:
    return ref.rsplit("#", 1)[-1]


# --- the efficiency check -------------------------------------------------------------------


def efficiency(conn: sqlite3.Connection, goal: str) -> list:
    """Why the goal's run must stop now; [] means below every limit (then re-plan with a
    changed approach, never the same attempt twice). Runs from before the run's start (the
    last sitting) are history for the first three; the cost baseline is the whole goal. A paused
    run whose last resume was followed by no worker run is stopped too: with no cap on resumes,
    resuming again would repeat a resume that did nothing."""
    rows = conn.execute("SELECT * FROM worker_runs WHERE master_issue = ? ORDER BY id", (goal,)).fetchall()
    run = conn.execute("SELECT started_at, state, worker_runs_at_resume FROM runs WHERE goal = ?", (goal,)).fetchone()
    ran = [r for r in rows if r["signature"] != LIMIT_STOPPED]  # a limit-stopped worker is a worker that ran, and no check's failure
    recent = [r for r in ran if run is None or r["ended_at"] >= run["started_at"]]
    why = [f"unit {u} bounced {n} times" for u, n in sorted(
        Counter(r["unit"] for r in recent if r["outcome"] == "bounced").items()) if n >= BOUNCES]
    why += [f"failure signature {s!r} seen {n} times" for s, n in sorted(
        Counter(r["signature"] for r in recent if r["signature"]).items()) if n >= SAME_SIGNATURE]
    last = recent[-DRY_RUNS:]
    if len(last) == DRY_RUNS and not any(r["outcome"] == "landed" for r in last):
        why.append(f"no checklist line landed in the last {DRY_RUNS} worker runs")
    if run is not None and run["state"] == "paused" and run["worker_runs_at_resume"] is not None \
            and len(rows) <= run["worker_runs_at_resume"]:
        why.append(NO_PROGRESS)
    spent: dict = {}  # unit -> [minutes, lines, landed]
    for r in ran:
        entry = spent.setdefault(r["unit"], [0, r["lines"], False])
        entry[0] += r["minutes"]
        entry[1] = r["lines"]
        entry[2] = entry[2] or r["outcome"] == "landed"
    done = [m / n for m, n, landed in spent.values() if landed]
    if len(done) >= BASELINE and median(done) > 0:
        base = median(done)
        why += [f"unit {u} spent {m} min on {n} line(s), over {COST_FACTOR}x the goal's median of {base:g} min a line"
                for u, (m, n, landed) in sorted(spent.items()) if not landed and m / n > COST_FACTOR * base]
    return why


# --- the run marker ------------------------------------------------------------------------


def _run(conn, goal: str):
    run = conn.execute("SELECT * FROM runs WHERE goal = ?", (goal,)).fetchone()
    if run is None:
        raise Refused(f"no run for goal {goal}: `govlog.py run start --goal {goal}` begins one")
    return run


OPEN_UNITS = f"SELECT * FROM units WHERE status NOT IN ({quoted(CLOSED)}) ORDER BY unit"


def open_units(conn, goal: str) -> list:
    return [r for r in conn.execute(OPEN_UNITS).fetchall() if issue_number(r["master_issue"]) == goal]


def goal_units(conn, goal: str) -> list:
    """The goal's rows that put a commit on its branch or may yet: every status but dropped, closed ones too."""
    return [r for r in conn.execute("SELECT * FROM units WHERE status != 'dropped' ORDER BY unit").fetchall()
            if issue_number(r["master_issue"]) == goal]


def start(conn, goal: str, session: str, now: datetime) -> str:
    """Begin (or take over) the goal's run at a sitting: the automatic-resume count restarts."""
    if not session:
        raise Refused("no session id: it comes from $CLAUDE_CODE_SESSION_ID, or pass --session")
    old = conn.execute("SELECT state, resume_at FROM runs WHERE goal = ?", (goal,)).fetchone()
    conn.execute("INSERT OR REPLACE INTO runs (goal, session, state, started_at, updated_at)"
                 " VALUES (?, ?, 'active', ?, ?)", (goal, session, stamp(now), stamp(now)))
    pending = f"; cancel the scheduled resume for {old['resume_at']}" if old and old["state"] == "paused" else ""
    return f"run for goal {goal} started{pending}; `unit verify` before the first spawn"


def unticked(body: str) -> list:
    """The unticked boxes of a goal issue, read as its doors read them (tracker.py): the task lines under `## Checklist`, outside code fences."""
    return [line for _, line in tracker.checklist_items(body) if line[line.index("[") + 1] == " "]


def stop(conn, goal: str, reason: str, issue: dict, now: datetime) -> tuple:
    """End the run for a reason the board and GitHub back, never one the governor only asserts. Ending a pause
    drops its resume time and prompt hash: the table keeps them only while paused. Returns (entry kind, severity,
    summary line) to log in the same transaction; it names the run, as govlog drops a line the board holds."""
    run = _run(conn, goal)
    who = f"goal {goal} (run {run['started_at']})"
    state, kind, severity = "stopped", "outcome", "notice"
    if reason == "tripped":
        why = efficiency(conn, goal)
        if not why:
            raise Refused("the efficiency check has not tripped: re-plan with a changed approach instead")
        kind, severity, line = "escalation", "urgent", f"{who}: efficiency check tripped: {why[0]}"
    elif reason == "demo-ready":
        left = [r["unit"] for r in open_units(conn, goal)]
        ticks = unticked(issue.get("body", ""))
        if left or ticks:
            raise Refused(f"not demo-ready: open units {', '.join(left) or 'none'}; "
                          f"{len(ticks)} unticked checklist line(s) on #{goal}")
        line = f"{who} is demo-ready: every unit closed and every checklist line ticked"
    elif reason == "done":
        if issue.get("state") != "CLOSED":
            raise Refused(f"#{goal} is still open: the maintainer closes it at demo acceptance")
        state, line = "consolidating", f"{who} closed: the memory consolidation pass runs next"
    else:
        raise Refused(f"unknown --reason {reason!r}; one of {', '.join(STOP_REASONS)}")
    conn.execute("UPDATE runs SET state = ?, reason = ?, resume_at = NULL, prompt_sha = NULL, last_digest = NULL,"
                 " updated_at = ? WHERE goal = ?", (state, reason, stamp(now), run["goal"]))
    return kind, severity, line


def fit_finding(code: int | None, output: str) -> str | None:
    """The line the goal-end check of the harm fit logs (`danger_calibrate.py --check`, run by `run stop
    --reason done`), or None when the fit holds. `code` is the check's exit status, None when it could not
    run. A disagreement is a log line and nothing else: a landing never blocks on the fit (module-routine.md)."""
    if code == 0:
        return None
    if code is None:
        return f"harm fit not checked: {output or 'the check could not run'}; run scripts/danger_calibrate.py --check"
    problems = [line for line in output.splitlines() if line.strip()]
    return f"harm fit disagrees with its counts or the retained rows ({len(problems)} problem(s)); run scripts/danger_calibrate.py --check"


def limits(conn, goal: str, readings: dict, resets: dict, prompt_sha, now: datetime) -> dict:
    """The budget breaker. `readings` are percentages the governor read from the app (a subset of
    LIMITS), `resets` the window reset times; nothing here reads usage itself. A reading at its
    limit pauses the run until the latest reset plus RESUME_DELAY, and a plan window's limit is its hard
    100%: a run spends the plan, with no earlier pause and no cap on its workers."""
    for name, percent in readings.items():
        if not 0 <= percent <= 100:
            raise Refused(f"--{name} is a percentage between 0 and 100, got {percent}")
    for name, span in WINDOWS.items():
        if name in readings and name not in resets:
            raise Refused(f"--{name} needs --{name}-reset: when that window resets, as the plan page shows it")
        if name in resets and not timedelta(0) <= resets[name] - now <= span:
            raise Refused(f"--{name}-reset must fall within the next {span} (now {stamp(now)}): check the zone")
    run = _run(conn, goal)
    if run["state"] != "active":
        raise Refused(f"the run for goal {goal} is {run['state']}, not active")
    hit = [(name, readings[name]) for name in LIMITS if readings.get(name, -1) >= LIMITS[name]]
    if hit:
        resume_at = max(resets.get(name, now) for name, _ in hit) + RESUME_DELAY
        why = ", ".join(f"{name} {percent}% >= {LIMITS[name]}%" for name, percent in hit)
        try:
            conn.execute("UPDATE runs SET state = 'paused', reason = ?, resume_at = ?, prompt_sha = ?,"
                         " verified_at = NULL, chain = 0, updated_at = ? WHERE goal = ?",
                         (why, stamp(resume_at), prompt_sha(), stamp(now), goal))
        except sqlite3.IntegrityError as exc:
            raise refusal(exc) from exc
        return {"action": "pause", "why": why, "resume_at": stamp(resume_at), "stuck": efficiency(conn, goal)}
    return {"action": "ok"}


def resume(conn, session: str, prompt_sha: str, urgent: int, now: datetime) -> tuple:
    """The scheduled resume, or refuse it: (goal, line to log). `urgent` counts the unreviewed
    urgent entries. No count of resumes refuses one: the run stops on its breakers (a tripped
    efficiency check, which includes a resume that ran no worker; a limit; an urgent entry) and
    ends when its goal is ready to demo."""
    if not session:
        raise Refused("no session id: it comes from $CLAUDE_CODE_SESSION_ID, or pass --session")
    run = conn.execute("SELECT * FROM runs WHERE state = 'paused'").fetchone()
    if run is None:
        raise Refused("no run is paused: there is nothing to resume")
    if now < parse(run["resume_at"]) - timedelta(minutes=1):
        raise Refused(f"the pause lasts until {run['resume_at']}: a resume before it spends the window")
    if urgent:
        raise Refused(f"{urgent} urgent entr{'y' if urgent == 1 else 'ies'} wait for the maintainer: "
                      "no automatic resume (`govlog.py review` shows them)")
    if prompt_sha != run["prompt_sha"]:
        raise Refused(f"{RESUME_PROMPT} changed since the pause: an unattended run starts only from the text "
                      "the maintainer's tree holds")
    why = efficiency(conn, run["goal"])
    if why:
        raise Refused(f"the efficiency check has tripped ({why[0]}): record it with `run stop --reason tripped`; "
                      "only the maintainer's `run start` begins the loop again")
    seen = conn.execute("SELECT count(*) FROM worker_runs WHERE master_issue = ?", (run["goal"],)).fetchone()[0]
    try:
        conn.execute("UPDATE runs SET state = 'active', session = ?, reason = NULL, resume_at = NULL,"
                     " prompt_sha = NULL, auto_resumes = auto_resumes + 1, worker_runs_at_resume = ?,"
                     " verified_at = NULL, chain = 0, last_digest = NULL, updated_at = ? WHERE goal = ?",
                     (session, seen, stamp(now), run["goal"]))
    except sqlite3.IntegrityError as exc:
        raise refusal(exc) from exc
    return run["goal"], f"goal {run['goal']} resumed (automatic resume {run['auto_resumes'] + 1}); `unit verify` first"


def current(db: Path, version: int) -> bool:
    """Is the file there, at this schema version? A hook never migrates: one that finds an older
    file stays quiet, and the next govlog command moves it forward."""
    try:
        conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    except sqlite3.Error:
        return False
    try:
        return conn.execute("PRAGMA user_version").fetchone()[0] == version
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def mark_verified(conn, now: datetime) -> None:
    """`unit verify` ran over the whole board: every active run may spawn again."""
    conn.execute("UPDATE runs SET verified_at = ? WHERE state = 'active'", (stamp(now),))


def admit(conn, goal: str):
    """Why a NEW unit of the goal may not be spawned now (None: it may). A goal with no run is
    not governed. The units table is the one place a spawn is recorded, so the refusal lives here."""
    run = conn.execute("SELECT * FROM runs WHERE goal = ?", (goal,)).fetchone()
    if run is None:
        return None
    if run["state"] == "paused":
        return f"the run is paused until {run['resume_at']} ({run['reason']}): no new spawns"
    if run["state"] != "active":
        return f"the run ended ({run['reason']}): only the maintainer's sitting begins another"
    if run["verified_at"] is None:
        return "run `scripts/govlog.py unit verify` first: a run reconciles the board with GitHub before it spawns"
    return None


# --- what the Stop hook says -------------------------------------------------------------------


def actions(rows: list, now: datetime) -> list:
    """What each open unit leaves for the governor to do; a worker still checkpointing is not one. A published unit is the
    governor's to review, close or, once bounced, respawn (ADR 0015). Nor is a review whose reviewer runs: the governor records the
    judge it spawns as a unit of its own, naming the commit it reads (`unit set <name> --status running --head-sha <sha> ...`), and drops it at its report."""
    out = []
    for r in rows:
        said = f" (its next action: {r['next_action']})" if r["next_action"] else ""
        silent = int((now - parse(r["updated_at"])).total_seconds() // 60)
        sha = (r["head_sha"] or "")[:7]
        if r["status"] == "running" and silent * 60 > FRESH.total_seconds():
            out.append(f"unit {r['unit']} has not checkpointed for {silent} min, so a restart may have killed its "
                       f"worker: run `scripts/govlog.py unit verify`, then respawn it from its row, or `unit drop` it if it never published{said}")
        elif r["status"] == "blocked":
            out.append(f"unit {r['unit']} is blocked on {r['blocked_on']}: resolve it, or raise it as "
                       f"waiting-maintainer{said}")
        elif r["status"] == "bounced":
            out.append(f"unit {r['unit']} was bounced by its review: respawn its worker with the findings (`unit set {r['unit']} "
                       f"--status running`); the fix goes up with `scripts/unit.sh {issue_number(r['master_issue'])} --amend`, then "
                       f"`unit set {r['unit']} --status published --head-sha <the fix>`{said}")
        elif r["status"] == "published" and r["review"] == "needed":
            continue  # waits, published, for the goal's one review at its end (ADR 0015): handoff names the units then
        elif r["status"] == "published":
            out.append(f"unit {r['unit']}: its commit {sha} is on the goal branch and no review is owed: close it with "
                       f"`scripts/govlog.py unit close {r['unit']}`{said}")
    return out


LANDED_FORMAT = "--format=%H%x1f%B%x1f%s%x1e"  # sha, body, subject per commit; _lands reads it back


def _lands(log: str | None, goal: str) -> str | None:
    """The sha of the first commit of `log` (LANDED_FORMAT) that lands goal N: subject `goal(#N): ` and a `Goal: N` trailer
    (ADR 0015). Git's own output is read, never a PR."""
    for record in (log or "").split("\x1e"):
        sha, _, rest = record.strip().partition("\x1f")
        body, _, subject = rest.rpartition("\x1f")
        if sha and subject.startswith(f"goal(#{goal}): ") and re.search(rf"^Goal: {goal}$", body, re.M):
            return sha
    return None


def goal_branch(repo: Path, goal: str):
    """The goal's local branch `goal/<N>-<slug>` (ADR 0015), or None when it has none or more than one (the unit door refuses those)."""
    found = (_git(repo, "for-each-ref", "--format=%(refname)", f"refs/heads/goal/{goal}-*") or "").split()
    return found[0].removeprefix("refs/heads/") if len(found) == 1 else None


def awaits_review(r) -> bool:
    """A published unit whose blind review is owed: it waits, published, for the goal's one review at its end (ADR 0015)."""
    return r["status"] == "published" and r["review"] == "needed"


def handoff(conn, goal: str, repo: Path) -> tuple:
    """What a goal with no unit open leaves, as (phase, actions), read from git (`repo` is the main checkout; nothing is fetched):
    `pushed` when origin/main (the local remote-tracking ref) holds the goal's commit, and nothing is owed; `demo` when local main's
    tip is that commit, unpushed: the maintainer's demo, then their push; `review` when every checklist line is ticked and every unit
    closed, the goal is not landed, and its branch exists: one review of the critical parts, then the landing (ADR 0015). Only
    `review` reads the goal issue, through gh; gh unable to answer, or an issue closed, says nothing: the next Stop asks."""
    if _lands(_git(repo, "log", "--grep=Goal:", LANDED_FORMAT, "refs/remotes/origin/main"), goal):
        return "pushed", []
    tip = _lands(_git(repo, "log", "-1", LANDED_FORMAT, "refs/heads/main"), goal)
    if tip:
        return "demo", [f"goal #{goal} is landed locally as {tip[:7]}: lead the maintainer's demo; they push. Record the run first with "
                        f"`scripts/govlog.py run stop --goal {goal} --reason demo-ready`"]
    branch = goal_branch(repo, goal)
    if not goal_units(conn, goal) or branch is None:
        return "", []
    still = open_units(conn, goal)
    if any(not awaits_review(r) for r in still):  # a worker or the maintainer is still on the goal: no review yet, and no gh read
        return "", []
    try:
        read = gh_json(["issue", "view", goal, "--json", "state,body"], repo)
    except Unavailable:
        return "", []
    if read.get("state") == "CLOSED" or unticked(read.get("body") or ""):
        return "", []
    if still:  # the goal's one review reads the critical parts: the published units its review left open (ADR 0015)
        parts = ", ".join(f"unit {r['unit']} (its commit {(r['head_sha'] or '')[:7]})" for r in still)
        return "review", [f"every checklist line of #{goal} is ticked and every other unit is closed, and goal #{goal} is not landed: "
                          f"one blind review reads the critical parts, {parts}; record each outcome with `unit set <unit> --review clean`, "
                          f"or `--review bounced --status bounced`; publish each confirmed fix as a unit, then land with "
                          f"`scripts/land.sh {goal} --outcome \"<line>\"`"]
    return "review", [f"every checklist line of #{goal} is ticked and every unit is closed, and goal #{goal} is not landed: pick the "
                      f"critical parts with `scripts/danger.py outcome --base main --head {branch}`, run one review, publish each "
                      f"confirmed fix as a unit, then land with `scripts/land.sh {goal} --outcome \"<line>\"`"]


def stop_reason(conn, session: str, active: bool, now: datetime, memory, repo: Path):
    """The text for blocking this session's Stop, or None to let the turn end. `active` is the
    event's stop_hook_active: a continuation that moved nothing on the board ends the turn,
    and a chain is capped at CHAIN, so the hook never loops. `memory()` returns the goal-end
    pass's (cap problems, stale references). `repo` is the main checkout that handoff reads the goal's landing from."""
    run = conn.execute("SELECT * FROM runs WHERE session = ? AND state IN ('active', 'consolidating')"
                       " ORDER BY updated_at DESC LIMIT 1", (session,)).fetchone()
    if run is None:
        return None
    goal, chain = run["goal"], run["chain"] if active else 0
    if run["state"] == "consolidating":
        problems, stale = memory()
        todo = [f"goal {goal} is closed: run the memory consolidation pass (the consolidate-memory skill) under "
                f"kinds.toml [memory]; retire what the goal moved into the repo, fix what these name"
                + "".join(f"\n  {s}" for s in stale[:10])] if run["last_digest"] is None else []
        todo += [f"memory is over its caps (kinds.toml [memory]): {p}" for p in problems]
        material = problems
    else:
        rows = open_units(conn, goal)
        tripped = efficiency(conn, goal)
        todo = ([f"the efficiency check tripped ({'; '.join(tripped)}): record it with `scripts/govlog.py run stop "
                 "--reason tripped` (it logs the urgent escalation), then stop"] if tripped else []) + actions(rows, now)
        phase, todo = handoff(conn, goal, repo) if not todo and all(awaits_review(r) for r in rows) else ("", todo)  # nothing owed but the review: its review, landing or demo may be due
        counts = conn.execute("SELECT (SELECT count(*) FROM worker_runs WHERE master_issue = ?),"
                              f" (SELECT count(*) FROM units WHERE status IN ({quoted(CLOSED)}))", (goal,)).fetchone()
        material = [[r["unit"], r["status"], r["step_n"], r["next_action"], r["pr"], r["head_sha"], r["blocked_on"], r["review"]]
                    for r in rows] + [list(counts), tripped, phase]
    digest = hashlib.sha1(json.dumps(material, default=str).encode()).hexdigest()[:16]
    if not todo or (active and digest == run["last_digest"]) or chain >= CHAIN:
        conn.execute("UPDATE runs SET chain = ? WHERE goal = ?", (chain, goal))
        return None
    conn.execute("UPDATE runs SET chain = ?, last_digest = ? WHERE goal = ?", (chain + 1, digest, goal))
    more = f" (+{len(todo) - 1} more: `scripts/govlog.py unit list`)" if len(todo) > 1 else ""
    return f"continue: {todo[0]}{more}"


# --- the goal-end prune --------------------------------------------------------------------------


# A remote that names a host and then `owner/repo`: `scheme://[user@]host[:port]/owner/repo` or scp-like `[user@]host:owner/repo`.
# A path (`/srv/git/acme/widgets.git`, `../widgets`, `file:///...`) names no host, so it names no owner and no repository.
_REMOTE = re.compile(r"^(?:(?:https?|ssh|git|git\+ssh|ssh\+git)://(?:[^/@\s]+@)?[^/@:\s]+(?::\d+)?/|(?:[^/@:\s]+@)?[^/@:\s]+:)"
                     r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$")


def origin_slug(repo: Path):
    """`owner/repo` of the checkout's `origin` remote, read from its git config (the network is never asked), or None
    when it has none or it is a local path (the last two segments of a path are no owner and repository). It is how a
    unit's master issue written `owner/repo#N` is told to be this repository's own."""
    found = _REMOTE.match(_git(repo, "config", "--get", "remote.origin.url") or "")
    return f"{found[1]}/{found[2]}" if found else None


def prunable(conn, project: str, goal: str, cutoff: str, slug) -> tuple:
    """What `run stop --reason done` deletes (goal-loop.md, Goal end), as rows: the project's entries created before
    `cutoff`, and the goal's closed units last touched before it. An entry is deleted when it is done: every outcome and
    deviation, a finding or blocker closed or struck, a ruling homed or struck, an escalation answered or struck; an open
    finding or blocker, a ruling in force or an escalation unanswered stays, whoever read it, and so does any urgent entry
    the maintainer has not read or struck (`waiting`). A
    unit belongs to the goal when its master issue is the bare number or `owner/repo#N` of this repository's origin
    (`slug`, case folded as GitHub folds it); another repository's `#N` never does. Returns (entries, units)."""
    entries = conn.execute(f"SELECT * FROM entries WHERE project = ? AND created_at < ? AND NOT {KEPT} ORDER BY id",
                           (project, cutoff)).fetchall()
    closed = conn.execute(f"SELECT * FROM units WHERE status IN ({quoted(CLOSED)}) AND updated_at < ? ORDER BY unit",
                          (cutoff,)).fetchall()
    own = {goal, f"{slug}#{goal}".casefold()} if slug else {goal}
    return entries, [r for r in closed if r["master_issue"].casefold() in own]


def carried(conn, project: str) -> list:
    """The project's entries that stay after a goal's end (the report lists them as Carried), oldest first: the open findings,
    blockers and escalation entries, the rulings in force, and the urgent entries waiting for the maintainer. `still_open`
    says which of them are open or in force; the others only wait."""
    return conn.execute(f"SELECT *, ({CARRIED}) AS still_open FROM entries WHERE project = ? AND {KEPT} ORDER BY id", (project,)).fetchall()


def prune_read(conn, entries: list, units: list) -> tuple:
    """Delete exactly the rows `prunable` listed, in the transaction that listed them (the saved report names these
    rows). Never a row of `runs` or `worker_runs`, which the efficiency check and later metrics read. Returns
    (entries deleted, units deleted)."""
    conn.executemany("DELETE FROM entries WHERE id = ?", [(r["id"],) for r in entries])
    conn.executemany("DELETE FROM units WHERE unit = ?", [(r["unit"],) for r in units])
    return len(entries), len(units)


# --- unit verify: the board against reality -------------------------------------------------------


def _git(path: Path, *args: str):
    done = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True)
    return done.stdout.strip() if done.returncode == 0 else None


def gh_json(args: list, cwd: Path):
    """`gh <args>` parsed ($GH names the binary, as the doors' tests substitute it): an array of objects for a `list` verb, else one object, each field of the type gh gives it (null is absent) and each label an
    object with a name. Unavailable when gh cannot run, fails, or prints what is not UTF-8, not JSON or not that shape, so a caller reads malformed output as no answer and never crashes on it."""
    types = {"number": int, "title": str, "state": str, "body": str, "createdAt": str, "headRefName": str, "headRefOid": str, "labels": list}
    try:
        done = subprocess.run([os.environ.get("GH", "gh"), *args], cwd=cwd, capture_output=True, text=True, timeout=60)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:  # a ValueError is output UTF-8 cannot decode
        raise Unavailable(str(exc))
    if done.returncode != 0:
        raise Unavailable(done.stderr.strip() or f"gh exited {done.returncode}")
    try:
        found = json.loads(done.stdout or "null")
    except ValueError as exc:
        raise Unavailable(f"gh gave malformed JSON ({exc})")
    if not isinstance(found, list if "list" in args[:2] else dict) or not all(
            isinstance(item, dict) and all(v is None or isinstance(v, types.get(k, object)) for k, v in item.items())
            and all(isinstance(label, dict) and isinstance(label.get("name"), str) for label in item.get("labels") or [])
            for item in (found if isinstance(found, list) else [found])):
        raise Unavailable("gh gave an answer of the wrong shape")
    return found


def main_checkout(path: Path) -> Path:
    common = _git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(common).parent if common else path


def worktree_path(row, repo: Path) -> Path:
    path = Path(row["worktree"])
    return path if path.is_absolute() else repo / path


def judge(row, repo: Path, now: datetime) -> list:
    """The flags the governor must act on for one open row: its worktree, branch and dirt as git has them, and a silent worker.
    Reality wins over the row and nothing is written. A unit has no PR of its own to reconcile (a goal lands as one commit, ADR 0015)."""
    path, flags = worktree_path(row, repo), []
    if not path.is_dir():
        flags.append("worktree-missing")
    else:
        branch = _git(path, "symbolic-ref", "--short", "-q", "HEAD")
        if branch != row["branch"]:
            flags.append(f"branch-is-{branch or 'detached'}")
        if _git(path, "status", "--porcelain"):
            flags.append("dirty")
    silent = int((now - parse(row["updated_at"])).total_seconds() // 60)
    if row["status"] == "running" and silent * 60 > FRESH.total_seconds():
        flags.append(f"stale-running-{silent}m")
    return flags

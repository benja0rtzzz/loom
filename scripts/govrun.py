#!/usr/bin/env python3
"""govrun -- the goal loop's govlog commands: `run ...`, `unit run` and `unit verify`.

govlog.py owns the file and the checks every command shares, and hands them over as `kit`
(transaction, db path, one-line and secret checks, log_line, now); the rules these commands
apply are scripts/govloop.py's. Stdlib only, Python 3.9+: govlog runs by its shebang under the
system python3. Process: docs/protocols/goal-loop.md.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import signal
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import govloop
from govloop import Refused


def repo_flag() -> argparse.ArgumentParser:
    flag = argparse.ArgumentParser(add_help=False)
    flag.add_argument("--repo", metavar="DIR", help="the main checkout (default: this script's)")
    return flag


def repo(args: argparse.Namespace) -> Path:
    return Path(args.repo) if args.repo else govloop.main_checkout(Path(__file__).resolve().parent)


def _python311() -> list:
    """The interpreter the 3.11+ scripts (kinds.toml readers) run under: this one, else uv's."""
    return [sys.executable] if sys.version_info >= (3, 11) else \
        ["uv", "run", "--offline", "--no-project", "--python", ">=3.11", "python"]


def _utc() -> datetime:
    return datetime.now(timezone.utc)


def _goal(args: argparse.Namespace, kit) -> str:
    return govloop.issue_number(kit.one_line("goal", args.goal, required=True))


def _session(args: argparse.Namespace) -> str:
    return (args.session or os.environ.get("CLAUDE_CODE_SESSION_ID") or "").strip()


def _gh_issue(goal: str, main: Path) -> dict:
    try:
        return govloop.gh_json(["issue", "view", goal, "--json", "state,body"], main)
    except govloop.Unavailable as exc:
        raise Refused(f"gh could not read issue #{goal}, so the claim stays unverified: {exc}")


def gh_list(args: list, cwd: Path) -> list:
    """`gh <args>` as a list of JSON objects. govloop.Unavailable when gh failed, or its answer is malformed or no such list."""
    try:
        found = govloop.gh_json(args, cwd)
    except ValueError as exc:
        raise govloop.Unavailable(f"gh gave malformed JSON ({exc})")
    if not isinstance(found, list) or not all(isinstance(item, dict) for item in found):
        raise govloop.Unavailable("gh gave an answer that is no list of objects")
    return found


def _resume_prompt(main: Path) -> str:
    """The hash of the tracked resume prompt. A session never writes it: an edit that is not
    committed refuses here, and a committed one changes the hash the pause recorded."""
    path = main / govloop.RESUME_PROMPT
    if not path.is_file():
        raise Refused(f"{govloop.RESUME_PROMPT} is missing from {main}: a pause needs its fixed resume text")
    state = subprocess.run(["git", "-C", str(main), "status", "--porcelain", "--", govloop.RESUME_PROMPT],
                           capture_output=True, text=True)
    if state.returncode != 0 or state.stdout.strip():
        raise Refused(f"{govloop.RESUME_PROMPT} is not the committed text: it is a tracked file no session edits")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_start(args: argparse.Namespace, kit) -> int:
    with kit.transaction(kit.db_path(args)) as conn:
        text = govloop.start(conn, _goal(args, kit), _session(args), _utc())
    print(f"govlog: {text}")
    return 0


# The tooling tests are the goal's last gate: a landing runs them only for the paths that can
# break them (TOOLING_TRIGGERS in scripts/tooling_map.py), so the whole group runs once, here.
# TOOLING_MARK is that group's `-m` expression; scripts/pr_land.py spells the same one, and
# tests/test_suite_gates.py keeps the two equal.
TOOLING_MARK = "tooling and not real_inference"
# Seconds: a run past this is a hang, and ends as a finding. The session first waits for the machine-wide suite
# lock, up to 1800 s (tests/budget.py LOCK_WAIT_SECONDS), and then runs for as long again at most.
TOOLING_TIMEOUT = 3600


def _kill_group(proc: subprocess.Popen) -> None:
    """SIGKILL the child's whole process group: `uv` runs pytest, which may spawn its own children, and a kill of `uv`
    alone leaves them running (the child leads its own group: `start_new_session`)."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass  # already gone


def tooling_tests(main: Path) -> tuple:
    """Run the tooling group in the main checkout (`uv` is $UV, as the doors' tests substitute it).
    Returns (passed, the summary line, the failed test ids). Never raises: a run that cannot
    finish is a failed one, with its reason. A run that times out or is interrupted leaves no orphan pytest."""
    env = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT")}
    try:
        proc = subprocess.Popen([os.environ.get("UV", "uv"), "run", "--offline", "pytest", "-q", "-m", TOOLING_MARK],
                                cwd=main, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                start_new_session=True)
    except OSError as exc:
        return False, f"did not finish: {exc}", []
    try:
        stdout, stderr = proc.communicate(timeout=TOOLING_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        _kill_group(proc)
        try:
            proc.communicate(timeout=30)  # the group is dead, so the pipes close; a grandchild that left it is not waited for
        except subprocess.TimeoutExpired:
            proc.wait()
        return False, f"did not finish: {exc}", []
    except BaseException:
        _kill_group(proc)
        raise
    lines = stdout.splitlines()
    over = [ln for ln in stderr.splitlines() if "CPU BUDGET EXCEEDED" in ln]  # tests/budget.py
    last = (over or lines or stderr.strip().splitlines() or [f"exit {proc.returncode}"])[-1]
    return proc.returncode == 0, last, [ln for ln in lines if ln.startswith(("FAILED", "ERROR"))]


def goal_end_tooling(args: argparse.Namespace, kit, goal: str) -> None:
    """`run stop --reason done`'s gate. It never blocks: the stop is already recorded, and a red
    or unfinished run is a notice-level finding for the next sitting."""
    main = repo(args)
    print(f"govlog: running the tooling tests in {main} (about two minutes on a quiet machine) ...")
    passed, summary, failed = tooling_tests(main)
    if passed:
        print(f"govlog: tooling tests green: {summary}")
        return
    for line in failed[:20]:
        print(f"  {line}")
    with kit.transaction(kit.db_path(args)) as conn:
        kit.log_line(conn, args.project, "finding", "notice", f"goal {goal} end: tooling tests failed: {summary}",
                     f"#{goal}")
    print("govlog: the tooling tests failed; logged as a finding (the stop stands)")


def fit_check(main: Path) -> tuple:
    """The harm fit against the rows the code-index database retains (scripts/danger_calibrate.py
    --check, Python 3.11+): (exit status, its output), the status None when the check could not run. It reads
    no git history: `main` goes as --repo, which the script accepts and ignores. $DANGER_CALIBRATE names
    another command, as the doors' GH and DANGER_BIN do."""
    command = [os.environ["DANGER_CALIBRATE"]] if os.environ.get("DANGER_CALIBRATE") else \
        [*_python311(), str(Path(__file__).with_name("danger_calibrate.py"))]
    try:
        done = subprocess.run([*command, "--repo", str(main), "--check"], capture_output=True, text=True,
                              timeout=govloop.FIT_CHECK_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, type(exc).__name__
    return done.returncode, (done.stdout or done.stderr).strip()


PART = ".part"  # a report's name until its prune commits
REPORTS = "reports"  # beside the log: a goal's report, named once its prune commits (goal-loop.md, Goal end)


def entry_line(r) -> str:
    """One entry as the saved report lists it, verbatim (a bullet that opens with a number is an entry's id)."""
    read = f"; read by {r['reviewed_by'] or 'unknown (before the log kept who)'} {r['reviewed_at']}" if r["reviewed_at"] else ""
    struck = f"; struck by {r['struck_by']} {r['struck_at']}: {r['struck_reason']}" if r["struck_at"] else ""
    done = f"; {govloop.resolution(r)} {r['resolved_at']}" if r["resolved_at"] else ""
    by = f" [{r['attributed_to']}]" if r["attributed_to"] else ""
    out = (f"- {r['id']} {r['created_at']} {r['kind']}/{r['severity']}{by} {r['summary']}"
           + (f" ({r['ref']})" if r["ref"] else "") + (f" session {r['session']}" if r["session"] else "") + read + struck + done)
    return "\n".join([out, *(f"    > {line}" for line in (r["quote"] or "").splitlines())])


def deleted_section(entries: list, units: list) -> str:
    """The "Deleted from the log" part of the saved report: every row the prune deletes, verbatim, so that nothing
    leaves the log unrecorded (a unit carries every column of its row, each value as JSON so that none runs into the
    next)."""
    out = [f"## Deleted from the log: {len(entries)} entries, {len(units)} closed units"]
    out += [entry_line(r) for r in entries]
    for r in units:
        out.append(f"- unit {r['unit']}: " + " ".join(f"{key}={json.dumps(r[key], ensure_ascii=False)}"
                                                      for key in r.keys() if key != "unit"))
    return "\n".join(out) + "\n"


def carried_counts(rows: list) -> str:
    """The carried entries by class: open findings and blockers, open escalation entries, rulings in force, and the urgent
    entries that only wait for the maintainer (kept, not open)."""
    n = lambda kinds: sum(r["still_open"] and r["kind"] in kinds for r in rows)  # noqa: E731
    return (f"(open findings and blockers {n(('finding', 'blocker'))}, open escalation entries {n(('escalation',))}, "
            f"rulings in force {n(('ruling',))}, urgent entries waiting {sum(not r['still_open'] for r in rows)})")


def carried_section(rows: list) -> str:
    """The "Carried" part of the saved report: what the prune leaves in the log, each open finding or blocker, open
    escalation and ruling in force, then the urgent entries waiting for the maintainer, so that the next goal starts from a
    list and not from a search."""
    out = [f"## Carried in the log: {len(rows)} {carried_counts(rows)}"]
    for kinds in (("finding", "blocker"), ("escalation",), ("ruling",)):
        out += [entry_line(r) for r in rows if r["still_open"] and r["kind"] in kinds]
    return "\n".join(out + [entry_line(r) for r in rows if not r["still_open"]]) + "\n"


CLEANUP_SECONDS = 300  # the sweep's fetch (30 s), gh (60 s) and removals: a run past this is a hang


def goal_end_cleanup(args: argparse.Namespace, kit, goal: str) -> list:
    """`run stop --reason done`: remove goal N's own finished worktrees and branches (`worktrees.py sweep --goal N`, Python 3.11+, so a
    process as the fit check is). Its lines: `removed ...`, `kept ...` (dirty or unpublished work), `refused ...`, `note: ...` and
    `$ <the one command that removes what git or the OS refused>`. Never raises: a sweep that cannot run is a note (the next session
    start sweeps what is finished again)."""
    argv = [*_python311(), str(Path(__file__).with_name("worktrees.py")), "--repo", str(repo(args)), "sweep", "--goal", goal,
            "--db", str(kit.db_path(args))]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=CLEANUP_SECONDS)
        lines = done.stdout.splitlines() if done.returncode == 0 else \
            [f"note: the worktree cleanup failed ({done.returncode}: {' '.join(done.stderr.split())[-100:]})"]
    except (OSError, subprocess.TimeoutExpired) as exc:
        lines = [f"note: the worktree cleanup did not finish ({type(exc).__name__})"]
    for line in lines:
        print(f"govlog: cleanup: {line}")
    return lines


def cleanup_section(lines: list, gone: int, closed: int, sessions: list) -> str:
    """The saved report's last section (goal-loop.md, Goal end): what the cleanup removed and kept, the entries pruned, and the one step
    that waits on the maintainer: a command for the finished work git or the sandbox refused to remove (never forced, so no dirty work
    is in it), a line on the dirty or unpublished work kept, and one naming the goal's sessions, which the session that started each deletes."""
    said = lambda *prefixes: [line.split(" ", 1)[1] for line in lines if line.startswith(prefixes)]  # noqa: E731
    removed, kept, refused = said("removed "), said("kept "), said("refused ")
    command = next((line[2:] for line in lines if line.startswith("$ ")), "")
    sessions = [session for session in sessions if session]  # a run row may hold none: then no line names one
    step = [*([f"run this once for the finished work git or the sandbox refused to remove (nothing is forced):\n\n```\n{command}\n```"]
              if command else []),
            *(["decide on the dirty or unpublished work kept above; the cleanup never deletes it."] if kept else []),
            *([f"delete this goal's session {', '.join(sessions)}: the session that started it deletes it, through the app's approval card."]
              if sessions else [])]
    return "\n".join(["## Cleanup", f"- Removed ({len(removed)}): " + ("; ".join(removed) or "none"),
                      f"- Kept, not deleted ({len(kept + refused)}): " + ("; ".join(kept + refused) or "none"),
                      *(f"- {line}" for line in lines if line.startswith("note: ")),
                      f"- Log: pruned {gone} entries (closed or struck) and {closed} closed units.",
                      "- Waits on you: " + ("one step:\n\n" + "\n\n".join(step) if step else "nothing.")]) + "\n"


def report_paths(folder: Path, goal: str, cutoff: str) -> tuple:
    """Where a goal's report goes: `goal-N.md`, never over an earlier report of the same goal, finished or still a
    `.part` that a failed rename left (a goal reopened and ended again would otherwise replace what the first prune
    took from the log), and the `.part` it is written to first."""
    path = folder / f"goal-{goal}.md"
    if path.exists() or path.with_name(path.name + PART).exists():  # a `.part` is the only record of a prune that committed
        path = folder / f"goal-{goal}-{cutoff.replace(':', '')}.md"
    return path.with_name(path.name + PART), path


def goal_end_prune(args: argparse.Namespace, kit, goal: str, cutoff: str, cleanup: list) -> None:
    """`run stop --reason done`'s last step (goal-loop.md, Goal end): write the goal's report with every row the prune
    deletes listed in it, delete those rows in the transaction that listed them, and only once that has committed give
    the report its name (a report under its name says what was deleted, so a prune that rolled back leaves it as
    `<name>.part`, which the finding names). It never blocks: the stop is recorded, and anything that keeps the prune
    from committing (gh down, the file) leaves the log whole, as a notice-level finding."""
    part = None
    try:
        slug = govloop.origin_slug(repo(args))  # git's config, never the network; before the transaction holds the log
        shown = io.StringIO()
        with contextlib.redirect_stdout(shown):  # `report` prints; a Refused (gh down) passes through
            kit.report(args, kit)
        folder = kit.db_path(args).parent / REPORTS
        with kit.transaction(kit.db_path(args)) as conn:  # the rows the file lists are the rows deleted: one transaction
            entries, units = govloop.prunable(conn, args.project, goal, cutoff, slug)
            kept = govloop.carried(conn, args.project)
            folder.mkdir(parents=True, exist_ok=True)
            part, saved = report_paths(folder, goal, cutoff)
            sessions = [r[0] for r in conn.execute("SELECT session FROM runs WHERE goal = ?", (goal,))]
            part.write_text(shown.getvalue() + "\n" + carried_section(kept) + "\n" + deleted_section(entries, units) + "\n"
                            + cleanup_section(cleanup, len(entries), len(units), sessions), encoding="utf-8")
            gone, closed = govloop.prune_read(conn, entries, units)
            counts = f"carried {len(kept)} {carried_counts(kept)}"
            kit.log_line(conn, args.project, "outcome", "notice",  # the counts first: a long line is cut from its end
                         f"goal {goal} end: pruned {gone} entries, {closed} closed units; {counts}; "
                         f"report {REPORTS}/{saved.name}", f"#{goal}")
    except Exception as exc:  # whatever kept the prune from committing: it rolled back, nothing is deleted
        why = " ".join(str(exc).split()) or type(exc).__name__
        left = f"unfinished report {REPORTS}/{part.name}; " if part is not None and part.exists() else ""
        with kit.transaction(kit.db_path(args)) as conn:
            kit.log_line(conn, args.project, "finding", "notice", f"goal {goal} end: log not pruned: {left}{why}", f"#{goal}")
        print(f"govlog: the log was not pruned ({why}); nothing was deleted, and the finding is logged (the stop stands)"
              + (f"\ngovlog: the unfinished report stays as {part}" if left else ""))
        return
    try:
        os.replace(part, saved)  # the prune has committed: the report takes its name
    except OSError as exc:
        with kit.transaction(kit.db_path(args)) as conn:
            kit.log_line(conn, args.project, "finding", "notice",
                         f"goal {goal} end: log pruned; report {REPORTS}/{part.name} not renamed: {' '.join(str(exc).split())}",
                         f"#{goal}")
        print(f"govlog: the log was pruned but its report stays as {part} ({exc}); the finding is logged")
        return
    print(f"govlog: report saved to {saved}")
    print(f"govlog: pruned {gone} entries and {closed} closed units from before {cutoff}; {counts}")


def run_stop(args: argparse.Namespace, kit) -> int:
    goal = _goal(args, kit)
    issue = _gh_issue(goal, repo(args)) if args.reason in ("demo-ready", "done") else {}
    stopped = _utc()  # the prune's cutoff: what the log gained after this instant is not the goal's to delete
    with kit.transaction(kit.db_path(args)) as conn:
        kind, severity, line = govloop.stop(conn, goal, args.reason, issue, stopped)
        if not kit.log_line(conn, args.project, kind, severity, line, f"#{goal}"):
            raise Refused(f"the board already holds this stop's line, so nothing was logged: {line}")
    print(f"govlog: run for goal {goal} ended ({args.reason}): {line}")
    if args.reason == "done":  # the goal-end steps (module-routine.md): the held PRs' citations, the harm fit, the tooling group, the cleanup, the log's prune
        for line in kit.close_merged(args, kit, goal):
            print(f"govlog: {line}")
        finding = govloop.fit_finding(*fit_check(repo(args)))
        if finding:
            with kit.transaction(kit.db_path(args)) as conn:
                kit.log_line(conn, args.project, "finding", "notice", finding, f"#{goal}")
        print(f"govlog: {finding or 'harm fit holds against its counts and the retained rows'}")
        goal_end_tooling(args, kit, goal)
        goal_end_prune(args, kit, goal, govloop.stamp(stopped), goal_end_cleanup(args, kit, goal))
    return 0


def run_limits(args: argparse.Namespace, kit) -> int:
    key = lambda name: name.replace("-", "_")  # noqa: E731
    readings = {n: getattr(args, key(n)) for n in govloop.LIMITS if getattr(args, key(n)) is not None}
    resets = {n: govloop.parse(getattr(args, key(n) + "_reset")) for n in govloop.WINDOWS
              if getattr(args, key(n) + "_reset") is not None}
    goal, main = _goal(args, kit), repo(args)
    with kit.transaction(kit.db_path(args)) as conn:
        verdict = govloop.limits(conn, goal, readings, resets, lambda: _resume_prompt(main), _utc())
        if verdict["action"] == "pause":
            kit.log_line(conn, args.project, "blocker", "notice",
                         f"paused: {verdict['why']}; resume {verdict['resume_at']}", f"#{goal}")
    if verdict["action"] == "pause" and verdict["stuck"]:
        print(f"govlog: PAUSE goal {goal}: {verdict['why']}.\n  The efficiency check has tripped ({verdict['stuck'][0]}), so a "
              "scheduled resume would be refused: schedule none. Record it with\n"
              "  `run stop --reason tripped`, then end the turn.")
    elif verdict["action"] == "pause":
        print(f"govlog: PAUSE goal {goal}: {verdict['why']}.\n  Spawn nothing; running workers checkpoint "
              f"(`unit set`). Schedule ONE one-time task for {verdict['resume_at']} whose prompt is the exact text of\n"
              f"  {govloop.RESUME_PROMPT}, then end the turn.")
    else:
        print("govlog: within every limit" + ("; ahead of the weekly pace, so one worker at a time"
                                              if verdict["action"] == "one-worker" else ""))
    return 0


def run_resume(args: argparse.Namespace, kit) -> int:
    with kit.transaction(kit.db_path(args)) as conn:
        goal, text = govloop.resume(conn, _session(args), _resume_prompt(repo(args)), len(govloop.waiting(conn)), _utc())
        kit.log_line(conn, args.project, "outcome", "notice", text, f"#{goal}")
    print(f"govlog: {text}")
    return 0


def run_status(args: argparse.Namespace, kit) -> int:
    with kit.transaction(kit.db_path(args)) as conn:
        runs = [dict(r) for r in conn.execute("SELECT * FROM runs ORDER BY goal")]
        for run in runs:
            run["tripped"] = govloop.efficiency(conn, run["goal"])
    if args.json:
        print(json.dumps(runs, indent=2, ensure_ascii=False))
    for run in ([] if args.json else runs):
        extra = "".join(f", {k} {run[k]}" for k in ("reason", "resume_at", "max_workers") if run[k] is not None)
        print(f"goal {run['goal']}: {run['state']}{extra}; {run['auto_resumes']} automatic resume(s); "
              f"efficiency {'TRIPPED: ' + '; '.join(run['tripped']) if run['tripped'] else 'ok'}")
    if not runs and not args.json:
        print("No runs.")
    return 3 if any(r["tripped"] for r in runs) else 0


def unit_run(args: argparse.Namespace, kit) -> int:
    """One worker run ended: what the efficiency check reads."""
    signature = " ".join((args.signature or "").lower().split()) or None
    if signature:
        signature = kit.one_line("signature", signature, True, 80)
        kit.no_secrets({"signature": signature})
    with kit.transaction(kit.db_path(args)) as conn:
        row = conn.execute("SELECT * FROM units WHERE unit = ?", (args.unit,)).fetchone()
        if row is None or row["status"] in govloop.CLOSED:
            raise Refused(f"no open unit {args.unit!r}: a run is recorded before its unit closes")
        goal = govloop.issue_number(row["master_issue"])
        try:
            conn.execute("INSERT INTO worker_runs (unit, master_issue, ended_at, outcome, minutes, lines, signature)"
                         " VALUES (?, ?, ?, ?, ?, ?, ?)", (args.unit, goal, kit.now(), args.outcome, args.minutes,
                                                           row["lines"], signature))
        except sqlite3.IntegrityError as exc:
            raise govloop.refusal(exc) from exc
        why = govloop.efficiency(conn, goal)
    print(f"govlog: run of unit {args.unit} recorded ({args.outcome}, {args.minutes} min)")
    if why:
        print("govlog: the efficiency check TRIPPED: " + "; ".join(why) + "\n  Stop the run: `run stop --reason tripped`.")
    return 0


def unit_verify(args: argparse.Namespace, kit) -> int:
    """Reconcile every open row with its worktree and branch before any action; exit 3 when a flag needs the governor."""
    main, now = repo(args), _utc()
    with kit.transaction(kit.db_path(args)) as conn:
        rows = conn.execute(govloop.OPEN_UNITS).fetchall()
    found = [(row, govloop.judge(row, main, now)) for row in rows]  # git, no lock held
    with kit.transaction(kit.db_path(args)) as conn:
        govloop.mark_verified(conn, now)
    for row, flags in found:
        print(f"{row['unit']:<12} " + (", ".join(flags) or "ok"))
    if not found:
        print("No open units.")
    return 3 if any(flags for _, flags in found) else 0


def register(sub, usub, db_flag: argparse.ArgumentParser, kit) -> None:
    """Add `run ...`, `unit run` and `unit verify` to govlog's parser."""
    where = repo_flag()
    project = argparse.ArgumentParser(add_help=False)
    project.add_argument("--project", default="loom", help="the project the loop's own log lines carry")

    def bind(parser, handler):
        parser.set_defaults(func=lambda args: handler(args, kit))

    urun = usub.add_parser("run", parents=[db_flag], help="record one worker run: its outcome and cost")
    urun.add_argument("unit")
    urun.add_argument("--outcome", required=True, choices=("landed", "bounced", "failed"))
    urun.add_argument("--minutes", type=int, required=True, help="the run's cost, spawn to its report")
    urun.add_argument("--signature", help="what failed, a few words: the same one twice trips the check")
    bind(urun, unit_run)
    uverify = usub.add_parser("verify", parents=[db_flag, where],
                              help="reconcile every open row with gh and its worktree; exit 3 on a flag")
    bind(uverify, unit_verify)

    run = sub.add_parser("run", help="a governor run: start, stop, limits, resume, status")
    rsub = run.add_subparsers(dest="run_command", required=True)
    for name, helptext in (("start", "begin a run at a sitting (restarts the automatic-resume count)"),
                           ("stop", "end it: demo-ready, tripped (efficiency) or done (goal closed)"),
                           ("limits", "check plan limits and context; pause, or cap at one worker"),
                           ("resume", "the scheduled resume (refused before its time, while an urgent entry waits, after a tripped check)")):
        sp = rsub.add_parser(name, parents=[db_flag, where, project], help=helptext)
        if name != "resume":
            sp.add_argument("--goal", required=True, help="the master issue: N or owner/repo#N")
        if name in ("start", "resume"):
            sp.add_argument("--session", help="the session id (default: $CLAUDE_CODE_SESSION_ID)")
        if name == "stop":
            sp.add_argument("--reason", required=True, choices=govloop.STOP_REASONS)
        if name == "limits":
            for window, percent in govloop.LIMITS.items():
                sp.add_argument(f"--{window}", type=int, metavar="PERCENT", help=f"used, pauses at {percent}")
            for window in govloop.WINDOWS:
                sp.add_argument(f"--{window}-reset", metavar="TIME", help=f"when the {window} window resets (Z or offset)")
        bind(sp, {"start": run_start, "stop": run_stop, "limits": run_limits, "resume": run_resume}[name])
    status = rsub.add_parser("status", parents=[db_flag], help="every run, with its efficiency check")
    status.add_argument("--json", action="store_true")
    bind(status, run_status)

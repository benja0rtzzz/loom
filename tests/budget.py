"""The suite's runtime budgets and its machine-wide lock: four pytest hooks `tests/conftest.py` loads.

The tests fall into two groups by the one marker `tests/tooling.py` already
polices: the *tooling* group (`pytest.mark.tooling`: tests that run `scripts/`
and `.githooks/` as processes in throwaway git repos) and the *product* group
(everything else). Each group has its own CPU budget. A run that holds at least
`MIN_ITEMS` tests of a group fails when that group spent more CPU seconds than
its budget, counting this process and every child it reaped (a child carries its
own reaped children, so a script's git calls count too). A test's CPU is the
span of its setup, call and teardown; what no test spent (imports, collection)
goes to the product group, or to the tooling group when the run holds no product
test, so a full run's groups add up to the whole. Wall time is printed, never
gated: it measures how busy the machine is. Kept apart from the conftest so
`tests/test_suite_gates.py` can run these hooks in a child pytest cheaply.
"""

from __future__ import annotations

import fcntl
import json
import os
import resource
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

PRODUCT = "product"
TOOLING = "tooling"
GROUPS = (PRODUCT, TOOLING)

# 2026-10-05, with this split, 2901 tests, quiet (load average 2.8, a
# simulator of another session now and then): the product group (1989 tests) 40.3s
# CPU (59s wall), the tooling group (912 tests) 85.0s (148s wall), each run apart.
# Before the split one budget held both: 56-58s quiet at 2251 tests, 108-110s with
# the machine saturated by parallel suites, since on 4 performance and 4 efficiency
# cores a second of work costs more CPU seconds once the performance cores are full
# (load average 65 inflated the tooling group to 144s, the product group by 1.4x).
# About 2x quiet clears saturation; re-measure each group the same way when it grows.
CPU_SECONDS = {PRODUCT: 80.0, TOOLING: 170.0}
# A partial run (a single nodeid, `-k`, a failed collection) isn't "the
# suite" and would make this budget noise instead of signal.
MIN_ITEMS = 100

# Two full sessions at once would inflate each other's CPU (see the note on CPU_SECONDS), so a
# session that holds at least `MIN_ITEMS` tests of a group takes a machine-wide lock when its
# collection ends, before any test runs: `SuiteLock`, an flock on one file that names its holder
# (pid, directory, command line). It waits while another holds it and prints who. The budget
# counts from the moment the lock is taken, so no two sessions' counted spans overlap: what the
# session spent before it (imports, collection, a wait) is printed apart and judged by no group.
# Nothing is locked when nothing runs (`--collect-only`), and a run of that size is judged and
# locked whatever it names: the budget cannot tell a narrowed suite from the suite. A killed
# holder's lock is the kernel's to release, so none is left behind. A pytest started below a
# holder (one test running another) sees `HELD_ENV` and takes none, or it would wait for its parent.
LOCK_ENV = "LOOM_SUITE_LOCK"  # the lock file; the default sits beside the governor log
HELD_ENV = "LOOM_SUITE_LOCK_HELD"  # the pid of the session holding it, for a pytest started below that session
REPORT_ENV = "LOOM_SUITE_REPORT"  # set: the `suite:` line also names a group the run holds fewer than MIN_ITEMS tests of
LOCK_WAIT_SECONDS = 1800  # a holder still running after this long is a hang, and the waiter gives up
# scripts/govrun.py runs a whole group at goal end under a wall timeout that must outlast this wait
# plus a run (tests/test_suite_gates.py keeps the two apart).
LOCK_POLL_SECONDS = 2.0
LOCK_REPORT_SECONDS = 60.0  # how often a waiter says it is still waiting


def cpu_seconds() -> float:
    """User + system CPU seconds of this process and its reaped children."""
    total = 0.0
    for who in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN):
        usage = resource.getrusage(who)
        total += usage.ru_utime + usage.ru_stime
    return total


def group_of(item) -> str:
    """The group a test belongs to: the `tooling` marker (tests/tooling.py) or nothing."""
    return TOOLING if item.get_closest_marker("tooling") is not None else PRODUCT


def lock_path() -> Path:
    """$LOOM_SUITE_LOCK, else beside the governor log: in $GOVLOG_DB's directory, else the default one under
    ~/.local/share (scripts/govlog.py `db_file`; tests/test_suite_gates.py keeps the two directories equal). A
    different log directory is a different machine to the lock: a test or a probe pointed at a copy locks there."""
    chosen = os.environ.get(LOCK_ENV)
    if chosen:
        return Path(chosen)
    log = os.environ.get("GOVLOG_DB")
    return (Path(log).expanduser().parent if log else Path.home() / ".local" / "share" / "loom-governor") / "pytest-suite.lock"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class SuiteLock:
    """The machine-wide lock of one full pytest session: flock on a file, which holds its holder."""

    def __init__(self, path: Path):
        self.path, self.fd, self._outer = path, None, None

    def holder(self) -> str:
        """Who the file says holds it ("unknown" while a holder is still writing its line)."""
        try:
            held = json.loads(self.path.read_text(encoding="utf-8"))
            return f"pid {held['pid']} since {held['since']} in {held['cwd']} running `pytest {held['args']}`"
        except (OSError, ValueError, KeyError):
            return "an unknown holder"

    def acquire(self, who: dict, say, sleep=time.sleep) -> float:
        """Take the lock, waiting while another session holds it; returns the seconds waited. `who` is
        what the file will say about this session, `say` takes the progress lines. Raises TimeoutError
        after LOCK_WAIT_SECONDS."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)  # not inheritable: a child never keeps it
        began, shown, named = time.monotonic(), None, None
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                waited = time.monotonic() - began
                if waited > LOCK_WAIT_SECONDS:
                    os.close(fd)
                    raise TimeoutError(f"{self.holder()} still holds {self.path} after {waited:.0f}s")
                holder = self.holder()
                if holder != named or shown is None or waited - shown >= LOCK_REPORT_SECONDS:
                    say(f"suite lock: waiting for {holder} ({self.path}, {waited:.0f}s so far)")
                    named, shown = holder, waited
                sleep(LOCK_POLL_SECONDS)
        self.fd = fd
        os.ftruncate(fd, 0)
        os.write(fd, json.dumps(who).encode())  # the previous holder's line, if it was killed, is replaced
        self._outer = os.environ.get(HELD_ENV)  # a session above this one stays above it: release puts it back
        os.environ[HELD_ENV] = str(os.getpid())
        waited = time.monotonic() - began
        if named is not None:
            say(f"suite lock: taken after {waited:.0f}s")
        return waited

    def release(self) -> None:
        if self.fd is not None:
            if self._outer is None:
                os.environ.pop(HELD_ENV, None)
            else:
                os.environ[HELD_ENV] = self._outer
            os.close(self.fd)  # closing drops the flock
            self.fd = None


def _held_above() -> bool:
    """Is a live session above this one holding the lock? Then this one runs under it."""
    held = os.environ.get(HELD_ENV, "")
    return held.isdigit() and int(held) != os.getpid() and _alive(int(held))


def pytest_sessionstart(session):
    collecting = bool(getattr(session.config.option, "collectonly", False))  # nothing runs: nothing to judge or lock
    session.config._loom_suite_start = None if collecting else (time.monotonic(), cpu_seconds())
    session.config._loom_group_cpu = {}


def pytest_collection_finish(session):
    """A session that will be judged against a budget (it holds at least MIN_ITEMS tests of a group) takes
    the machine-wide lock before its first test, and its budget counts from there: the seconds before it
    (imports, collection, the wait) are kept apart in `_loom_before_lock`, printed and judged by no group."""
    config = session.config
    if getattr(config, "_loom_suite_start", None) is None or _held_above():
        return
    if not any(sum(1 for item in session.items if group_of(item) == g) >= MIN_ITEMS for g in GROUPS):
        return
    terminal = config.pluginmanager.get_plugin("terminalreporter")

    def say(line: str) -> None:  # past the capture, and flushed: a waiter's line is read while it still waits
        if terminal:
            terminal.write_line(line, yellow=True)
            terminal.flush()
        else:
            print(line, file=sys.stderr, flush=True)

    params = config.invocation_params
    who = {"pid": os.getpid(), "since": datetime.now().isoformat(timespec="seconds"), "cwd": str(params.dir),
           "args": " ".join(params.args)}
    lock, wall, cpu = SuiteLock(lock_path()), time.monotonic(), cpu_seconds()
    try:
        lock.acquire(who, say)
    except TimeoutError as exc:
        pytest.exit(f"the suite lock: gave up waiting, {exc}", returncode=3)
    except OSError as exc:  # no place to keep the lock (a read-only home): the run goes on, and says so
        say(f"suite lock: not taken, {exc}")
        return
    before = config._loom_suite_start
    config._loom_before_lock = (wall - before[0], cpu - before[1])  # what ran before the lock was asked for
    config._loom_suite_start = (time.monotonic(), cpu_seconds())
    config._loom_suite_lock = lock


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item, nextitem):
    spent = getattr(item.config, "_loom_group_cpu", None)
    before = cpu_seconds()
    try:
        return (yield)
    finally:
        if spent is not None:
            group = group_of(item)
            spent[group] = spent.get(group, 0.0) + cpu_seconds() - before


def pytest_sessionfinish(session, exitstatus):
    try:
        _judge_budgets(session, exitstatus)
    finally:
        lock = getattr(session.config, "_loom_suite_lock", None)
        if lock is not None:
            lock.release()


def _judge_budgets(session, exitstatus):
    start = getattr(session.config, "_loom_suite_start", None)
    if start is None:
        return
    counts = {g: sum(1 for item in session.items if group_of(item) == g) for g in GROUPS}
    checked = [g for g in GROUPS if counts[g] >= MIN_ITEMS]
    # REPORT_ENV (scripts/land_door.py sets it) asks for the line of a partial run too: the landing records the CPU of the
    # tooling files it ran, which hold fewer than MIN_ITEMS tests. A group below MIN_ITEMS is reported, never judged.
    reported = [g for g in GROUPS if counts[g]] if os.environ.get(REPORT_ENV) else checked
    if not reported:
        return
    if os.environ.get("COVERAGE_RUN"):
        return  # `coverage run` sets it: a traced run measures coverage, not speed
    wall = time.monotonic() - start[0]
    spent = dict(session.config._loom_group_cpu)
    bearer = PRODUCT if counts[PRODUCT] else TOOLING  # the group that pays for imports and collection
    spent[bearer] = spent.get(bearer, 0.0) + (cpu_seconds() - start[1]) - sum(spent.values())
    before = getattr(session.config, "_loom_before_lock", None)
    print(
        "\nsuite: "
        + ", ".join(f"{g} {spent.get(g, 0.0):.1f}s CPU of a {CPU_SECONDS[g]:g}s budget" for g in reported)
        + f", {wall:.1f}s wall"
        + (f" (counted from the suite lock; {before[1]:.1f}s CPU of startup before it is not)" if before else ""),
        file=sys.stderr,
    )
    over = [g for g in checked if spent.get(g, 0.0) > CPU_SECONDS[g]]
    if exitstatus == 0 and over:
        session.exitstatus = 1
        print(
            "SUITE CPU BUDGET EXCEEDED: "
            + ", ".join(f"{g} {spent[g]:.1f}s > {CPU_SECONDS[g]:g}s" for g in over)
            + " (see tests/budget.py): either the group genuinely got slower (a Hypothesis "
            "profile left on `explore`? a new runaway test?) or its budget needs a fresh baseline.",
            file=sys.stderr,
        )

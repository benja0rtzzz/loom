"""Gates on the suite itself rather than on Loom: the git every test runs never
reads the host's own config and, on a Mac, is the real binary rather than the
xcrun stub in front of it (`tests/conftest.py`); the runtime budgets
(`tests/budget.py`) count the CPU seconds each group spends (the product tests,
and the `tooling`-marked ones), so a busy machine never trips them, a
CPU-hungry test does, and a `coverage run` is exempt; and a test that runs the
repo's tooling as a process is marked `tooling` (`tests/tooling.py`).
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from . import budget, support
from .support import GIT_REPO_VARS, copy_tree, suite_git_config
from .tooling import tooling_triggers
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
import govlog  # noqa: E402
import govrun  # noqa: E402


def test_git_ignores_host_config(tmp_path, monkeypatch):
    # A host-wide config the suite's git must never read: if the conftest
    # isolation went away, git would find this one through HOME.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    (tmp_path / ".gitconfig").write_text("[loom]\n\tsentinel = host\n")
    listed = subprocess.run(
        ["git", "config", "--list"], cwd=tmp_path, capture_output=True, text=True
    )
    assert "loom.sentinel" not in listed.stdout
    assert os.environ["GIT_CONFIG_NOSYSTEM"] == "1"
    assert not [name for name in GIT_REPO_VARS if name in os.environ]


# Read at import, before any fixture leads PATH: the git the host would have given the suite.
_HOST_GIT = shutil.which("git")


@pytest.mark.skipif(
    sys.platform != "darwin" or _HOST_GIT != "/usr/bin/git",
    reason="only a Mac whose git is /usr/bin/git has the xcrun stub in front of it",
)
def test_git_skips_the_xcrun_stub():
    # The stub starts xcrun and then the real git on every call; the suite makes thousands of calls.
    found = shutil.which("git")
    real = subprocess.run(["xcrun", "--find", "git"], capture_output=True, text=True, check=True).stdout.strip()
    assert found and found != "/usr/bin/git"
    assert Path(found).resolve() == Path(real).resolve()
    for flag in ("--version", "--exec-path"):  # the same git: it finds the same helpers
        ours, stub = (subprocess.run([git, flag], capture_output=True, text=True).stdout for git in (found, "/usr/bin/git"))
        assert ours and ours == stub


def test_the_suites_git_reads_its_config(tmp_path):
    """tests/conftest.py points every git of the suite at the config `suite_git_config` builds and at no other: no
    automatic maintenance, and a template without git's sample hooks (`os.devnull` would read as a host with neither)."""
    read = subprocess.run(["git", "config", "--global", "--get-all", "maintenance.auto"], capture_output=True, text=True)
    assert read.stdout.split() == ["false"] and os.environ.get("GIT_CONFIG_NOSYSTEM") == "1"
    subprocess.run(["git", "init", "-q", str(tmp_path / "repo")], check=True, capture_output=True)
    assert (tmp_path / "repo" / ".git" / "info" / "exclude").is_file()
    assert not (tmp_path / "repo" / ".git" / "hooks").exists(), "git's own template made this repository"


@pytest.mark.parametrize("name", ["x#y;z", 'q"uo\\te d'], ids=["comment characters", "quote and backslash"])
def test_the_git_config_reads_any_path(tmp_path, name):
    """The template's path is quoted in the config: an unquoted `#` or `;` starts a comment, git drops the rest of
    the path, and every repository the suite makes silently takes git's own template (sample hooks and all)."""
    root = tmp_path / name
    root.mkdir()
    env = {**os.environ, "GIT_CONFIG_GLOBAL": str(suite_git_config(root)), "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(["git", "init", "-q", str(tmp_path / "repo")], env=env, check=True, capture_output=True)
    assert (tmp_path / "repo" / ".git" / "info" / "exclude").is_file()
    assert not (tmp_path / "repo" / ".git" / "hooks").exists(), "git's own template made this repository"


def _tree(root: Path) -> Path:
    """A small tree with every kind of entry a template repository holds: an executable, a read-only file, an empty
    directory, and symlinks (relative, dangling, to a directory)."""
    src = root / "src"
    (src / "sub").mkdir(parents=True)
    (src / "empty").mkdir()
    (src / "sub" / "file.txt").write_text("x\n")
    (src / "run.sh").write_text("#!/bin/sh\n")
    (src / "run.sh").chmod(0o755)
    (src / "locked.txt").write_text("r\n")
    (src / "locked.txt").chmod(0o444)
    (src / "rel").symlink_to("sub/file.txt")
    (src / "dangling").symlink_to("nowhere")
    (src / "dirlink").symlink_to("sub")
    return src


def _entries(root: Path) -> dict:
    found = {}
    for path in sorted(root.rglob("*")):
        name, mode = path.relative_to(root).as_posix(), stat.S_IMODE(path.lstat().st_mode)
        if path.is_symlink():
            found[name] = ("link", os.readlink(path))
        elif path.is_dir():
            found[name] = ("dir", mode)
        else:
            found[name] = ("file", mode, path.read_bytes())
    return found


@pytest.mark.parametrize("how", ["clone", "no clonefile", "clone refused"])
def test_copy_tree_copies_as_copytree_does(tmp_path, monkeypatch, how):
    """The clone and each way to the fallback (a host without `clonefile`, a volume that refuses it) leave what
    `shutil.copytree(symlinks=True)` leaves: the same entries, modes, link targets and contents."""
    src, refused = _tree(tmp_path), []
    if how == "no clonefile":
        monkeypatch.setattr(support, "_CLONEFILE", None)
    elif how == "clone refused":
        monkeypatch.setattr(support, "_CLONEFILE", lambda *args: refused.append(args) or -1)
    copy_tree(src, tmp_path / "got")
    shutil.copytree(src, tmp_path / "want", symlinks=True)
    assert _entries(tmp_path / "got") == _entries(tmp_path / "want")
    assert len(_entries(tmp_path / "got")) == 8 and bool(refused) == (how == "clone refused")


def _item(group: str) -> SimpleNamespace:
    """A collected test as the budget hooks see one: it answers for its marker."""
    marker = object() if group == budget.TOOLING else None
    return SimpleNamespace(get_closest_marker=lambda name: marker)


def _session(spent: dict, counts: dict, imports: float = 0.0) -> SimpleNamespace:
    """A finished session that ran `counts` tests per group, which spent `spent` CPU
    seconds per group, on top of `imports` seconds no test spent (imports, collection)."""
    return SimpleNamespace(
        items=[_item(g) for g, n in counts.items() for _ in range(n)],
        exitstatus=0,
        config=SimpleNamespace(
            _loom_suite_start=(time.monotonic(), budget.cpu_seconds() - sum(spent.values()) - imports),
            _loom_group_cpu=dict(spent),
        ),
    )


@pytest.mark.parametrize(("coverage", "status"), [(None, 1), ("true", 0)], ids=["plain", "traced"])
def test_budget_skips_coverage_runs(monkeypatch, coverage, status):
    monkeypatch.setattr(budget, "CPU_SECONDS", dict.fromkeys(budget.GROUPS, 0.0))
    monkeypatch.delenv("COVERAGE_RUN", raising=False)
    if coverage:
        monkeypatch.setenv("COVERAGE_RUN", coverage)
    session = _session({budget.PRODUCT: 1.0}, {budget.PRODUCT: budget.MIN_ITEMS})

    budget.pytest_sessionfinish(session, 0)

    assert session.exitstatus == status


_MANY, _FEW = budget.MIN_ITEMS, 5
_BOTH = {"product": _MANY, "tooling": _MANY}

# Against budgets of 10 and 20 seconds: what each group's tests spent, how many ran,
# the seconds no test spent, and the verdict: the run's status and the groups it names.
_VERDICTS = [
    ("both_under", {"product": 9, "tooling": 19}, _BOTH, 0, 0, ""),
    ("product_over", {"product": 11, "tooling": 5}, _BOTH, 0, 1, "product"),
    ("tooling_over", {"product": 5, "tooling": 21}, _BOTH, 0, 1, "tooling"),
    ("both_over", {"product": 11, "tooling": 21}, _BOTH, 0, 1, "product tooling"),
    # A group is judged only where the run holds enough of it to be that group.
    ("few_tests_unjudged", {"product": 5, "tooling": 99}, {"product": _MANY, "tooling": _FEW}, 0, 0, ""),
    ("tooling_only_run", {"tooling": 21}, {"tooling": _MANY}, 0, 1, "tooling"),
    ("product_only_run", {"product": 5}, {"product": _MANY}, 0, 0, ""),
    # No test spent the imports: the product group pays for them, or the tooling
    # group when the run holds no product test.
    ("imports_go_to_product", {"product": 7, "tooling": 5}, _BOTH, 4, 1, "product"),
    ("imports_go_to_tooling", {"tooling": 17}, {"tooling": _MANY}, 4, 1, "tooling"),
]


@pytest.mark.parametrize(
    ("spent", "counts", "imports", "status", "named"),
    [c[1:] for c in _VERDICTS],
    ids=[c[0] for c in _VERDICTS],
)
def test_each_group_has_its_own_budget(monkeypatch, capsys, spent, counts, imports, status, named):
    monkeypatch.setattr(budget, "CPU_SECONDS", {budget.PRODUCT: 10.0, budget.TOOLING: 20.0})
    monkeypatch.delenv("COVERAGE_RUN", raising=False)
    session = _session(spent, counts, imports)

    budget.pytest_sessionfinish(session, 0)

    err = capsys.readouterr().err
    assert session.exitstatus == status, err
    over = err.split("EXCEEDED: ")[1].split(" (see")[0] if status else ""
    assert [g for g in budget.GROUPS if g in over] == named.split(), err


@pytest.mark.parametrize(("report", "spent", "counts", "named", "status"), [
    (False, {"tooling": 25}, {"tooling": _FEW}, [], 0),  # a partial run prints and judges nothing
    (True, {"tooling": 25}, {"tooling": _FEW}, ["tooling 25.0s CPU of a 20s budget"], 0),  # asked for, it prints and judges nothing
    (True, {"product": 5, "tooling": 25}, {"product": _MANY, "tooling": _FEW}, ["product 5.0s CPU", "tooling 25.0s CPU"], 0),
    (True, {"product": 11, "tooling": 5}, {"product": _MANY, "tooling": _FEW}, ["product 11.0s CPU", "tooling 5.0s CPU"], 1),  # a full group stays judged
    (True, {"product": 5}, {"product": _MANY}, ["product 5.0s CPU"], 0),
], ids=["not asked", "partial tooling", "partial beside a full product", "full group still judged", "full alone"])
def test_a_partial_run_is_reported_if_asked(monkeypatch, capsys, report, spent, counts, named, status):
    """The landing records the CPU of the tooling files it ran (scripts/land_door.py), fewer tests than MIN_ITEMS: with
    LOOM_SUITE_REPORT the `suite:` line names the group, and only a group with MIN_ITEMS tests is ever judged."""
    monkeypatch.setattr(budget, "CPU_SECONDS", {budget.PRODUCT: 10.0, budget.TOOLING: 20.0})
    monkeypatch.delenv("COVERAGE_RUN", raising=False)
    monkeypatch.delenv(budget.REPORT_ENV, raising=False)
    if report:
        monkeypatch.setenv(budget.REPORT_ENV, "1")
    session = _session(spent, counts)

    budget.pytest_sessionfinish(session, 0)

    err = capsys.readouterr().err
    assert session.exitstatus == status, err
    assert all(part in err for part in named) and ("suite:" in err) is bool(named), err


# The small suites below are run as processes with the plugins of the environment (hypothesis, anyio and the like) left unloaded: a
# plugin's import is most of what starting pytest costs, and the hooks under test are this repository's own, loaded by the inner conftest.
_NO_PLUGINS = "PYTEST_DISABLE_PLUGIN_AUTOLOAD"
# Two small suites under this suite's own budget hooks, with budgets of a fifth of a second.
_BUDGET = 0.2
_INNER_CONFTEST = f"""\
from tests import budget
from tests.budget import pytest_runtest_protocol, pytest_sessionfinish, pytest_sessionstart

budget.CPU_SECONDS = dict.fromkeys(budget.GROUPS, {_BUDGET})
budget.MIN_ITEMS = 1


def pytest_configure(config):
    config.addinivalue_line("markers", "tooling: the marker the budgets group by")
"""


def _inner_suite(
    tmp_path: Path, test: str, conftest: str = _INNER_CONFTEST
) -> subprocess.CompletedProcess:
    (tmp_path / "conftest.py").write_text(conftest)
    (tmp_path / "test_inner.py").write_text("import time\n\n\n" + test)
    env = {k: v for k, v in os.environ.items() if k != "COVERAGE_RUN"}
    env["PYTHONPATH"] = str(_ROOT)
    env[_NO_PLUGINS] = "1"
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(tmp_path)],
        cwd=tmp_path, capture_output=True, text=True, env=env, timeout=120,
    )


def test_budget_ignores_a_busy_machine(tmp_path):
    # One burner per core, orphaned by `sh` so their CPU never becomes this
    # process's child usage, while the inner suite waits past its budget in wall
    # time: neither counts, only CPU the suite spends itself.
    burner = "import time\nend = time.monotonic() + 30\nwhile time.monotonic() < end:\n    pass\n"
    spawn = 'for _ in $(seq "$2"); do "$0" -c "$1" </dev/null >/dev/null 2>&1 & echo $!; done'
    pids = subprocess.run(
        ["sh", "-c", spawn, sys.executable, burner, str(os.cpu_count() or 2)],
        capture_output=True, text=True, check=True,
    ).stdout.split()
    try:
        result = _inner_suite(tmp_path, "def test_waits():\n    time.sleep(1.0)\n")
    finally:
        for pid in pids:
            try:
                os.kill(int(pid), signal.SIGKILL)
            except ProcessLookupError:
                pass

    assert result.returncode == 0, result.stdout + result.stderr
    wall = float(re.search(r"([\d.]+)s wall", result.stderr).group(1))
    assert wall > _BUDGET  # a wall-clock budget would have failed this run


# Twice the budget in CPU, spent by the test itself or by a child it waits for (most of the suite's CPU is git, bash and servers).
_SPIN = 2 * _BUDGET
# A test that spins in its own process and a test that waits for a child that spins, each for under the budget and both for over it: the run
# trips only if the CPU of the test itself and the CPU of the child it reaped are both counted, so one run proves both.
_HALF = 0.65 * _BUDGET
_HOGS = f"""\
import subprocess, sys

SPIN = "import time\\nend = time.process_time() + {_HALF}\\nwhile time.process_time() < end: pass"


def test_spins_in_process():
    end = time.process_time() + {_HALF}
    while time.process_time() < end:
        pass


def test_spins_in_a_child():
    subprocess.run([sys.executable, "-c", SPIN], check=True)
"""


def test_budget_trips_on_a_cpu_hog(tmp_path):
    result = _inner_suite(tmp_path, _HOGS)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "2 passed" in result.stdout  # the budget failed the run, not a test
    assert "CPU BUDGET EXCEEDED" in result.stderr


# One test per group, the second spinning twice the budgets: only
# the group whose test spent the CPU trips, whichever way the marker falls.
_ONE_PER_GROUP = f"""\
import pytest


def spin():
    end = time.process_time() + {_SPIN}
    while time.process_time() < end:
        pass


@pytest.mark.tooling
def test_tooling_side():
    {{tooling}}


def test_product_side():
    {{product}}
"""


@pytest.mark.parametrize(
    ("tooling", "product", "tripped", "spared"),
    [("spin()", "pass", "tooling", "product"), ("pass", "spin()", "product", "tooling")],
    ids=["tooling_hog", "product_hog"],
)
def test_the_hogs_group_trips(tmp_path, tooling, product, tripped, spared):
    result = _inner_suite(tmp_path, _ONE_PER_GROUP.format(tooling=tooling, product=product))

    assert result.returncode == 1, result.stdout + result.stderr
    assert "2 passed" in result.stdout  # the budget failed the run, not a test
    tripped_groups = result.stderr.split("EXCEEDED: ")[1].split(" (see")[0]
    assert tripped in tripped_groups and spared not in tripped_groups, result.stderr


# A one-test suite under the `tooling` marker's gate, its test running a real
# tool: the gate fails it at teardown unless it is marked.
_TOOLING_CONFTEST = "from tests.tooling import pytest_runtest_setup, pytest_runtest_teardown\n"
_RUNS_A_TOOL = f"""\
import subprocess
import sys

import pytest


{{mark}}
def test_runs_a_tool():
    usage = subprocess.run(
        [sys.executable, {str(_ROOT / "scripts" / "kinds.py")!r}, "--help"],
        capture_output=True, text=True, check=True,
    )
    assert usage.stdout.startswith("usage: kinds.py")
"""


@pytest.mark.parametrize(
    ("mark", "status"), [("", 1), ("@pytest.mark.tooling", 0)], ids=["unmarked", "marked"]
)
def test_tooling_marker_is_required(tmp_path, mark, status):
    result = _inner_suite(tmp_path, _RUNS_A_TOOL.format(mark=mark), _TOOLING_CONFTEST)

    assert result.returncode == status, result.stdout + result.stderr
    assert "1 passed" in result.stdout  # the test itself always passes
    assert ("kinds.py" in result.stdout) is bool(status)  # the gate names the tool


def test_every_trigger_is_a_real_path():
    # A renamed directory or a typo would silently stop a path from running the tooling tests.
    for entry in tooling_triggers():
        path = _ROOT / entry
        assert (path.is_dir() if entry.endswith("/") else path.is_file()), f"{entry} is not in the repo"


def test_triggers_cover_the_schema_imports():
    # docs/schema.md renders what scripts/render-schema.py imports: an edit to any of it must
    # run test_schema_is_up_to_date, so the list is checked against the real import closure.
    probe = ("import runpy, sys; runpy.run_path('scripts/render-schema.py', run_name='probe'); "
             "print(*(m.__file__ for n, m in list(sys.modules.items()) if n.partition('.')[0] == "
             "'loom' and getattr(m, '__file__', None)), sep='\\n')")
    out = subprocess.run([sys.executable, "-c", probe], cwd=_ROOT, capture_output=True,
                         text=True, check=True).stdout
    triggers = tooling_triggers()
    for line in out.split():
        rel = Path(line).resolve().relative_to(_ROOT).as_posix()
        assert any(rel.startswith(t) if t.endswith("/") else rel == t for t in triggers), rel


def test_triggers_hold_the_group_files():
    # The files that define the groups and their budgets, and the referee layer the tooling tests run.
    assert {"tests/budget.py", "tests/conftest.py", "tests/tooling.py", "tests/support.py",
            "pyproject.toml", "scripts/", ".githooks/", ".claude/"
            } <= set(tooling_triggers())


# The four ways a test can be marked, as the two groups' `-m` expressions must sort them.
_MARKED = """\
import pytest


def test_plain(): pass


@pytest.mark.tooling
def test_tool(): pass


@pytest.mark.real_inference
def test_real(): pass


@pytest.mark.tooling
@pytest.mark.real_inference
def test_tool_real(): pass
"""


@pytest.mark.parametrize(("name", "expected"), [("PRODUCT_MARK", "test_plain"), ("TOOLING_MARK", "test_tool")])
def test_the_marks_split_the_suite(tmp_path, name, expected):
    # Each group's expression is spelled where it runs; both spellings must pick exactly their group.
    land = (_ROOT / "scripts" / "land_door.py").read_text()
    govrun = (_ROOT / "scripts" / "govrun.py").read_text()
    spelled = re.search(rf"^{name} = '(.*)'$", land, re.M).group(1)
    if name == "TOOLING_MARK":
        assert re.search(rf'^{name} = "(.*)"$', govrun, re.M).group(1) == spelled
    (tmp_path / "test_inner.py").write_text(_MARKED)
    listed = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", "-m", spelled,
         str(tmp_path)],
        cwd=tmp_path, capture_output=True, text=True, timeout=120, env={**os.environ, _NO_PLUGINS: "1"},
    ).stdout
    assert [ln.split("::")[1] for ln in listed.splitlines() if "::" in ln] == [expected]


# --- the machine-wide suite lock -----------------------------------------------------------
# A full session takes `budget.SuiteLock` before its first test and drops it when it ends, so no
# two sessions overlap in CPU accounting. These run small suites as processes, under their own lock
# file, each with the lock hook loaded as tests/conftest.py loads it.

_LOCK_CONFTEST = """\
from tests import budget
from tests.budget import pytest_collection_finish, pytest_runtest_protocol, pytest_sessionfinish, pytest_sessionstart

budget.MIN_ITEMS = {min_items}
budget.LOCK_POLL_SECONDS = 0.05
budget.LOCK_WAIT_SECONDS = {wait_seconds}
budget.CPU_SECONDS = dict.fromkeys(budget.GROUPS, 600.0)
"""


def _lock_env(lock: Path, held: bool = False) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in ("COVERAGE_RUN", budget.HELD_ENV)}
    return {**env, "PYTHONPATH": str(_ROOT), budget.LOCK_ENV: str(lock), _NO_PLUGINS: "1",
            **({budget.HELD_ENV: str(os.getpid())} if held else {})}


def _lock_suite(tmp_path: Path, lock: Path, min_items: int = 1, held: bool = False, out=None, wait: bool = True,
                wait_seconds: float = budget.LOCK_WAIT_SECONDS):
    """A one-test suite under the lock hook, started now. Returns the process (or, with wait, its result)."""
    suite = tmp_path / "inner"
    suite.mkdir(exist_ok=True)
    (suite / "conftest.py").write_text(_LOCK_CONFTEST.format(min_items=min_items, wait_seconds=wait_seconds))
    (suite / "test_inner.py").write_text("def test_ok():\n    pass\n")
    argv = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(suite)]
    if not wait:
        return subprocess.Popen(argv, cwd=suite, env=_lock_env(lock, held), stdout=out, stderr=subprocess.STDOUT, text=True)
    return subprocess.run(argv, cwd=suite, env=_lock_env(lock, held), capture_output=True, text=True, timeout=30)


def _hold(lock: Path) -> int:
    """Another session's hold on `lock`: the flock and the line it writes, without this process's HELD_ENV."""
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    os.write(fd, json.dumps({"pid": os.getpid(), "since": "2026-10-09T12:00:00", "cwd": "/elsewhere", "args": "-q tests"}).encode())
    return fd


def test_a_full_session_waits_for_it(tmp_path):
    lock, log = tmp_path / "suite.lock", tmp_path / "inner.log"
    fd = _hold(lock)
    with log.open("w") as out:
        proc = _lock_suite(tmp_path, lock, out=out, wait=False)
        try:
            deadline = time.monotonic() + 20
            while "waiting for" not in log.read_text() and time.monotonic() < deadline:
                time.sleep(0.05)
            said = log.read_text()
            assert f"waiting for pid {os.getpid()} since 2026-10-09T12:00:00 in /elsewhere running `pytest -q tests`" in said
            time.sleep(0.5)
            assert proc.poll() is None and "passed" not in log.read_text()  # no test ran while another suite holds it
            os.close(fd)  # the other suite ends
            fd = -1
            assert proc.wait(timeout=30) == 0
        finally:
            if fd >= 0:
                os.close(fd)
            if proc.poll() is None:
                proc.kill()
    done = log.read_text()
    assert "suite lock: taken after" in done and "1 passed" in done


def test_a_killed_suites_lock_is_taken(tmp_path, monkeypatch):
    monkeypatch.setenv(budget.HELD_ENV, "4242")  # whatever session runs this test, its own value is put back
    lock = tmp_path / "suite.lock"
    code = ("import os, sys, time\nfrom pathlib import Path\nfrom tests import budget\n"
            "budget.SuiteLock(Path(sys.argv[1])).acquire({'pid': os.getpid(), 'since': 't', 'cwd': '/x', 'args': '-q'}, print)\n"
            "print('held', flush=True)\ntime.sleep(300)\n")
    holder = subprocess.Popen([sys.executable, "-c", code, str(lock)], env=_lock_env(lock), stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        holder.kill()  # no release: the process is simply gone
        holder.wait()
        mine = budget.SuiteLock(lock)
        began = time.monotonic()
        try:
            mine.acquire({"pid": os.getpid(), "since": "now", "cwd": "/y", "args": "-q"}, lambda line: None)
            assert time.monotonic() - began < 5
            assert f'"pid": {os.getpid()}' in lock.read_text() and f'"pid": {holder.pid}' not in lock.read_text()
        finally:
            mine.release()
    finally:
        holder.kill()


def test_a_pytest_below_a_holder_takes_none(tmp_path, monkeypatch):
    """One test running another full session must not wait for its own parent (a deadlock)."""
    monkeypatch.delenv(budget.HELD_ENV, raising=False)  # this test plays the holder; the real outer value is put back
    lock = tmp_path / "suite.lock"
    mine = budget.SuiteLock(lock)
    mine.acquire({"pid": os.getpid(), "since": "now", "cwd": "/y", "args": "-q"}, lambda line: None)
    try:
        assert os.environ[budget.HELD_ENV] == str(os.getpid())  # what a child inherits
        done = _lock_suite(tmp_path, lock, held=True)
    finally:
        mine.release()
    assert done.returncode == 0, done.stdout + done.stderr
    assert "waiting" not in done.stdout + done.stderr and "1 passed" in done.stdout
    assert budget.HELD_ENV not in os.environ  # released: nothing above this test but the monkeypatch


def test_a_partial_session_takes_no_lock(tmp_path):
    lock = tmp_path / "suite.lock"
    fd = _hold(lock)
    try:
        done = _lock_suite(tmp_path, lock, min_items=100)  # one test is no full session: it runs at once
    finally:
        os.close(fd)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "waiting" not in done.stdout + done.stderr and "1 passed" in done.stdout


def test_a_lock_that_never_frees_gives_up(tmp_path, monkeypatch):
    lock = tmp_path / "suite.lock"
    fd = _hold(lock)
    monkeypatch.setattr(budget, "LOCK_WAIT_SECONDS", 0.2)
    monkeypatch.setattr(budget, "LOCK_POLL_SECONDS", 0.05)
    said = []
    try:
        with pytest.raises(TimeoutError, match=f"pid {os.getpid()} since .* still holds .* after"):
            budget.SuiteLock(lock).acquire({"pid": 1, "since": "t", "cwd": "/", "args": ""}, said.append)
    finally:
        os.close(fd)
    assert len(said) == 1 and "waiting for pid" in said[0]  # told once, not on every poll


def test_the_budget_counts_from_the_lock(monkeypatch):
    """The budget starts when the lock is taken: the wait, and the startup before it, are out of every group's clock."""
    clock = {"wall": 100.0, "cpu": 10.0}
    monkeypatch.delenv(budget.HELD_ENV, raising=False)
    monkeypatch.setattr(budget, "time", SimpleNamespace(monotonic=lambda: clock["wall"]))
    monkeypatch.setattr(budget, "cpu_seconds", lambda: clock["cpu"])

    class Waits:
        def __init__(self, path):
            pass

        def acquire(self, who, say):
            clock["wall"] += 30.0
            clock["cpu"] += 3.0

    monkeypatch.setattr(budget, "SuiteLock", Waits)
    config = SimpleNamespace(_loom_suite_start=(90.0, 5.0), pluginmanager=SimpleNamespace(get_plugin=lambda name: None),
                             invocation_params=SimpleNamespace(dir=Path("/w"), args=("-q",)))
    budget.pytest_collection_finish(SimpleNamespace(items=[_item("product")] * budget.MIN_ITEMS, config=config))
    assert config._loom_suite_start == (130.0, 13.0) and isinstance(config._loom_suite_lock, Waits)
    assert config._loom_before_lock == (10.0, 5.0)  # startup before the lock was asked for, apart from the wait


def test_locked_run_names_startup(tmp_path):
    done = _lock_suite(tmp_path, tmp_path / "suite.lock")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "s CPU of startup before it is not)" in done.stderr and "counted from the suite lock" in done.stderr


def test_collecting_alone_takes_no_lock(tmp_path):
    """--collect-only runs nothing, so it neither waits for a suite nor holds one up, whatever it collects."""
    lock = tmp_path / "suite.lock"
    fd = _hold(lock)
    try:
        suite = tmp_path / "inner"
        suite.mkdir()
        (suite / "conftest.py").write_text(_LOCK_CONFTEST.format(min_items=1, wait_seconds=1))
        (suite / "test_inner.py").write_text("def test_ok():\n    pass\n")
        done = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", str(suite)],
                              cwd=suite, env=_lock_env(lock), capture_output=True, text=True, timeout=30)
    finally:
        os.close(fd)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "waiting" not in done.stdout + done.stderr and "1 test collected" in done.stdout and "suite:" not in done.stderr


def test_no_place_for_the_lock_is_no_stop(tmp_path):
    (tmp_path / "file").write_text("not a directory\n")
    done = _lock_suite(tmp_path, tmp_path / "file" / "suite.lock")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "suite lock: not taken" in done.stdout and "1 passed" in done.stdout


# --- what each part of the lock is held to (GD-2) -----------------------------------------------------------


def _open_fds() -> set:
    found = set()
    for fd in range(256):  # tests/conftest.py pins the descriptor limit at 256
        try:
            os.fstat(fd)
        except OSError:
            continue
        found.add(fd)
    return found


def test_conftest_wires_budget_hooks(request):
    """Removing the import from tests/conftest.py would turn the budgets and the lock off and every other test
    would still pass: this session must hold each hook the budget module defines."""
    for name in ("pytest_sessionstart", "pytest_collection_finish", "pytest_runtest_protocol", "pytest_sessionfinish"):
        functions = [impl.function for impl in getattr(request.config.hook, name).get_hookimpls()]
        assert getattr(budget, name) in functions, f"tests/conftest.py does not load budget.{name}"


def test_lock_path_follows_the_log(monkeypatch, tmp_path):
    monkeypatch.delenv(budget.LOCK_ENV, raising=False)
    monkeypatch.delenv("GOVLOG_DB", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    default = tmp_path / "home" / ".local" / "share" / "loom-governor"
    assert budget.lock_path() == default / "pytest-suite.lock" and govlog.db_file().parent == default
    monkeypatch.setenv("GOVLOG_DB", str(tmp_path / "copy" / "log.sqlite"))
    assert budget.lock_path() == tmp_path / "copy" / "pytest-suite.lock" == govlog.db_file().parent / "pytest-suite.lock"
    monkeypatch.setenv(budget.LOCK_ENV, str(tmp_path / "explicit.lock"))
    assert budget.lock_path() == tmp_path / "explicit.lock"


def test_a_live_pid_is_told_from_a_dead_one(monkeypatch):
    assert budget._alive(os.getpid())
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    assert not budget._alive(child.pid)

    def denied(pid, sig):
        raise PermissionError

    monkeypatch.setattr(budget.os, "kill", denied)
    assert budget._alive(1)  # a process of another user is alive


def test_session_above_is_alive(monkeypatch):
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    for held, expected in ((str(os.getppid()), True), (str(os.getpid()), False), (str(child.pid), False),
                           ("", False), ("not-a-pid", False)):
        monkeypatch.setenv(budget.HELD_ENV, held)
        assert budget._held_above() is expected, held
    monkeypatch.delenv(budget.HELD_ENV)
    assert budget._held_above() is False


def test_a_new_holder_replaces_a_longer_line(tmp_path):
    """The previous holder's line, left by a killed session, must not outlive the new one's: ftruncate, then write."""
    path = tmp_path / "suite.lock"
    path.write_text(json.dumps({"pid": 1, "since": "x" * 200, "cwd": "/" + "d" * 200, "args": "-q"}))
    mine, who = budget.SuiteLock(path), {"pid": os.getpid(), "since": "now", "cwd": "/y", "args": "-q"}
    mine.acquire(who, lambda line: None)
    try:
        assert json.loads(path.read_text()) == who
    finally:
        mine.release()


def test_lock_fd_not_inherited(tmp_path):
    mine = budget.SuiteLock(tmp_path / "suite.lock")
    mine.acquire({"pid": 1, "since": "t", "cwd": "/", "args": ""}, lambda line: None)
    try:
        assert os.get_inheritable(mine.fd) is False  # a child process never keeps the lock alive
    finally:
        mine.release()


def test_giving_up_closes_the_descriptor(tmp_path, monkeypatch):
    lock = tmp_path / "suite.lock"
    fd = _hold(lock)
    monkeypatch.setattr(budget, "LOCK_WAIT_SECONDS", 0.1)
    monkeypatch.setattr(budget, "LOCK_POLL_SECONDS", 0.02)
    before = _open_fds()
    try:
        with pytest.raises(TimeoutError):
            budget.SuiteLock(lock).acquire({"pid": 1, "since": "t", "cwd": "/", "args": ""}, lambda line: None)
        assert _open_fds() == before
    finally:
        os.close(fd)


def test_giving_up_exits_3(tmp_path):
    lock = tmp_path / "suite.lock"
    fd = _hold(lock)
    try:
        done = _lock_suite(tmp_path, lock, wait_seconds=0.3)
        held = json.loads(lock.read_text())
    finally:
        os.close(fd)
    assert done.returncode == 3, done.stdout + done.stderr
    assert "the suite lock: gave up waiting" in done.stdout + done.stderr and "passed" not in done.stdout
    assert held["cwd"] == "/elsewhere"  # the holder's line is not touched by a session that never held it


def test_a_session_end_gives_the_lock_back(tmp_path, monkeypatch):
    monkeypatch.delenv(budget.HELD_ENV, raising=False)
    path = tmp_path / "suite.lock"
    for judging_fails in (False, True):
        mine = budget.SuiteLock(path)
        mine.acquire({"pid": os.getpid(), "since": "t", "cwd": "/", "args": ""}, lambda line: None)
        session = SimpleNamespace(items=[], exitstatus=0, config=SimpleNamespace(_loom_suite_start=None, _loom_suite_lock=mine))
        if judging_fails:
            monkeypatch.setattr(budget, "_judge_budgets", lambda *a: (_ for _ in ()).throw(RuntimeError("judging broke")))
            with pytest.raises(RuntimeError):
                budget.pytest_sessionfinish(session, 0)
        else:
            budget.pytest_sessionfinish(session, 0)
        assert mine.fd is None and budget.HELD_ENV not in os.environ
        other = os.open(path, os.O_RDWR)
        try:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)  # free: it raises while the session still holds it
        finally:
            os.close(other)


def test_outer_holders_mark_restored(tmp_path, monkeypatch):
    monkeypatch.setenv(budget.HELD_ENV, "4242")
    mine = budget.SuiteLock(tmp_path / "suite.lock")
    mine.acquire({"pid": 1, "since": "t", "cwd": "/", "args": ""}, lambda line: None)
    assert os.environ[budget.HELD_ENV] == str(os.getpid())
    mine.release()
    assert os.environ[budget.HELD_ENV] == "4242"
    mine.release()  # a second release changes nothing
    assert os.environ[budget.HELD_ENV] == "4242"


def test_group_outlasts_lock_wait():
    """`run stop --reason done` runs the tooling group under this timeout, and its pytest may wait the whole lock
    wait first: the same number for both would kill the run it was waiting to start."""
    assert govrun.TOOLING_TIMEOUT >= budget.LOCK_WAIT_SECONDS + 1800

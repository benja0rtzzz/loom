"""The doors as processes: scripts/unit.sh and scripts/land.sh, the wrappers that run scripts/unit_door.py and scripts/land_door.py.

What a process shows and a function does not: the wrapper starts (uv, the caller's `UV`, `GH` and `DANGER_BIN`, CDPATH), the
temp files and the throwaway worktree go under TMPDIR and are gone on every exit path, and the landing's git and kinds.py answer
for real. Every decision is tested in-process, in tests/test_unit_door.py, tests/test_land_door.py and tests/test_land_suite.py.

No network: `origin` is a bare repo under `tmp_path`; `gh`, the suite's `uv` and danger.py are stub scripts (the doors' `GH`, `UV`
and `DANGER_BIN` variables) that serve the goal issue, a passing or failing suite, and the signals.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from .doors import CHECKLIST, OUTCOME, Lane, add_unit, clean_env, goal_issue, git as _git, landing_repo, lane_template_for, outcome_text, worktrees as _worktrees

pytestmark = pytest.mark.tooling

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT / "scripts"))
import danger  # noqa: E402

_OPEN = _REPO_ROOT / "scripts" / "unit.sh"
_LAND = _REPO_ROOT / "scripts" / "land.sh"


def test_every_gate_test_is_classed():
    """A test file that names a script or a hook, or carries the `tooling` marker, pins a gate:
    hollowing it unpins the gate with the gate untouched, so it is how we work. So is a helper such a
    file imports from tests/ (tests/doors.py ...), which does the same from beneath.
    The list is the class table's own (the only one); a new such file fails here until it is added to it."""
    names = {p.name for p in (_REPO_ROOT / "scripts").iterdir() if p.is_file() and not p.name.startswith(".")}
    names |= {p.name for p in (_REPO_ROOT / ".githooks").iterdir() if p.is_file() and not p.name.startswith(".")}
    pins = []
    for path in sorted((_REPO_ROOT / "tests").glob("test_*.py")):
        text = path.read_text(encoding="utf-8")
        if "mark.tooling" in text or any(name in text for name in names):
            pins.append(f"tests/{path.name}")
    assert pins, "the detection found no gate test: it is broken"
    assert [p for p in pins if p not in danger.GATE_TESTS] == [], "add each to the how-we-work class in scripts/danger.py"
    assert [p for p in danger.GATE_TESTS if not (_REPO_ROOT / p).is_file()] == [], "the class table names a test file that is gone"
    imported = {f"tests/{name}.py" for p in pins
                for name in re.findall(r"^from \.(?: import )?(\w+)", (_REPO_ROOT / p).read_text(encoding="utf-8"), re.M)}
    helpers = sorted(h for h in imported if (_REPO_ROOT / h).is_file() and not h.startswith("tests/test_"))
    # shared product and gate helpers: support.py's gate-relevant changes are caught by the tooling tests it triggers; the three the dev loop's handler test imports are
    # also imported by product tests, which classing them as how we work would hold behind the gates label; so are the fixtures that make a file cheaper
    shared = {"tests/support.py", "tests/children_support.py", "tests/devloop_support.py", "tests/parse_cache.py", "tests/tmp_dirs.py", "tests/one_certificate.py",
              "tests/cheap_spawns.py"}
    assert {"tests/doors.py", *shared} <= set(helpers), "the detection found no helper: it is broken"
    product = (p for p in sorted((_REPO_ROOT / "tests").glob("test_*.py")) if f"tests/{p.name}" not in pins)
    used = {f"tests/{name}.py" for p in product for name in re.findall(r"^from \.(?: import )?(\w+)", p.read_text(encoding="utf-8"), re.M)}
    assert sorted(shared - used) == [], "a shared helper is imported by no product test: class it as how we work in scripts/danger.py"
    assert [h for h in helpers if h not in shared and "how we work" not in danger.touches(h)] == [], "add each helper to the how-we-work class in scripts/danger.py"


@pytest.mark.parametrize("wrapper", [_OPEN, _LAND], ids=["unit", "land"])
def test_a_wrapper_is_thin_and_execs(wrapper):
    """The decisions live in Python (tests/test_unit_door.py, tests/test_land_door.py): a door's shell is a wrapper that execs
    its entry, under 40 lines, and holds no decision of its own."""
    text = wrapper.read_text(encoding="utf-8")
    entry = "unit_door.py" if wrapper == _OPEN else "land_door.py"
    assert len(text.splitlines()) < 40
    assert f"exec uv run --offline --no-project --python '>=3.11' python \"$HERE/{entry}\" \"$@\"" in text
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert "unset CDPATH" in code and not re.search(r"\b(jq|awk|sed|git|mktemp|gh)\b", code)


# CDPATH makes `cd` echo its target, so `$(cd "$(dirname "$0")" && pwd)` captured two lines and the danger.py lookup died
# after the push. Only a relative `$0` not starting with `.` consults CDPATH: hence `tools/…`, a symlink standing in for a
# worktree's own `scripts/`.
_CDPATH_ENV = {"CDPATH": "."}


def _link_scripts(where: Path) -> str:
    # `.loom` is on the manifest's allowlist, so the link never counts as a stray file.
    (where / ".loom").symlink_to(_REPO_ROOT / "scripts")
    return ".loom/"


# --- unit.sh ------------------------------------------------------------------


@pytest.fixture(scope="module")
def lane_template(tmp_path_factory) -> Path:
    return lane_template_for(tmp_path_factory)


@pytest.fixture
def lane(tmp_path, lane_template):
    return Lane(tmp_path, lane_template)


def _clean(lane) -> None:
    """The door's temp files and its throwaway worktree are gone on every exit path."""
    assert list(lane.tmpdir.iterdir()) == []
    assert _worktrees(lane) == [f"worktree {lane.work}"]


def test_a_unit_reaches_the_local_goal_only(lane):
    """As processes: a unit is published and ticked on the local goal branch, a conflicting one is refused leaving nothing behind (no
    temp file, no worktree, the change staged again), and the first is reworked by an --amend that replaces its commit. No push, no
    fetch of the goal, no PR."""
    prefix = _link_scripts(lane.work)  # run from a relative path under a CDPATH, which made `cd` echo its target
    (lane.work / ".git" / "info" / "exclude").write_text(".loom\n")
    lane.start("b")
    lane.stage("shared.txt", "from b\n")
    lane.write_msg("feat(#38): b\n\nWhy: because.\nRisk: a wrong guard fails its test.\n")
    first = lane.run("38", "--msg-file", str(lane.msg), "--suite", "12 passed", "--mutation", "dropped the guard; test_x failed", "--covers", CHECKLIST[1],
                     script=prefix + "unit.sh", env=_CDPATH_ENV)
    assert first.returncode == 0, first.stderr
    assert first.stdout.splitlines()[0].startswith("unit: published unit 'b' as ")
    assert lane.stub.boxes() == [False, True, False], "the tracker door ticked the covered line, as a process"
    assert lane.local_log() == ["feat(#38): b"] and lane.remote() is None, "the unit reaches the local goal branch; origin is not touched"
    assert not [v for v in lane.stub.verbs() if v[0] == "pr"], "no PR is read, listed or made"
    tip = lane.local()
    lane.start("a", base="origin/main")
    lane.stage("shared.txt", "from a\n")
    lane.write_msg("feat(#38): a\n\nWhy: because.\nRisk: a wrong guard fails its test.\n")
    refused = lane.publish("--covers", "the first")
    assert refused.returncode != 0 and "does not apply cleanly" in refused.stderr
    assert lane.local() == tip and lane.stub.boxes() == [False, True, False] and _git(["diff", "--cached", "--name-only"], lane.work) == "shared.txt"
    _clean(lane)
    _git(["checkout", "-q", "-f", "b"], lane.work)  # the refused unit's change is dropped
    lane.stage("fix.txt")
    lane.write_msg("feat(#38): b, reworked\n\nWhy: bounce.\nRisk: a wrong guard fails its test.\n")
    amended = lane.publish("--amend")
    assert amended.returncode == 0, amended.stderr
    assert amended.stdout.splitlines()[0].startswith("unit: amended unit 'b' as ")
    assert lane.local() != tip and lane.local_log() == ["feat(#38): b, reworked"] and lane.local_files() == ["README.md", "fix.txt", "shared.txt"]
    assert lane.remote() is None
    _clean(lane)


@pytest.mark.parametrize("flag", [["--danger", "3"], ["--ruling", "a ruling"], ["--open"]], ids=["danger", "ruling", "open"])
def test_no_estimate_size_or_open_flags(lane, flag):
    """A guessed number is no input, a size is no gate, a ruling is no part of a unit, and `--open` made a PR, which no longer exists:
    the flags are gone, so the door prints its usage (which names none of them)."""
    lane.stage()
    before = lane.head()
    result = lane.publish(*flag)
    assert result.returncode == 2 and "usage:" in result.stderr and flag[0] not in result.stderr
    assert lane.head() == before and lane.local() is None and lane.remote() is None and not [v for v in lane.stub.verbs() if v[0] == "pr"]


# --- land.sh ------------------------------------------------------------------

_STUB_GH = """#!/bin/sh
if [ "$1 $2" = "issue view" ]; then cat "$STUB_ISSUE"; exit 0; fi
echo "gh stub: not served: $*" >&2
exit 1
"""
_STUB_DANGER = """#!/bin/sh
cat "$STUB_OUTCOME"
"""
_STUB_UV = """#!/bin/sh
case "$*" in
  *pytest*)
    if [ -e FAIL ]; then echo "FAILED tests/test_x.py::test_boom"; exit 1; fi
    echo "suite: product 1.5s CPU of an 80s budget"
    echo "3 passed"
    exit 0 ;;
esac
echo "uv stub: not served: $*" >&2
exit 1
"""


@pytest.fixture
def landing(tmp_path):
    """A landing repository, and the stubs a wrapper's process reads: gh (the goal issue), the suite's uv and danger.py, the
    governor log and the temp dir under the test's own directory, never the maintainer's."""
    origin, work = landing_repo(tmp_path)
    bin_dir = tmp_path / "stubs"
    bin_dir.mkdir()
    for name, text in (("gh", _STUB_GH), ("uv", _STUB_UV), ("danger", _STUB_DANGER)):
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    (tmp_path / "tmp").mkdir()
    issue = tmp_path / "issue.json"
    issue.write_text(json.dumps(goal_issue()))
    outcome = tmp_path / "outcome.txt"
    outcome.write_text(outcome_text())
    env = clean_env({"GH": str(bin_dir / "gh"), "UV": str(bin_dir / "uv"), "DANGER_BIN": str(bin_dir / "danger"),
                     "GOVLOG_DB": str(tmp_path / "govlog" / "govlog.sqlite"), "TMPDIR": str(tmp_path / "tmp"),
                     "STUB_ISSUE": str(issue), "STUB_OUTCOME": str(outcome)})
    return {"root": tmp_path, "origin": origin, "work": work, "env": env}


def _land(landing, *args: str, script: str | None = None, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", script or str(_LAND), "38", *args], cwd=landing["work"], capture_output=True, text=True,
                          env={**landing["env"], **(env or {})})


def _main(landing) -> str:
    return _git(["rev-parse", "main"], landing["work"])


def test_land_lands_through_the_wrapper(landing):
    """As a process: the wrapper runs the door, the suite runs through the caller's `UV`, and local main moves to the one goal commit;
    origin is not touched and nothing is pushed."""
    work = landing["work"]
    base, origin_before = _main(landing), _git(["for-each-ref", "--format=%(refname) %(objectname)"], landing["origin"])
    result = _land(landing, "--outcome", OUTCOME)
    assert result.returncode == 0, result.stderr
    assert _git(["rev-parse", "main^"], work) == base
    assert re.search(r"^land: landed goal #38 as [0-9a-f]{7} on local main; nothing pushed\.$", result.stdout, re.M), result.stdout
    assert "after the demo, the maintainer pushes: git push origin main" in result.stdout
    assert _git(["for-each-ref", "--format=%(refname) %(objectname)"], landing["origin"]) == origin_before
    assert (landing["root"] / "govlog" / "landing-cpu.jsonl").is_file(), "the CPU figure is kept beside the governor log"
    assert list((landing["root"] / "tmp").iterdir()) == [] and _worktrees_of(work) == [f"worktree {work}"]


def test_land_no_outcome_moves_nothing(landing):
    before = _main(landing)
    result = _land(landing)
    assert result.returncode == 1 and '--outcome "<line>" is required' in result.stderr, result.stderr
    assert _main(landing) == before


def test_land_usage_has_no_pr_flags(landing):
    """The PR-only flags are gone: `--record` is a usage error that names nothing of a hold."""
    result = _land(landing, "--record", "--decision-file", "d.md")
    assert result.returncode == 2 and "usage:" in result.stderr and "--record" not in result.stderr, result.stderr


def test_land_red_suite_moves_nothing(landing):
    work = landing["work"]
    add_unit(work, "broken", "FAIL", text="x\n")
    before = _main(landing)
    result = _land(landing, "--outcome", OUTCOME)
    assert result.returncode == 1 and "the suite fails on goal #38" in result.stderr, result.stderr
    assert _main(landing) == before and list((landing["root"] / "tmp").iterdir()) == [] and _worktrees_of(work) == [f"worktree {work}"]


def test_land_lands_under_cdpath(landing):
    """The wrapper runs from a relative path under CDPATH, as a worker's worktree does: the door still finds its own directory."""
    work = landing["work"]
    prefix = _link_scripts(work)
    (work / ".git" / "info" / "exclude").write_text(".loom\n")
    result = _land(landing, "--outcome", OUTCOME, script=prefix + "land.sh", env=_CDPATH_ENV)
    assert result.returncode == 0, result.stderr
    assert "landed goal #38" in result.stdout


def _worktrees_of(work: Path) -> list[str]:
    return [line for line in _git(["worktree", "list", "--porcelain"], work).splitlines() if line.startswith("worktree ")]

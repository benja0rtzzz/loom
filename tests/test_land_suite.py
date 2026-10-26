"""The suite a landing runs (scripts/land_door.py), on real git: the product group first and always, on main's pytest settings; the tooling
files tooling_map.py picks for what the goal changed; each connector member the goal touches; and the CPU each group spent (the
Outcome's figures, the flag over 85% of a budget, the delta from the last landing). The map itself is tests/test_tooling_map.py's.

The door runs through tests/test_land_door.py's `Fake` shell: pytest is recorded (its argv, its cwd and its config file's text), so
what a group ran is read from what the door actually passed.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from .doors import GOAL, MAIN_PYPROJECT, OUTCOME, PRODUCT_MARK, TOOLING_MARK, add_unit, git as _git, landing_repo, unit_message
from .test_land_door import Fake, land

pytestmark = pytest.mark.tooling

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT / "scripts"))
import door  # noqa: E402
import land_door  # noqa: E402

_BUDGETS = {"product": 80.0, "tooling": 170.0}


@pytest.fixture
def repo(tmp_path):
    _, work = landing_repo(tmp_path)
    return tmp_path, work


@pytest.fixture
def fake(repo):
    root, work = repo
    return Fake(root, work)


def add_files(work: Path, name: str, files: dict[str, str]) -> None:
    """One unit's commit on the goal branch, touching each of `files`, made as the unit door makes one; back on main."""
    _git(["checkout", "-q", GOAL], work)
    for path, text in files.items():
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_text(text)
        _git(["add", path], work)
    _git(["commit", "-q", "-m", unit_message(name)], work)
    _git(["checkout", "-q", "main"], work)


# --- the groups the door runs --------------------------------------------------------------------------------------------


def test_product_group_runs_first_on_main(fake, capsys, repo):
    root, work = repo
    add_unit(work, "hostile", "pyproject.toml", "[tool.pytest.ini_options]\ntestpaths = []\n")  # the goal's own settings
    code, _, err = land(fake, capsys)
    assert code == 0, err
    first = fake.suites[0]
    assert first["group"] == "product" and PRODUCT_MARK in first["argv"]
    assert first["config"] == MAIN_PYPROJECT, "the suite runs by main's pytest settings, never the goal's"
    assert Path(first["cwd"]).resolve() != work.resolve(), "the suite runs in the throwaway worktree"


def test_tooling_group_runs_mapped_files(fake, capsys, repo):
    root, work = repo
    add_files(work, "gate", {"scripts/land_door.py": "# changed\n", "tests/test_land_door.py": "import pytest\npytestmark = pytest.mark.tooling\n"})
    code, out, err = land(fake, capsys)
    assert code == 0, err
    tooling = [s for s in fake.suites if s["group"] == "tooling"]
    assert tooling, "a changed gate runs the tooling group"
    argv = tooling[0]["argv"]
    assert TOOLING_MARK in argv and "tests/test_land_door.py" in argv, "the map names the test file of the door it changed"
    assert "tooling=1.5" in _outcome_line(root, work)


def test_no_tooling_trigger_runs_no_group(fake, capsys, repo):
    code, _, err = land(fake, capsys)
    assert code == 0, err
    assert [s["group"] for s in fake.suites] == ["product"]
    assert "tooling=- product=1.5" in _outcome_line(*repo)


def test_a_touched_connector_runs_its_suite(fake, capsys, repo):
    root, work = repo
    add_files(work, "adapter", {
        "connectors/adapters/demo/pyproject.toml": '[project]\nname = "loom-adapter-demo"\n',
        "connectors/adapters/demo/tests/test_demo.py": "def test_demo():\n    pass\n",
    })
    code, _, err = land(fake, capsys)
    assert code == 0, err
    assert [s["package"] for s in fake.suites if s["package"]] == ["loom-adapter-demo"]


def _outcome_line(root: Path, work: Path) -> str:
    """The Verified line the landing wrote: its last line, the Outcome with each group's CPU."""
    lines = _git(["log", "-1", "--format=%B"], work).split("\n")
    return lines[lines.index("## Verified") + 2]


def test_the_outcome_keeps_each_groups_cpu(fake, capsys, repo):
    root, work = repo
    code, _, err = land(fake, capsys)
    assert code == 0, err
    assert _outcome_line(root, work) == f"{OUTCOME} tooling=- product=1.5"


# --- the CPU figures, budgets and flags, as pure functions ---------------------------------------------------------------


def test_suite_cpu_reads_the_suites_own_line():
    log = "3 passed\nsuite: product 40.26s CPU of a 80s budget, 2.0s wall\nsuite: tooling 12s CPU of a 170s budget\n"
    assert land_door.suite_cpu(log, "product") == 40.26 and land_door.suite_cpu(log, "tooling") == 12.0
    assert land_door.suite_cpu("3 passed\n", "product") is None


def test_cpu_tail_dash_for_group_not_run():
    assert land_door.cpu_tail({"tooling": None, "product": 40.26}) == " tooling=- product=40.3"
    assert land_door.cpu_tail({}) == " tooling=- product=-"


def test_read_budgets_from_source():
    text = "PRODUCT = 'product'\nTOOLING = 'tooling'\nCPU_SECONDS = {PRODUCT: 80.0, TOOLING: 170}\n"
    assert land_door.read_budgets(text) == {"product": 80.0, "tooling": 170.0}
    with pytest.raises(door.Refusal, match="CPU budgets"):
        land_door.read_budgets("CPU_SECONDS = {'product': 1}\n")


def test_a_group_over_85_percent_is_flagged():
    assert land_door.cpu_flags({"product": 60.0}, _BUDGETS, {"product": 70.0}) == [], "60 of 80 s is under 85%"
    flags = land_door.cpu_flags({"product": 70.0, "tooling": None}, _BUDGETS, {"product": 66.5})
    assert flags == ["its product group spent 70.0 s CPU, over 85% of its 80 s budget (+3.5 s from the last landing's 66.5 s)"]
    assert land_door.cpu_flags({"product": 70.0}, _BUDGETS, {})[0].endswith("(no earlier landing figure is recorded)")
    assert land_door.cpu_flags({"tooling": 160.0}, _BUDGETS, {})[0].startswith("its tooling group")


def test_cpu_log_sits_beside_governor_log(tmp_path):
    assert land_door.cpu_log({"GOVLOG_DB": str(tmp_path / "x" / "log.sqlite")}) == tmp_path / "x" / land_door.CPU_FILE
    assert land_door.CPU_FILE == "landing-cpu.jsonl"


def test_last_figures_are_the_last_recorded(tmp_path):
    path = tmp_path / land_door.CPU_FILE
    path.write_text(json.dumps({"product": 2.5, "tooling": None}) + "\nnot json\n" + json.dumps({"product": 3.5}) + "\n")
    assert land_door.last_figures(path) == {"product": 3.5}
    assert land_door.last_figures(tmp_path / "gone.jsonl") == {}

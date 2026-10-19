"""The suite a landing runs (scripts/pr_land.py): the two groups, the tooling files the map picks, the connector members, and
the CPU each group spent: the Outcome's figures, the flag over 85% of a budget, the delta from the last landing.

In-process, like tests/test_pr_land.py: the repository is in memory (`Scripted`) unless a test asks for `real_git`.
The map itself is tests/test_tooling_map.py's.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tomllib
from pathlib import Path

import pytest

from .doors import (MAIN_PYPROJECT, OUTCOME, PRODUCT_MARK, TOOLING_MARK, Land, Memory, ScriptedLand, clean_env, git as _git,
                    land_template_for, outcome_text as _outcome, run_door, worktrees as _worktrees)
from .tooling import tooling_triggers

pytestmark = pytest.mark.tooling

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT / "scripts"))
import govlog  # noqa: E402
import pr_door  # noqa: E402
import pr_land  # noqa: E402
import tooling_map  # noqa: E402

_BUDGETS = pr_land.read_budgets((_REPO_ROOT / "tests" / "budget.py").read_text(encoding="utf-8"))
_PRODUCT, _TOOLING = _BUDGETS["product"], _BUDGETS["tooling"]
_MARKED = "import pytest\n\n\n@pytest.mark.tooling\ndef test_x(): pass\n"
_DECISION = "Question: q\nContext: c\nOptions: o\nRecommendation: r\n"


@pytest.fixture(scope="module")
def land_template(tmp_path_factory) -> Path:
    return land_template_for(tmp_path_factory)


@pytest.fixture
def real_git():
    """A test that asks for this one runs on a sandbox clone with real git; the others on a repository in memory."""


@pytest.fixture
def land(request, tmp_path, land_template):
    if "real_git" in request.fixturenames:
        return Land(tmp_path, land_template, inproc=True)
    return ScriptedLand(tmp_path)


def _writes(land):
    return [c for c in land.stub.calls() if c[:2] in (["pr", "comment"], ["pr", "edit"], ["pr", "merge"]) or (c[0] == "api" and c[1] != "graphql")]


def _body_after(land) -> str:
    (edit,) = [c for c in land.stub.calls() if c[:2] == ["pr", "edit"]]
    return edit[4]


def _squashed(land) -> list[str]:
    """The `gh pr merge` the landing made: a squash pinned to the head the suite tested."""
    (merge,) = [c for c in land.stub.calls() if c[:2] == ["pr", "merge"]]
    assert merge[3] == "--squash" and merge[-2:] == ["--match-head-commit", land.sha], merge
    return merge


def _verified(body: str) -> str:
    """The one line under Verified: the gate, then the Outcome."""
    (line,) = _lines(body, "Verified")
    return line


def _triggers(result) -> str:
    """The review triggers a landing printed to the governor (the sentences danger.py and the CPU flag name)."""
    return "".join(line.strip().removeprefix("triggers: ") for line in result.stdout.splitlines() if line.strip().startswith("triggers: "))


def _label_args(land) -> list[str]:
    (edit,) = [c for c in land.stub.calls() if c[:2] == ["pr", "edit"]]
    return edit[5:]


def _lines(body: str, section: str) -> list:
    out, inside = [], False
    for line in body.splitlines():
        if line.startswith("## "):
            inside = line == f"## {section}"
        elif inside and line:
            out.append(line)
    return out


def _decision(land) -> str:
    f = land.work.parent / "decision.md"
    f.write_text(_DECISION)
    return str(f)


def _groups_run(land) -> list[str]:
    """The `-m` expression of each plain suite run the uv stub saw, in order."""
    return [r["argv"][r["argv"].index("-m") + 1] for r in land.suite_runs() if "--package" not in r["argv"]]


def _tooling_run(land) -> list[str]:
    """The test files the tooling run was given (none: the whole group)."""
    (run,) = [r["argv"] for r in land.suite_runs() if TOOLING_MARK in r["argv"]]
    return run[run.index(TOOLING_MARK) + 1:]


def _figures(land) -> list[dict]:
    path = land.stub.govlog.parent / pr_land.CPU_FILE
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


# --- which PRs run the tooling tests ------------------------------------------------------------------------


def test_every_listed_trigger_fires():
    paths = [t + "any/file.txt" if t.endswith("/") else t for t in tooling_triggers()]
    assert [p for p in paths if tooling_map.is_trigger(p)] == paths


def test_near_misses_do_not_fire():
    # A subtree is a prefix with its slash, a file an exact path: neighbours stay product-only.
    assert [p for p in ["src/loom/core/loop.py", "tests/test_core_loop.py", "docs/modules/schema.md", "CLAUDE.md", "scripts", ".claude",
                        "scriptsx/a.sh", "docs/schema.md.bak", "kinds.toml.bak", "sub/pyproject.toml", "pyproject.tomlx", "tests/budget.pyc"]
            if tooling_map.is_trigger(p)] == []


@pytest.mark.parametrize("changed", ["scripts/x.sh", "tests/budget.py"], ids=["subtree", "file"])
def test_a_trigger_path_runs_tooling(land, changed):
    land.diff_names("src/loom/core/loop.py", changed)
    # --record: the same suite and gate run whatever the path's class.
    result = land.run("7", "--record", "--decision-file", _decision(land))
    assert result.returncode == 0, result.stderr
    assert _groups_run(land) == [PRODUCT_MARK, TOOLING_MARK]
    assert f"pr-land: {changed} runs the tooling tests" in result.stdout
    assert f"tooling tests green (3 passed in 0.01s), run for {changed}" in _body_after(land)


def test_triggers_name_the_referee_layer():
    assert {"scripts/", ".githooks/", ".claude/"} <= set(tooling_triggers())


def test_a_tooling_test_edit_runs_tooling(land):
    land.diff_names("tests/test_new_tool.py")
    land.push_head(extra={"tests/test_new_tool.py": "import pytest\n\npytestmark = pytest.mark.tooling\n"})
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    assert _groups_run(land) == [PRODUCT_MARK, TOOLING_MARK]
    assert _tooling_run(land) == ["tests/test_new_tool.py", "tests/test_tooling_map.py"], "the file itself, and the map's own test"


def test_losing_the_marker_runs_tooling(land):
    # Main holds a tooling test; the PR strips its marker: the file left the group.
    land.world.main_files["tests/test_old_tool.py"] = _MARKED
    land.push_head(name="tests/test_old_tool.py", content="def test_x(): pass\n")
    land.diff_names("tests/test_old_tool.py")
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    assert _groups_run(land) == [PRODUCT_MARK, TOOLING_MARK]


def test_a_product_test_edit_runs_product(land):
    land.diff_names("tests/test_plain.py")
    land.push_head(extra={"tests/test_plain.py": "def test_x(): pass\n"})
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    assert _groups_run(land) == [PRODUCT_MARK]
    assert "tooling tests not run: no changed path is a tooling trigger" in _body_after(land)


def test_a_tooling_failure_refuses(land):
    land.diff_names("scripts/x.sh")
    land.push_head(name="FAIL_TOOLING")
    result = land.run("7", "--record", "--decision-file", _decision(land))
    assert result.returncode != 0
    assert "the tooling tests fail on PR #7" in result.stderr
    assert "FAILED tests/test_t.py::test_tool_boom" in result.stderr
    assert _writes(land) == []


# --- only the tests the map names ---------------------------------------------------------------------------


def test_only_the_mapped_tests_run(land):
    """The files the map names for the path, and the map's own test: not the whole group."""
    land.diff_names("scripts/danger_calibrate.py")
    result = land.run("7", "--record", "--decision-file", _decision(land))
    assert result.returncode == 0, result.stderr
    mapped = sorted({*tooling_map.TESTS["scripts/danger_calibrate.py"], *tooling_map.ALWAYS})
    assert _tooling_run(land) == mapped and len(mapped) < len(tooling_map.mapped_files())
    gate = _verified(_body_after(land))
    assert f"run for scripts/danger_calibrate.py ({len(mapped)} of {len(tooling_map.mapped_files())} test files)" in gate


def test_the_files_of_several_paths_run_once(land):
    land.diff_names("scripts/path_guard.py", "scripts/setup-hooks.sh", "scripts/govrecord.py")
    assert land.run("7", "--record", "--decision-file", _decision(land)).returncode == 0
    assert _tooling_run(land) == ["tests/test_govlog_record.py", "tests/test_path_guard.py", "tests/test_setup_hooks.py",
                                  "tests/test_tooling_map.py", "tests/test_tracker_guard.py"]


def test_no_entry_runs_the_group(land):
    """A new script has no entry until its author adds one (the map's own test fails meanwhile): it runs everything."""
    land.diff_names("scripts/brand_new.py")
    result = land.run("7", "--record", "--decision-file", _decision(land))
    assert result.returncode == 0, result.stderr
    assert _tooling_run(land) == []
    assert "run for scripts/brand_new.py (the whole group)" in _body_after(land)


def test_a_shared_path_runs_the_group(land):
    land.diff_names("tests/conftest.py")
    assert land.run("7", "--record", "--decision-file", _decision(land)).returncode == 0
    assert _tooling_run(land) == []


def test_a_rule_gained_after_the_fork(land):
    """The PR touches no tooling path; main touched one after the PR forked. The suite runs on main plus the PR, so
    the tests that path maps to run, and the Gate says whose path it was."""
    land.diff_names("src/loom/core/loop.py")
    land.world.gained = ["scripts/kinds.py", "README.md"]
    result = land.run("7", "--record", "--decision-file", _decision(land))
    assert result.returncode == 0, result.stderr
    assert _groups_run(land) == [PRODUCT_MARK, TOOLING_MARK]
    assert _tooling_run(land) == sorted({*tooling_map.TESTS["scripts/kinds.py"], *tooling_map.ALWAYS})
    assert "pr-land: scripts/kinds.py (main gained it since the PR forked) runs the tooling tests" in result.stdout
    assert "run for scripts/kinds.py (main gained it since the PR forked) (" in _body_after(land)


def test_gained_non_trigger_runs_nothing(land):
    land.diff_names("src/loom/core/loop.py")
    land.world.gained = ["src/loom/core/other.py", "docs/modules/api.md", "tests/test_plain.py"]
    assert land.run("7", "--record", "--decision-file", _decision(land)).returncode == 0
    assert _groups_run(land) == [PRODUCT_MARK]


def test_the_prs_path_is_named_first(land):
    land.diff_names("scripts/danger_calibrate.py")
    land.world.gained = ["scripts/kinds.py"]
    result = land.run("7", "--record", "--decision-file", _decision(land))
    assert "pr-land: scripts/danger_calibrate.py runs the tooling tests" in result.stdout
    assert set(_tooling_run(land)) >= {*tooling_map.TESTS["scripts/danger_calibrate.py"], *tooling_map.TESTS["scripts/kinds.py"]}


def test_no_merge_base_refuses(land):
    shell = Memory(land.stub, clean_env(land.stub.env()), cwd=land.work, world=land.world)
    answer = land.world.git
    land.world.git = lambda args, cwd=None: pr_door.Proc(1, "", "fatal\n") if "merge-base" in args else answer(args, cwd)
    result = run_door(pr_land, ["7", "--outcome", OUTCOME], shell)
    assert result.returncode == 1 and "could not find where PR #7 forked from main" in result.stderr
    assert _writes(land) == []


def test_deleting_tooling_tests(land):
    """The deleted file is not asked of pytest (it is gone from the tree); the map's own test runs, and refuses a map that
    still names the file."""
    land.world.main_files["tests/test_old_tool.py"] = _MARKED
    land.world.pr_files, land.world.pr_deleted = {}, ["tests/test_old_tool.py"]
    land.diff_names("tests/test_old_tool.py")
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    assert _tooling_run(land) == ["tests/test_tooling_map.py"]
    assert "tests/test_old_tool.py" not in " ".join(sum((r["argv"] for r in land.suite_runs()), []))


def test_deleting_product_tests(land):
    land.world.main_files["tests/test_plain.py"] = "def test_x(): pass\n"
    land.world.pr_files, land.world.pr_deleted = {}, ["tests/test_plain.py"]
    land.diff_names("tests/test_plain.py")
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    assert _groups_run(land) == [PRODUCT_MARK]


def test_mapped_files_gone_run_nothing(land):
    """Every file the map names for the path is gone: nothing is asked of pytest, and the Gate says so."""
    for name in tooling_map.mapped_files():
        land.world.main_files.pop(name)
    land.diff_names("scripts/danger_calibrate.py")
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    assert _groups_run(land) == [PRODUCT_MARK]
    assert "tooling tests not run: the test files the map names for scripts/danger_calibrate.py are not in the tree" in _body_after(land)
    assert _verified(_body_after(land)).endswith("tooling=- product=1.5")


# --- member suites: connectors/ ----------------------------------------------------------------------------


def _member(name: str, kind: str = "adapters", tests: bool = True) -> dict:
    """The files of one connector member, as a PR commit would add them."""
    root = f"connectors/{kind}/{name}"
    files = {f"{root}/pyproject.toml": f'[project]\nname = "pkg-{name}"\nversion = "0"\n'}
    if tests:
        files[f"{root}/tests/test_it.py"] = "def test_it(): pass\n"
    return files


def _package_runs(land) -> list:
    return [r["argv"] for r in land.suite_runs() if "--package" in r["argv"]]


def test_member_kinds_match_workspace():
    """The member suites the door runs are those of the kinds the workspace has, no other."""
    globs = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["uv"]["workspace"]["members"]
    assert set(pr_land.MEMBER_KINDS) == {g.split("/")[1] for g in globs if g.startswith("connectors/")} != set()


def test_member_suite_runs(land):
    # gmail and bridge-example have tests; tap-example has none; the PR removes `gone`.
    land.diff_names("connectors/adapters/gmail/README.md", "connectors/adapters/tap-example/README.md",
                    "connectors/providers/bridge-example/README.md", "connectors/adapters/gone/pyproject.toml")
    land.push_head(extra=_member("gmail") | _member("tap-example", tests=False) | _member("bridge-example", "providers") | _member("apple-fm", "providers"))
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    runs = land.suite_runs()
    assert runs[0]["argv"] == ["run", "--offline", "pytest", "-q", "-m", PRODUCT_MARK]
    assert sorted(a[a.index("--package") + 1] for a in _package_runs(land)) == ["pkg-bridge-example", "pkg-gmail"]
    assert ["run", "--offline", "--package", "pkg-gmail", "pytest", "-q", "connectors/adapters/gmail/tests"] in _package_runs(land)
    assert "pr-land: running the pkg-gmail suite" in result.stdout
    assert "member suites green: pkg-gmail pkg-bridge-example" in _body_after(land)
    for run in runs:
        assert run["venv"] is None and Path(run["cwd"]).name == "head"


def test_a_kit_change_runs_its_whole_seam(land):
    land.diff_names("connectors/adapters/kit/README.md")
    land.push_head(extra=_member("kit") | _member("gmail") | _member("tap-example") | _member("apple-fm", "providers") | _member("kit", "providers"))
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    assert sorted(a[a.index("--package") + 1] for a in _package_runs(land)) == ["pkg-gmail", "pkg-kit", "pkg-tap-example"]
    assert "member suites green:" in _body_after(land)


def test_no_member_suite_outside_connectors(land):
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    assert _package_runs(land) == []
    assert "member suites" not in _body_after(land)


def test_no_member_suite_for_a_charter_alone(land):
    land.diff_names("connectors/CLAUDE.md")  # a charter alone: no member suite
    result = land.run("7", "--record", "--decision-file", _decision(land))
    assert result.returncode == 0, result.stderr
    assert _package_runs(land) == []


def test_failing_member_suite_stops(land):
    land.diff_names("connectors/adapters/gmail/README.md")
    land.push_head(extra=_member("gmail"))
    result = land.run("7", env={"FAIL_PACKAGE": "pkg-gmail"})
    assert result.returncode != 0
    assert "the pkg-gmail suite fails on PR #7" in result.stderr
    assert "test_member_boom" in result.stderr
    assert _writes(land) == []
    assert land.world.wt is None or not land.world.wt.exists()
    assert list(land.tmpdir.iterdir()) == []


def test_a_member_without_a_name_refuses(land):
    land.diff_names("connectors/adapters/nameless/README.md")
    land.push_head(extra={"connectors/adapters/nameless/pyproject.toml": "[project]\nversion = '0'\n",
                          "connectors/adapters/nameless/tests/test_it.py": "def test_it(): pass\n"})
    result = land.run("7")
    assert result.returncode != 0 and "connectors/adapters/nameless/pyproject.toml has no [project] name: cannot run its suite." in result.stderr


# --- the suite on what lands -----------------------------------------------------------------------------------


def test_pr_land_no_checks_after_suite(land, real_git):
    # Actions is off, so no checks are reported; the local suite on the exact head SHA is the gate, run in a throwaway
    # worktree, not the cwd.
    land.set_view(statusCheckRollup=[])
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    assert f"suite green on {land.sha}" in result.stdout
    assert "3 passed" in result.stdout
    (run,) = land.suite_runs()
    assert run["argv"] == ["run", "--offline", "pytest", "-q", "-m", PRODUCT_MARK]
    assert run["parent"] == _git(["rev-parse", "main"], land.work)
    assert Path(run["cwd"]).resolve().parent.parent == land.tmpdir.resolve()
    assert run["venv"] is None, "the caller's venv must not leak into the head's run"
    assert _squashed(land)[:3] == ["pr", "merge", "7"]
    assert _worktrees(land) == [f"worktree {land.work}"]
    assert list(land.tmpdir.iterdir()) == []


def test_pr_land_suite_on_main_plus_commit(land, real_git):
    # Test what lands. Main moved after the PR was cut, so the bare head lacks other.txt; the tested tree must have both.
    base = land.advance_main()
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    (run,) = land.suite_runs()
    assert run["parent"] == base
    assert run["head"] != land.sha
    assert {"other.txt", "change.txt"} <= set(run["files"])
    assert f"over {base}" in result.stdout
    assert _squashed(land)[:3] == ["pr", "merge", "7"]


def test_pr_land_suite_failure_stops(land):
    land.push_head(fail=True)
    result = land.run("7")
    assert result.returncode != 0
    assert "1 failed" in result.stderr
    (run,) = land.suite_runs()
    assert "FAIL" in run["files"]
    assert _writes(land) == []


def test_a_suite_log_is_tailed_when_it_fails(land):
    land.push_head(fail=True)
    result = land.run("7")
    assert result.stderr.index("FAILED tests/test_x.py::test_boom") < result.stderr.index("pr-land: the suite fails on PR #7")


# --- the Outcome carries each group's CPU ------------------------------------------------------------------------


def test_the_outcome_carries_each_groups_cpu(land):
    land.diff_names("tests/budget.py")
    result = land.run("7", env={"STUB_CPU": "41.26", "STUB_CPU_TOOLING": "12.3"})
    assert result.returncode == 0, result.stderr
    assert _verified(_body_after(land)).endswith(f". {OUTCOME} tooling=12.3 product=41.3")
    assert OUTCOME + " tooling=12.3 product=41.3" in _squashed(land)[7], "the squash commit's message carries it"


def test_a_group_not_run_reads_a_dash(land):
    result = land.run("7", "--dry-run", env={"STUB_CPU": "41.2"})
    assert result.returncode == 0, result.stderr
    assert f". {OUTCOME} tooling=- product=41.2\n" in result.stdout
    assert _writes(land) == []


@pytest.mark.parametrize(("group", "path"), [("product", "src/loom/core/loop.py"), ("tooling", "tests/budget.py")], ids=["product", "tooling"])
def test_a_suite_log_with_no_cpu_line_fails(land, group, path):
    """pytest ended well and printed no `suite:` line (it crashed before its session ended, a plugin was off): the
    landing has no figure to record, so it does not land with a dash."""
    land.diff_names(path)
    result = land.run("7", env={"NO_CPU_LINE": group})
    assert result.returncode == 1
    assert f"printed no `suite: {group} <s>s CPU` line (tests/budget.py)" in result.stderr and "not landing" in result.stderr
    assert _writes(land) == []
    assert list(land.tmpdir.iterdir()) == []
    assert _figures(land) == []


@pytest.mark.parametrize(("log", "group", "found"), [
    ("suite: product 40.3s CPU of a 80s budget, 59.0s wall\n3 passed", "product", 40.3),
    ("suite: product 40.3s CPU of a 80s budget, tooling 85.0s CPU of a 170s budget, 148.0s wall", "tooling", 85.0),
    ("suite: product 40.3s CPU of a 80s budget, tooling 85.0s CPU of a 170s budget, 148.0s wall", "product", 40.3),
    ("noise\nsuite: tooling 1.0s CPU of a 170s budget\nsuite: tooling 2.5s CPU of a 170s budget", "tooling", 2.5),
    ("suite: tooling 7s CPU of a 170s budget", "tooling", 7.0),
    ("suite: product 40.3s CPU of a 80s budget", "tooling", None),
    ("tooling 9.0s CPU", "tooling", None),
    ("a test printed: suite: tooling 9.0s CPU", "tooling", None),
    ("", "product", None),
    ("3 passed in 1.0s", "product", None),
], ids=["product", "both: tooling", "both: product", "last line wins", "whole seconds", "other group", "not a suite line", "quoted", "empty", "no line"])
def test_the_cpu_is_read_from_the_suite_line(log, group, found):
    assert pr_land.suite_cpu(log, group) == found


def test_each_run_asks_for_its_cpu_line(land):
    """tests/budget.py prints a group's line for a partial run only on request (LOOM_SUITE_REPORT): every run the landing
    makes asks, and none moves the suite lock, which stays shared on purpose."""
    land.diff_names("tests/conftest.py", "connectors/adapters/gmail/README.md")
    land.push_head(extra=_member("gmail"))
    assert land.run("7").returncode == 0
    runs = land.suite_runs()
    assert len(runs) == 3 and {r["report"] for r in runs} == {"1"}
    assert {r["lock"] for r in runs} == {land.env_for({}).get("LOOM_SUITE_LOCK")}


def test_outer_door_exports_never_leak_in(land, monkeypatch):
    """A landing runs this file with what the doors export in its environment (DOOR_UV names the real uv): the fixtures build
    the door's environment without it, so the stub uv is the binary the suite runs by."""
    monkeypatch.setenv("DOOR_UV", "uv")
    monkeypatch.setenv("LOOM_SUITE_REPORT", "outer")
    assert not {"DOOR_UV", "LOOM_SUITE_REPORT"} & land.env_for({}).keys()
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    assert len(land.suite_runs()) == 1


def test_the_suite_is_given_no_door_runner(land):
    """pr-land.sh gives the door the suite's runner as DOOR_UV; the tests it runs must not inherit it, or a door test's stub uv
    is bypassed (a goal that changes the door could never land through it)."""
    land.diff_names("tests/conftest.py", "connectors/adapters/gmail/README.md")
    land.push_head(extra=_member("gmail"))
    result = land.run("7", env={"DOOR_UV": str(land.uv)})
    assert result.returncode == 0, result.stderr
    runs = land.suite_runs()
    assert len(runs) == 3 and {r["door_uv"] for r in runs} == {None}


def test_the_tail_dashes_a_group_not_run():
    assert pr_land.cpu_tail({"tooling": None, "product": 40.26}) == " tooling=- product=40.3"
    assert pr_land.cpu_tail({"tooling": 85.0, "product": None}) == " tooling=85.0 product=-"
    assert pr_land.cpu_tail({}) == " tooling=- product=-"


# --- over 85% of a budget is listed ---------------------------------------------------------------------------------


def test_budgets_are_read_from_source():
    assert pr_land.read_budgets("PRODUCT = 'product'\nTOOLING = 'tooling'\nCPU_SECONDS = {PRODUCT: 80.0, TOOLING: 170}\n") == {"product": 80.0, "tooling": 170.0}
    assert pr_land.read_budgets("CPU_SECONDS = {'product': 1, 'tooling': 2.5}\n") == {"product": 1.0, "tooling": 2.5}
    assert set(_BUDGETS) == {"product", "tooling"} and all(v > 0 for v in _BUDGETS.values())
    for text in ("", "x = 1\n", "CPU_SECONDS = {PRODUCT: 80.0}\n", "PRODUCT = 'product'\nCPU_SECONDS = dict(PRODUCT=80)\n"):
        with pytest.raises(pr_door.Refusal, match="could not read the CPU budgets"):
            pr_land.read_budgets(text)


_FLAG = "its {group} group spent {now} s CPU, over 85% of its {budget:g} s budget ({delta})"


@pytest.mark.parametrize(("group", "now", "flagged"), [
    ("product", _PRODUCT * 0.85 - 0.1, False), ("product", _PRODUCT * 0.85, False), ("product", _PRODUCT * 0.85 + 0.2, True),
    ("tooling", _TOOLING * 0.85 - 0.1, False), ("tooling", _TOOLING * 0.85, False), ("tooling", _TOOLING * 0.85 + 0.2, True),
    ("tooling", _TOOLING * 1.1, True), ("product", 0.0, False),
], ids=["product under", "product at 85%", "product over", "tooling under", "tooling at 85%", "tooling over", "tooling past its budget", "none"])
def test_a_group_over_85_percent_is_flagged(group, now, flagged):
    found = pr_land.cpu_flags({group: round(now, 1)}, _BUDGETS, {})
    assert bool(found) is flagged, found


def test_the_flag_names_cpu_and_delta():
    figures = {"product": 70.0, "tooling": 150.0}
    both = pr_land.cpu_flags(figures, {"product": 80.0, "tooling": 170.0}, {})
    assert both == ["its product group spent 70.0 s CPU, over 85% of its 80 s budget (no earlier landing figure is recorded)",
                    "its tooling group spent 150.0 s CPU, over 85% of its 170 s budget (no earlier landing figure is recorded)"]
    assert pr_land.cpu_flags(figures, {"product": 80.0, "tooling": 170.0}, {"product": 66.5, "tooling": 160.0}) == [
        "its product group spent 70.0 s CPU, over 85% of its 80 s budget (+3.5 s from the last landing's 66.5 s)",
        "its tooling group spent 150.0 s CPU, over 85% of its 170 s budget (-10.0 s from the last landing's 160.0 s)"]
    assert pr_land.cpu_flags({"product": 70.0}, {"product": 80.0, "tooling": 170.0}, {"product": 70.0, "tooling": 1.0}) == [
        "its product group spent 70.0 s CPU, over 85% of its 80 s budget (+0.0 s from the last landing's 70.0 s)"]
    assert pr_land.cpu_flags({"product": 70.0, "tooling": None}, {"product": 80.0, "tooling": 170.0}, {})[0].startswith("its product")


def test_a_group_over_its_line_is_listed(land):
    over = round(_PRODUCT * 0.85 + 1, 1)
    result = land.run("7", env={"STUB_CPU": str(over)})
    assert result.returncode == 0, result.stderr
    sentence = _FLAG.format(group="product", now=f"{over:.1f}", budget=_PRODUCT, delta="no earlier landing figure is recorded")
    body = _body_after(land)
    assert _triggers(result) == sentence, "printed to the governor"
    assert sentence not in body and "Governor" not in body and _lines(body, "Decision")[-1] == "Not held: no decision question applies."
    assert _label_args(land) == [], "listed, and no label marks it: a review that is triggered happens before landing"
    assert "PR #7 landed as one squash commit." in result.stdout
    assert _squashed(land)[7] == body


def test_a_group_under_its_line_lands_plain(land):
    result = land.run("7", env={"STUB_CPU": f"{_PRODUCT * 0.85:.1f}"})
    assert result.returncode == 0, result.stderr
    assert _label_args(land) == [] and _triggers(result) == ""


def test_two_landings_in_a_row(land):
    """The first landing leaves its figure; the second's sentence is its own figure minus that one, and a third reads the second."""
    first = round(_PRODUCT * 0.85 + 1, 1)
    land.run("7", env={"STUB_CPU": str(first)})
    assert [f["product"] for f in _figures(land)] == [first]
    second = land.run("7", env={"STUB_CPU": str(first + 4)})
    assert second.returncode == 0, second.stderr
    assert f"(+4.0 s from the last landing's {first:.1f} s)" in _triggers(second)
    third = land.run("7", env={"STUB_CPU": str(first + 1)})
    assert third.returncode == 0, third.stderr
    assert f"(-3.0 s from the last landing's {first + 4:.1f} s)" in _triggers(third)
    assert [f["product"] for f in _figures(land)] == [first, first + 4, first + 1]


def test_each_group_keeps_its_figure(land):
    """A landing that ran only the product tests leaves the tooling figure it found: the delta of the next whole tooling run reads it."""
    tooling_over = round(_TOOLING * 0.85 + 2, 1)
    land.diff_names("tests/conftest.py")  # a path every tooling test leans on: the whole group runs
    land.run("7", env={"STUB_CPU": "1.0", "STUB_CPU_TOOLING": str(tooling_over)})
    land.diff_names("src/loom/core/loop.py")
    land.run("7", env={"STUB_CPU": "2.0"})
    assert [(f["product"], f["tooling"]) for f in _figures(land)] == [(1.0, tooling_over), (2.0, None)]
    land.diff_names("tests/conftest.py")
    again = land.run("7", env={"STUB_CPU": "1.0", "STUB_CPU_TOOLING": str(tooling_over + 5)})
    assert again.returncode == 0, again.stderr
    assert f"(+5.0 s from the last landing's {tooling_over:.1f} s)" in _triggers(again)


# A landing runs only the mapped tooling files, so its tooling CPU is a subset's: it is judged against nothing (the whole
# group's budget, the last whole run's figure) and kept for nothing; the Outcome still shows that run's CPU.


def test_a_whole_run_is_kept_and_flagged(land):
    over = round(_TOOLING * 0.85 + 2, 1)
    land.diff_names("tests/conftest.py")
    result = land.run("7", env={"STUB_CPU": "1.0", "STUB_CPU_TOOLING": str(over)})
    assert result.returncode == 0, result.stderr
    assert _tooling_run(land) == [], "the whole group ran"
    body = _body_after(land)
    sentence = _FLAG.format(group="tooling", now=f"{over:.1f}", budget=_TOOLING, delta="no earlier landing figure is recorded")
    assert _verified(body).endswith(f". {OUTCOME} tooling={over:.1f} product=1.0")
    assert _triggers(result) == sentence and sentence not in body and _label_args(land) == []
    assert [(f["product"], f["tooling"]) for f in _figures(land)] == [(1.0, over)]


def test_a_subset_run_is_shown_not_judged(land):
    over = round(_TOOLING * 0.85 + 2, 1)
    land.diff_names("scripts/danger_calibrate.py")
    result = land.run("7", env={"STUB_CPU": "1.0", "STUB_CPU_TOOLING": str(over)})
    assert result.returncode == 0, result.stderr
    assert _tooling_run(land) != [], "a mapped subset ran, not the whole group"
    body = _body_after(land)
    assert _verified(body).endswith(f". {OUTCOME} tooling={over:.1f} product=1.0"), "the Outcome shows the run's own CPU"
    assert _triggers(result) == "" and _label_args(land) == [], "no tooling flag over a subset"
    assert [(f["product"], f["tooling"]) for f in _figures(land)] == [(1.0, None)], "no tooling figure is kept"


def test_a_subset_is_no_base_for_a_delta(land):
    """The whole run after a subset reads the last whole run's figure, never the subset's."""
    over = round(_TOOLING * 0.85 + 2, 1)
    land.diff_names("tests/conftest.py")
    land.run("7", env={"STUB_CPU": "1.0", "STUB_CPU_TOOLING": str(over)})
    land.diff_names("scripts/danger_calibrate.py")
    land.run("7", env={"STUB_CPU": "1.0", "STUB_CPU_TOOLING": "12.0"})
    land.diff_names("tests/conftest.py")
    again = land.run("7", env={"STUB_CPU": "1.0", "STUB_CPU_TOOLING": str(over + 5)})
    assert again.returncode == 0, again.stderr
    assert f"(+5.0 s from the last landing's {over:.1f} s)" in _triggers(again)
    assert [f["tooling"] for f in _figures(land)] == [over, None, over + 5]


def test_figures_sit_beside_the_log(land):
    land.run("7", env={"STUB_CPU": "3.0"})
    path = land.stub.govlog.parent / "landing-cpu.jsonl"
    (entry,) = [json.loads(line) for line in path.read_text().splitlines()]
    assert entry["pr"] == 7 and entry["head"] == land.sha and entry["main"] == land.world.BASE
    assert (entry["product"], entry["tooling"]) == (3.0, None) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00", entry["at"])


def test_the_log_directory_is_the_governors(monkeypatch, tmp_path):
    monkeypatch.setenv("GOVLOG_DB", str(tmp_path / "x" / "log.sqlite"))
    assert pr_land.cpu_log(dict(os.environ)) == govlog.db_file().parent / pr_land.CPU_FILE == tmp_path / "x" / pr_land.CPU_FILE
    monkeypatch.delenv("GOVLOG_DB")
    assert pr_land.cpu_log({}) == govlog.db_file().parent / pr_land.CPU_FILE
    assert pr_land.cpu_log({"GOVLOG_DB": "~/z/log.sqlite"}) == Path("~/z").expanduser() / pr_land.CPU_FILE


@pytest.mark.parametrize("how", ["dry", "hold", "record"])
def test_only_a_landing_leaves_a_figure(land, how):
    args = {"dry": ["--dry-run"], "record": ["--record", "--decision-file", None], "hold": []}[how]
    if how == "hold":
        land.stub.outcome.write_text(_outcome(holds=[("b", "raises the tooling budget from 170 s to 200 s")]))
    args = [_decision(land) if a is None else a for a in args]
    assert land.run("7", *args, env={"STUB_CPU": "3.0"}).returncode == 0
    assert _figures(land) == []


def test_no_figure_file_no_unmerge(land, tmp_path):
    (tmp_path / "file").write_text("not a folder")
    result = land.run("7", env={"GOVLOG_DB": str(tmp_path / "file" / "log.sqlite")})
    assert result.returncode == 0, result.stderr
    assert "PR #7 landed, but its CPU figures were not recorded in" in result.stderr and "PR #7 landed" in result.stdout
    assert ("pr", "merge") in land.stub.verbs()


def test_a_damaged_line_is_skipped(tmp_path):
    path = tmp_path / pr_land.CPU_FILE
    path.write_text('{"product": 1.5, "tooling": null}\nnot json\n[1]\n{"product": true, "tooling": "x"}\n{"product": 2.5}\n')
    assert pr_land.last_figures(path) == {"product": 2.5}
    assert pr_land.last_figures(tmp_path / "gone.jsonl") == {}


def test_a_raised_budget_still_holds(land):
    """The line a PR is measured against is main's, never its own: raising the tooling budget in tests/budget.py holds as
    how we work (reason b, as ever), and does not buy the PR out of the trigger. The held PR lists the trigger beside its hold."""
    over = round(_TOOLING * 0.85 + 2, 1)
    land.stub.outcome.write_text(_outcome(holds=[("b", "changes how we work in tests/budget.py"), ("b", "raises the tooling budget from 170 s to 200 s")]))
    land.diff_names("tests/budget.py", "tests/conftest.py")  # the second runs the whole tooling group, the one a budget judges
    land.world.pr_files = {"tests/budget.py": "PRODUCT = 'product'\nTOOLING = 'tooling'\nCPU_SECONDS = {PRODUCT: 80.0, TOOLING: 200.0}\n"}
    result = land.run("7", env={"STUB_CPU_TOOLING": str(over)})
    assert result.returncode == 0, result.stderr
    assert "held for the maintainer" in result.stdout and ("pr", "merge") not in land.stub.verbs()
    assert _label_args(land) == ["--add-label", "needs-maintainer"]
    sentence = _FLAG.format(group="tooling", now=f"{over:.1f}", budget=_TOOLING, delta="no earlier landing figure is recorded")
    assert _lines(_body_after(land), "Decision")[-2:] == [
        "Hold b: it changes how we work in tests/budget.py.", "Hold b: it raises the tooling budget from 170 s to 200 s."]
    assert _triggers(result) == sentence and sentence not in _body_after(land), "the trigger is listed beside the hold, to the governor"
    assert _figures(land) == [], "a hold is no landing: nothing is kept"


def _main_budgets(tooling: float) -> str:
    return f"PRODUCT = 'product'\nTOOLING = 'tooling'\nCPU_SECONDS = {{PRODUCT: {_PRODUCT}, TOOLING: {tooling}}}\n"


def _flagged_against_main(land, tooling: float) -> None:
    """The landing's tooling group spent over 85% of `tooling` s, a budget lower than this checkout's own tests/budget.py
    (which the referee-layer drift check does not hold level): the flag names main's."""
    over = round(tooling * 0.85 + 1, 1)
    assert over < _TOOLING * 0.85, "this checkout's budget would not flag it: the test proves nothing"
    land.diff_names("tests/conftest.py")  # the whole tooling group, the one a budget judges
    result = land.run("7", env={"STUB_CPU": "1.0", "STUB_CPU_TOOLING": str(over)})
    assert result.returncode == 0, result.stderr
    sentence = _FLAG.format(group="tooling", now=f"{over:.1f}", budget=tooling, delta="no earlier landing figure is recorded")
    assert _triggers(result) == sentence and _label_args(land) == []


def test_the_flag_reads_main_budgets(land):
    land.world.main_files["tests/budget.py"] = _main_budgets(_TOOLING / 2)
    _flagged_against_main(land, _TOOLING / 2)


def test_the_flag_reads_main_budgets_in_git(land, real_git):
    land.advance_main("tests/budget.py", _main_budgets(_TOOLING / 2))
    _flagged_against_main(land, _TOOLING / 2)


def test_no_budgets_on_main_no_landing(land):
    del land.world.main_files["tests/budget.py"]
    result = land.run("7")
    assert result.returncode != 0 and "cannot read tests/budget.py at main" in result.stderr
    assert _writes(land) == [] and ("pr", "merge") not in land.stub.verbs()


_NARROWED = '[tool.pytest.ini_options]\ntestpaths = ["tests/test_a.py"]\naddopts = "-k nothing"\n'


def test_the_suite_runs_by_mains_settings(land, tmp_path):
    """The tree is main plus the PR, its pyproject.toml included, and a PR's own `testpaths` or `addopts` would hollow the run:
    every run (the groups, a member's) takes main's pytest settings from a file outside the tree, rooted at the tree. Real pytest
    collects the whole `tests` of main under them, TMPDIR spelled through a link as macOS does (pytest's cwd is the real path)."""
    land.diff_names("src/loom/core/loop.py", "connectors/adapters/gmail/README.md")
    land.world.main_files |= {"tests/test_a.py": "def test_a(): pass\n", "tests/test_b.py": "def test_b(): pass\n", "other/test_c.py": "def test_c(): pass\n"}
    land.push_head(extra={"pyproject.toml": _NARROWED, **_member("gmail")})
    (tmp_path / "link").symlink_to(land.tmpdir)
    result = land.run("7", env={"STUB_COLLECT": "1", "TMPDIR": str(tmp_path / "link")})
    assert result.returncode == 0, result.stderr
    product, member = land.suite_runs()
    assert product["config"] == member["config"] == MAIN_PYPROJECT and product["rootdir"] == member["rootdir"] == "."
    assert product["collected"] == ["tests/test_a.py::test_a", "tests/test_b.py::test_b"]


def test_the_tooling_run_takes_main_config(land):
    land.diff_names("scripts/x.sh")
    land.push_head(extra={"pyproject.toml": _NARROWED})
    assert land.run("7").returncode == 0
    assert [r["config"] for r in land.suite_runs()] == [MAIN_PYPROJECT] * 2 and _groups_run(land) == [PRODUCT_MARK, TOOLING_MARK]


def test_no_pyproject_on_main_no_landing(land):
    """Without main's settings the landing would run the suite by the PR's own: it refuses instead."""
    del land.world.main_files["pyproject.toml"]
    result = land.run("7")
    assert result.returncode != 0 and "cannot read pyproject.toml at main" in result.stderr
    assert land.suite_runs() == [] and _writes(land) == [] and list(land.tmpdir.iterdir()) == []


# --- line ends ------------------------------------------------------------------------------------------------


def test_a_crlf_body_lands_clean(land):
    """GitHub's web editor writes CRLF: the body is still the one this door wrote, and what it writes back holds no carriage return."""
    body = json.loads(land.stub.view.read_text())["body"].replace("\n", "\r\n") + "\r\n"
    land.set_view(body=body)
    result = land.run("7")
    assert result.returncode == 0, result.stderr
    assert "\r" not in _body_after(land) and "\r" not in _squashed(land)[7]
    assert _lines(_body_after(land), "What Loom now does") == ["- the first checklist line"]

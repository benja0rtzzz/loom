"""scripts/tooling_map.py: the map from the paths the tooling group covers to the test files that exercise them.

The landing (scripts/land_door.py) runs only the mapped files for what a PR changed and what main gained since its merge
base. These tests keep the map complete, so a missing entry fails here and not in a landing that ran too little: every
real path under the triggers has an entry, every entry names a real path and real tooling test files, every tooling
test file is reached from some path, and every file another test reads is mapped to that test. `select` is the
landing's choice, alone.
"""

from __future__ import annotations

import functools
import subprocess
import sys
from pathlib import Path

import pytest

from .doors import TOOLING_MARK

pytestmark = pytest.mark.tooling

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
import danger  # noqa: E402
import tooling_map  # noqa: E402


def _tracked_and_new() -> list[str]:
    """Every path git knows or would add (a file is read before its commit), present on disk."""
    listed = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=_ROOT,
                            capture_output=True, check=True).stdout
    return sorted({p for p in listed.decode("utf-8", "surrogateescape").split("\0") if p and (_ROOT / p).is_file()})


def _under_the_triggers() -> list[str]:
    return [p for p in _tracked_and_new() if tooling_map.is_trigger(p)]


def _tooling_files(root: Path) -> list[str]:
    """The test files under `root/tests` that hold a test the landing's tooling group runs, as pytest collects them.
    The suite puts a test in a group by the marker pytest finds on it (`get_closest_marker("tooling")`, in
    tests/budget.py and tests/tooling.py), and a module's `pytestmark`, a decorator and an alias of either all set it, so
    the text `mark.tooling` is no proof: a string or a comment holds it too. The collection costs a few CPU seconds,
    which the tooling group's budget counts."""
    done = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", "-m", TOOLING_MARK,
                           "--rootdir", str(root), str(root / "tests")], cwd=root, capture_output=True, text=True, timeout=600)
    assert done.returncode == 0, done.stdout + done.stderr
    return sorted({line.partition("::")[0] for line in done.stdout.splitlines() if "::" in line})


@functools.cache
def _tooling_tests() -> list[str]:
    return _tooling_files(_ROOT)


def test_the_listing_reads_the_tree():
    paths = _under_the_triggers()
    assert len(paths) > 30 and "scripts/land_door.py" in paths and ".githooks/commit-msg" in paths, "the scan found no tree: it would pass vacuously"


def test_every_trigger_path_has_an_entry():
    missing = [p for p in _under_the_triggers() if tooling_map.tests_for(p) is None]
    assert missing == [], f"add each to TESTS in scripts/tooling_map.py (until then it runs the whole group): {missing}"


def test_every_entry_is_a_real_path():
    gone = [key for key in tooling_map.TESTS
            if not ((_ROOT / key).is_dir() if key.endswith("/") else (_ROOT / key).is_file()) or not tooling_map.is_trigger(key)]
    assert gone == [], f"entries of TESTS that are no trigger path in the tree: {gone}"


def test_the_marker_is_read_by_pytest(tmp_path):
    """A file counts when pytest puts a test of it in the tooling group the landing runs, however the marker is set
    (module, decorator, alias), and does not for the text alone or for a marker the landing's expression excludes."""
    (tmp_path / "pytest.ini").write_text("[pytest]\nmarkers =\n    tooling: x\n    real_inference: y\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    head = "import pytest\n\n"
    for name, text in {
        "test_text_only.py": head + '"""Carries mark.tooling, says the text."""\nNOTE = "@pytest.mark.tooling"  # pytest.mark.tooling\n\n\ndef test_a():\n    pass\n',
        "test_module.py": head + "pytestmark = pytest.mark.tooling\n\n\ndef test_a():\n    pass\n",
        "test_decorated.py": head + "@pytest.mark.tooling\ndef test_a():\n    pass\n\n\ndef test_b():\n    pass\n",
        "test_alias.py": head + "process = pytest.mark.tooling\n\n\n@process\ndef test_a():\n    pass\n",
        "test_real_only.py": head + "pytestmark = [pytest.mark.tooling, pytest.mark.real_inference]\n\n\ndef test_a():\n    pass\n",
        "test_plain.py": head + "def test_a():\n    pass\n",
    }.items():
        (tmp_path / "tests" / name).write_text(text, encoding="utf-8")
    assert _tooling_files(tmp_path) == ["tests/test_alias.py", "tests/test_decorated.py", "tests/test_module.py"]


def test_every_entry_names_real_tests():
    wanted = {name for names in tooling_map.TESTS.values() for name in names if name != tooling_map.ALL} | set(tooling_map.ALWAYS)
    assert sorted(wanted - set(_tooling_tests())) == [], "a mapped file is gone, or carries no `tooling` marker"
    assert all(names for names in tooling_map.TESTS.values()), "an entry names no test"


def test_every_tooling_test_is_reached():
    unreached = sorted(set(_tooling_tests()) - tooling_map.mapped_files())
    assert unreached == [], f"no path runs these tooling tests: add each to an entry of TESTS: {unreached}"


def test_the_cap_files_map_to_their_test():
    """tests/test_danger.py::test_every_cap_is_still_set reads every file danger.CAPS and danger.MINS name: a PR that
    changes one runs that test, or a renamed cap constant would show up only at goal end."""
    caps = sorted({*danger.CAPS, *danger.MINS})
    assert len(caps) > 5 and "scripts/unit_door.py" in caps, "the table is empty or moved: this would pass vacuously"
    chosen = {path: _pick([path]) for path in caps}
    missed = [path for path, picked in chosen.items() if not (picked.whole or "tests/test_danger.py" in picked.files)]
    assert missed == [], f"add tests/test_danger.py to each entry in scripts/tooling_map.py: {missed}"


def test_the_map_s_own_test_always_runs():
    assert tooling_map.ALWAYS == ("tests/test_tooling_map.py",) and "tests/test_tooling_map.py" in _tooling_tests()
    assert "tests/test_tooling_map.py" in tooling_map.TESTS["scripts/tooling_map.py"]


def test_the_longest_subtree_wins():
    assert tooling_map.tests_for("src/loom/contracts/deep/x.py") == tooling_map.TESTS["src/loom/contracts/"]
    assert tooling_map.tests_for(".claude/agents/loom-judge.md") == tooling_map.TESTS[".claude/agents/"]
    assert tooling_map.tests_for("scripts/not_listed.py") is None and tooling_map.tests_for("src/loom/core/loop.py") is None


# --- the choice -------------------------------------------------------------------------------------------


def _pick(changed, marked=(), gone=()):
    return tooling_map.select(changed, lambda path: path in marked, lambda path: path not in gone)


def test_nothing_covered_runs_nothing():
    chosen = _pick(["src/loom/core/loop.py", "tests/test_core_loop.py", "docs/modules/api.md", "README.md"])
    assert not chosen.runs and chosen.trigger == "" and chosen.files == () and not chosen.whole


def test_a_mapped_path_runs_its_files():
    chosen = _pick(["src/loom/core/loop.py", "scripts/danger_calibrate.py"])
    assert chosen.runs and chosen.trigger == "scripts/danger_calibrate.py" and not chosen.whole
    assert chosen.files == tuple(sorted({*tooling_map.TESTS["scripts/danger_calibrate.py"], *tooling_map.ALWAYS}))


def test_the_first_changed_trigger_is_named():
    assert _pick(["a.txt", "scripts/kinds.py", "scripts/danger.py"]).trigger == "scripts/kinds.py"


def test_no_entry_runs_the_whole_group():
    chosen = _pick(["scripts/not_listed.py", "scripts/danger_calibrate.py"])
    assert chosen.runs and chosen.whole and chosen.files == ()


@pytest.mark.parametrize("path", ["tests/conftest.py", "tests/tooling.py", "tests/support.py"])
def test_a_shared_path_runs_the_group(path):
    assert _pick([path]).whole


def test_a_marked_test_runs_itself():
    chosen = _pick(["tests/test_brand_new.py", "tests/test_plain.py"], marked={"tests/test_brand_new.py"})
    assert chosen.files == ("tests/test_brand_new.py", "tests/test_tooling_map.py") and chosen.trigger == "tests/test_brand_new.py"
    assert not _pick(["tests/test_plain.py"]).runs and not _pick(["tests/notes.txt"], marked={"tests/notes.txt"}).runs


def test_a_deleted_file_is_not_run():
    """The goal deletes a tooling test: it is gone from the tree, the map's own test runs and refuses an entry that still names it."""
    chosen = _pick(["tests/test_old.py"], marked={"tests/test_old.py"}, gone={"tests/test_old.py"})
    assert chosen.runs and chosen.files == ("tests/test_tooling_map.py",)
    mapped = _pick(["scripts/danger_calibrate.py"], gone={"tests/test_danger_calibrate.py"})
    assert "tests/test_danger_calibrate.py" not in mapped.files and "tests/test_govloop.py" in mapped.files


def test_nothing_in_the_tree_runs_nothing():
    chosen = _pick(["scripts/danger_calibrate.py"], gone=set(tooling_map.mapped_files()))
    assert chosen.trigger == "scripts/danger_calibrate.py" and chosen.files == () and not chosen.whole and not chosen.runs


def test_the_whole_group_beats_the_files():
    chosen = _pick(["scripts/danger_calibrate.py", "tests/conftest.py"])
    assert chosen.whole and chosen.files == ()


def test_the_order_changes_no_files():
    first = _pick(["scripts/kinds.py", "scripts/path_guard.py"])
    second = _pick(["scripts/path_guard.py", "scripts/kinds.py"])
    assert first.files == second.files and first.trigger != second.trigger

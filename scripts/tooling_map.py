"""Which tooling tests a landing runs: a map from the paths the tooling group covers to the test files that exercise them.

scripts/pr_land.py runs the product group on every PR and, of the tooling group, only the test files this map names for what
changed: the PR's own diff and what main gained since the PR's merge base (a rule that landed on main after the fork runs
the tests it maps to). A path under TOOLING_TRIGGERS with no entry here runs the whole group, and a changed test file
that carries the `tooling` marker runs itself. "Exercises" means the test runs the path or imports it, or the path is
the test's own subject; a scan of the whole tree is not a reason to list every path, because the commit hooks and goal end's
whole-group run (scripts/govrun.py) catch what such a scan guards. tests/test_tooling_map.py keeps the map complete: every real
path under the triggers has an entry, every entry names real tooling test files, every tooling test file is reached from some
path, and each file tests/test_danger.py reads (danger.CAPS, danger.MINS) maps to it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

# Paths whose change can break the tooling group; a trailing `/` is a subtree, anything else an exact path. The referee
# layer the tooling tests run; then the files that define the groups, their budgets and the git environment every test
# runs in; then the live files those tests pin. tests/tooling.py reads this list for the tests of it.
TOOLING_TRIGGERS = (
    "scripts/",
    ".githooks/",
    ".claude/",
    "tests/budget.py",
    "tests/conftest.py",
    "tests/tooling.py",
    "tests/support.py",
    "tests/doors.py",
    "pyproject.toml",
    "kinds.toml",
    ".gitignore",
    "uv.lock",
    "docs/schema.md",
    "docs/protocols/module-routine.md",
    "src/loom/contracts/",
    "src/loom/__init__.py",
    "src/loom/audit/__init__.py",
    "src/loom/audit/ledger.py",
    "src/loom/util/__init__.py",
    "src/loom/util/time.py",
)

ALL = "*"  # in place of test files: the whole tooling group (a path every tooling test leans on)
ALWAYS = ("tests/test_tooling_map.py",)  # runs whenever anything does, so a stale or missing entry never waits for goal end
# What reads danger.py and the fit (the real reader of a diff), then everything the doors have in tests, then pr_open's own.
_READ = ("tests/test_pr_doors.py", "tests/test_pr_open.py", "tests/test_pr_land.py")
_DOORS = (*_READ, "tests/test_pr_land_suite.py")
_OPEN = ("tests/test_pr_doors.py", "tests/test_pr_open.py")
_SCHEMA = ("tests/test_schema_doc.py",)
# test_danger.py's test_every_cap_is_still_set reads every file danger.CAPS and danger.MINS name (tests/test_tooling_map.py keeps
# each of them mapped here), so a rename of a cap's constant is caught by the PR that makes it.
_CAPS = ("tests/test_danger.py",)

# A key is an exact path, or a subtree with its trailing `/` (the longest wins). The scripts and hooks are listed one by
# one, never as a subtree: a new file there has no entry until its author adds one, and runs the whole group meanwhile.
TESTS: dict[str, tuple[str, ...]] = {
    "scripts/agent_hooks.py": ("tests/test_agent_hooks.py", "tests/test_goal_stop.py", "tests/test_govlog_record.py",
                               "tests/test_govloop.py", "tests/test_worktrees.py"),
    "scripts/danger-fit.json": ("tests/test_danger.py", "tests/test_danger_calibrate.py", "tests/test_govloop.py", *_READ),
    "scripts/danger.py": ("tests/test_danger.py", "tests/test_danger_calibrate.py", "tests/test_kinds.py", *_READ),
    "scripts/danger_calibrate.py": ("tests/test_danger_calibrate.py", "tests/test_govloop.py"),
    "scripts/fetch-model.sh": ("tests/test_kinds.py",),
    "scripts/govlog.py": ("tests/test_govlog.py", "tests/test_govlog_record.py", "tests/test_goal_stop.py", "tests/test_govloop.py"),
    "scripts/govloop.py": ("tests/test_govloop.py", "tests/test_goal_stop.py", "tests/test_govlog_record.py", "tests/test_worktrees.py",
                           *_CAPS),
    "scripts/govrecord.py": ("tests/test_govlog_record.py",),
    "scripts/govreport.py": ("tests/test_govloop.py",),
    "scripts/govrun.py": ("tests/test_govloop.py", "tests/test_govlog_record.py"),
    "scripts/kinds.py": ("tests/test_kinds.py", "tests/test_danger.py", "tests/test_danger_calibrate.py", "tests/test_agent_hooks.py",
                         "tests/test_hooks.py", "tests/test_goal_stop.py", "tests/test_schema_doc.py", "tests/test_worktrees.py",
                         *_READ),
    "scripts/mainaudit.py": ("tests/test_worktrees.py", "tests/test_agent_hooks.py", "tests/test_govlog_record.py"),
    "scripts/path_guard.py": ("tests/test_tracker_guard.py", "tests/test_path_guard.py"),
    "scripts/pr-land.sh": ("tests/test_pr_doors.py", "tests/test_govlog_record.py"),
    "scripts/pr-open.sh": ("tests/test_pr_doors.py",),
    "scripts/pr_door.py": (*_DOORS, *_CAPS),
    "scripts/pr_land.py": (*_DOORS, *_CAPS, "tests/test_govlog_record.py", "tests/test_worktrees.py"),
    "scripts/pr_open.py": (*_OPEN, *_CAPS),
    "scripts/render-schema.py": _SCHEMA,
    "scripts/resume-prompt.md": ("tests/test_govloop.py", "tests/test_govlog_record.py"),
    "scripts/setup-hooks.sh": ("tests/test_setup_hooks.py",),
    "scripts/tooling_map.py": ("tests/test_tooling_map.py", "tests/test_pr_land_suite.py", "tests/test_pr_doors.py"),
    "scripts/tracker-guard.sh": ("tests/test_tracker_guard.py", "tests/test_tracker_contract.py"),
    "scripts/tracker_guard.py": ("tests/test_tracker_guard.py", "tests/test_tracker_contract.py"),
    "scripts/tracker.sh": ("tests/test_tracker_contract.py", "tests/test_tracker_guard.py", "tests/test_pr_doors.py", "tests/test_pr_open.py"),
    "scripts/tracker.py": ("tests/test_tracker_contract.py", "tests/test_tracker_guard.py", "tests/test_pr_doors.py", "tests/test_pr_open.py", *_CAPS),
    "scripts/worktrees.py": ("tests/test_worktrees.py", "tests/test_agent_hooks.py"),
    ".githooks/check-citations": ("tests/test_citation_check.py",),
    ".githooks/commit-msg": ("tests/test_hooks.py", "tests/test_setup_hooks.py", "tests/test_pr_open.py", *_CAPS),
    ".githooks/pre-commit": ("tests/test_hooks.py", "tests/test_citation_check.py", "tests/test_setup_hooks.py"),
    ".claude/agents/": ("tests/test_kinds.py",),
    ".claude/settings.json": ("tests/test_agent_hooks.py", "tests/test_goal_stop.py", "tests/test_tracker_guard.py"),
    "tests/budget.py": ("tests/test_pr_land_suite.py", *_CAPS),
    "tests/conftest.py": (ALL,),
    "tests/tooling.py": (ALL,),
    "tests/support.py": (ALL,),
    "tests/doors.py": (*_DOORS, "tests/test_govlog_record.py"),
    "pyproject.toml": ("tests/test_kinds.py", "tests/test_pr_land_suite.py"),
    "kinds.toml": ("tests/test_kinds.py", "tests/test_danger.py", "tests/test_hooks.py", "tests/test_agent_hooks.py",
                   "tests/test_goal_stop.py", "tests/test_schema_doc.py", "tests/test_worktrees.py", *_READ),
    ".gitignore": ("tests/test_kinds.py", "tests/test_agent_hooks.py", "tests/test_worktrees.py"),
    "uv.lock": ("tests/test_kinds.py", "tests/test_danger.py"),
    "docs/schema.md": ("tests/test_schema_doc.py", "tests/test_kinds.py"),
    "docs/protocols/module-routine.md": ("tests/test_pr_land.py", "tests/test_govloop.py", "tests/test_govlog_record.py"),
    "src/loom/contracts/": _SCHEMA,
    "src/loom/__init__.py": _SCHEMA,
    "src/loom/audit/__init__.py": _SCHEMA,
    "src/loom/audit/ledger.py": _SCHEMA,
    "src/loom/util/__init__.py": _SCHEMA,
    "src/loom/util/time.py": _SCHEMA,
}


def is_trigger(path: str) -> bool:
    return any(path.startswith(entry) if entry.endswith("/") else path == entry for entry in TOOLING_TRIGGERS)


def tests_for(path: str) -> tuple[str, ...] | None:
    """The test files the map names for a path (`ALL` for the whole group), None when it has no entry."""
    if path in TESTS:
        return TESTS[path]
    subtree = max((key for key in TESTS if key.endswith("/") and path.startswith(key)), key=len, default=None)
    return TESTS[subtree] if subtree else None


def mapped_files() -> frozenset[str]:
    """Every test file some entry names (the map's reach)."""
    return frozenset(name for names in TESTS.values() for name in names if name != ALL) | frozenset(ALWAYS)


@dataclass(frozen=True)
class Selection:
    trigger: str  # the first changed path that runs the tooling group; "" when none does
    files: tuple[str, ...]  # the test files to run; empty with `whole` set
    whole: bool  # the whole group runs: a path every tooling test leans on, or a trigger with no entry

    @property
    def runs(self) -> bool:
        """Something to run: the whole group, or at least one of the named files is in the tree."""
        return bool(self.trigger) and (self.whole or bool(self.files))


def select(changed: Iterable[str], marked: Callable[[str], bool], exists: Callable[[str], bool]) -> Selection:
    """The tooling tests for these changed paths, in the order given. `marked` says whether a test file carries the
    `tooling` marker as the PR leaves it or as main has it (so a deleted one counts), `exists` whether a file is in the
    tree the suite runs on (a mapped file the PR deleted is not run; the map's own test, which always runs, refuses the
    stale entry)."""
    trigger, files, whole = "", set(), False
    for path in changed:
        if is_trigger(path):
            mapped = tests_for(path) or (ALL,)
        elif path.startswith("tests/") and path.endswith(".py") and marked(path):
            mapped = (path,)
        else:
            continue
        trigger = trigger or path
        whole = whole or ALL in mapped
        files.update(name for name in mapped if name != ALL)
    if trigger:
        files.update(ALWAYS)
    return Selection(trigger, () if whole else tuple(sorted(f for f in files if exists(f))), whole)

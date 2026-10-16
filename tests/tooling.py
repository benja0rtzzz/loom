"""The `tooling` marker's gate: two pytest hooks `tests/conftest.py` loads.

A test that runs the repo's process tooling (a file in `scripts/` or
`.githooks/`) as a process carries `pytest.mark.tooling`, so an inner loop can
deselect exactly those; one that does not fails at teardown, naming what it
ran. Spawns are seen through Python's `subprocess.Popen` audit event and matched
by file name, so a symlinked or copied tool counts too; a hook that git itself
runs is not seen. Kept apart from the conftest so `tests/test_suite_gates.py`
can run these hooks in a child pytest. `tooling_triggers` reads the list that says
which PRs run the tooling tests (scripts/tooling_map.py holds it) for the tests of it.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
import tooling_map  # noqa: E402

TOOLS = frozenset(
    path.name
    for folder in ("scripts", ".githooks")
    for path in (_ROOT / folder).iterdir()
    if path.is_file()
)
# The tools the running test spawned; None between tests, so a spawn from a
# session-scoped fixture or a stray thread is nobody's.
_ran: list[str] | None = None


def _audit(event: str, args: tuple) -> None:
    if event != "subprocess.Popen" or _ran is None:
        return
    for arg in args[1]:  # argv; a shell command line is one element, split here
        _ran.extend(t for t in os.fsdecode(arg).split() if os.path.basename(t) in TOOLS)


sys.addaudithook(_audit)  # process-wide and permanent; inert outside a test


@pytest.hookimpl(tryfirst=True)  # before the test's fixtures are set up
def pytest_runtest_setup(item):
    global _ran
    _ran = []


@pytest.hookimpl(trylast=True)  # after its fixtures are torn down
def pytest_runtest_teardown(item, nextitem):
    global _ran
    ran, _ran = _ran, None
    if ran and item.get_closest_marker("tooling") is None:
        pytest.fail(
            f"runs {sorted(set(ran))} as a process but is not marked "
            "`pytest.mark.tooling` (see tests/tooling.py)",
            pytrace=False,
        )


def tooling_triggers() -> list[str]:
    """The paths whose change runs the tooling group on a landing, as scripts/tooling_map.py's
    `TOOLING_TRIGGERS` spells them: a trailing `/` is a subtree, else an exact path."""
    return list(tooling_map.TOOLING_TRIGGERS)

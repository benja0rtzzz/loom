"""loom-tap-kit: a conformance kit for Singer-protocol taps.

Public entry points a tap repo's own tests (or CLI) call:

- ``run_tap`` — launches a tap executable as a subprocess and parses its
  stdout as a Singer message stream (``runner.py``).
- ``assert_tap_conforms`` — runs ``run_tap`` plus every implemented check in
  ``checks.py`` and raises ``AssertionError`` (all failures at once) if any
  fail; returns the parsed ``TapResult`` on success.

Talks to a tap over stdio only, the same boundary Loom's own launcher uses
(see the adapters charter) — this package does not
import or vendor any Loom code, and holds no filesystem reference to the
Loom repo. See ``kit/README.md`` for which checks are implemented vs. TODO.
"""

from .checks import ConformanceReport, run_checks
from .runner import TapResult, run_tap

__all__ = ["ConformanceReport", "TapResult", "assert_tap_conforms", "run_checks", "run_tap"]


def assert_tap_conforms(
    command: list[str],
    *,
    timeout: float = 30.0,
    require_state: bool = True,
) -> TapResult:
    """Launch ``command`` (a tap's argv) and check its stdio behavior against
    every implemented conformance check. Raises ``AssertionError`` listing
    every failing check (not just the first) if any fail; otherwise returns
    the parsed ``TapResult`` for a caller that wants to inspect it further."""
    result = run_tap(command, timeout=timeout)
    report = run_checks(result, require_state=require_state)
    if not report.ok:
        raise AssertionError(report.describe())
    return result

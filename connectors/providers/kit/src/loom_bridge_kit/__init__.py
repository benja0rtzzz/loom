"""loom-bridge-kit: a conformance kit for OpenAI-compatible inference
bridges.

Public entry points: ``run_checks`` (every implemented check against a
live ``base_url``/``model``, ``checks.py``) and ``assert_bridge_conforms``
(``run_checks`` plus raising ``AssertionError`` with every failure at
once).

Talks to a bridge over HTTP only, the same boundary the core's
``HttpChatTransport`` speaks (see the providers charter)
— no Loom code imported or vendored, no filesystem reference to the Loom
repo. See ``kit/README.md`` for implemented vs. TODO checks.
"""

from .checks import ConformanceReport, run_checks

__all__ = ["ConformanceReport", "assert_bridge_conforms", "run_checks"]


def assert_bridge_conforms(base_url: str, model: str, *, timeout: float = 30.0) -> ConformanceReport:
    """Run every implemented check against a live endpoint. Raises
    ``AssertionError`` listing every failing check (not just the first) if
    any fail; otherwise returns the passing ``ConformanceReport``."""
    report = run_checks(base_url, model, timeout=timeout)
    if not report.ok:
        raise AssertionError(report.describe())
    return report

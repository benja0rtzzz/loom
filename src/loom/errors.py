"""The one taxonomy root every Loom runtime error shares.

``LoomError`` lets a consumer (the Agent API foremost) catch one class for
"something in Loom went wrong"; per-package errors (``CodexCliError``,
``MeasureComputationError``, ``ObjectiveEvaluationError``, ``InferenceError``,
...) reparent to it while keeping their own internal hierarchy. Imports
nothing from ``loom``, so every other module can import it without risking a
cycle.

Exception: ``contracts/`` validators keep raising plain ``ValueError`` on
purpose (pydantic requires it inside ``@model_validator`` to aggregate into
its own ``ValidationError``); ``BundleInvalid`` (``config/loader.py``) is the
single seam that translates it to ``LoomError``.
"""

from __future__ import annotations


class LoomError(Exception):
    """Base for every error Loom's runtime (as opposed to third-party or stdlib
    code) raises. Catch this to mean "something in Loom went wrong"."""


class BundleInvalid(LoomError):
    """A bundle failed schema validation. Raised by the ``config/loader.py`` load
    seam only; the underlying pydantic ``ValidationError`` survives as
    ``__cause__`` for callers that want the field-level detail."""

"""The run caller id: the one bearer name a delegated run's own token carries (ADR 0016 rule 4).

Kept apart from `escalation` on purpose: the token check (`api.tokens`) and the release path
(`safety.release`) both read `is_run_caller`, and `escalation` imports `safety`, so importing it from
either closed a cycle (`api.tokens` -> `escalation` -> `safety` -> `release` -> `escalation`). This module
imports nothing, so every one of those importers can take it at load.
"""

from __future__ import annotations

__all__ = ["is_run_caller", "run_caller_id"]

_RUN_PREFIX = "run-"


def run_caller_id(lease_id: str) -> str:
    """The caller id a run's own bearer token names: the one caller that may not release what it parked."""
    return f"{_RUN_PREFIX}{lease_id}"


def is_run_caller(caller_id: str) -> bool:
    """True for a run's token (`run_caller_id`). Its routes are the run's own (ADR 0016 rule 4): its lease, its own
    escalations, its observations and the stream; it releases nothing."""
    return caller_id.startswith(_RUN_PREFIX)

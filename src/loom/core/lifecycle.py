"""The terminal-objective lifecycle (DESIGN.md §5): `active`, then `met` or `expired`.

An invariant objective is always `active`. A terminal one is resolved by `resolve_objective`,
one evaluation at a time, from its own stored bookkeeping (`TerminalState`):

- **met**: it passed on every evaluation across at least `window` (`goal.evaluate_every`): one
  passing cycle never resolves it, and a failing or `no_data` evaluation restarts the run.
- **expired**: its `deadline` (relative to activation, pinned once to an absolute UTC time under
  its `condition`, never moved) was reached (at exactly it too) and it is not passing.
- **re-armed**: a resolved objective changes only when the bundle revision differs from the one
  it resolved under; it then runs again from a fresh streak and keeps its pinned clock. A
  changed `condition` is a new goal: a new activation and a new clock.

A met or expired objective is retired from the model's context and still reported. The agent is
`served` when no objective is `active`: derived from the stored lifecycles, never a state of its own.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta

from ..contracts.bundle import Objective
from ..contracts.duration import parse_duration
from ..storage.records import ObjectiveLifecycle, ObjectiveStatus, StatusRecord, TerminalState

__all__ = ["is_served", "resolve_objective"]

_RESOLVED = (ObjectiveLifecycle.met, ObjectiveLifecycle.expired)


def resolve_objective(
    label: str,
    objective: Objective,
    status: ObjectiveStatus,
    prior: StatusRecord | None,
    *,
    now: datetime,
    revision: str,
    window: timedelta,
) -> StatusRecord:
    """The status row to write for `label` this cycle: `status` is this cycle's evaluation,
    `prior` the stored row (or `None` the first time the objective is seen), `revision` the
    running bundle's. Pure: it reads and writes nothing."""
    activated = prior.activated_at if prior is not None and prior.activated_at is not None else now
    if not objective.terminal:
        return StatusRecord(
            objective=label, status=status, evaluated_at=now, activated_at=activated, updated_at=now
        )

    pins = prior.terminal if prior is not None else None
    if pins is None or pins.condition != objective.condition:
        activated, pins, resolved = now, TerminalState(condition=objective.condition), False
    else:
        assert prior is not None
        resolved = prior.lifecycle in _RESOLVED
    if resolved and pins.resolved_revision == revision:
        # Retired: it stays as resolved and is only re-reported with this cycle's reading.
        assert prior is not None
        return prior.model_copy(update={"status": status, "evaluated_at": now, "updated_at": now})

    count, since = (0, None) if resolved else (pins.streak_count, pins.streak_since)
    if status is ObjectiveStatus.passed:
        count, since = count + 1, since if since is not None else now
    else:
        count, since = 0, None
    # Resolved once, then only read: a later revision's longer `deadline` on the same condition
    # cannot move it, so editing the bundle is no way to dodge an expiry. A condition that had no
    # deadline when it activated gets its clock the first time one is declared.
    deadline_at = pins.deadline_at
    if deadline_at is None and objective.deadline:
        deadline_at = activated + parse_duration(objective.deadline)

    lifecycle = ObjectiveLifecycle.active
    if since is not None and now - since >= window:
        lifecycle = ObjectiveLifecycle.met
    elif deadline_at is not None and now >= deadline_at and status is not ObjectiveStatus.passed:
        lifecycle = ObjectiveLifecycle.expired
    return StatusRecord(
        objective=label,
        status=status,
        lifecycle=lifecycle,
        evaluated_at=now,
        activated_at=activated,
        updated_at=now,
        terminal=TerminalState(
            condition=objective.condition,
            deadline_at=deadline_at,
            streak_since=since,
            streak_count=count,
            resolved_revision=None if lifecycle is ObjectiveLifecycle.active else revision,
        ),
    )


def is_served(records: Iterable[StatusRecord]) -> bool:
    """Whether nothing is `active` among `records`: the agent is parked, reasons no more, and
    keeps answering reads. A met or expired objective never makes an agent active again."""
    return not any(r.lifecycle is ObjectiveLifecycle.active for r in records)

"""``hold``: the dev loop's last act is to land the goal on local main, for the maintainer to demo and push.

Loom pushes nothing and opens no pull request. Once every unit is closed (clean or reviewed clean, and a critical one only after
the goal's one review has run) this handler runs the landing door (`land.sh <N> --outcome "<line>"`, the goal's issue number),
which folds the goal branch into one commit, runs the suite on it and moves local main to it on green. The door's line
`land: landed goal #N as <sha7> on local main; nothing pushed.` is read, and a `landing` record (`records.landing`) of the goal and
that sha is written to the parent's log, the only thing the loop's `landed` measure counts. A goal already landed is landed again only
once a unit has published since (a fix after a failed demo is a new unit, then the door again). The outcome line's counts are the
loop's own, read from the parent's log (`outcome_line`); the mutation field is `none`, since Loom ran none. The capability is `human`:
the maintainer approves the proposal that runs this.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from . import log, proc, records
from .proc import DevloopError

__all__ = ["hold", "outcome_line"]

LAND_TIMEOUT = 3600.0  # the door runs the suite
_LANDED = re.compile(r"^land: landed goal #([0-9]+) as ([0-9a-f]{7,40}) on local main; nothing pushed\.$", re.MULTILINE)


def outcome_line(history: list[dict[str, Any]], now: datetime) -> str:
    """The `Outcome:` line the land door takes, from the loop's records: findings the reviewers gave, bounces (a unit's reports
    beyond its first), minutes since the first record. The mutation field is `none`: Loom ran none."""
    findings = sum(len(r.get("findings", [])) for r in history if r["kind"] == records.REVIEW)
    reports = [r["unit"] for r in history if r["kind"] == records.REPORT]
    first = min((datetime.strptime(r["at"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc) for r in history), default=now)
    return (f"Outcome: findings={findings} bounces={len(reports) - len(set(reports))} mutation=none fixes=- "
            f"minutes={max(0, int((now - first).total_seconds() // 60))}")


async def hold(goal: int) -> dict[str, Any]:
    root, own = proc.checkout(), log.own()
    history = await log.history(own)
    reviewed = {r["unit"] for r in history if r["kind"] == records.REVIEW}  # a review record covers its unit (a fixer's unit too)
    unclosed = {unit: rec["state"] for unit, rec in log.newest(history).items() if not records.closed(rec["state"], unit in reviewed)}
    late = [unit for unit, state in unclosed.items() if state == records.CRITICAL and reviewed]
    if late:
        raise DevloopError(f"goal #{goal} would land {', '.join(late)} unreviewed: each stands critical, published after the goal's review, "
                           "and no review record covers it (only a fixer's unit, started by a bounce with findings, lands unreviewed after the review)")
    if unclosed:
        raise DevloopError(f"goal #{goal} is not ready to land: {', '.join(f'{u} stands {s}' for u, s in unclosed.items())} (a goal lands when every unit is closed)")
    landed = await log.landed(own, goal)
    if landed and not any(r["kind"] == records.VERDICT and r["at"] > landed[0]["at"] for r in history):
        raise DevloopError(f"goal #{goal} already landed as {landed[0]['sha']}, and no unit has published since: there is nothing new to land")
    outcome = outcome_line(history, datetime.now(timezone.utc))
    done = await proc.run([root / "scripts" / proc.LAND_DOOR, str(goal), "--outcome", outcome], cwd=root, timeout=LAND_TIMEOUT)
    found = _LANDED.search(done.out) if done.code == 0 else None
    if found is None or int(found[1]) != goal:
        raise DevloopError(f"the land door did not land goal #{goal} (exit {done.code}): {(done.err or done.out).strip()[-400:]}")
    sha = found[2]
    await log.post(own, records.landing(goal, sha))
    return {"goal": goal, "sha": sha, "outcome": outcome, "landed": True}

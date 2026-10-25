"""``hold``: the dev loop's last act is to open the goal's PR and hold it for the maintainer, who merges it.

Loom merges nothing, labels no PR by hand and edits no goal body. Once every checklist line is ticked this handler runs the open door
(`pr-open.sh <N> --open`), which folds the goal's branch into one commit and makes the PR from it and the issue, then reads the units that
commit names (a PR that lacks a unit the loop closed is not held), then the land door in its record mode
(`pr-land.sh <PR> --outcome ... --record --decision-file <f>`), which runs the suite on main plus the goal branch, writes the outcome
into the PR's body and holds it under the door's own `needs-maintainer` label. The decision file says the maintainer merges it
squashed. The outcome line's counts are the loop's own, read from the parent's log (the review findings, the bounces, the minutes
since its first record); the mutation field is `none`, since Loom ran none. A PR already open (a hold that stopped at the second
door) is held, not opened again. The capability is `human`: the maintainer approves the proposal that runs this.
"""

from __future__ import annotations

import re
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import log, proc, records
from .proc import DevloopError

__all__ = ["hold", "outcome_line"]

LAND_TIMEOUT = 3600.0  # the door runs the suite
_OPENED = re.compile(r"/pull/([0-9]+)")
_ALREADY = re.compile(r"PR is already open: #([0-9]+) \(open\)")
DECISION = """Question: Merge goal #{goal}'s PR #{pr}, squashed?
Context: Every checklist line of goal #{goal} is ticked and the dev loop opened this PR and holds it; the loop merges nothing.
Options: Merge it squashed after the demo, or leave it open for another unit.
Recommendation: The maintainer merges it squashed after the demo.
"""


async def folded_units(root: Path, goal: int) -> list[str]:
    """The units goal N's PR holds, read from its one commit: the `Unit:` trailers of origin's goal branch over main, as the open door left
    it fetched (ADR 0015 rule 1). A branch of any other count of commits is no PR the door folded."""
    refs = (await proc.git("for-each-ref", "--format=%(refname)", f"refs/remotes/origin/goal/{goal}-*", cwd=root)).split()
    if len(refs) != 1:
        raise DevloopError(f"origin holds {len(refs)} branches for goal #{goal} here, not one: the PR cannot be read")
    commits = (await proc.git("log", "--format=%H %(trailers:key=Unit,valueonly,separator=%x20)", f"origin/main..{refs[0]}", cwd=root)).splitlines()
    if len(commits) != 1:
        raise DevloopError(f"goal #{goal}'s PR shows {len(commits)} commits, not one: the open door folds a branch into one commit, so it is not held")
    return commits[0].split()[1:]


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
    states = await log.states(own)
    unclosed = {unit: rec["state"] for unit, rec in states.items() if rec["state"] not in records.CLOSED}
    if unclosed:
        raise DevloopError(f"goal #{goal} is not ready to hold: {', '.join(f'{u} stands {s}' for u, s in unclosed.items())} (a PR is held when every unit is closed)")
    opened = await proc.run([root / "scripts" / proc.OPEN_DOOR, str(goal), "--open"], cwd=root, timeout=300.0)
    found = _OPENED.search(opened.out) if opened.code == 0 else _ALREADY.search(opened.err)
    if found is None:
        raise DevloopError(f"the open door did not open goal #{goal}'s PR (exit {opened.code}): {(opened.err or opened.out).strip()[-400:]}")
    pr = found[1]
    named = await folded_units(root, goal)
    if lacking := [unit for unit in states if unit.partition("/")[2].startswith(f"{goal}-") and unit not in named]:
        raise DevloopError(f"PR #{pr}'s one commit does not name {', '.join(lacking)}, which the loop closed: it is not held")
    outcome = outcome_line(await log.history(own), datetime.now(timezone.utc))
    scratch = Path(tempfile.mkdtemp(prefix="devloop-"))
    try:
        decision = scratch / "decision.txt"
        decision.write_text(DECISION.format(goal=goal, pr=pr), encoding="utf-8")
        landed = await proc.run([root / "scripts" / proc.LAND_DOOR, pr, "--outcome", outcome, "--record", "--decision-file", decision],
                                cwd=root, timeout=LAND_TIMEOUT)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if landed.code:
        raise DevloopError(f"PR #{pr} is open but the land door did not record it as held (exit {landed.code}): {(landed.err or landed.out).strip()[-400:]}")
    return {"goal": goal, "pr": int(pr), "outcome": outcome, "held": True}

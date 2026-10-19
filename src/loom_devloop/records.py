"""What the dev loop keeps in the parent's log, defined once for those who write it and those who read it.

Everything arrives on the parent's one `trigger: push` adapter (`EVENTS`), whose type is the record's
`kind`: the plugin's session events, and the four kinds below that carry a `unit` (its branch,
`<lane>/<N>-<slug>`) and a `state`. The newest of them for a unit says where the unit stands, and the
parent's measure `unit_state` reads exactly that, so a capability's condition (code, never the model's
word) can ask "does some unit stand here?" before the capability runs:

  claim    a worker or reviewer took the unit up (written when it is handed its task, before any work): working, reviewing
  report   a worker finished (or did not):  reported, outside, failed, limit
  verdict  the door answered a publish:      needs_review, clean, refused, fixed
  review   a reviewer finished:              reviewed_clean, reviewed_findings

A unit in flight (`working`, `reviewing`) is offered nothing: no worker is started for it, no review and no bounce, so a
slow child is never doubled. A `wait` record is no state: it stamps the end of a usage limit (see `wait`).
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

EVENTS = "events"  # the parent's push adapter; the bundle names it too, and a test keeps the two equal
TASK, BOUNCE, REVIEW_REQUEST = "task", "bounce", "review_request"  # handed down to a child
CLAIM, REPORT, VERDICT, REVIEW = "claim", "report", "verdict", "review"  # reported up to the parent
LIFECYCLE = (CLAIM, REPORT, VERDICT, REVIEW)
WAIT = "wait"  # a usage limit's end, stamped so a windowed measure counts it exactly until then

WORKING, REVIEWING = "working", "reviewing"
REPORTED, OUTSIDE, FAILED, LIMIT = "reported", "outside", "failed", "limit"
NEEDS_REVIEW, CLEAN, REFUSED = "needs_review", "clean", "refused"
REVIEWED_CLEAN, REVIEWED_FINDINGS = "reviewed_clean", "reviewed_findings"
#: Reviewed once and fixed since: the amended publish passed its covering tests, and the door still says `review: needed`, which
#: offers no second review (ADR 0015 rule 2: a unit gets one review, never a re-review).
FIXED = "fixed"
#: Where a unit goes back to its worker: the door refused it, the reviewer found something, or the worker did not finish.
BOUNCEABLE = (REFUSED, REVIEWED_FINDINGS, OUTSIDE, FAILED, LIMIT)
IN_FLIGHT = (WORKING, REVIEWING)
#: Where a unit is done: the goal's PR is held only when every unit stands in one of these (module-routine.md, Open).
CLOSED = (CLEAN, REVIEWED_CLEAN, FIXED)
WAIT_WINDOW = timedelta(days=7)  # the bundle's `waiting` measure reads this window


_UNIT = re.compile(r"([a-z][a-z0-9-]*)/([0-9]+)-([a-z0-9][a-z0-9-]*)")


def parse_unit(unit: str) -> tuple[str, int, str]:
    """A unit is its branch, `<lane>/<N>-<slug>` (module-routine.md); its (lane, goal number, slug), or `ValueError`.
    A name that passes is safe in a path, a git ref and a filter."""
    found = _UNIT.fullmatch(unit)
    if found is None:
        raise ValueError(f"{unit!r} is not a unit: its branch is <lane>/<N>-<slug>, lower case")
    return found[1], int(found[2]), found[3]


def worktree_of(unit: str) -> str:
    """The unit's worktree folder under `.claude/worktrees/`: its name with the slash a dash."""
    parse_unit(unit)
    return unit.replace("/", "-")


_FENCE = re.compile(r"\A```(?:json)?\s*(.*?)\s*```\Z", re.DOTALL)


def parse_json(message: str) -> Any:
    """The JSON a harness was told to end with: its whole final message, in a code fence or not. `ValueError` when it is not."""
    text = message.strip()
    fenced = _FENCE.match(text)
    return json.loads(fenced[1] if fenced else text)


def stamp() -> str:
    """Now, in UTC to the microsecond: the `at` of a record, which orders a unit's records."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def record(kind: str, unit: str, state: str, **more: Any) -> dict[str, Any]:
    """One lifecycle record, with the `id` the adapter keys on (a resend of this very record is stored once)."""
    if kind not in LIFECYCLE:
        raise ValueError(f"{kind!r} is not a lifecycle record: {LIFECYCLE}")
    return {"id": f"{kind}:{unit}:{uuid.uuid4().hex[:12]}", "kind": kind, "unit": unit, "state": state, "at": stamp(), **more}


def wait(unit: str, until: datetime) -> dict[str, Any]:
    """The end of a unit's usage limit, as a record the parent's `waiting` measure (a count per unit over the last `WAIT_WINDOW`)
    holds until then and no longer: its `at` is `until` less the window, so it is inside the window exactly while `until` has not
    passed. (A measure compares no instant with now; the window does.) A limit more than the window away counts from now."""
    until = until.astimezone(timezone.utc)
    start = min(until - WAIT_WINDOW, datetime.now(timezone.utc))
    return {"id": f"{WAIT}:{unit}:{uuid.uuid4().hex[:12]}", "kind": WAIT, "unit": unit, "until": until.isoformat(),
            "at": start.strftime("%Y-%m-%dT%H:%M:%S.%fZ")}

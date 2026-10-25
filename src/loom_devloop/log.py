"""The dev loop's reads and writes of the parent's log, through the parent's Agent API (DESIGN.md §12), never its store.

A handler reaches Loom's data only as ADR 0008 §1 says; this is the loop's own client for the three things it needs: the
newest lifecycle record of each unit (`records`), whether the GitHub tap shows a goal's PR open, and a record added to the
parent's push adapter. A child reaches its parent as the `Parent` the engine passes it (`loom.tools.children`); the parent's own
handlers reach the Loom they run in by `LOOM_URL` (the same variable the plugin reads), which the command that starts it names (`own`).
"""

from __future__ import annotations

import os
from typing import Any

import httpx

from loom.tools.children import Parent

from . import records
from .proc import DevloopError

__all__ = ["history", "newest", "own", "post", "pr_open", "states"]

_PAGE = 1000


def own() -> Parent:
    """The Agent API of the Loom this handler runs in, with the loop's own events adapter."""
    found = os.environ.get("LOOM_URL")
    if not found:
        raise DevloopError("LOOM_URL is not set: the loop records into the Loom it runs in, which the command that starts it names")
    return Parent(api=found.rstrip("/"), adapter=records.EVENTS)


async def history(parent: Parent, unit: str | None = None) -> list[dict[str, Any]]:
    """The lifecycle records of `unit` (of every unit when none is named), newest first: each is its fields."""
    if unit is not None:
        records.parse_unit(unit)  # it goes into the filter below
    return await _read(parent, f"type in {list(records.LIFECYCLE)}" + (f" && fields.unit == '{unit}'" if unit is not None else ""))


async def pr_open(parent: Parent, goal: int) -> bool:
    """Whether the GitHub tap's last read shows a PR of goal N's branch open: the head ref `held_prs` of the bundle reads, `goal/<N>-`. As old
    as the tap's poll, so the door still decides; what the log cannot say is an error, never `not open`."""
    return bool(await _read(parent, f"type == 'pull_request' && fields.state == 'open' && fields.head_ref.startsWith('goal/{goal}-')"))


async def _read(parent: Parent, where: str) -> list[dict[str, Any]]:
    """The `fields` of every observation `where` selects, newest first."""
    found: list[dict[str, Any]] = []
    cursor = None
    async with parent.open() as client:
        while True:
            params: dict[str, Any] = {"select": ["fields"], "filter": where, "limit": _PAGE, **({"cursor": cursor} if cursor else {})}
            try:
                response = await client.get("/observations", params=params, timeout=30.0)
            except httpx.HTTPError as exc:
                raise DevloopError(f"the log at {parent.api} did not answer: {type(exc).__name__}") from exc
            if response.status_code != 200:
                raise DevloopError(f"the log at {parent.api} refused the read: {response.status_code} {response.text[:200]}")
            try:
                page = response.json()
                found += [row["fields"] for row in page["rows"]]
                cursor = page["next_cursor"]
            except (ValueError, KeyError, TypeError) as exc:
                raise DevloopError(f"the log at {parent.api} answered something that is not a page of rows") from exc
            if cursor is None:
                return found


def newest(found: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Each unit's newest record among `found` (newest first, as `history` gives them), by unit, oldest unit first."""
    now: dict[str, dict[str, Any]] = {}
    for fields in found:
        now.setdefault(fields["unit"], fields)  # newest first: the first seen is the unit's now
    return dict(sorted(now.items(), key=lambda item: item[1]["at"]))


async def states(parent: Parent) -> dict[str, dict[str, Any]]:
    """Each unit's newest lifecycle record, by unit, oldest unit first: where every unit stands."""
    return newest(await history(parent))


async def post(parent: Parent, record: dict[str, Any]) -> None:
    """Add `record` to the parent's push adapter; raises unless the log stored it."""
    try:
        async with parent.open() as client:
            response = await client.post("/observations", json={"adapter": parent.adapter, "records": [record]}, timeout=30.0)
    except httpx.HTTPError as exc:
        raise DevloopError(f"the log at {parent.api} did not answer: {type(exc).__name__}") from exc
    if response.status_code != 200:
        raise DevloopError(f"the log at {parent.api} refused the record: {response.status_code} {response.text[:200]}")
    refused = [o["reason"] for o in response.json()["records"] if o["status"] != "stored"]
    if refused:
        raise DevloopError(f"the log at {parent.api} refused the record: {refused}")

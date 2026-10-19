"""The dev loop's reads and writes of the parent's log, through the parent's Agent API (DESIGN.md §12), never its store.

A handler reaches Loom's data only as ADR 0008 §1 says; this is the loop's own client for the two things it needs: the
newest lifecycle record of each unit (`records`), and a record added to the parent's push adapter. The parent's address is
`LOOM_URL` where the parent's own handlers run (the same variable the plugin reads) and `LOOM_PARENT_API` in a child, which
the runner sets (`loom.tools.children`).
"""

from __future__ import annotations

import os
from typing import Any

import httpx

from loom.tools.children import PARENT_API_ENV

from . import records
from .proc import DevloopError

__all__ = ["history", "newest", "own_api", "parent_api", "post", "states"]

_PAGE = 1000


def own_api() -> str:
    """The Agent API of the Loom this handler runs in, named by the command that started it."""
    found = os.environ.get("LOOM_URL")
    if not found:
        raise DevloopError("LOOM_URL is not set: the loop records into the Loom it runs in, which the command that starts it names")
    return found.rstrip("/")


def parent_api() -> str:
    found = os.environ.get(PARENT_API_ENV)
    if not found:
        raise DevloopError(f"{PARENT_API_ENV} is not set: this agent was spawned with no parent to read")
    return found.rstrip("/")


async def history(api: str, unit: str | None = None) -> list[dict[str, Any]]:
    """The lifecycle records of `unit` (of every unit when none is named), newest first: each is its fields."""
    if unit is not None:
        records.parse_unit(unit)  # it goes into the filter below
    where = f"type in {list(records.LIFECYCLE)}" + (f" && fields.unit == '{unit}'" if unit is not None else "")
    found: list[dict[str, Any]] = []
    cursor = None
    async with httpx.AsyncClient(trust_env=False, timeout=30.0) as client:
        while True:
            params: dict[str, Any] = {"select": ["fields"], "filter": where, "limit": _PAGE, **({"cursor": cursor} if cursor else {})}
            try:
                response = await client.get(f"{api}/observations", params=params)
            except httpx.HTTPError as exc:
                raise DevloopError(f"the log at {api} did not answer: {type(exc).__name__}") from exc
            if response.status_code != 200:
                raise DevloopError(f"the log at {api} refused the read: {response.status_code} {response.text[:200]}")
            page = response.json()
            found += [row["fields"] for row in page["rows"]]
            cursor = page["next_cursor"]
            if cursor is None:
                return found


def newest(found: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Each unit's newest record among `found` (newest first, as `history` gives them), by unit, oldest unit first."""
    now: dict[str, dict[str, Any]] = {}
    for fields in found:
        now.setdefault(fields["unit"], fields)  # newest first: the first seen is the unit's now
    return dict(sorted(now.items(), key=lambda item: item[1]["at"]))


async def states(api: str) -> dict[str, dict[str, Any]]:
    """Each unit's newest lifecycle record, by unit, oldest unit first: where every unit stands."""
    return newest(await history(api))


async def post(api: str, record: dict[str, Any], adapter: str = records.EVENTS) -> None:
    """Add `record` to the parent's push adapter; raises unless the log stored it."""
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=30.0) as client:
            response = await client.post(f"{api}/observations", json={"adapter": adapter, "records": [record]})
    except httpx.HTTPError as exc:
        raise DevloopError(f"the log at {api} did not answer: {type(exc).__name__}") from exc
    if response.status_code != 200:
        raise DevloopError(f"the log at {api} refused the record: {response.status_code} {response.text[:200]}")
    refused = [o["reason"] for o in response.json()["records"] if o["status"] != "stored"]
    if refused:
        raise DevloopError(f"the log at {api} refused the record: {refused}")

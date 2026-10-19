"""The capability handlers of a parent and its children (DESIGN.md §5).

A parent's bundle binds `handler: loom.tools.children:spawn_child` to ask for a child and
`handler: loom.tools.children:hand_to_child` to hand a task to one that is already live; a
child's binds `handler: loom.tools.children:report_to_parent` to hand results back. They live
here, with the packaged handlers, and import nothing of Loom's data: ADR 0008 §1 keeps a handler
off `loom.storage`, and `tests/test_handler_import_boundary.py` scans this file for it. The
engine's side (`core.children`) imports them, never the other way round.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

import httpx

from ..errors import LoomError

__all__ = [
    "PARENT_ADAPTER_ENV", "PARENT_API_ENV", "ChildError", "ChildrenUnwired", "ParentRefused",
    "ParentUnreachable", "hand_to_child", "report_to_parent", "spawn_child",
]

# What a child's own handlers read to report back to the parent that spawned it
# (`report_to_parent`): its parent's Agent API and the push adapter there.
PARENT_API_ENV = "LOOM_PARENT_API"
PARENT_ADAPTER_ENV = "LOOM_PARENT_ADAPTER"

_REPORT_ATTEMPTS = 3
_REPORT_PAUSE = 0.2


class ChildError(LoomError):
    """A spawn was refused or a child could not be reached; `str()` is the reason."""


class ChildrenUnwired(ChildError):
    """The wiring a parent with children needs (a supervisor, or the engine's registry) is missing."""


class ParentUnreachable(ChildError):
    """A child could not reach the parent's Agent API to report back."""


class ParentRefused(ChildError):
    """The parent's Agent API refused a report, or its gate refused a record of it."""


def spawn_child(
    child: str, task: list[Any] | None = None, tag: str | None = None, report_adapter: str | None = None
) -> dict[str, Any]:
    """The handler a parent's capability names (`handler: loom.tools.children:spawn_child`) to
    ask for a child. It runs only through a `SupervisedRegistry`, which binds the request to
    the parent's supervisor: the child's alias, task, tag and reply adapter are `Supervisor.request_spawn`'s."""
    raise ChildrenUnwired("spawn_child runs only through the engine's supervised registry (core.children)")


def hand_to_child(child: str, tag: str, task: list[Any]) -> dict[str, Any]:
    """The handler a parent's capability names (`handler: loom.tools.children:hand_to_child`) to hand
    `task` to the live `persistent` child `child` that holds `tag`, and start a cycle there. It runs
    only through a `SupervisedRegistry`, which binds the request to the parent's supervisor: a child
    that was spawned without a tag, or is no longer running, is refused there."""
    raise ChildrenUnwired("hand_to_child runs only through the engine's supervised registry (core.children)")


async def report_to_parent(records: list[Any]) -> dict[str, Any]:
    """The handler a child's capability names (`handler: loom.tools.children:report_to_parent`)
    to hand `records` to the parent that spawned it, as observations on the parent's push
    adapter (`POST /observations`). The parent's address comes from the environment the
    runner started the child with, so an agent spawned with no parent link has nothing to
    report to. A parent that does not answer is retried a few times and then
    raised as `ParentUnreachable`, which the executor records as a failed action: the child
    stays up and the next cycle may report again."""
    api, adapter = os.environ.get(PARENT_API_ENV), os.environ.get(PARENT_ADAPTER_ENV)
    if not api or not adapter:
        raise ParentUnreachable("this agent was spawned with no parent to report to")
    async with httpx.AsyncClient(trust_env=False, timeout=5.0) as client:
        for attempt in range(_REPORT_ATTEMPTS):
            try:
                response = await client.post(f"{api}/observations", json={"adapter": adapter, "records": records})
                break
            except httpx.TransportError as exc:
                last = exc
                await asyncio.sleep(_REPORT_PAUSE * (attempt + 1))
        else:
            raise ParentUnreachable(f"the parent at {api} did not answer {_REPORT_ATTEMPTS} times: {last}")
    if response.status_code != 200:
        raise ParentRefused(f"the parent refused the report: {response.status_code} {response.text[:300]}")
    outcomes = response.json()["records"]
    refused = [o["reason"] for o in outcomes if o["status"] != "stored"]
    if refused:
        raise ParentRefused(f"the parent's gate refused {len(refused)} record(s): {refused}")
    return {"stored": len(outcomes)}

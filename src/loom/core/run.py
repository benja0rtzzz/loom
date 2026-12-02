"""The driver: turns a bundle's cycles until its goal stands or it must stop (DESIGN.md §5).

`run_cycle` turns once, and what a cycle's actions did is only seen by the next. `drive` turns it again over a store in a folder of
its own, handing every `workspace: true` capability one given folder, and after each cycle hands the bundle the outcome of every
action it proposed as an observation through the bundle's own push adapter (`Commands.add_observations`), so the model reads what
its last call did. It stops, with its reason, when the objectives stand met or the agent is served (a bundle with no goal stops as `no_goal`, never served), when the bundle's limits trip,
when a cycle raises, when `stall` cycles in a row bring nothing new (a proposal of the same call with the same outcome is nothing
new, so a model looping without progress stops), or after `max_cycles`. The audit ledger is untouched: outcomes reach the model
through observations, the ledger stays the record. A model reasons only while an objective stands failed: `no_data` is not
failing, so a measure of such a bundle needs a default, and a cycle that leaves one without data stops the drive. A passing
objective counts as met even while a terminal one's streak (a span of the clock, not of cycles) is still running.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from ..contracts.action import ActionProposal, Principal, PrincipalKind
from ..contracts.adapter import TriggerMode
from ..contracts.bundle import Bundle
from ..errors import LoomError
from ..inference.transport import ChatTransport, build_transport
from ..secrets import FileSecretBackend, SecretResolutionError
from ..safety.executor import ExecutionResult, Executor
from ..storage import AuditWindowUsage, ObjectiveLifecycle, ObjectiveStatus, SqliteStorageBackend, StorageBackend
from ..util.time import now_utc
from .commands import Commands
from .loop import CycleResult, run_cycle

__all__ = ["ACTION", "DriveRefused", "Driven", "Spent", "Stop", "drive"]

#: The `kind` of a record that reports what became of one proposed action: a bundle's push adapter types it from `$.kind`.
ACTION = "action"
STALL = 3
MAX_CYCLES = 100
#: One outcome may take this share of the memory window's `token_budget`, so a few of them fit beside the task and the newest
#: line is never the one that empties the window (`memory.policies.context._within_budget` keeps lines until one overflows).
SHARE = 4
CHARS_PER_TOKEN = 4  # the memory policy's own estimate (`memory.policies.context._estimate_tokens`)
PARAM_CHARS = 80
KEEP = 32  # the least of a cut string that stays
MARK = 24  # more than the longest cut marker
#: The window `StorageBackend.audit_window_usage` aggregates when it must hold the whole ledger: a drive's spend is the difference of two.
_LEDGER = (datetime(1970, 1, 1, tzinfo=timezone.utc), datetime(9999, 1, 1, tzinfo=timezone.utc))


class DriveRefused(LoomError, ValueError):
    """The bundle or the call cannot be driven (the bundle names its own store path, the store is inside the workspace or cannot be
    made, the adapter is no push adapter of it, a count is out of range), or the bundle's adapter refused a record it was handed.
    `str()` is the reason."""


class Stop(str, Enum):
    met = "met"  # no active objective is failing and none lacks data: the model has nothing left to be asked
    served = "served"  # nothing is active: every objective is resolved
    no_goal = "no_goal"  # the bundle has no goal, so no cycle reasons and nothing is served: not reached, whatever the cycle says
    limits = "limits"  # the bundle's `limits` breaker tripped
    errored = "errored"  # a cycle raised (`Driven.error` is what)
    stalled = "stalled"  # `stall` cycles in a row brought nothing new, or an objective lacks data and nothing can change it
    cycles = "cycles"  # `max_cycles` cycles were turned


@dataclass(frozen=True)
class Spent:
    """What the model calls of one drive used, summed by the store's own audit aggregate (`StorageBackend.audit_window_usage`, never a
    scan of the ledger): the attempts of every verdict, retries included (ADR 0013 §5: one `inferred` row per attempt), and the input
    and output tokens they reported added together (the ledger keeps each call's split). `tokens` is None where no call reported a
    count, never an estimate."""

    calls: int
    tokens: int | None


@dataclass(frozen=True)
class Driven:
    """How a drive ended. `output` is the last emission's `output` (what the model concluded), None when it never emitted one."""

    stop: Stop
    reason: str
    cycles: int
    output: dict[str, Any] | None
    spent: Spent
    error: Exception | None = None

    @property
    def reached(self) -> bool:
        return self.stop in (Stop.met, Stop.served)


async def drive(
    bundle: Bundle,
    *,
    store: Path,
    workspace: Path,
    adapter: str,
    records: Sequence[Mapping[str, Any]] = (),
    transport: ChatTransport | None = None,
    actor: Principal | None = None,
    stall: int = STALL,
    max_cycles: int = MAX_CYCLES,
) -> Driven:
    """Hand `records` to the push adapter `adapter`, then turn `bundle`'s cycles over the store in the folder `store` (made if
    missing, and continued if it holds one: a second drive over it sees all the first left) until one of `Stop` ends it.
    `workspace` is given to every `workspace: true` capability and holds no store: one inside it is refused. The registry (which
    may start a tool server to check its tool), the executor and the transport are built once, for the whole drive, and every cycle
    reuses them. `transport` is the model's; omitted, the bundle's `inference` block builds it, and it is closed here however the
    drive ends. A bundle that names its own store path is refused: the store would not be in `store`."""
    if stall < 1 or max_cycles < 1:
        raise DriveRefused(f"stall and max_cycles count cycles: both are at least 1, got {stall} and {max_cycles}")
    if bundle.storage.options.get("path"):
        raise DriveRefused(f"bundle {bundle.name!r} names its own store path, so its store would not be in the folder given: {store}")
    push = sorted(a.name for a in bundle.adapters if a.trigger.mode is TriggerMode.push)
    if adapter not in push:
        raise DriveRefused(f"adapter {adapter!r} is not a `trigger: push` adapter of bundle {bundle.name!r} (its push adapters: {push})")
    root = workspace.resolve()
    if store.resolve().is_relative_to(root):  # `git add --all` would stage the ledger with the change
        raise DriveRefused(f"the store ({store}) is inside the workspace ({workspace}), so the ledger would land in the change it stages")
    try:
        model = transport if transport is not None else build_transport(bundle.inference, secrets=FileSecretBackend())
    except SecretResolutionError as exc:
        raise DriveRefused(f"the model key does not resolve: {exc}") from exc
    try:
        storage = _open(bundle, store)
        try:
            return await _drive(bundle, storage, model, root, adapter, records, actor, stall, max_cycles)
        finally:
            storage.close()
    finally:
        if transport is None:
            await model.aclose()


def _open(bundle: Bundle, store: Path) -> StorageBackend:
    """The store in the folder `store`, which is made if missing; a folder or file that cannot be made is a refusal, not an `OSError`."""
    try:
        store.mkdir(parents=True, exist_ok=True)
        return SqliteStorageBackend(bundle, base_dir=store)
    except (OSError, sqlite3.Error) as exc:
        raise DriveRefused(f"the store cannot be made in {store}: {exc}") from exc


async def _drive(
    bundle: Bundle, storage: StorageBackend, transport: ChatTransport, workspace: Path, adapter: str,
    records: Sequence[Mapping[str, Any]], actor: Principal | None, stall: int, max_cycles: int,
) -> Driven:
    from .__main__ import build_wiring  # lazy, as `core.child` does: the CLI module imports the adapters and the config loader

    wiring = build_wiring(bundle, storage)
    # ADR 0008 §1: a workspace capability's handler is given a folder by the Executor's resolver; the drive's is the one folder given
    executor = Executor(wiring.registry, storage, audit=bundle.audit, workspace_for=lambda _method: workspace)
    commands = Commands(
        bundle, storage, wiring.registry, executor, transport=transport, adapters=wiring.adapters, secrets=wiring.secrets,
    )
    actor = actor if actor is not None else Principal(id=f"drive-{uuid.uuid4().hex[:8]}", kind=PrincipalKind.service)
    before = storage.audit_window_usage(*_LEDGER)
    tokens = max(1, bundle.memory.token_budget // SHARE)
    await _hand(commands, adapter, records)

    seen: set[str] = set()
    idle = cycles = 0
    output: dict[str, Any] | None = None

    def ended(stop: Stop, reason: str, error: Exception | None = None) -> Driven:
        return Driven(stop, reason, cycles, output, _spent(storage, before), error)

    while cycles < max_cycles:
        try:
            result = await run_cycle(
                bundle, storage, wiring.registry, executor, actor=actor, transport=transport,
                adapters=wiring.adapters, secrets=wiring.secrets,
            )
        except Exception as exc:  # the cycle's own record carries it; the drive reports it, with the store kept for a resume
            return ended(Stop.errored, f"{type(exc).__name__}: {exc}", exc)
        cycles += 1
        if result.emission is not None:
            output = result.emission.output
        if result.served:
            # A goal-less bundle is trivially "nothing active": that means no goal, not a goal served.
            if bundle.goal is None:
                return ended(Stop.no_goal, "this bundle has no goal, so no cycle reasons and none is served")
            return ended(Stop.served, _served(result))
        if result.limits.tripped:
            return ended(Stop.limits, result.limits.reason or "the limits breaker tripped")
        if not result.reasoned:
            waiting = sorted(
                o.objective for o in result.status.objectives
                if o.lifecycle == ObjectiveLifecycle.active.value and result.objective_status[o.objective] is not ObjectiveStatus.passed
            )
            if not waiting:
                return ended(Stop.met, "every active objective passes")
            return ended(Stop.stalled, f"objective(s) {waiting} have no data, so the model is never asked: a measure needs a default")

        proposals = result.emission.proposals if result.emission is not None else []
        fresh = False
        for proposal, execution in zip(proposals, result.executions):
            signature = _signature(proposal, execution)
            fresh = fresh or signature not in seen
            seen.add(signature)
        await _hand(commands, adapter, [_fitted(_action(p, e), tokens, adapter) for p, e in zip(proposals, result.executions)])
        idle = 0 if fresh else idle + 1
        if idle >= stall:
            return ended(Stop.stalled, f"{idle} cycles in a row brought nothing new: {_idle(result)}")
    return ended(Stop.cycles, f"{max_cycles} cycles were turned and the goal does not yet stand")


def _served(result: CycleResult) -> str:
    expired = sorted(o.objective for o in result.status.objectives if o.lifecycle == ObjectiveLifecycle.expired.value)
    return "no objective is active" + (f"; expired unmet: {expired}" if expired else "")


def _idle(result: CycleResult) -> str:
    """What the last cycle that brought nothing new was."""
    if result.emission_errors:
        return "no reply of the model validated (" + "; ".join(result.emission_errors)[:300] + ")"
    if result.emission is None or not result.emission.proposals:
        return "the model proposed nothing"
    methods = sorted({p.method for p in result.emission.proposals})
    return f"the model proposed {', '.join(methods)} again, to the same outcome"


async def _hand(commands: Commands, adapter: str, records: Sequence[Mapping[str, Any]]) -> None:
    """Give `records` to `adapter`; one it refuses ends the drive loudly, since the model would then act blind."""
    if not records:
        return
    handed = await commands.add_observations(adapter, list(records))
    refused = [r.reason for r in handed.records if r.status == "refused"]
    if refused:
        raise DriveRefused(f"adapter {adapter!r} refused {len(refused)} of {len(records)} record(s) the drive handed it: {refused[0]}")


def _signature(proposal: ActionProposal, execution: ExecutionResult) -> str:
    """What a proposal and its outcome come to, as one digest: the same call with the same outcome is the same signature."""
    outcome = execution.outcome.value if execution.outcome is not None else None
    body = json.dumps([proposal.method, proposal.params, outcome, execution.result, execution.errors], sort_keys=True, default=str)
    return hashlib.sha256(body.encode()).hexdigest()


def _action(proposal: ActionProposal, execution: ExecutionResult) -> dict[str, Any]:
    """The record of one proposed action's outcome: its method, the outcome (the ledger's word for it), its params in brief, and
    the handler's result or what the pipeline or the handler said went wrong."""
    outcome = execution.outcome.value if execution.outcome is not None else execution.checkpoint_stage.value
    record: dict[str, Any] = {
        "kind": ACTION, "proposal": execution.proposal_id, "method": proposal.method, "outcome": outcome,
        "params": {name: _brief(value) for name, value in proposal.params.items()},
    }
    if execution.errors:
        record["error"] = "; ".join(execution.errors)
    elif execution.result is not None:
        record["result"] = execution.result
    return json.loads(json.dumps(record, default=str))


def _brief(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return text if len(text) <= PARAM_CHARS else text[:PARAM_CHARS] + _marker(len(text) - PARAM_CHARS)


def _marker(cut: int) -> str:
    return f"…[{cut} more chars]"


def _strings(node: Any, path: tuple = ()) -> list[tuple[tuple, str]]:
    """Every string in a JSON value, with the keys and indexes that lead to it."""
    if isinstance(node, str):
        return [(path, node)]
    pairs = node.items() if isinstance(node, dict) else enumerate(node) if isinstance(node, list) else ()
    return [leaf for key, value in pairs for leaf in _strings(value, (*path, key))]


def _fitted(record: dict[str, Any], tokens: int, adapter: str) -> dict[str, Any]:
    """`record` with its longest strings cut until the memory line it becomes costs at most `tokens`. Cut once each, longest first
    and no more than the excess needs; when strings alone cannot make it fit, only what identifies the action stays."""
    limit = tokens * CHARS_PER_TOKEN - len(f"- [{now_utc()}] {record['kind']} ({adapter}): ")
    cut: set[tuple] = set()
    while (excess := len(repr(record)) - limit) > 0:
        candidates = [(path, text) for path, text in _strings(record) if path not in cut and len(text) > KEEP + MARK]
        if not candidates:
            return {**{k: record[k] for k in ("kind", "proposal", "method", "outcome")}, "note": "the rest was too large to keep"}
        path, text = max(candidates, key=lambda leaf: len(leaf[1]))
        keep = max(KEEP, len(text) - excess - MARK)
        holder = record
        for step in path[:-1]:
            holder = holder[step]
        holder[path[-1]] = text[:keep] + _marker(len(text) - keep)
        cut.add(path)
    return record


def _spent(storage: StorageBackend, before: AuditWindowUsage) -> Spent:
    """What the model calls since `before` (the ledger's totals when the drive began) used."""
    after = storage.audit_window_usage(*_LEDGER)
    return Spent(after.calls - before.calls, (after.tokens - before.tokens) or None)  # no token counted is no count reported

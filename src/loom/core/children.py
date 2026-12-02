"""A parent's children: spawning, reaping and talking to them (DESIGN.md §5, §10; ADR 0007 §2).

The `Supervisor` is the engine's one door to a child, whoever asks (a capability's handler, a
host): it spawns only what `agents:` declares, within `max_children` live children and the depth
the lineage leaves (`min(parent_remaining - 1, own max_depth)`), from a registry composed once
at that spawn (`core.compose`), as an agent of its own over its own store (`core.runner`).
Parent and child then speak only through each other's Agent API, in JSON: tasks go down as
observations and cycles, results come back as observations on the parent's push adapter.

Lineage is a table in the parent's store. An open row says the parent has not reaped that child,
never that it lives: liveness is asked of the runner every time, so a restarted parent finds and
reaps its orphans (or starts again the detached children that ended with its process) and a child
that died stops counting toward `max_children`. Reaping happens at cycle boundaries and spawn
attempts, never on a timer: `ttl` and `on_parent_exit` apply there. A reap stops the child and what
it spawned, archives their audit records and closes its row; an `ephemeral` child's store goes after.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import json
import logging
import re
import shutil
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any

import httpx

from ..contracts.adapter import TriggerMode
from ..contracts.action import PrincipalKind
from ..contracts.bundle import Bundle, ChildPersistence, ChildRef, OnParentExit
from ..contracts.duration import parse_duration
from ..inference.params import declares_param
from ..safety.registry import Registry
from ..secrets import DEFAULT_SECRETS_DIR, FileSecretBackend
from ..storage.archive import archive_audit
from ..storage.backend import StorageBackend
from ..storage.records import ChildExit, LineageRecord
from ..storage.sqlite_backend import read_lineage
from ..storage.workspace import children_dir
from ..tools.children import (
    ChildError, ChildrenUnwired, Parent, ParentRefused, ParentUnreachable, hand_to_child, spawn_child,
)
from ..util.time import now_utc
from .compose import compose_child, dry_spawn, place_store
from .runner import ForeignChild, InProcessRunner, Launch, ParentLink, Runner

__all__ = [
    "Boundary", "ChildBusy", "ChildCapReached", "ChildError", "ChildNotDeclared", "ChildNotLive", "ChildRefused",
    "ChildTagBusy", "ChildUnreachable", "ChildrenUnwired", "DepthExceeded", "ParentRefused",
    "ParentUnreachable", "ParentedRegistry", "Spawned", "Supervision", "Supervisor", "SupervisedRegistry",
]

_log = logging.getLogger(__name__)

# Beside the children's folders, named so that no alias (a bare identifier) can be it.
_ARCHIVE_DIR = ".archive"
#: The caller id a child accepts from its parent, in the child's own store. The caller id a parent accepts from a child
#: is `reply_caller(instance)`, in the parent's store. A child acts as `agent` (ADR 0003 §3).
PARENT_CALLER = "parent"
_TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")


def reply_caller(instance: str) -> str:
    """The caller id a parent accepts from its child `instance` (`child-<instance>`, kind `agent`)."""
    return f"child-{instance}"


def child_secrets(folder: Path) -> FileSecretBackend:
    """The secret store of the child whose folder is `folder`: the one its own app checks its callers in."""
    return FileSecretBackend(folder / DEFAULT_SECRETS_DIR)


def _tokens():
    """`api/tokens.py`, imported where a token is issued, revoked or checked: that module needs the server libraries,
    which an iOS host lacks (ADR 0012 §1), so a module that only names children never imports it."""
    from ..api import tokens

    return tokens


def children_namespace(parent_name: str) -> str:
    """Where the agent `parent_name` keeps the token it sends each child, beside its callers' records and not in them:
    `TokenCheck.callers` lists the latter, so a token kept there would be taken for a caller."""
    return f"{_tokens().namespace_for(parent_name)}-children"


def held_child_token(secrets: FileSecretBackend, parent_name: str, instance: str) -> str:
    """The token the agent `parent_name`, whose own store is `secrets`, sends its child `instance`: what it keeps for
    that child. Read on every request, so a restarted parent signs in to the children it finds."""
    kept = _tokens().held(secrets, children_namespace(parent_name), instance)
    if kept is None:
        raise ChildNotLive(f"no token is kept for child {instance!r}: {parent_name!r} did not spawn it")
    return json.loads(kept)["token"]


class ChildNotDeclared(ChildError):
    """The alias is not one of the parent's `agents.children`: a parent spawns only what it declares."""


class ChildCapReached(ChildError):
    """`agents.max_children` children are already live."""


class ChildNotLive(ChildError):
    """No open lineage row has that instance: it was never spawned here, or it was reaped."""


class ChildTagBusy(ChildError):
    """A live `persistent` child already holds that tag, and so its store."""


class ChildBusy(ChildError):
    """The child is running another cycle: a task handed to it started none, so it is not being worked on yet."""


class DepthExceeded(ChildError):
    """No generation is left below this agent (`agents.max_depth` min-composed down the lineage)."""


class ChildUnreachable(ChildError):
    """The child's Agent API did not answer."""


class ChildRefused(ChildError):
    """The child's Agent API answered with an error status."""


class Boundary(str, Enum):
    """A cycle boundary, where reaping happens (DESIGN.md §5: no background timer)."""

    start = "start"
    end = "end"


@dataclass(frozen=True)
class Supervision:
    """Where an agent stands as a supervisor. `base_dir` is the folder of its own bundle file,
    where its children's refs resolve. `handed_depth` is the generations its parent allows it
    below itself (`None` for a root). `self_api` is the address its own Agent API is served
    at, which its children reply to. `runner` defaults to the children running inside this process.
    `data_dir` places the children's stores (the parent's own store folder when `None`).
    `cycle_wait` bounds how long a spawn waits for the child's first cycle."""

    base_dir: Path
    handed_depth: int | None = None
    self_api: str | None = None
    runner: Runner | None = None
    data_dir: Path | None = None
    cycle_wait: float = 10.0
    #: The secret store this agent's own Agent API checks callers in (`api/tokens.py`): where it keeps the token each
    #: child reports with. Defaults to a store under `base_dir`, which is only right where the API uses that same store.
    secrets: FileSecretBackend | None = None


@dataclass(frozen=True)
class Spawned:
    """A child just spawned: its identity, its Agent API, its working folder and the
    `trigger: push` adapters it takes tasks on."""

    alias: str
    instance: str
    api: str
    handle: str
    store: Path
    push: tuple[str, ...]


class ParentedRegistry(Registry):
    """A child's `Registry`: a handler that takes a `parent` keyword is passed the `Parent` this child
    reports to, as one that declares `workspace: true` is passed its folder (ADR 0008 §1: Loom-owned things
    reach a handler as keywords Loom passes). It is the child's own, so two children in one process each
    report to their own parent. A proposal never names it (`capability_params_errors`), and were one to reach
    the call, Loom's value would still replace it; a handler that declares `parent` among the model's params
    gets the model's."""

    def __init__(self, bundle: Bundle, parent: Parent | None) -> None:
        super().__init__(bundle)
        self._parent = parent

    def handler(self, method: str) -> Callable[..., Any] | None:
        resolved = super().handler(method)
        if resolved is None or not _takes_parent(resolved, self.capability(method)):
            return resolved
        return _with_parent(resolved, self._parent)


def _with_parent(handler: Callable[..., Any], parent: Parent | None) -> Callable[..., Any]:
    """`handler` called with `parent=`, set last: `functools.partial` would let a call's own `parent` replace it."""
    if inspect.iscoroutinefunction(handler):
        @functools.wraps(handler)
        async def bound(*args: Any, **kwargs: Any) -> Any:
            return await handler(*args, **{**kwargs, "parent": parent})
    else:
        @functools.wraps(handler)
        def bound(*args: Any, **kwargs: Any) -> Any:
            return handler(*args, **{**kwargs, "parent": parent})
    return bound


def _takes_parent(handler: Callable[..., Any], capability: Any) -> bool:
    try:
        named = inspect.signature(handler).parameters.get("parent")
    except (TypeError, ValueError):
        return False
    return (
        named is not None
        and named.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        and not (capability is not None and declares_param(capability.params_schema, "parent"))
    )


class SupervisedRegistry(ParentedRegistry):
    """A `Registry` whose `spawn_child` and `hand_to_child` capabilities are bound to the parent's
    supervisor, so a request to spawn or to hand a task passes validate, approve and execute like
    any action and then meets the same restrictions as any other asker."""

    def __init__(self, bundle: Bundle, supervisor: Supervisor, parent: Parent | None = None) -> None:
        super().__init__(bundle, parent)
        self._supervisor = supervisor

    def handler(self, method: str) -> Callable[..., Any] | None:
        resolved = super().handler(method)
        if resolved is spawn_child:
            return self._supervisor.request_spawn
        return self._supervisor.request_hand if resolved is hand_to_child else resolved


class Supervisor:
    """One agent's children (see the module docstring). Built once with the agent's wiring;
    keeps no state but its store handle, its runner and the numbers it was built from."""

    def __init__(
        self,
        bundle: Bundle,
        store: StorageBackend,
        supervision: Supervision,
        *,
        clock: Callable[[], datetime] = now_utc,
    ) -> None:
        self._bundle = bundle
        self._store = store
        # Children run inside this Loom unless a runner is named. A child mostly supervises one Claude Code
        # session, which is already its own program, so a Loom copy per child bought isolation for a thin
        # supervisor at the cost of loading Loom every time. The costs of this default: a bug in a child's code can
        # affect the parent; children stop with the parent and are started again from its lineage records; and
        # running them on other machines needs `ProcessRunner` (pass it in `Supervision`).
        self._runner = supervision.runner if supervision.runner is not None else InProcessRunner()
        self._base_dir = supervision.base_dir
        self._self_api = supervision.self_api
        self._cycle_wait = supervision.cycle_wait
        self._children_dir = children_dir(bundle, supervision.data_dir)
        self._secrets = supervision.secrets if supervision.secrets is not None else FileSecretBackend(
            supervision.base_dir / DEFAULT_SECRETS_DIR
        )
        self._clock = clock
        handed = supervision.handed_depth
        # ADR 0007 §2: depth min-composes down the lineage, so a child never out-permissions its parent.
        self.remaining = bundle.agents.max_depth if handed is None else min(handed, bundle.agents.max_depth)
        self._lock = asyncio.Lock()
        dry_spawn(bundle, self._base_dir, self.remaining)

    # --- spawning ------------------------------------------------------------------------

    async def spawn(
        self, alias: str, *, tag: str | None = None, report_adapter: str | None = None
    ) -> Spawned:
        """Spawn the declared child `alias`. Raises `ChildNotDeclared`, `DepthExceeded`,
        `ChildCapReached`, `ChildBundleInvalid` (the child no longer composes) or `RunnerError`."""
        async with self._lock:
            ref = self._bundle.agents.children.get(alias)
            if ref is None:
                raise ChildNotDeclared(
                    f"no child {alias!r}: this agent declares {sorted(self._bundle.agents.children)}"
                )
            if self.remaining < 1:
                raise DepthExceeded(f"{self._bundle.name!r} may spawn no generation below itself")
            await self._reconcile(self._clock())
            live = self._store.query_lineage(open_only=True)  # the reconcile closed every row whose child is gone
            if len(live) >= self._bundle.agents.max_children:
                raise ChildCapReached(
                    f"{len(live)} of {self._bundle.agents.max_children} children are live: reap one first"
                )
            if tag is not None and (ref.persistence is not ChildPersistence.persistent or not _TAG.fullmatch(tag)):
                raise ValueError(
                    f"tag {tag!r} is a plain name that only a `persistent` child takes (child {alias!r} is "
                    f"{ref.persistence.value})"
                )
            composed = compose_child(alias, ref, self._base_dir)
            instance = uuid.uuid4().hex[:12]
            folder = self._children_dir / alias / (tag if tag is not None else instance)
            if tag is not None and any(r.store == str(folder) for r in live):
                raise ChildTagBusy(f"the persistent child {alias!r} tagged {tag!r} is already live")
            placed = place_store(composed, folder / f"{composed.bundle.name}.sqlite3")
            link = self._reply_link(report_adapter, instance)  # (issues the token the child reports with, when it reports)
            try:
                self._issue_parent_token(instance, placed.name, folder)
                launch = Launch(
                    alias=alias, instance=instance, bundle=placed.model_dump(mode="json"),
                    source_dir=str(composed.path.parent), depth_remaining=self.remaining - 1, parent=link,
                )
                # The row first, naming the child by what the runner knows before it exists: a parent
                # killed from here on leaves a row that finds the child, never a child with no row.
                self._store.record_spawn(
                    LineageRecord(
                        alias=alias, instance=instance, bundle=ref.bundle, revision=composed.own.revision,
                        composed_revision=placed.revision, handle=self._runner.locate(folder), api=None,
                        store=str(folder), depth_remaining=self.remaining - 1, spawned_at=self._clock(),
                    )
                )
            except BaseException:
                self._release(instance, folder)
                raise
            try:
                started = await self._runner.start(launch, workdir=folder)
            except BaseException:
                self._close_unstarted(instance, folder)
                raise
            try:
                self._store.update_lineage_endpoint(instance, handle=started.handle, api=started.api)
            except BaseException:
                await self._runner.stop(started.handle)
                self._close_unstarted(instance, folder)
                raise
            return Spawned(
                alias=alias, instance=instance, api=started.api, handle=started.handle, store=folder,
                push=tuple(a.name for a in placed.adapters if a.trigger.mode is TriggerMode.push),
            )

    def _close_unstarted(self, instance: str, folder: Path) -> None:
        """Close the row of a child that did not come up (or whose endpoint could not be recorded):
        it is gone, its tokens are revoked, and a failure here must not hide the one being raised."""
        try:
            self._store.close_lineage(instance, reaped_at=self._clock(), exit_state=ChildExit.exited)
        except Exception:
            _log.exception("child %s did not start and its lineage row could not be closed", instance)
        try:
            self._release(instance, folder)
        except Exception:
            _log.exception("child %s did not start and its tokens could not be revoked", instance)

    def _reply_link(self, adapter: str | None, instance: str) -> ParentLink | None:
        """Where child `instance` reports: this agent's API and push adapter, and the token it reports with, issued
        here in this agent's own store. A token issued again replaces the one a restarted child held."""
        push = [a.name for a in self._bundle.adapters if a.trigger.mode is TriggerMode.push]
        if self._self_api is None or (adapter is None and not push):
            return None
        if adapter is None and len(push) > 1:
            raise ValueError(f"this agent has several push adapters {push}: name the one a child reports to")
        chosen = adapter if adapter is not None else push[0]
        if chosen not in push:
            raise ValueError(f"{chosen!r} is not a push adapter of this agent (it has {push})")
        token = _tokens().issue(
            self._secrets, self._parent_namespace(), reply_caller(instance), kind=PrincipalKind.agent, replace=True,
        )
        return ParentLink(api=self._self_api, adapter=chosen, token=token)

    # --- the tokens between a parent and its children (api/tokens.py) ----------------------

    def _parent_namespace(self) -> str:
        """The namespace of this agent's own callers; its children's `reply_caller` ids are among them."""
        return _tokens().namespace_for(self._bundle.name)

    def _issue_parent_token(self, instance: str, child_name: str, folder: Path) -> None:
        """Issue the token this agent sends child `instance` (caller `parent`, kind `agent`) into the child's own store,
        and keep its text here, with the child's namespace, so a restarted parent can still reach the child."""
        tokens = _tokens()
        child_ns = tokens.namespace_for(child_name)
        token = tokens.issue(child_secrets(folder), child_ns, PARENT_CALLER, kind=PrincipalKind.agent, replace=True)
        tokens.hold(self._secrets, children_namespace(self._bundle.name), instance, json.dumps({"namespace": child_ns, "token": token}))

    def _child_token(self, instance: str) -> str:
        """The token this agent sends child `instance`, read from its own store on every request."""
        return held_child_token(self._secrets, self._bundle.name, instance)

    def _release(self, instance: str, folder: Path | None) -> None:
        """Revoke what child `instance` signs in with: the token this agent accepts from it, the token it accepts from this
        agent (in the child's own store, under the namespace kept with the copy), and that copy."""
        tokens = _tokens()
        tokens.revoke(self._secrets, self._parent_namespace(), reply_caller(instance))
        kept = tokens.held(self._secrets, children_namespace(self._bundle.name), instance)
        if kept is None:
            return
        if folder is not None:
            tokens.revoke(child_secrets(folder), json.loads(kept)["namespace"], PARENT_CALLER)
        tokens.unhold(self._secrets, children_namespace(self._bundle.name), instance)

    async def request_spawn(
        self,
        child: str,
        task: list[Any] | None = None,
        tag: str | None = None,
        report_adapter: str | None = None,
    ) -> dict[str, Any]:
        """The capability's spawn: the child, then (when `task` is given) its task as observations
        on the child's one push adapter and the start of its first cycle, waiting at most the
        supervision's `cycle_wait` for that cycle. The result is JSON, for the audit row."""
        spawned = await self.spawn(child, tag=tag, report_adapter=report_adapter)
        result: dict[str, Any] = {"alias": child, "instance": spawned.instance, "api": spawned.api}
        if task is None:
            return result
        try:
            if len(spawned.push) != 1:
                raise ChildRefused(
                    f"child {child!r} has {len(spawned.push)} push adapters {list(spawned.push)}: "
                    "a task needs exactly one to take it"
                )
            handed = await self.hand_task(spawned.instance, spawned.push[0], task)
            refused = [r["reason"] for r in handed["records"] if r["status"] != "stored"]
            if refused:  # the parent must not believe a worker has work it never got
                raise ChildRefused(f"child {child!r} refused {len(refused)} of {len(handed['records'])} task record(s): {refused}")
            result["task"] = {"stored": len(handed["records"])}
            result["cycle"] = await self.start_cycle(spawned.instance, f"spawn-{spawned.instance}", wait=self._cycle_wait)
        except ChildError as exc:
            # The child exists and is in the lineage: say so, or the failure hides which one to reap.
            raise type(exc)(f"{exc} (child {spawned.instance} was spawned and is still open)") from exc
        return result

    async def request_hand(self, child: str, tag: str, task: list[Any]) -> dict[str, Any]:
        """The capability's hand: `task` as observations on the one push adapter of the live child
        `child` that holds `tag`, then the start of a cycle there (waiting at most the supervision's
        `cycle_wait`, as a spawn does). The child must be tagged (a tag is what names one across
        parent cycles) and running, or `ChildNotLive` says so. The result is JSON, for the audit row."""
        async with self._lock:
            row = await self._live_tagged(child, tag)
        push = [a.name for a in compose_child(child, self._bundle.agents.children[child], self._base_dir).bundle.adapters
                if a.trigger.mode is TriggerMode.push]
        if len(push) != 1:
            raise ChildRefused(f"child {child!r} has {len(push)} push adapters {push}: a task needs exactly one to take it")
        handed = await self.hand_task(row.instance, push[0], task)
        refused = [r["reason"] for r in handed["records"] if r["status"] != "stored"]
        if refused:  # the parent must not believe a worker has work it never got
            raise ChildRefused(f"child {child!r} refused {len(refused)} of {len(handed['records'])} task record(s): {refused}")
        cycle, started = await self._start_cycle(row.instance, f"hand-{uuid.uuid4().hex}", wait=self._cycle_wait)  # a new key: a resend would start nothing
        if not started:  # the parent must not believe a worker is on a task that no cycle there has begun
            raise ChildBusy(f"child {row.instance} ({child!r} tagged {tag!r}) is busy with another cycle: the task is stored there but "
                            "no cycle started; hand it again once the child is idle")
        return {"alias": child, "instance": row.instance, "task": {"stored": len(handed["records"])}, "cycle": cycle}

    async def _live_tagged(self, alias: str, tag: str) -> LineageRecord:
        """The open lineage row of the running child `alias` held under `tag`. A child spawned without a
        tag lives in a folder named by its instance, so it has no tag: asking for it by that name is refused too."""
        if alias not in self._bundle.agents.children:
            raise ChildNotDeclared(f"no child {alias!r}: this agent declares {sorted(self._bundle.agents.children)}")
        folder = str(self._children_dir / alias / tag)
        row = next((r for r in self._store.query_lineage(open_only=True) if r.alias == alias and r.store == folder), None)
        if not _TAG.fullmatch(tag) or row is None or row.instance == tag:  # an instance's own name is no tag
            raise ChildNotLive(f"no live child {alias!r} is tagged {tag!r}: only a spawn that named the tag can be handed a task")
        if not await self._runner.alive(row.handle):
            raise ChildNotLive(f"the child {alias!r} tagged {tag!r} is no longer running")
        return row

    # --- talking to a child (its Agent API, in JSON) --------------------------------------

    async def hand_task(self, instance: str, adapter: str, records: list[Any]) -> dict[str, Any]:
        """Hand `records` to the child's `trigger: push` adapter `adapter`: `POST /observations`."""
        row = self._open_row(instance)
        return await self._call(row, "POST", "/observations", {"adapter": adapter, "records": records})

    async def start_cycle(self, instance: str, key: str, *, wait: float) -> dict[str, Any]:
        """Start one cycle in the child (`POST /cycles` under `key`) and wait at most `wait`
        seconds for it. `finished: False` means it still runs there: send the same key again to
        read its result once it has ended (a resend never starts a second cycle)."""
        return (await self._start_cycle(instance, key, wait=wait))[0]

    async def _start_cycle(self, instance: str, key: str, *, wait: float) -> tuple[dict[str, Any], bool]:
        """`start_cycle`'s answer, and whether a cycle was started (a 409 started none)."""
        row = self._open_row(instance)
        try:
            async with self._runner.client(row.handle, row.api or "", self._child_token(row.instance)) as client:
                response = await client.post(
                    "/cycles", json={"key": key}, timeout=httpx.Timeout(max(wait, 0.05), connect=5.0)
                )
        except httpx.ReadTimeout:
            return {"key": key, "finished": False}, True
        except httpx.TransportError as exc:
            raise ChildUnreachable(f"child {row.instance} did not answer POST /cycles: {exc}") from exc
        if response.status_code == 409:  # another cycle holds the child's store: this one has not started
            return {"key": key, "finished": False}, False
        if response.status_code != 200:
            raise ChildRefused(f"child {row.instance} refused POST /cycles: {response.status_code} {response.text[:300]}")
        return {"key": key, "finished": True, **response.json()}, True

    async def _call(self, row: LineageRecord, method: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            async with self._runner.client(row.handle, row.api or "", self._child_token(row.instance)) as client:
                response = await client.request(method, path, json=body, timeout=30.0)
        except httpx.TransportError as exc:
            raise ChildUnreachable(f"child {row.instance} did not answer {method} {path}: {exc}") from exc
        if response.status_code != 200:
            raise ChildRefused(f"child {row.instance} refused {method} {path}: {response.status_code} {response.text[:300]}")
        return response.json()

    def _open_row(self, instance: str) -> LineageRecord:
        row = self._store.get_lineage(instance)
        if row is None or row.reaped_at is not None:
            raise ChildNotLive(f"no child {instance!r} is open in this agent's lineage")
        return row

    # --- liveness and reaping ---------------------------------------------------------------

    async def _reconcile(self, now: datetime) -> None:
        """At a spawn attempt: close the rows of children the runner says are gone (their liveness is
        its to say, never the table's) and reap the ones whose `ttl` ran out."""
        await self._sweep(now, parent_exit=None)

    async def reap_boundary(self, boundary: Boundary, now: datetime) -> list[str]:
        """At a cycle boundary, the instances reaped: a child that ended on its own is closed,
        one past its `ttl` is stopped, and a child whose policy is `on_parent_exit: reap` goes
        when its parent's cycle ends, or, found at the next cycle's start, was left by a cycle
        that ended without reaping it (a crash)."""
        async with self._lock:
            return await self._sweep(now, parent_exit=ChildExit.parent_exit if boundary is Boundary.end else ChildExit.orphaned)

    async def reap(self, instance: str) -> None:
        """Reap one child now, on request."""
        async with self._lock:
            await self._reap(self._open_row(instance), ChildExit.stopped, self._clock())

    async def _sweep(self, now: datetime, *, parent_exit: ChildExit | None) -> list[str]:
        reaped: list[str] = []
        for row in self._store.query_lineage(open_only=True):
            ref = self._bundle.agents.children.get(row.alias)
            if not await self._runner.alive(row.handle):
                if await self._restart(row, ref, now):
                    continue
                why = ChildExit.exited
            elif ref is not None and ref.ttl is not None and row.spawned_at + parse_duration(ref.ttl) <= now:
                why = ChildExit.ttl
            elif parent_exit is not None and (ref is None or ref.on_parent_exit is OnParentExit.reap):
                why = parent_exit  # a child the bundle no longer declares is not kept either
            else:
                continue
            try:
                await self._reap(row, why, now)
            except ForeignChild as exc:
                # Two processes on one store: the child the other one runs is its to stop, so it stays open here and the
                # cycle goes on. The process that runs it reaps it at its own boundary.
                _log.warning("child %s (%s) runs elsewhere and is left to the process that runs it: %s", row.instance, row.alias, exc)
                continue
            reaped.append(row.instance)
        return reaped

    async def _restart(self, row: LineageRecord, ref: ChildRef | None, now: datetime) -> bool:
        """Start the child `row` names again, under the same instance and in the same folder, when it ended
        with the process that ran it (`Runner.survives_parent`) and its declaration still keeps it: detached and
        within its `ttl`. Its state is its own store, which the folder still holds, so a `persistent` child
        resumes under its tag. False when it is not to be restarted or cannot be, and the caller closes its row."""
        if self._runner.survives_parent or ref is None or ref.on_parent_exit is not OnParentExit.detach or row.store is None:
            return False
        if ref.ttl is not None and row.spawned_at + parse_duration(ref.ttl) <= now:
            return False
        started = None
        try:
            composed = compose_child(row.alias, ref, self._base_dir)
            folder = Path(row.store)
            placed = place_store(composed, folder / f"{composed.bundle.name}.sqlite3")
            launch = Launch(
                alias=row.alias, instance=row.instance, bundle=placed.model_dump(mode="json"),
                source_dir=str(composed.path.parent), depth_remaining=row.depth_remaining,
                parent=self._reply_link(None, row.instance),
            )
            started = await self._runner.start(launch, workdir=folder)
            self._store.update_lineage_endpoint(row.instance, handle=started.handle, api=started.api)
        except Exception:
            _log.exception("child %s (%s) ended with its parent's process and could not be started again", row.instance, row.alias)
            if started is not None:
                try:
                    await self._runner.stop(started.handle)
                except Exception:
                    _log.exception("child %s was started again and could not be stopped after its row was not updated", row.instance)
            return False
        return True

    async def _reap(self, row: LineageRecord, exit_state: ChildExit, now: datetime) -> None:
        await self._runner.stop(row.handle)
        await self._reap_descendants(row)
        self._release(row.instance, Path(row.store) if row.store is not None else None)
        archive = self._archive(row)
        self._store.close_lineage(row.instance, reaped_at=now, exit_state=exit_state, archive=archive)

    async def _reap_descendants(self, row: LineageRecord) -> None:
        """Stop whatever the stopped child `row` left running in its own lineage, and keep each
        one's audit record, before its working state can be dropped. A child is stopped before
        its own children are read (one that lives could spawn another meanwhile). `detach` is a
        child's answer to its parent's cycle ending; its parent being reaped takes the whole
        subtree, because the only row that could find a detached grandchild sits in the store
        this reap is about to drop: no child may run without a row some living ancestor can reap."""
        for below in self._open_rows_below(row):
            await self._runner.stop(below.handle)
            await self._reap_descendants(below)
            self._keep_record(below)

    def _open_rows_below(self, row: LineageRecord) -> list[LineageRecord]:
        """The open lineage rows in the store of `row`'s (stopped) child. That store is another
        process's file: an unreadable one is logged, not fatal, and a row that points outside
        the child's own folder is not acted on (Loom stops only what it started)."""
        store_file = _store_file(Path(row.store)) if row.store is not None else None
        if store_file is None:
            return []
        try:
            below = read_lineage(store_file)
        except sqlite3.Error:
            _log.exception("child %s: its own lineage could not be read; what it spawned is not reaped with it", row.instance)
            return []
        inside = Path(row.store).resolve()
        for lost in [b for b in below if b.store is None or not Path(b.store).resolve().is_relative_to(inside)]:
            _log.warning("child %s lists a child %s outside its own folder: left alone", row.instance, lost.instance)
        return [b for b in below if b.store is not None and Path(b.store).resolve().is_relative_to(inside)]

    def _keep_record(self, row: LineageRecord) -> list[Path]:
        """Copy the stopped child's audit record into the archive folder (ADR 0013 §9: archived,
        never deleted). A store that will not archive is logged and left where it is."""
        store_file = _store_file(Path(row.store)) if row.store is not None else None
        if store_file is None:
            return []
        try:
            return archive_audit(store_file, self._children_dir / _ARCHIVE_DIR, f"{row.alias}.{row.instance}")
        except (sqlite3.Error, OSError):
            _log.exception("child %s: its audit record could not be archived; its store is left in %s", row.instance, store_file.parent)
            return []

    def _archive(self, row: LineageRecord) -> str | None:
        """Keep the stopped child's audit record, then (for an `ephemeral` child only) drop its
        working state, never before the record is written, and never outside Loom's own children folder."""
        written = self._keep_record(row)
        ref = self._bundle.agents.children.get(row.alias)
        # Unknown alias: its persistence is unknown too, so its state is kept.
        ephemeral = ref is not None and ref.persistence is ChildPersistence.ephemeral
        if ephemeral and written and row.store is not None:
            folder, root = Path(row.store).resolve(), self._children_dir.resolve()
            if folder != root and folder.is_relative_to(root):
                shutil.rmtree(folder, ignore_errors=True)
        return str(written[0]) if written else None


def _store_file(folder: Path) -> Path | None:
    """The one store file a child keeps in its folder, if it has made it yet."""
    return next(iter(sorted(folder.glob("*.sqlite3"))), None)

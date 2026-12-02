"""The native harness: a bundle's own model and capabilities as an agent that edits files in a workspace.

Claude Code and Codex are CLIs that run under their own sandbox; this harness is Loom itself. `loom.core.run.drive` turns the
bundle's cycles, every read, edit, search and command is one of the bundle's capabilities through validate, approve, execute, and the
workspace goes to each that declares `workspace: true`. No provider is named here: the model is the bundle's `inference` block.
The task is the first observation, a record of `kind` `task` on the bundle's push adapter. The session is the drive's store, a folder
under `store` named for it, so a resumed session continues the store. The change is read from git after the drive, never from the
model's words, and nothing here commits or pushes. A usage limit of the provider (an HTTP 429 or its limit reply) fails the drive
with its session kept; so does any stop short of the goal, with the driver's reason.
"""

from __future__ import annotations

import json
import re
import shutil
import uuid
from pathlib import Path

from ..contracts.action import Principal
from ..contracts.adapter import TriggerMode
from ..contracts.bundle import Bundle
from ..core.run import MAX_CYCLES, STALL, Driven, Stop, drive
from ..errors import LoomError
from ..inference.transport import ChatTransport, build_transport
from ..inference.types import TokenUsage, TransportError
from ..secrets import FileSecretBackend, SecretResolutionError
from ..tools.git import GitError, require_worktree, staged_change
from ..util.time import now_utc
from .types import Harness, HarnessResult, HarnessRun, HarnessRunFailed, HarnessUnavailable, HarnessUsage

__all__ = ["TASK", "NativeHarness"]

#: The `kind` of the record that carries a task: the bundle's push adapter types it from `$.kind`.
TASK = "task"
_SESSION = re.compile(r"native-[0-9a-f]{32}")
#: A provider's limit reply. `HttpChatTransport` words any HTTP error as "returned <status>: <body>", so a 429 is one whatever its body
#: says; the CLI transports pass on what their CLI printed, so a limit there is read only if it uses one of the other words.
_LIMIT = re.compile(r"returned 429\b|usage limit|limit reached|rate.?limit|quota|too many requests", re.IGNORECASE)


class NativeHarness(Harness):
    """One drive per :meth:`run`. `bundle` is the worker's (its model, goal, capabilities and one push adapter, named by `adapter`
    when it has several); `store` is the folder the sessions' stores live in, and none of them may be inside a workspace. `transport`
    replaces the one the bundle's `inference` block builds, for a host that supplies its own.

    A bundle it runs must keep its task in view: its memory drops the oldest observation first, and the task is the first one, so a
    memory that fills with the outcomes of later actions forgets the task. Making a bundle's memory hold it is the bundle's work,
    not this class's."""

    def __init__(
        self, bundle: Bundle, *, store: Path, adapter: str | None = None, transport: ChatTransport | None = None,
        actor: Principal | None = None, stall: int = STALL, max_cycles: int = MAX_CYCLES,
    ) -> None:
        self.bundle = bundle
        self.store = Path(store)
        self.adapter = adapter
        self.transport = transport
        self.actor = actor
        self.stall = stall
        self.max_cycles = max_cycles

    def _adapter(self) -> str:
        push = sorted(a.name for a in self.bundle.adapters if a.trigger.mode is TriggerMode.push)
        if self.adapter is not None and self.adapter not in push:
            raise HarnessUnavailable(f"adapter {self.adapter!r} is not a `trigger: push` adapter of bundle {self.bundle.name!r} (its push adapters: {push})")
        if self.adapter is None and len(push) != 1:
            raise HarnessUnavailable(f"bundle {self.bundle.name!r} has {len(push)} push adapters ({push}): name the one the task goes to")
        return self.adapter or push[0]

    async def probe(self) -> None:
        self._adapter()
        if self.bundle.storage.options.get("path"):
            raise HarnessUnavailable(f"bundle {self.bundle.name!r} names its own store path, so a session's store could not be told apart")
        if shutil.which("git") is None:
            raise HarnessUnavailable("git not found on PATH: the change is read from the workspace's git")
        try:
            model = self.transport if self.transport is not None else build_transport(self.bundle.inference, secrets=FileSecretBackend())
        except (ValueError, SecretResolutionError) as exc:
            raise HarnessUnavailable(f"the bundle's model cannot be reached: {exc}") from exc
        try:
            await model.probe()
        except TransportError as exc:
            raise HarnessUnavailable(f"the bundle's model failed its probe: {exc}") from exc
        finally:
            if self.transport is None:
                await model.aclose()

    async def run(self, job: HarnessRun) -> HarnessResult:
        workspace = job.workspace.resolve()
        await require_worktree(workspace)
        adapter = self._adapter()
        session = job.session or f"native-{uuid.uuid4().hex}"
        if _SESSION.fullmatch(session) is None:
            raise HarnessRunFailed(f"{session!r} is not a native session")
        folder = self.store / session
        if job.session and not folder.is_dir():
            raise HarnessRunFailed(f"native session {session!r} has no store under {self.store}, so it cannot be resumed")
        task = {"kind": TASK, "task": job.task, "session": session, "at": now_utc().isoformat()}  # (the time keeps a repeated task new)
        try:
            driven = await drive(
                self.bundle, store=folder, workspace=workspace, adapter=adapter, records=[task], transport=self.transport,
                actor=self.actor, stall=self.stall, max_cycles=self.max_cycles,
            )
        except (LoomError, ValueError) as exc:
            raise HarnessRunFailed(f"native run refused: {exc}", session=session if folder.is_dir() else None) from exc
        if driven.stop is Stop.errored:
            what = "hit a usage limit" if _LIMIT.search(driven.reason) else "failed"
            raise HarnessRunFailed(f"native run {what}: {driven.reason}", session=session)
        if not driven.reached:
            raise HarnessRunFailed(f"native run stopped, {driven.stop.value}: {driven.reason}", session=session)
        try:
            change = await staged_change(workspace)
        except GitError as exc:  # the drive happened: a failed run that carries its session, so the next call resumes it
            raise HarnessRunFailed(f"native run ended, but reading its change from git failed: {exc}", session=session) from exc
        message = json.dumps(driven.output, ensure_ascii=False) if driven.output is not None else driven.reason
        return HarnessResult(session=session, change=change, message=message, usage=_usage(driven))


def _usage(driven: Driven) -> HarnessUsage | None:
    """What the drive's model calls used, from the store's audit aggregate; None when it made none. Its token count is one total: the
    aggregate adds input and output together."""
    spent = driven.spent
    if spent.calls == 0:
        return None
    return HarnessUsage(
        tokens=TokenUsage(prompt_tokens=None, completion_tokens=None, total_tokens=spent.tokens),
        report={"calls": spent.calls, "cycles": driven.cycles},
    )

"""The harness type: an agent that edits files in a workspace and keeps a session.

A harness takes a task in a workspace, optionally resuming a session, and gives
back the session, the change it left staged in the workspace's git, its final
message and the usage it reported. Those entries are the whole type: nothing
else crosses, and a result or run with another field is refused.

Everything a harness produces passes Loom's gate. It writes only inside its
workspace and never commits or pushes, never held by a prompt: for Claude Code
and Codex by their CLI's own sandbox and permission settings, for the native
harness by Loom's gate on each action and the OS sandbox its test run is put
under (:mod:`loom_devloop.sandbox`). Loom reads the change from git after the
run, never from the harness's final message. Claude Code
(:mod:`.claude_code`), Codex (:mod:`.codex`) and the native harness
(:mod:`.native`) share this type and nothing else of the package.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from ..errors import LoomError
from ..inference.types import TokenUsage


class HarnessError(LoomError):
    """Base for everything a harness raises. ``session`` is the run's session id
    when the failed run had one, so the next run can resume it."""

    def __init__(self, message: str, *, session: str | None = None) -> None:
        super().__init__(message)
        self.session = session


class HarnessUnavailable(HarnessError):
    """The harness cannot serve a run here: its CLI is missing or too old, or the
    sandbox bound cannot be set. Raised by ``probe`` so it is never found mid-run."""


class HarnessRunFailed(HarnessError):
    """A run failed or hit a limit (a usage limit, a crash, a timeout, an error reply)."""


class HarnessRun(BaseModel):
    """What goes in: the task, the workspace (an existing directory that is the top
    level of a git worktree) and the session to resume, or None for a fresh one."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task: str
    workspace: Path
    session: str | None = None


class HarnessUsage(BaseModel):
    """Usage as the harness reported it. ``tokens`` are the counts it gave (None where
    it gave none); ``report`` is the CLI's own usage payload verbatim (cache tokens,
    cost), the way ``Completion.raw`` keeps a transport's, so no statistic is lost."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tokens: TokenUsage
    report: dict[str, Any]


class HarnessResult(BaseModel):
    """What comes out. ``change`` is the staged patch against HEAD, read from the
    workspace's git ("" when the run changed nothing). ``usage`` is what the harness
    reported, None where it reported nothing, never an estimate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    session: str
    change: str
    message: str
    usage: HarnessUsage | None


class Harness(ABC):
    """One agent CLI as a harness. Implementations are async subprocess drivers."""

    @abstractmethod
    async def probe(self) -> None:
        """Verify, before any run, that the CLI is there, recent enough and able to
        hold the sandbox bound; raise :class:`HarnessUnavailable` loudly if not."""

    @abstractmethod
    async def run(self, job: HarnessRun) -> HarnessResult:
        """Run the task in the workspace. Raise :class:`HarnessRunFailed` (carrying the
        session id) on failure, never a half-result."""

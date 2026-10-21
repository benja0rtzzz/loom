"""Codex as a harness: ``codex exec`` run in a workspace under its own sandbox.

Built on :func:`loom.tools.codex_cli.run_codex`; the sibling of the model-only
:mod:`loom.inference.codex` transport, which runs ``--sandbox read-only``. The
bound is Codex's own: ``--sandbox workspace-write`` with ``-C`` the workspace,
its git dir read-only (in a worktree it lies outside the workspace altogether),
no network and no ``/tmp``, nothing asked (``approval_policy="never"``), and
``--ignore-user-config`` / ``--ignore-rules`` so neither ``config.toml`` nor an
execpolicy rule can widen it. ``probe`` runs ``codex sandbox`` to see the sandbox
can be applied here at all. Probed on ``codex-cli`` 0.163.0, the real_inference
tests' CLI.

The session is the thread ``--json`` names in its first event, and
``--output-last-message`` carries the final message exactly; ``exec resume``
continues a thread. Codex reports tokens in ``turn.completed``.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Mapping

from ..tools.claude_cli import NESTED_SESSION_ENV_KEYS
from ..tools.codex_cli import CodexCliError, CodexCliNotFound, CodexCliTimeout, run_codex
from ..tools.git import require_worktree, staged_change
from .types import (
    Harness,
    HarnessResult,
    HarnessRun,
    HarnessRunFailed,
    HarnessUnavailable,
    HarnessUsage,
    TokenUsage,
)

#: Lowest ``codex-cli`` this harness is verified against: the one its real_inference
#: tests passed on (2026-10-19: ``codex --version`` -> "codex-cli 0.163.0").
MIN_CODEX_VERSION = (0, 163, 0)

_VERSION_RE = re.compile(r"codex-cli (\d+)\.(\d+)\.(\d+)")

_PROBE_TIMEOUT = 60.0


def _events(stdout: str) -> list[dict]:
    """The JSON objects among ``--json``'s lines; anything else (a log line) is skipped."""
    found = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            found.append(event)
    return found


def _thread(events: list[dict]) -> str | None:
    for event in events:
        if event.get("type") == "thread.started" and isinstance(event.get("thread_id"), str):
            return event["thread_id"]
    return None


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _usage(events: list[dict]) -> HarnessUsage | None:
    """The last ``turn.completed`` usage, its counts and the payload as Codex sent it."""
    reported = [e["usage"] for e in events if e.get("type") == "turn.completed" and isinstance(e.get("usage"), dict)]
    if not reported:
        return None
    tokens = TokenUsage(
        prompt_tokens=_count(reported[-1].get("input_tokens")),
        completion_tokens=_count(reported[-1].get("output_tokens")),
        total_tokens=None,
    )
    return HarnessUsage(tokens=tokens, report=reported[-1])


def _failure(events: list[dict]) -> str | None:
    """The reason a ``turn.failed`` event gives, or None when no turn failed."""
    for event in events:
        if event.get("type") == "turn.failed":
            error = event.get("error")
            return str(error.get("message") if isinstance(error, dict) else error or "turn failed")
    return None


class CodexHarness(Harness):
    """One ``codex exec`` per :meth:`run`. ``model`` is required, as for Claude Code."""

    def __init__(
        self,
        *,
        model: str,
        binary: str = "codex",
        env: Mapping[str, str] | None = None,
        timeout: float | None = 1800.0,
    ) -> None:
        self.model = model
        self.binary = binary
        self.env = env
        self.timeout = timeout

    def _env(self) -> dict[str, str]:
        """This process's env (or ``self.env``) minus the Claude Code session markers."""
        base = self.env if self.env is not None else os.environ
        return {k: v for k, v in base.items() if k not in NESTED_SESSION_ENV_KEYS}

    async def probe(self) -> None:
        try:
            result = await run_codex(["--version"], binary=self.binary, env=self._env(), timeout=_PROBE_TIMEOUT)
        except CodexCliNotFound as exc:
            raise HarnessUnavailable(
                f"codex binary {self.binary!r} not found on PATH; install codex-cli yourself "
                "(Loom does not install or manage it) and re-run"
            ) from exc
        except CodexCliError as exc:
            raise HarnessUnavailable(f"codex {self.binary!r} --version failed: {exc}") from exc

        match = _VERSION_RE.search(result.stdout.strip())
        if match is None:
            raise HarnessUnavailable(
                f"codex {self.binary!r} --version output not understood: {result.stdout.strip()!r} "
                "(expected 'codex-cli X.Y.Z')"
            )
        found = tuple(int(part) for part in match.groups())
        if found < MIN_CODEX_VERSION:
            raise HarnessUnavailable(
                f"codex-cli {'.'.join(map(str, found))} found, {'.'.join(map(str, MIN_CODEX_VERSION))}+ "
                "required; upgrade codex-cli yourself (Loom does not install or manage it) and re-run"
            )

        try:
            await run_codex(
                ["sandbox", "--", "/usr/bin/true"], binary=self.binary, env=self._env(), timeout=_PROBE_TIMEOUT
            )
        except CodexCliError as exc:
            raise HarnessUnavailable(
                f"codex cannot apply its sandbox here, so the workspace bound cannot be set: {exc}"
            ) from exc

    async def run(self, job: HarnessRun) -> HarnessResult:
        workspace = job.workspace.resolve()
        await require_worktree(workspace)
        with tempfile.TemporaryDirectory(prefix="loom-codex-") as scratch:
            temp, last_message = Path(scratch) / "tmp", Path(scratch) / "last-message.txt"
            temp.mkdir()
            args = [
                "exec",
                "--json",
                "--ignore-user-config",
                "--ignore-rules",
                "--sandbox", "workspace-write",
                "-C", str(workspace),
                "-c", 'approval_policy="never"',
                "-c", "sandbox_workspace_write.network_access=false",
                "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
                "--output-last-message", str(last_message),
                "--model", self.model,
                *(["resume", job.session] if job.session else []),
                "-",  # the task, from stdin
            ]
            try:
                result = await run_codex(
                    args,
                    stdin=job.task,
                    binary=self.binary,
                    cwd=str(workspace),
                    env={**self._env(), "TMPDIR": str(temp)},
                    timeout=self.timeout,
                    check=False,
                )
            except CodexCliNotFound as exc:
                raise HarnessUnavailable(f"codex binary {self.binary!r} not found on PATH") from exc
            except CodexCliTimeout as exc:
                raise HarnessRunFailed(
                    f"codex run failed: {exc}", session=_thread(_events(exc.stdout)) or job.session
                ) from exc
            message = last_message.read_text().strip() if last_message.exists() else None

        events = _events(result.stdout)
        session = _thread(events) or job.session
        reason = _failure(events)
        if reason is None and result.returncode != 0:
            said = [e["message"] for e in events if e.get("type") == "error" and isinstance(e.get("message"), str)]
            tail = result.stderr.strip().splitlines()[-8:]
            reason = f"exit {result.returncode}: {said[-1] if said else ' | '.join(tail) or '<no stderr>'}"
        if reason is not None:
            raise HarnessRunFailed(f"codex run failed: {reason}", session=session)
        if message is None:
            raise HarnessRunFailed("codex exited 0 but wrote no last message", session=session)
        if session is None:
            raise HarnessRunFailed("codex exited 0 but named no thread (--json printed no thread.started)")

        return HarnessResult(
            session=session, change=await staged_change(workspace), message=message, usage=_usage(events)
        )

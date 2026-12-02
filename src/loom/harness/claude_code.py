"""Claude Code as a harness: ``claude -p`` run in a workspace under its own sandbox.

Built on :func:`loom.tools.claude_cli.run_claude`; the sibling of the model-only
:mod:`loom.inference.claude` transport, which switches tools, session and
settings off. Here the tools and the session are the point, so the bound is
Claude Code's own: ``--settings`` turns its OS sandbox on (``failIfUnavailable``,
so a missing backend fails the run instead of running unconfined), confines Bash
writes to the workspace with its git dir read-only and no network, and denies
``git commit`` and ``git push``; ``--permission-prompts none`` turns anything the
rules do not allow into a denial, and ``--setting-sources ""`` keeps user and
project settings from loosening any of it. Probed on ``claude`` 2.1.283. A fresh
run is given its session id (``--session-id``), so a run that dies before it prints
anything still has one to resume (``--resume``). A run may load Loom's plugin
(``plugin_dir``) and be told where its hooks send session events (``events``); the
bound does not move for it: Bash has no network, and the plugin's write tools are denied.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Mapping, Sequence

from ..tools.claude_cli import (
    NESTED_SESSION_ENV_KEYS,
    ClaudeCliError,
    ClaudeCliNotFound,
    ClaudeCliTimeout,
    run_claude,
)
from ..tools.git import GitError, require_worktree, staged_change
from .types import (
    Harness,
    HarnessResult,
    HarnessRun,
    HarnessRunFailed,
    HarnessUnavailable,
    HarnessUsage,
    TokenUsage,
)

#: Lowest ``claude`` version this harness is verified against: the one probed on
#: this host (2026-10-16: ``claude --version`` -> "2.1.283 (Claude Code)").
MIN_CLAUDE_CODE_VERSION = (2, 1, 283)

_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)")

_PROBE_TIMEOUT = 60.0

#: Per platform, the command that proves the OS sandbox Claude Code builds on can be
#: applied here. A platform not listed has no verified bound, so its probe refuses.
SANDBOX_CHECKS: Mapping[str, Sequence[str]] = {
    "darwin": ("/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", "/usr/bin/true"),
}


#: What the plugin reads (``clients/claude-code/README.md``): Loom's address, the adapter that takes events, and the bearer
#: token the session signs in with (``api/tokens.py``).
EVENT_ENV = ("LOOM_URL", "LOOM_ADAPTER", "LOOM_TOKEN")

#: The plugin's tools that write to Loom (``mcp__plugin_<plugin>_<server>__<tool>``): a session has none of them.
PLUGIN_WRITE_TOOLS = (
    "mcp__plugin_loom_loom__loom_run_cycle", "mcp__plugin_loom_loom__loom_add_observations",
    "mcp__plugin_loom_loom__loom_open_conversation", "mcp__plugin_loom_loom__loom_take_turn",
)


def bound_settings(workspace: Path) -> dict:
    """The ``--settings`` document that holds a run to its workspace."""
    return {
        "permissions": {
            "deny": ["Bash(git commit)", "Bash(git commit *)", "Bash(git push)", "Bash(git push *)", *PLUGIN_WRITE_TOOLS],
        },
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,
            "filesystem": {"allowWrite": [str(workspace)], "denyWrite": [str(workspace / ".git")]},
            "network": {"allowedDomains": []},
        },
    }


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


#: The reply fields that report usage and cost; all of them go into ``HarnessUsage.report`` as sent.
_REPORT_KEYS = ("usage", "total_cost_usd", "modelUsage")


def _usage(body: Mapping[str, object]) -> HarnessUsage | None:
    report = {key: body[key] for key in _REPORT_KEYS if key in body}
    if not report:
        return None
    counts = body.get("usage") if isinstance(body.get("usage"), dict) else {}
    tokens = TokenUsage(
        prompt_tokens=_count(counts.get("input_tokens")),
        completion_tokens=_count(counts.get("output_tokens")),
        total_tokens=None,
    )
    return HarnessUsage(tokens=tokens, report=report)


class ClaudeCodeHarness(Harness):
    """One ``claude -p`` per :meth:`run`. ``model`` is required: omitting ``--model``
    falls back to the account's default, which varies run over run."""

    def __init__(
        self,
        *,
        model: str,
        binary: str = "claude",
        env: Mapping[str, str] | None = None,
        timeout: float | None = 1800.0,
        sandbox_check: Sequence[str] | None = SANDBOX_CHECKS.get(sys.platform),
        plugin_dir: Path | None = None,
        events: tuple[str, str, str] | None = None,
    ) -> None:
        if events is not None and plugin_dir is None:
            raise ValueError("`events` is read by the plugin's hooks: name the `plugin_dir` that carries them")
        if events is not None and (len(events) != len(EVENT_ENV) or not all(events)):
            # A session without its token is refused at once, not at its first hook: its calls would all be 401s.
            raise ValueError("`events` names Loom's address, its adapter and the token the session signs in with")
        self.model = model
        self.binary = binary
        self.env = env
        self.timeout = timeout
        self.sandbox_check = tuple(sandbox_check) if sandbox_check else None
        self.plugin_dir = Path(plugin_dir).resolve() if plugin_dir is not None else None
        self.events = events

    def _env(self) -> dict[str, str]:
        """This process's env (or ``self.env``) minus the nested-session markers."""
        base = self.env if self.env is not None else os.environ
        return {k: v for k, v in base.items() if k not in NESTED_SESSION_ENV_KEYS}

    def _run_env(self, scratch: Path) -> dict[str, str]:
        """The run's env, its temp dir pointed at a folder made for this run alone: Claude
        Code's sandbox always lets Bash write to ``$TMPDIR``, so that must never be a shared one.
        Loom's address, adapter and token reach it only as ``events`` says: any in this process's own env
        is dropped, so no run posts session events, or signs in, by accident."""
        env = {k: v for k, v in self._env().items() if k not in EVENT_ENV}
        if self.events is not None:
            env.update(zip(EVENT_ENV, self.events))
        return {**env, "TMPDIR": str(scratch)}

    async def probe(self) -> None:
        try:
            result = await run_claude(["--version"], binary=self.binary, env=self._env(), timeout=_PROBE_TIMEOUT)
        except ClaudeCliNotFound as exc:
            raise HarnessUnavailable(
                f"claude binary {self.binary!r} not found on PATH; install Claude Code yourself "
                "(Loom does not install or manage it) and re-run"
            ) from exc
        except ClaudeCliError as exc:
            raise HarnessUnavailable(f"claude {self.binary!r} --version failed: {exc}") from exc

        match = _VERSION_RE.search(result.stdout.strip())
        if match is None:
            raise HarnessUnavailable(
                f"claude {self.binary!r} --version output not understood: {result.stdout.strip()!r} "
                "(expected 'X.Y.Z (Claude Code)')"
            )
        found = tuple(int(part) for part in match.groups())
        if found < MIN_CLAUDE_CODE_VERSION:
            raise HarnessUnavailable(
                f"claude {'.'.join(map(str, found))} found, {'.'.join(map(str, MIN_CLAUDE_CODE_VERSION))}+ "
                "required; upgrade Claude Code yourself (Loom does not install or manage it) and re-run"
            )
        await self._check_sandbox()

    async def _check_sandbox(self) -> None:
        """Refuse unless the OS sandbox Claude Code's bound rests on can be applied here."""
        if self.sandbox_check is None:
            raise HarnessUnavailable(
                f"no verified sandbox for platform {sys.platform!r}: the workspace bound cannot be set"
            )
        try:
            proc = await asyncio.create_subprocess_exec(
                *self.sandbox_check, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            _, err = await asyncio.wait_for(proc.communicate(), timeout=_PROBE_TIMEOUT)
        except (OSError, TimeoutError) as exc:
            raise HarnessUnavailable(
                f"the OS sandbox check {self.sandbox_check[0]!r} did not run ({exc!r}); "
                "the workspace bound cannot be set"
            ) from exc
        if proc.returncode != 0:
            tail = " | ".join(err.decode(errors="replace").strip().splitlines()[-4:]) or "<no stderr>"
            raise HarnessUnavailable(
                f"the OS sandbox cannot be applied here (exit {proc.returncode}: {tail}); "
                "the workspace bound cannot be set"
            )

    async def run(self, job: HarnessRun) -> HarnessResult:
        workspace = job.workspace.resolve()
        await require_worktree(workspace)
        session = job.session or str(uuid.uuid4())
        with tempfile.TemporaryDirectory(prefix="loom-claude-") as scratch:
            args = [
                "-p",
                "--output-format", "json",
                "--model", self.model,
                "--setting-sources", "",
                "--settings", json.dumps(bound_settings(workspace)),
                "--permission-mode", "acceptEdits",
                "--permission-prompts", "none",
                "--strict-mcp-config",
                *(["--plugin-dir", str(self.plugin_dir)] if self.plugin_dir is not None else []),
                "--resume" if job.session else "--session-id", session,
            ]
            try:
                result = await run_claude(
                    args,
                    stdin=job.task,
                    binary=self.binary,
                    cwd=str(workspace),
                    env=self._run_env(Path(scratch)),
                    timeout=self.timeout,
                    check=False,
                )
            except ClaudeCliNotFound as exc:
                raise HarnessUnavailable(f"claude binary {self.binary!r} not found on PATH") from exc
            except ClaudeCliTimeout as exc:
                raise HarnessRunFailed(f"claude code run failed: {exc}", session=session) from exc

        try:
            body = json.loads(result.stdout)
        except ValueError:
            body = None
        if not isinstance(body, dict):
            tail = (result.stderr.strip() or result.stdout.strip()).splitlines()[-8:]
            raise HarnessRunFailed(
                f"claude code exited {result.returncode} with no parseable --output-format json body: "
                f"{' | '.join(tail) or '<no output>'}",
                session=session,
            )
        session = body.get("session_id") if isinstance(body.get("session_id"), str) else session
        if body.get("is_error") or result.returncode != 0:
            reason = body.get("result") or body.get("subtype") or f"exit {result.returncode}"
            raise HarnessRunFailed(f"claude code run failed: {reason}", session=session)
        message = body.get("result")
        if not isinstance(message, str):
            raise HarnessRunFailed(f"claude code reply had no text 'result' field: {body!r}", session=session)

        try:
            change = await staged_change(workspace)
        except GitError as exc:  # the run happened (an index lock, say): a failed run that carries its session, so the next call resumes it
            raise HarnessRunFailed(f"claude code ran, but reading its change from git failed: {exc}", session=session) from exc
        return HarnessResult(session=session, change=change, message=message, usage=_usage(body))

"""``claude`` (Claude Code CLI) chat transport.

Own implementation end to end, not shared with :mod:`loom.inference.codex`
(maintainer ruling) — only the *doctrine* mirrors: the CLI is a
model at this seam (tools/MCP/settings disabled), version-pinned, exact
JSON handoff over stdout scraping, house error taxonomy. Built on
:func:`loom.tools.claude_cli.run_claude`.

Everything here was probed on this host (2026-08-12, ``claude`` 2.1.229)
rather than assumed against codex's shape — see :class:`ClaudeCliTransport`,
:func:`flatten_messages`, and :meth:`ClaudeCliTransport.complete` for what
was probed and why each diverges.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from typing import Any, Mapping, Sequence

from ..tools.claude_cli import NESTED_SESSION_ENV_KEYS as _NESTED_SESSION_ENV_KEYS
from ..tools.claude_cli import ClaudeCliError, ClaudeCliNotFound, ClaudeCliTimeout, run_claude
from .transport import ChatTransport
from .types import Completion, Message, SessionLost, SessionRef, TokenUsage, TransportError

#: Lowest ``claude`` (Claude Code) version this transport is verified against
#: -- the version installed and probed on this host (2026-08-12: `claude
#: --version` -> "2.1.229 (Claude Code)"). Module-level constant, not bundle
#: config, mirroring `codex.MIN_CODEX_VERSION`. Loom never installs or
#: upgrades the CLI itself -- the human does that; this only reports.
MIN_CLAUDE_VERSION = (2, 1, 229)

#: Matches this host's observed `claude --version` output: "X.Y.Z (Claude Code)".
_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)")

#: What `claude -p --resume <unknown id>` says on stderr (probed on 2.1.283: stdout empty, exit 1).
_SESSION_GONE_RE = re.compile(r"no conversation found", re.IGNORECASE)


def flatten_messages(messages: Sequence[Message]) -> tuple[str, str]:
    """Split a chat into ``(system_prompt, prompt_body)``.

    ``system_prompt`` folds every system turn (in order) into one string for
    ``--system-prompt``; ``prompt_body`` role-tags the remaining turns (their
    relative order preserved) for the piped stdin prompt.

    Divergence from codex's single-string fold, probed not assumed: unlike
    codex, ``claude -p`` ships a baked-in "Claude Code" agent persona as its
    default system prompt, and that persona leaks into replies (e.g. "I'm
    Claude Code... I can help with software engineering tasks in this
    repository") unless overridden. So system turns replace the CLI's
    default via ``--system-prompt`` instead of being folded into the piped
    prompt text — an empty string is a valid override (probed: it does not
    fall back to the CLI's default), so an all-system-message chat still
    suppresses the persona correctly.
    """
    system = "\n\n".join(m.content for m in messages if m.role.value == "system")
    body = "\n\n".join(f"[{m.role.value}]\n{m.content}" for m in messages if m.role.value != "system")
    return system, body


class ClaudeCliTransport(ChatTransport):
    """One ``claude -p`` invocation per :meth:`complete` call.

    ``model`` is required — unlike codex's optional ``model``. Probed:
    omitting ``--model`` falls back to the invoking account's configured
    default session model, observed to vary run over run (one probe came
    back on a Fable-tier model, another on Haiku, with no flag changed) —
    not a fit for a seam that must be deterministic given a bundle.

    Nested-session hazard, probed: this transport typically runs *inside* a
    Claude Code session, whose environment carries session markers
    (``CLAUDECODE``, ``CLAUDE_CODE_*``, ``CLAUDE_PID``, ``CLAUDE_EFFORT``,
    ``AI_AGENT``). Left in place these did not change a pinned-model reply
    in probing, but :meth:`_child_env` strips them unconditionally anyway —
    exactly the kind of ambient state this seam must not depend on. The
    rest of the environment is kept intact: a fully scrubbed environment
    (bare ``PATH``/``HOME``) was probed too and broke keychain-backed auth
    ("Not logged in"), so this is a narrow, pinned strip, not a blanket one
    — see :data:`_NESTED_SESSION_ENV_KEYS`.

    A call made in a session (``complete(..., session=...)``, `inference.session: keep`) drops
    ``--no-session-persistence`` and begins the session under an id of its own (``--session-id``)
    or resumes the one it is given (``--resume``): the id is known before the call, so a call that
    times out keeps it. The CLI keeps sessions per working directory (``cwd``), so a resume from
    another one finds none (:class:`SessionLost`, and the caller begins a new session).
    """

    keeps_sessions = True

    def __init__(
        self,
        *,
        model: str,
        binary: str = "claude",
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = 600.0,
        extra_args: Sequence[str] = (),
    ) -> None:
        self.model = model
        self.binary = binary
        self.cwd = cwd
        self.env = env
        self.timeout = timeout
        self.extra_args = tuple(extra_args)

    def _child_env(self) -> dict[str, str]:
        """The env `run_claude` should use: `self.env` if given, else this
        process's own `os.environ` -- either way, minus
        :data:`_NESTED_SESSION_ENV_KEYS` (see the class docstring's
        "Nested-session hazard" note). Always returns an explicit dict,
        never `None`: `run_claude` /
        `asyncio.create_subprocess_exec` treat a `None` env as "inherit the
        process env unmodified", which would silently undo the strip."""
        base = self.env if self.env is not None else os.environ
        return {k: v for k, v in base.items() if k not in _NESTED_SESSION_ENV_KEYS}

    async def probe(self) -> None:
        """Startup check: the binary must be on PATH and at least
        :data:`MIN_CLAUDE_VERSION` -- never discovered mid-reasoning, inside
        the first :meth:`complete` call. Loud and specific on failure; silent
        on success (ADR-aligned: declare + probe, never install)."""
        try:
            result = await run_claude(
                ["--version"], binary=self.binary, cwd=self.cwd, env=self._child_env(), timeout=self.timeout
            )
        except ClaudeCliNotFound as exc:
            raise TransportError(
                f"claude-cli binary {self.binary!r} not found on PATH; install Claude Code "
                "yourself (Loom does not install or manage it) and re-run"
            ) from exc
        except ClaudeCliError as exc:
            raise TransportError(f"claude-cli {self.binary!r} --version failed: {exc}") from exc

        match = _VERSION_RE.search(result.stdout.strip())
        if match is None:
            raise TransportError(
                f"claude-cli {self.binary!r} --version output not understood: "
                f"{result.stdout.strip()!r} (expected 'X.Y.Z (Claude Code)')"
            )
        found = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
        if found < MIN_CLAUDE_VERSION:
            raise TransportError(
                f"claude-cli {'.'.join(map(str, found))} found, "
                f"{'.'.join(map(str, MIN_CLAUDE_VERSION))}+ required; "
                "upgrade Claude Code yourself (Loom does not install or manage it) and re-run"
            )

    async def complete(
        self,
        messages: Sequence[Message],
        *,
        temperature: float | None = None,  # noqa: ARG002 — not CLI-settable, ignored
        max_tokens: int | None = None,  # noqa: ARG002 — not CLI-settable, ignored
        session: SessionRef | None = None,
    ) -> Completion:
        """Divergence from codex, probed not assumed: ``claude -p`` reports
        request-level failures (bad model, no auth, refused prompt) as
        ``{"is_error": true, "result": "<message>"}`` on stdout with an
        *empty* stderr and exit 1 — probed with an invalid ``--model`` and a
        scrubbed-auth environment, both reproduced that shape — rather than
        codex's stderr message on nonzero exit. So this always calls
        :func:`run_claude` with ``check=False`` and interprets the JSON body
        itself below; a genuine pre-JSON crash (bad flags, broken binary)
        leaves no JSON on stdout and falls back to the stderr-tail error
        codex uses. Usage is real here too (``usage.input_tokens``/
        ``output_tokens`` populated, unlike codex's ``None``) but the CLI
        reports no combined total, so ``total_tokens`` stays ``None`` rather
        than being computed (scope: report what the CLI reports)."""
        system_prompt, prompt_body = flatten_messages(messages)
        resuming = session is not None and session.id is not None
        asked = session.id if resuming else (str(uuid.uuid4()) if session is not None else None)
        if session is None:
            session_args = ["--no-session-persistence"]  # leave no resumable session behind
        else:
            session_args = ["--resume" if resuming else "--session-id", asked]
        args = [
            "-p",
            "--output-format",
            "json",
            "--tools",
            "",  # tool execution disabled -- the CLI is a model at this seam
            "--setting-sources",
            "",  # no project/user CLAUDE.md, skills, or settings.json
            "--strict-mcp-config",  # no MCP servers (belt-and-braces alongside --tools "")
            *session_args,
            "--system-prompt",
            system_prompt,
            "--model",
            self.model,
            *self.extra_args,
        ]

        try:
            result = await run_claude(
                args,
                stdin=prompt_body,
                binary=self.binary,
                cwd=self.cwd,
                env=self._child_env(),
                timeout=self.timeout,
                check=False,  # this CLI signals failure via the JSON body -- see docstring above
            )
        except ClaudeCliError as exc:  # covers ClaudeCliNotFound/ClaudeCliTimeout too
            # A call that timed out may have begun its session: the id stays the next call's to try.
            raise TransportError(
                f"claude-cli transport failed: {exc}",
                session=asked if isinstance(exc, ClaudeCliTimeout) else None,
            ) from exc

        body: Any
        try:
            body = json.loads(result.stdout)
        except ValueError:
            body = None

        # Only a session this call resumed is known to exist; a new one's id is named by the CLI's own reply.
        known = asked if resuming else None
        if not isinstance(body, dict):
            tail = result.stderr.strip().splitlines()[-8:]
            if resuming and _SESSION_GONE_RE.search(result.stderr):
                raise SessionLost(f"claude-cli session {asked} is gone: {' | '.join(tail)}", session=asked)
            raise TransportError(
                f"claude-cli exited {result.returncode} with no parseable "
                f"--output-format json body: {' | '.join(tail) or '<no stderr>'}",
                session=known,
            )

        named = body.get("session_id") if session is not None and isinstance(body.get("session_id"), str) else None
        if body.get("is_error"):
            reason = body.get("result") or "<no result message>"
            if resuming and isinstance(reason, str) and _SESSION_GONE_RE.search(reason):
                raise SessionLost(f"claude-cli session {asked} is gone: {reason}", session=asked)
            raise TransportError(f"claude-cli transport failed: {reason}", session=named or known)

        text = body.get("result")
        if not isinstance(text, str):
            raise TransportError(f"claude-cli reply had no text 'result' field: {body!r}", session=named or known)

        usage = body.get("usage")
        return Completion(
            text=text,
            model=self.model,
            usage=TokenUsage(
                prompt_tokens=usage.get("input_tokens"),
                completion_tokens=usage.get("output_tokens"),
                total_tokens=None,  # the CLI reports no combined total -- see docstring above
            )
            if isinstance(usage, dict)
            else None,
            raw=body,
            # The CLI's own word for the session wins: a compacted or continued session may carry a new id.
            session=named or asked,
        )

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
from typing import Any, Mapping, Sequence

from ..tools.claude_cli import ClaudeCliError, ClaudeCliNotFound, run_claude
from .transport import ChatTransport
from .types import Completion, Message, TokenUsage, TransportError

#: Lowest ``claude`` (Claude Code) version this transport is verified against
#: -- the version installed and probed on this host (2026-08-12: `claude
#: --version` -> "2.1.229 (Claude Code)"). Module-level constant, not bundle
#: config, mirroring `codex.MIN_CODEX_VERSION`. Loom never installs or
#: upgrades the CLI itself -- the human does that; this only reports.
MIN_CLAUDE_VERSION = (2, 1, 229)

#: Matches this host's observed `claude --version` output: "X.Y.Z (Claude Code)".
_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)")

#: Env keys stripped from the child process unconditionally -- pinned from a
#: probe of this worker's own (nested) session environment. See the
#: "Nested-session hazard" note on `ClaudeCliTransport`; not a prefix
#: wildcard, an exact, probed list, so an unrelated host-set `CLAUDE_*`
#: variable survives.
_NESTED_SESSION_ENV_KEYS = frozenset(
    {
        "CLAUDECODE",
        "CLAUDE_CODE_ENTRYPOINT",
        "CLAUDE_CODE_EXECPATH",
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_CODE_CHILD_SESSION",
        "CLAUDE_PID",
        "CLAUDE_EFFORT",
        "AI_AGENT",
    }
)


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
    """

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
        args = [
            "-p",
            "--output-format",
            "json",
            "--tools",
            "",  # tool execution disabled -- the CLI is a model at this seam
            "--setting-sources",
            "",  # no project/user CLAUDE.md, skills, or settings.json
            "--strict-mcp-config",  # no MCP servers (belt-and-braces alongside --tools "")
            "--no-session-persistence",  # leave no resumable session behind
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
            raise TransportError(f"claude-cli transport failed: {exc}") from exc

        body: Any
        try:
            body = json.loads(result.stdout)
        except ValueError:
            body = None

        if not isinstance(body, dict):
            tail = result.stderr.strip().splitlines()[-8:]
            raise TransportError(
                f"claude-cli exited {result.returncode} with no parseable "
                f"--output-format json body: {' | '.join(tail) or '<no stderr>'}"
            )

        if body.get("is_error"):
            raise TransportError(
                f"claude-cli transport failed: {body.get('result') or '<no result message>'}"
            )

        text = body.get("result")
        if not isinstance(text, str):
            raise TransportError(f"claude-cli reply had no text 'result' field: {body!r}")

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
        )

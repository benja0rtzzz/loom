"""``codex-cli`` chat transport.

codex-cli is not OpenAI-compatible HTTP, so the inference seam gains this
subprocess transport alongside HTTP, built on
:func:`loom.tools.codex_cli.run_codex`. One call flattens the chat into a
single prompt (codex exec is single-shot) and reads the reply from
``--output-last-message`` — an exact file handoff, not stdout scraping.
``--sandbox read-only`` is the default: at this seam Codex is a *model*, and
anything it wants done must travel Loom's own propose→validate→approve→execute
pipeline.

Accepted constraints (verified upstream, do not re-litigate): no token/
rate-limit visibility through the CLI (``usage`` is always ``None``);
``temperature``/``max_tokens`` are not CLI-settable and are ignored.
"""

from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path
from typing import Mapping, Sequence

from ..tools.codex_cli import CodexCliError, CodexCliNotFound, CodexCliTimeout, run_codex
from .transport import ChatTransport
from .types import Completion, Message, SessionLost, SessionRef, TransportError

#: Lowest ``codex-cli`` version this transport is verified against — the
#: version installed and probed on this host (2026-07-29: `codex --version`
#: -> "codex-cli 0.144.1"). Module-level constant, not bundle config (a
#: gated `requirements:` schema entry is a separate, later unit that
#: will feed this same probe). Loom never installs or upgrades codex-cli
#: itself — the human does that; this only reports.
MIN_CODEX_VERSION = (0, 144, 1)

#: Lowest ``codex-cli`` a kept session (`inference.session: keep`) runs on: the ``exec resume``
#: path, and the words it fails with, were read from the 0.163.0 binary and from nothing older.
MIN_CODEX_SESSION_VERSION = (0, 163, 0)

#: Matches this host's observed `codex --version` output: "codex-cli X.Y.Z".
_VERSION_RE = re.compile(r"codex-cli (\d+)\.(\d+)\.(\d+)")

#: What `codex exec resume <unknown id>` says when the session is gone: the wordings in the
#: 0.163.0 binary's own strings (its `exec resume` path), not run here -- a sandbox that
#: cannot start the CLI could not probe it.
_SESSION_GONE_RE = re.compile(
    r"no saved session found|no rollout found|thread not found|session not found", re.IGNORECASE
)


def flatten_messages(messages: Sequence[Message]) -> str:
    """Deterministically fold a chat into one prompt: system turns first (as
    plain preamble), then role-tagged turns."""
    preamble = [m.content for m in messages if m.role.value == "system"]
    turns = [f"[{m.role.value}]\n{m.content}" for m in messages if m.role.value != "system"]
    return "\n\n".join(preamble + turns)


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
    """The thread ``--json``'s first event names: the session a later ``exec resume`` continues."""
    for event in events:
        if event.get("type") == "thread.started" and isinstance(event.get("thread_id"), str):
            return event["thread_id"]
    return None


def _failure(events: list[dict]) -> str | None:
    """The reason a ``turn.failed`` event gives, or None when no turn failed."""
    for event in events:
        if event.get("type") == "turn.failed":
            error = event.get("error")
            return str(error.get("message") if isinstance(error, dict) else error or "turn failed")
    return None


class CodexCliTransport(ChatTransport):
    """One ``codex exec`` per :meth:`complete` call.

    A call made in a session (``complete(..., session=...)``, `inference.session: keep`) reads
    the thread ``--json`` names in its first event and continues one with ``exec resume``, whose
    prompt is only what the thread has not seen (the system turns went with its first call). The
    CLI keeps threads per working directory (``cwd``): a resume from another finds none."""

    keeps_sessions = True

    def __init__(
        self,
        *,
        model: str | None = None,
        binary: str = "codex",
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = 600.0,
        sandbox: str | None = "read-only",
        extra_args: Sequence[str] = (),
        for_session: bool = False,
    ) -> None:
        self.for_session = for_session  # the bundle keeps a session: the probe wants the CLI its resume path was read from
        self.model = model
        self.binary = binary
        self.cwd = cwd
        self.env = env
        self.timeout = timeout
        self.sandbox = sandbox
        self.extra_args = tuple(extra_args)

    async def probe(self) -> None:
        """Startup check: the binary must be on PATH and at least
        :data:`MIN_CODEX_VERSION` (:data:`MIN_CODEX_SESSION_VERSION` when ``for_session``)
        — never discovered mid-reasoning, inside the first :meth:`complete` call. Loud and
        specific on failure; silent on success (ADR-aligned: declare + probe, never install)."""
        try:
            result = await run_codex(
                ["--version"], binary=self.binary, cwd=self.cwd, env=self.env, timeout=self.timeout
            )
        except CodexCliNotFound as exc:
            raise TransportError(
                f"codex-cli binary {self.binary!r} not found on PATH; install codex-cli "
                "yourself (Loom does not install or manage it) and re-run"
            ) from exc
        except CodexCliError as exc:
            raise TransportError(f"codex-cli {self.binary!r} --version failed: {exc}") from exc

        match = _VERSION_RE.search(result.stdout.strip())
        if match is None:
            raise TransportError(
                f"codex-cli {self.binary!r} --version output not understood: "
                f"{result.stdout.strip()!r} (expected 'codex-cli X.Y.Z')"
            )
        found = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
        required = max(MIN_CODEX_VERSION, MIN_CODEX_SESSION_VERSION) if self.for_session else MIN_CODEX_VERSION
        if found < required:
            why = " for inference.session 'keep' (the resume path was read from it)" if self.for_session else ""
            raise TransportError(
                f"codex-cli {'.'.join(map(str, found))} found, "
                f"{'.'.join(map(str, required))}+ required{why}; "
                "upgrade codex-cli yourself (Loom does not install or manage it) and re-run"
            )

    async def complete(
        self,
        messages: Sequence[Message],
        *,
        temperature: float | None = None,  # noqa: ARG002 — not CLI-settable, see module doc
        max_tokens: int | None = None,  # noqa: ARG002 — not CLI-settable, see module doc
        session: SessionRef | None = None,
    ) -> Completion:
        if session is not None:
            return await self._complete_in_session(messages, session)
        with tempfile.TemporaryDirectory(prefix="loom-codex-") as tmp:
            last_message = Path(tmp) / "last-message.txt"
            args = ["exec", "--skip-git-repo-check", "--output-last-message", str(last_message)]
            if self.model:
                args += ["--model", self.model]
            if self.sandbox:
                args += ["--sandbox", self.sandbox]
            args += [*self.extra_args, "-"]  # "-": read the prompt from stdin

            try:
                result = await run_codex(
                    args,
                    stdin=flatten_messages(messages),
                    binary=self.binary,
                    cwd=self.cwd,
                    env=self.env,
                    timeout=self.timeout,
                )
            except CodexCliError as exc:
                raise TransportError(f"codex-cli transport failed: {exc}") from exc

            try:
                text = last_message.read_text()
            except FileNotFoundError:
                # The subprocess's own output file is the boundary (CLAUDE.md
                # "tolerate at the boundary"); a missing file is loud, never guessed.
                raise TransportError(
                    "codex exited 0 but wrote no last message "
                    "(--output-last-message file missing)"
                ) from None

        return Completion(
            text=text.strip(),
            model=self.model,
            usage=None,  # the CLI surfaces no token accounting — accepted constraint
            raw={"stdout": result.stdout, "stderr": result.stderr, "returncode": result.returncode},
        )

    async def _complete_in_session(self, messages: Sequence[Message], session: SessionRef) -> Completion:
        """:meth:`complete` in a session. ``--json`` names the thread; a failure keeps stdout, where
        the CLI reports it, so this reads the events itself (``check=False``) instead of a stderr tail."""
        resume = session.id
        prompt = flatten_messages([m for m in messages if resume is None or m.role.value != "system"])
        with tempfile.TemporaryDirectory(prefix="loom-codex-") as tmp:
            last_message = Path(tmp) / "last-message.txt"
            args = ["exec", "--json", "--skip-git-repo-check", "--output-last-message", str(last_message)]
            if self.model:
                args += ["--model", self.model]
            if self.sandbox:
                args += ["--sandbox", self.sandbox]
            args += [*self.extra_args, *(["resume", resume] if resume else []), "-"]

            try:
                result = await run_codex(
                    args, stdin=prompt, binary=self.binary, cwd=self.cwd, env=self.env,
                    timeout=self.timeout, check=False,
                )
            except CodexCliTimeout as exc:  # it printed its thread before it hung: the next call resumes it
                raise TransportError(
                    f"codex-cli transport failed: {exc}", session=_thread(_events(exc.stdout)) or resume
                ) from exc
            except CodexCliError as exc:
                raise TransportError(f"codex-cli transport failed: {exc}") from exc
            text = last_message.read_text() if last_message.exists() else None

        events = _events(result.stdout)
        named = _thread(events)
        reason = _failure(events)
        if reason is None and result.returncode != 0:
            said = [e["message"] for e in events if e.get("type") == "error" and isinstance(e.get("message"), str)]
            tail = result.stderr.strip().splitlines()[-8:]
            reason = f"exit {result.returncode}: {said[-1] if said else ' | '.join(tail) or '<no stderr>'}"
        if reason is not None:
            if resume and _SESSION_GONE_RE.search(f"{reason} {result.stderr}"):
                raise SessionLost(f"codex-cli session {resume} is gone: {reason}", session=resume)
            raise TransportError(f"codex-cli transport failed: {reason}", session=named or resume)
        if text is None:
            raise TransportError(
                "codex exited 0 but wrote no last message (--output-last-message file missing)", session=named or resume
            )
        return Completion(
            text=text.strip(),
            model=self.model,
            usage=None,  # the CLI surfaces no token accounting -- accepted constraint
            raw={"stdout": result.stdout, "stderr": result.stderr, "returncode": result.returncode},
            session=named or resume,
        )

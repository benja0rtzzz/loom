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

import re
import tempfile
from pathlib import Path
from typing import Mapping, Sequence

from ..tools.codex_cli import CodexCliError, CodexCliNotFound, run_codex
from .transport import ChatTransport
from .types import Completion, Message, TransportError

#: Lowest ``codex-cli`` version this transport is verified against — the
#: version installed and probed on this host (2026-07-29: `codex --version`
#: -> "codex-cli 0.144.1"). Module-level constant, not bundle config (a
#: gated `requirements:` schema entry is a separate, later unit that
#: will feed this same probe). Loom never installs or upgrades codex-cli
#: itself — the human does that; this only reports.
MIN_CODEX_VERSION = (0, 144, 1)

#: Matches this host's observed `codex --version` output: "codex-cli X.Y.Z".
_VERSION_RE = re.compile(r"codex-cli (\d+)\.(\d+)\.(\d+)")


def flatten_messages(messages: Sequence[Message]) -> str:
    """Deterministically fold a chat into one prompt: system turns first (as
    plain preamble), then role-tagged turns."""
    preamble = [m.content for m in messages if m.role.value == "system"]
    turns = [f"[{m.role.value}]\n{m.content}" for m in messages if m.role.value != "system"]
    return "\n\n".join(preamble + turns)


class CodexCliTransport(ChatTransport):
    """One ``codex exec`` per :meth:`complete` call."""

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
    ) -> None:
        self.model = model
        self.binary = binary
        self.cwd = cwd
        self.env = env
        self.timeout = timeout
        self.sandbox = sandbox
        self.extra_args = tuple(extra_args)

    async def probe(self) -> None:
        """Startup check: the binary must be on PATH and at least
        :data:`MIN_CODEX_VERSION` — never discovered mid-reasoning, inside the
        first :meth:`complete` call. Loud and specific on failure; silent on
        success (ADR-aligned: declare + probe, never install)."""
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
        if found < MIN_CODEX_VERSION:
            raise TransportError(
                f"codex-cli {'.'.join(map(str, found))} found, "
                f"{'.'.join(map(str, MIN_CODEX_VERSION))}+ required; "
                "upgrade codex-cli yourself (Loom does not install or manage it) and re-run"
            )

    async def complete(
        self,
        messages: Sequence[Message],
        *,
        temperature: float | None = None,  # noqa: ARG002 — not CLI-settable, see module doc
        max_tokens: int | None = None,  # noqa: ARG002 — not CLI-settable, see module doc
    ) -> Completion:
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

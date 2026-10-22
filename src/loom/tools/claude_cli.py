"""``claude`` (Claude Code) subprocess primitive — run the CLI, capture the result.

Mirrors :mod:`loom.tools.codex_cli` deliberately: one tiny, deterministic
wrapper, one consumer today (:mod:`loom.inference.claude`). It knows how to
*invoke* the binary and report what happened; it attaches no meaning to the
arguments or to ``stdout`` — callers own their own flags and their own
interpretation of the reply. In particular, unlike ``codex``, ``claude -p``
signals request-level failures (bad model, no auth, ...) via an ``is_error``
field inside its own ``stdout`` JSON body rather than a nonzero exit paired
with a ``stderr`` message — this module does not know that; the caller does.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Mapping, Sequence

from ..errors import LoomError
from ..util.procgroup import end_group

#: Env keys stripped from the child process unconditionally -- pinned from a
#: probe of this worker's own (nested) session environment. See the
#: "Nested-session hazard" note on `ClaudeCliTransport`; not a prefix
#: wildcard, an exact, probed list, so an unrelated host-set `CLAUDE_*`
#: variable survives.
NESTED_SESSION_ENV_KEYS = frozenset(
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


class ClaudeCliError(LoomError):
    """The CLI ran and failed (non-zero exit)."""

    def __init__(self, message: str, *, returncode: int | None = None, stderr: str = "") -> None:
        super().__init__(message)
        self.returncode = returncode
        self.stderr = stderr


class ClaudeCliNotFound(ClaudeCliError):
    """The binary is not on PATH (or the given path does not exist)."""


class ClaudeCliTimeout(ClaudeCliError):
    """The CLI exceeded the caller's deadline and was killed."""


@dataclass(frozen=True)
class ClaudeResult:
    """What one invocation produced. ``stderr`` is kept even on success —
    it is where the CLI logs, and callers may want it as raw signal."""

    stdout: str
    stderr: str
    returncode: int


async def run_claude(
    args: Sequence[str],
    *,
    stdin: str | None = None,
    binary: str = "claude",
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
    check: bool = True,
) -> ClaudeResult:
    """Run ``<binary> <args...>``, optionally feeding ``stdin``, and return the result.

    ``env``, when given, *replaces* the child environment (pass an amended copy of
    ``os.environ`` to extend instead). With ``check`` (default) a non-zero exit
    raises :class:`ClaudeCliError` carrying a stderr excerpt; ``check=False`` hands
    the failure back in the :class:`ClaudeResult` for callers that triage themselves
    (the transport always does — see the module docstring).
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            binary,
            *args,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=dict(env) if env is not None else None,
            start_new_session=True,  # its own process group: `end_group` ends it and what it started
        )
    except FileNotFoundError as exc:
        raise ClaudeCliNotFound(
            f"claude binary {binary!r} not found; install Claude Code or pass `binary=`"
        ) from exc

    try:
        out, err = await asyncio.wait_for(
            proc.communicate(stdin.encode() if stdin is not None else None),
            timeout=timeout,
        )
    except TimeoutError:
        await end_group(proc)
        raise ClaudeCliTimeout(
            f"claude call exceeded {timeout}s and was killed", returncode=None
        ) from None
    except asyncio.CancelledError:
        # The caller was stopped (a child reaped mid-harness): nothing it started outlives it.
        await end_group(proc)
        raise

    result = ClaudeResult(
        stdout=out.decode(errors="replace"),
        stderr=err.decode(errors="replace"),
        returncode=proc.returncode if proc.returncode is not None else -1,
    )
    if check and result.returncode != 0:
        tail = result.stderr.strip().splitlines()[-8:]
        raise ClaudeCliError(
            f"claude exited {result.returncode}: {' | '.join(tail) or '<no stderr>'}",
            returncode=result.returncode,
            stderr=result.stderr,
        )
    return result

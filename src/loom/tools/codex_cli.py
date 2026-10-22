"""``codex-cli`` subprocess primitive — run the Codex CLI, capture the result.

One tiny, deterministic wrapper with two consumers: the inference transport
(:mod:`loom.inference.codex`) and the future M2 ``codex-chat-scrape`` adapter.
It knows how to *invoke* the binary and report what happened; it attaches no
meaning to the arguments — callers own their own flags.

Known constraint (verified upstream, accepted): the Codex CLI does **not**
surface rate-limit headers, so no budget/rate accounting happens at this layer —
budget is estimated elsewhere. Do not add a tracker here.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Mapping, Sequence

from ..errors import LoomError
from ..util.procgroup import end_group


class CodexCliError(LoomError):
    """The CLI ran and failed (non-zero exit)."""

    def __init__(self, message: str, *, returncode: int | None = None, stderr: str = "") -> None:
        super().__init__(message)
        self.returncode = returncode
        self.stderr = stderr


class CodexCliNotFound(CodexCliError):
    """The binary is not on PATH (or the given path does not exist)."""


class CodexCliTimeout(CodexCliError):
    """The CLI exceeded the caller's deadline and was killed. ``stdout`` and ``stderr``
    hold what it had printed by then: a ``--json`` run has named its thread by the first line."""

    def __init__(self, message: str, *, returncode: int | None = None, stderr: str = "", stdout: str = "") -> None:
        super().__init__(message, returncode=returncode, stderr=stderr)
        self.stdout = stdout


@dataclass(frozen=True)
class CodexResult:
    """What one invocation produced. ``stderr`` is kept even on success —
    it is where the CLI logs, and callers may want it as raw signal."""

    stdout: str
    stderr: str
    returncode: int


async def run_codex(
    args: Sequence[str],
    *,
    stdin: str | None = None,
    binary: str = "codex",
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
    check: bool = True,
) -> CodexResult:
    """Run ``<binary> <args...>``, optionally feeding ``stdin``, and return the result.

    ``env``, when given, *replaces* the child environment (pass an amended copy of
    ``os.environ`` to extend instead). With ``check`` (default) a non-zero exit
    raises :class:`CodexCliError` carrying a stderr excerpt; ``check=False`` hands
    the failure back in the :class:`CodexResult` for callers that triage themselves.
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
        raise CodexCliNotFound(
            f"codex binary {binary!r} not found; install codex-cli or pass `binary=`"
        ) from exc

    out, err = bytearray(), bytearray()

    async def pump(stream: asyncio.StreamReader, sink: bytearray) -> None:
        while chunk := await stream.read(65536):
            sink += chunk

    async def feed() -> None:
        if stdin is None:
            return
        try:
            proc.stdin.write(stdin.encode())
            await proc.stdin.drain()
            proc.stdin.close()
        except (BrokenPipeError, ConnectionResetError):
            pass  # the child exited before reading its prompt; its exit status says why

    try:
        await asyncio.wait_for(
            asyncio.gather(feed(), pump(proc.stdout, out), pump(proc.stderr, err), proc.wait()),
            timeout=timeout,
        )
    except TimeoutError:
        await end_group(proc)
        raise CodexCliTimeout(
            f"codex call exceeded {timeout}s and was killed",
            returncode=None,
            stderr=err.decode(errors="replace"),
            stdout=out.decode(errors="replace"),
        ) from None
    except asyncio.CancelledError:
        # The caller was stopped (a child reaped mid-harness): nothing it started outlives it.
        await end_group(proc)
        raise

    result = CodexResult(
        stdout=out.decode(errors="replace"),
        stderr=err.decode(errors="replace"),
        returncode=proc.returncode if proc.returncode is not None else -1,
    )
    if check and result.returncode != 0:
        tail = result.stderr.strip().splitlines()[-8:]
        raise CodexCliError(
            f"codex exited {result.returncode}: {' | '.join(tail) or '<no stderr>'}",
            returncode=result.returncode,
            stderr=result.stderr,
        )
    return result

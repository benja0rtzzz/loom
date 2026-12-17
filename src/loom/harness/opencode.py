"""OpenCode (``loom-code``) as a harness: ``loom-code run`` in a workspace, under Loom's policy.

The bound is the policy IR: :func:`loom.delegated.ir.compile_ir` compiles the bundle's
coding capability once, and each run writes that IR into its run dir as ``ir.json`` for the
CLI to enforce. The CLI gets the task, the workspace and the run dir, and prints one JSON
line ``{session, message, usage}`` and exits 0, or ``{error, session}`` and exits 1. It
never commits; Loom reads the change from git after the run, as for the other harnesses.

A run resumes with ``--session`` when the job carries one, so the run dir must outlive the
run: it is the CLI's state as well as the IR's home, and the harness never deletes it. The run's
stdout and stderr go to ``reply.out`` and ``run.err`` in that dir, not to pipes, and its pid to
``run.pid``, so the next start can read the reply or find the process a crash left (ADR 0016
rule 5, ``delegated/run.py:resume_runs``). A stop ends the run's process group, unrecorded.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import threading
from pathlib import Path
from typing import Any, Mapping

from ..contracts.bundle import Bundle
from ..delegated.ir import compile_ir
from ..tools.git import GitError, require_worktree, staged_change
from ..util.procgroup import end_group
from .types import (
    Harness,
    HarnessResult,
    HarnessRun,
    HarnessRunFailed,
    HarnessUnavailable,
    HarnessUsage,
    TokenUsage,
)


#: The files a run leaves in its run dir: its reply line and stderr, its pid while it lives, and its task.
REPLY_FILE, ERR_FILE, PID_FILE, TASK_FILE = "reply.out", "run.err", "run.pid", "task.txt"
#: How often a run checks whether Loom is shutting down (seconds).
STOP_POLL = 0.2


def last_reply(stdout: str) -> dict[str, Any] | None:
    """The last JSON object among stdout's lines; a line that is not JSON (a log line) is skipped."""
    found: dict[str, Any] | None = None
    for line in stdout.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            found = value
    return found


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _usage(report: object) -> HarnessUsage | None:
    """The CLI's usage object as ``HarnessUsage``: its counts, and the object verbatim as ``report``."""
    if report is None:
        return None
    if not isinstance(report, dict):
        raise ValueError(f"usage is not an object: {report!r}")
    tokens = TokenUsage(
        prompt_tokens=_count(report.get("input_tokens")),
        completion_tokens=_count(report.get("output_tokens")),
        total_tokens=_count(report.get("total_tokens")),
    )
    return HarnessUsage(tokens=tokens, report=dict(report))


def reply_of(
    stdout: str, stderr: str, returncode: int | None, *, session: str | None
) -> tuple[str, str, HarnessUsage | None]:
    """The session, message and usage of a finished run's reply (the last JSON line of `stdout`), or
    `HarnessRunFailed`. `returncode` is None for a run Loom resumed after a restart: its exit status is not
    Loom's to read, so the reply alone decides."""
    body = last_reply(stdout)
    if body is None:
        tail = (stderr.strip() or stdout.strip()).splitlines()[-8:]
        exited = f"exited {returncode}" if returncode is not None else "ended"
        raise HarnessRunFailed(
            f"loom-code {exited} with no JSON reply line: {' | '.join(tail) or '<no output>'}",
            session=session,
        )
    named = body["session"] if isinstance(body.get("session"), str) and body["session"] else session
    if "error" in body or (returncode is not None and returncode != 0):
        reason = body.get("error", f"exit {returncode}")
        raise HarnessRunFailed(f"loom-code run failed: {reason}", session=named)
    if not isinstance(body.get("session"), str) or not body["session"]:
        raise HarnessRunFailed(f"loom-code reply named no session: {body!r}", session=session)
    message = body.get("message")
    if not isinstance(message, str):
        raise HarnessRunFailed(f"loom-code reply had no text 'message' field: {body!r}", session=named)
    try:
        usage = _usage(body.get("usage"))
    except ValueError as exc:
        raise HarnessRunFailed(f"loom-code reply malformed: {exc}", session=named) from exc
    return named, message, usage


class OpenCodeHarness(Harness):
    """One ``loom-code run`` per :meth:`run`, its IR compiled from ``bundle``'s ``method``.

    ``run_dir`` is the durable folder the CLI keeps its state in; ``lease`` and ``loom`` are
    the runtime's to hold and go into the IR as :func:`compile_ir` takes them.
    """

    def __init__(
        self,
        *,
        bundle: Bundle,
        method: str,
        lease: Mapping[str, Any],
        loom: Mapping[str, Any],
        run_dir: Path,
        binary: str = "loom-code",
        env: Mapping[str, str] | None = None,
        timeout: float | None = 1800.0,
        stopping: threading.Event | None = None,
        base_dir: Path | None = None,
    ) -> None:
        self.run_dir = Path(run_dir).resolve()
        self.stopping = stopping  # set while Loom shuts down: the run then ends unrecorded, for the next start to resume
        self.binary = binary
        self.env = env
        self.timeout = timeout
        self.ir = compile_ir(bundle, method, lease=dict(lease), loom=dict(loom), base_dir=base_dir)

    def _env(self) -> dict[str, str]:
        return dict(self.env) if self.env is not None else dict(os.environ)

    async def probe(self) -> None:
        if shutil.which(self.binary, path=self._env().get("PATH")) is None:
            raise HarnessUnavailable(
                f"loom-code binary {self.binary!r} not found on PATH; install loom-code yourself "
                "(Loom does not install or manage it) and re-run"
            )

    async def _wait_for_exit(self, proc: asyncio.subprocess.Process) -> bool:
        """Wait until `proc` exits, or until its bound passes (True), or until Loom starts shutting down (`stopping`,
        checked every STOP_POLL seconds): the caller ends the group then, so the wait returns at once for either."""
        loop = asyncio.get_running_loop()
        give_up = None if self.timeout is None else loop.time() + self.timeout
        waiter = asyncio.ensure_future(proc.wait())
        try:
            while not waiter.done() and not (self.stopping is not None and self.stopping.is_set()):
                left = STOP_POLL if give_up is None else min(STOP_POLL, give_up - loop.time())
                if left <= 0:
                    return True
                await asyncio.wait({waiter}, timeout=left)
            return False
        finally:
            waiter.cancel()

    async def run(self, job: HarnessRun) -> HarnessResult:
        workspace = job.workspace.resolve()
        await require_worktree(workspace)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        ir_path = self.run_dir / "ir.json"
        ir_path.write_text(json.dumps(self.ir, sort_keys=True))
        (self.run_dir / TASK_FILE).write_text(job.task)
        argv = [
            self.binary, "run",
            "--ir", str(ir_path),
            "--task", job.task,
            "--workspace", str(workspace),
            "--run-dir", str(self.run_dir),
            *(["--session", job.session] if job.session else []),
        ]
        # Output goes to files, not pipes: a run that outlives Loom keeps its reply where the next Loom reads it.
        reply_path, err_path = self.run_dir / REPLY_FILE, self.run_dir / ERR_FILE
        try:
            with reply_path.open("wb") as out, err_path.open("wb") as err:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=out,
                    stderr=err,
                    cwd=str(self.run_dir),
                    env=self._env(),
                    start_new_session=True,  # its own process group: `end_group` ends it and what it started
                )
        except FileNotFoundError as exc:
            raise HarnessUnavailable(f"loom-code binary {self.binary!r} not found on PATH") from exc
        (self.run_dir / PID_FILE).write_text(str(proc.pid))
        try:
            timed_out = await self._wait_for_exit(proc)
        except asyncio.CancelledError:
            await end_group(proc)
            raise
        if self.stopping is not None and self.stopping.is_set():
            # Loom is shutting down: the run ends with it, unrecorded, whether the stop killed it or it exited on the signal.
            await end_group(proc)
            raise asyncio.CancelledError()
        if timed_out:
            await end_group(proc)
            raise HarnessRunFailed(
                f"loom-code run exceeded {self.timeout}s and was killed", session=job.session
            )
        # The run exited and its reply is read next: a child it started and did not end stays in the group, so end the
        # group here too, or that child outlives the reply it was started for.
        await end_group(proc)

        returncode = proc.returncode if proc.returncode is not None else -1
        session, message, usage = reply_reading(reply_path, err_path, returncode, job.session)
        try:
            change = await staged_change(workspace)
        except GitError as exc:  # the run happened: a failed run that carries its session, so the next call resumes it
            raise HarnessRunFailed(
                f"loom-code ran, but reading its change from git failed: {exc}", session=session
            ) from exc
        return HarnessResult(session=session, change=change, message=message, usage=usage)


def reply_reading(
    reply_path: Path, err_path: Path, returncode: int | None, session: str | None
) -> tuple[str, str, HarnessUsage | None]:
    """`reply_of` over a run's files in its run dir: the reply in `reply.out`, the errors in `run.err`."""
    stdout = reply_path.read_text(errors="replace") if reply_path.exists() else ""
    stderr = err_path.read_text(errors="replace") if err_path.exists() else ""
    return reply_of(stdout, stderr, returncode, session=session)

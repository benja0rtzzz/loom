"""The built-in delegating handler: one coding task run by OpenCode (``loom-code``) under Loom's policy (ADR 0016).

A bundle binds it as ``handler: loom.delegated.run:code`` on a ``workspace: true`` capability that declares
``tools``. The executor calls it as ``code(task, workspace=<folder>, delegation=<Delegation>)`` (a Loom action:
validate, approve, execute, ledger), and it issues the run's lease and bearer token, compiles the policy IR
(`OpenCodeHarness`), and runs the CLI in the workspace under a session Loom minted. The result is recorded as the
executed action. The model key comes from the bundle's `inference.secret_ref` when it has one, never from the
server's environment.

A run Loom stops is resumed, not abandoned: its run dir keeps the session, workspace and task, and the next start
(`resume_runs`) continues the same session under the same lease, then records the run once (ADR 0016 rule 5).
"""

from __future__ import annotations

import asyncio
import ctypes
import ctypes.util
import fcntl
import logging
import os
import signal
import sqlite3
import struct
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

from ..errors import LoomError
from ..harness import HarnessError, HarnessRun, HarnessRunFailed
from ..harness.opencode import ERR_FILE, PID_FILE, REPLY_FILE, TASK_FILE, OpenCodeHarness, last_reply, reply_reading
from ..secrets import SecretResolutionError
from ..util.time import now_utc, to_utc_iso
from .context import Delegation, run_dir_for
from .escalation import run_caller_id
from .leases import Lease, LeaseStore

__all__ = ["LEASE_TTL", "MODEL_KEY_ENV", "TOKEN_ENV", "RunBusy", "RunNotRecorded", "code", "resume_runs"]

log = logging.getLogger(__name__)

#: A lease outlives one run: OpenCode's own bound is 1800 s, and a lease that expired mid-run would be refused.
LEASE_TTL = timedelta(hours=1)
#: The environment variable the CLI reads the run's bearer token from (the IR's `loom.token_env`).
TOKEN_ENV = "LOOM_CODE_TOKEN"
#: The environment variable loom-code reads the model key from; it puts the key into OpenCode's provider config.
MODEL_KEY_ENV = "LOOM_MODEL_KEY"
#: The files a run dir keeps beside the harness's own: the session the CLI resumes, the workspace it works in, the
#: proposal whose execution started it (resume closes that proposal's audit row), the lock a live Loom holds while it
#: runs, and the `done` marker written once the run's record is stored.
SESSION_FILE, WORKSPACE_FILE, PROPOSAL_FILE, LOCK_FILE, DONE_FILE = "session.txt", "workspace.txt", "proposal.txt", "run.lock", "done"
#: How long a leftover process gets to exit after its kill before the resume gives up on this start (seconds).
LEFTOVER_WAIT = 5.0
#: The sysctl names macOS answers a process's arguments under (`sys/sysctl.h`: CTL_KERN, KERN_PROCARGS2).
_CTL_KERN, _KERN_PROCARGS2 = 1, 49
_REVOKED = "the lease was revoked before the run ended after Loom restarted"


def _run_env(delegation: Delegation) -> dict[str, str]:
    """The environment loom-code runs in. With `inference.secret_ref` set, the model key is resolved from Loom's
    secret store and passed as `LOOM_MODEL_KEY`, and the provider's own variable (`<PROVIDER>_API_KEY`, as
    `inference/transport.py` names it) is removed, so the key sits in no other variable. Unset, the server's
    environment passes through. A key that does not resolve raises before a lease or a token exists."""
    env = dict(os.environ)
    inference = delegation.bundle.inference
    if inference.secret_ref is None:
        return env
    try:
        key = delegation.secrets.resolve(inference.secret_ref)
    except SecretResolutionError as exc:
        raise SecretResolutionError(f"the model key {inference.secret_ref!r} did not resolve: {exc}") from None
    env.pop(f"{inference.provider.upper()}_API_KEY", None)
    env[MODEL_KEY_ENV] = key
    return env


class RunNotRecorded(LoomError):
    """The push adapter refused a run's record, so the run is not kept in the ledger's observations (ADR 0016 rule 5)."""


class RunBusy(LoomError):
    """Another live Loom holds the run dir's lock: that Loom resumes the run, not this one."""


class _NotStarted(LoomError):
    """A resume stopped before anything was recorded (a leftover would not die, a key does not resolve): the run stays
    pending for the next start, its proposal open."""


@contextmanager
def _held(run_dir: Path) -> Iterator[None]:
    """Hold the run dir's lock for one call: a second live Loom cannot take the run over while this one has it
    (ADR 0016 rule 5). The lock is the open file's, so it ends with the process that holds it."""
    with (run_dir / LOCK_FILE).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RunBusy(f"the run in {run_dir} is held by another Loom") from None
        yield


async def _record(
    delegation: Delegation, lease_id: str, task: str, *, ok: bool, session: str | None,
    usage: dict[str, Any] | None, error: str | None,
) -> None:
    """Hand the run's one record to the push adapter through the ingest `POST /observations` runs. Its key is the
    lease's, so a resend lands once; a refusal raises, since a run that is not recorded must not pass unrecorded."""
    record: dict[str, Any] = {
        "type": "action", "key": f"run:{lease_id}", "method": delegation.method, "outcome": "success" if ok else "failure",
        "task": task, "session": session, "lease_id": lease_id, "usage": usage,
    }
    if error is not None:
        record["error"] = error
    outcome_of = (await delegation.ingest(delegation.push_adapter, [record])).records[0]
    if outcome_of.status != "stored":
        raise RunNotRecorded(f"the run's record was refused: {outcome_of.reason}")


async def _end(
    delegation: Delegation, lease_id: str, run_dir: Path, task: str, *, ok: bool, session: str | None,
    usage: dict[str, Any] | None, error: str | None,
) -> None:
    """A run's one record, then its `done` marker, then its token and lease taken back. A record the push adapter
    refuses raises before anything is taken back, so the run stays for the next start to record (ADR 0016 rule 5).
    One place decides how a run ends."""
    await _record(delegation, lease_id, task, ok=ok, session=session, usage=usage, error=error)
    (run_dir / DONE_FILE).write_text(lease_id)
    delegation.revoke_token(run_caller_id(lease_id))
    delegation.leases.revoke(lease_id)


async def code(
    task: str, *, workspace: Path, delegation: Delegation, proposal_id: str | None = None,
) -> dict[str, Any]:
    """Run `task` in `workspace` (a git worktree) under a fresh lease for `delegation.method`, in a session Loom mints
    now. Its one record is written whether the run succeeds or raises, and the failure is raised after it. A cancel
    from Loom's own bound (the executor's handler timeout) ends the run and records its failure. A stop (Loom shutting
    down, `delegation.stopping` set) ends the run unrecorded: its lease and run dir stay, and `resume_runs` continues
    it at the next start. `proposal_id` is the proposal this run answers; it goes into the run dir for resume to close."""
    env = _run_env(delegation)
    lease = delegation.leases.issue_lease(delegation.method, LEASE_TTL)
    run_dir = run_dir_for(delegation.run_root, lease.id)
    run_dir.mkdir(parents=True, exist_ok=True)
    with _held(run_dir):
        return await _execute(
            delegation, lease, env, run_dir, task=task, workspace=workspace,
            session=f"ses_{uuid.uuid4().hex}", proposal=proposal_id,
        )


async def _execute(
    delegation: Delegation, lease: Lease, env: dict[str, str], run_dir: Path, *,
    task: str, workspace: Path, session: str, proposal: str | None = None,
) -> dict[str, Any]:
    """Run the CLI once for `lease` in `session` and record its outcome. The token is minted here, for this lease's
    epoch. Shared by a first start (`code`) and a resume (`_resume_run`)."""
    token = delegation.mint_token(run_caller_id(lease.id))
    try:
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / SESSION_FILE).write_text(session)
        (run_dir / WORKSPACE_FILE).write_text(str(workspace))
        if proposal is not None:
            (run_dir / PROPOSAL_FILE).write_text(proposal)
        harness = OpenCodeHarness(
            bundle=delegation.bundle,
            method=delegation.method,
            lease={"id": lease.id, "epoch": lease.epoch, "expires_at": to_utc_iso(lease.expires_at)},
            loom={"url": delegation.loom_url, "adapter": delegation.push_adapter, "token_env": TOKEN_ENV},
            run_dir=run_dir,
            env={**env, TOKEN_ENV: token},
            stopping=delegation.stopping,
            base_dir=delegation.base_dir,
        )
        result = await harness.run(HarnessRun(task=task, workspace=workspace, session=session))
    except asyncio.CancelledError:
        if not delegation.stopping.is_set():  # Loom's own bound ended the run: its failure is recorded
            await _end(delegation, lease.id, run_dir, task, ok=False, session=None, usage=None, error="the run was cancelled")
        raise
    except Exception as exc:
        session_named = exc.session if isinstance(exc, HarnessError) else None
        await _end(delegation, lease.id, run_dir, task, ok=False, session=session_named, usage=None, error=str(exc))
        raise
    usage = result.usage.report if result.usage is not None else None
    await _end(delegation, lease.id, run_dir, task, ok=True, session=result.session, usage=usage, error=None)
    return {"session": result.session, "message": result.message, "usage": usage, "lease_id": lease.id}


def _text(path: Path) -> str:
    return path.read_text() if path.exists() else ""


def _alive(pid: int) -> bool:
    """Whether a process with this pid exists. A pid another user owns counts as alive: its signal is refused, not missing."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _command_line(pid: int) -> str:
    """The command line of process `pid` as one string, "" when it cannot be read. Read from the kernel, not `ps`: a
    sandboxed Loom may not run `ps`. macOS answers `KERN_PROCARGS2`; Linux has the same text under /proc."""
    proc_cmdline = Path("/proc") / str(pid) / "cmdline"
    if proc_cmdline.exists():
        return proc_cmdline.read_bytes().replace(b"\0", b" ").decode(errors="replace")
    libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.dylib", use_errno=True)
    mib = (ctypes.c_int * 3)(_CTL_KERN, _KERN_PROCARGS2, pid)
    size = ctypes.c_size_t(0)
    if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0 or size.value == 0:
        return ""
    buf = ctypes.create_string_buffer(size.value)
    if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
        return ""
    data = buf.raw[: size.value]
    argc = struct.unpack("i", data[:4])[0]  # argc, then the exec path, NUL padding, then argc NUL-ended arguments
    args = data[4:].split(b"\0", 1)[1].lstrip(b"\0").split(b"\0")[:argc]
    return " ".join(arg.decode(errors="replace") for arg in args)


def _is_this_run(pid: int, run_dir: Path) -> bool:
    """Whether `pid`'s command line names this run dir: the CLI a crashed Loom started for it, and no other process the
    pid may have been reused for (ADR 0016 rule 5)."""
    return str(run_dir.resolve()) in _command_line(pid)


async def _stop_leftover(run_dir: Path) -> None:
    """Kill the process an earlier Loom left in this run dir, if it is still going and is this run's. Any other pid is
    never signalled, and a reply already in the run dir stands whatever pid it names (ADR 0016 rule 5)."""
    pid_text = _text(run_dir / PID_FILE).strip()
    if not pid_text.isdigit() or not _alive(int(pid_text)):
        return
    pid = int(pid_text)
    if not _is_this_run(pid, run_dir):
        return
    try:
        os.killpg(pid, signal.SIGKILL)  # its own group: `OpenCodeHarness.run` starts it in a session of its own
    except ProcessLookupError:
        pass
    loop = asyncio.get_running_loop()
    give_up = loop.time() + LEFTOVER_WAIT
    while _alive(pid):
        if loop.time() >= give_up:
            raise RuntimeError(f"the leftover process {pid} of the run did not exit after its kill")
        await asyncio.sleep(0.05)


async def _finish_from_reply(delegation: Delegation, lease_id: str, run_dir: Path, task: str) -> dict[str, Any]:
    """A run that ended while Loom was down: its record from the reply its process left in the run dir. The CLI does not
    run again, since the run already ended."""
    try:
        session, message, usage = reply_reading(run_dir / REPLY_FILE, run_dir / ERR_FILE, None, None)
    except HarnessRunFailed as exc:
        await _end(delegation, lease_id, run_dir, task, ok=False, session=exc.session, usage=None, error=str(exc))
        raise
    report = usage.report if usage is not None else None
    await _end(delegation, lease_id, run_dir, task, ok=True, session=session, usage=report, error=None)
    return {"session": session, "message": message, "usage": report, "lease_id": lease_id}


async def _resume_run(delegation: Delegation, lease_id: str, run_dir: Path, task: str) -> dict[str, Any]:
    """Continue one run an earlier Loom left, under its lease renewed to a new epoch (so a leftover process is refused),
    with a fresh token, and record it once. A lease revoked on purpose records a failure instead of resuming."""
    try:
        env = _run_env(delegation)  # a model key that no longer resolves leaves the run for a later start, as at a first start
        await _stop_leftover(run_dir)
    except (SecretResolutionError, RuntimeError) as exc:
        raise _NotStarted(str(exc)) from exc
    lease = delegation.leases.renew(lease_id, LEASE_TTL)
    if lease is None:
        await _end(delegation, lease_id, run_dir, task, ok=False, session=None, usage=None, error=_REVOKED)
        raise HarnessRunFailed(_REVOKED)
    if last_reply(_text(run_dir / REPLY_FILE)) is not None:
        return await _finish_from_reply(delegation, lease_id, run_dir, task)
    session, workspace = _text(run_dir / SESSION_FILE).strip(), _text(run_dir / WORKSPACE_FILE).strip()
    if not session or not workspace:
        error = "the run has no session or workspace to resume after Loom restarted"
        await _end(delegation, lease_id, run_dir, task, ok=False, session=None, usage=None, error=error)
        raise HarnessRunFailed(error)
    delegation.revoke_token(run_caller_id(lease_id))  # the token of the stopped run, if it was not taken back
    return await _execute(delegation, lease, env, run_dir, task=task, workspace=Path(workspace), session=session)


async def _resume_one(
    delegation: Delegation, lease_id: str, run_dir: Path,
    close_proposal: Callable[[str, str, dict[str, Any] | None, str | None], object] | None, method: str,
) -> None:
    """Resume one run dir and close its proposal the way the executor would have: a recorded outcome closes it, a refused
    record leaves it open for the next start. `method` is the lease's capability, which the close checks the result against."""
    task = _text(run_dir / TASK_FILE)
    proposal = _text(run_dir / PROPOSAL_FILE).strip() or None
    try:
        with _held(run_dir):
            result = await _resume_run(delegation, lease_id, run_dir, task)
    except RunBusy:
        log.info("the run %s is held by another Loom; that Loom resumes it", lease_id)
        return
    except _NotStarted as exc:
        log.warning("the run %s was left for the next start: %s", lease_id, exc)
        return
    except (asyncio.CancelledError, RunNotRecorded):
        raise
    except Exception as exc:  # its failure is recorded: close the proposal with it
        if proposal is not None and close_proposal is not None:
            close_proposal(proposal, method, None, str(exc))
        return
    if proposal is not None and close_proposal is not None:
        close_proposal(proposal, method, result, None)


def resume_runs(
    delegation_for: Callable[[str], Delegation], leases: LeaseStore, run_root: Path, *,
    close_proposal: Callable[[str, str, dict[str, Any] | None, str | None], object] | None = None,
) -> list[asyncio.Task[None]]:
    """Start, on the running loop, one background task per run dir that holds a task and no `done` marker: a run an
    earlier Loom left when it stopped or crashed (ADR 0016 rule 5). Each resumes under its lease, live or expired
    (`_resume_run`), and records once under the lease's key. `close_proposal(proposal_id, method, result, error)` writes the
    proposal's terminal audit row (the executor's own writer). Startup does not wait for the tasks; the caller cancels
    them on shutdown, and a resume a shutdown cut short is taken up again by the next start. A store with no lease table
    yet holds no run to resume."""
    if not run_root.is_dir():
        return []
    tasks: list[asyncio.Task[None]] = []
    for run_dir in sorted(p for p in run_root.iterdir() if p.is_dir()):
        if not (run_dir / TASK_FILE).is_file() or (run_dir / DONE_FILE).exists():
            continue
        try:
            lease = leases.read(run_dir.name)
        except sqlite3.OperationalError:
            return tasks  # no lease table yet: no run to resume
        if lease is None:
            log.warning("run dir %s names no lease; left as it is", run_dir)
            continue
        delegation = delegation_for(lease.capability)

        async def resume(
            lease_id: str = lease.id, run_dir: Path = run_dir, delegation: Delegation = delegation,
            method: str = lease.capability,
        ) -> None:
            try:
                await _resume_one(delegation, lease_id, run_dir, close_proposal, method)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — a background run's failure is logged, not lost, and the run stays for a retry
                log.exception("resuming the run of lease %s failed", lease_id)

        tasks.append(asyncio.create_task(resume(), name=f"resume-run-{lease.id}"))
    return tasks

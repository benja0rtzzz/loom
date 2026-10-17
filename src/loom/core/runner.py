"""Running a child: the runner interface and its two implementations (DESIGN.md §10).

A parent never holds a child, only a `Runner` and the opaque handle it gave back. The
`ProcessRunner` starts one OS process per child (`python -m loom.core.child`), so a crash
in a child takes nothing of its parent's down, and a handle names that process well
enough for a *restarted* parent to find it again: liveness is asked of the runner, from
the operating system, never remembered by the parent (ADR 0007 §2, lineage). A child is
named by its lock file alone, which the parent locks before the child exists and hands it
down, so there is no instant at which a child runs that a lineage row written first could
not find (`Runner.locate`). The `InProcessRunner` serves a child's app inside this process
for tests; it isolates nothing.

What crosses to a child is one JSON `Launch` on its stdin, once, and from then on only its
own Agent API (`POST /observations`, `POST /cycles`): no shared memory, store or file.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import time
import uuid
import warnings
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
from pydantic import BaseModel, ConfigDict, Field

from ..errors import LoomError
from ..tools.children import PARENT_ADAPTER_ENV, PARENT_API_ENV

if TYPE_CHECKING:
    from fastapi import FastAPI

    from ..storage.backend import StorageBackend

__all__ = [
    "InProcessRunner", "Launch", "ParentLink", "ProcessRunner", "Runner", "RunnerError", "Started",
    "PARENT_ADAPTER_ENV", "PARENT_API_ENV", "child_env",
]

LOCK_NAME = "child.lock"
LOG_NAME = "child.log"


class RunnerError(LoomError):
    """A child could not be started, or would not stop."""


class ParentLink(BaseModel):
    """Where a child reports back: its parent's Agent API address and the `trigger: push`
    adapter there that takes its results as observations."""

    model_config = ConfigDict(extra="forbid")

    api: str
    adapter: str


class Launch(BaseModel):
    """Everything a runner hands one child, as JSON, once. `bundle` is the composed child
    bundle (the parent's restrictions applied, its own store placed) in wire form, and
    `source_dir` the folder its own file sits in, where the child's children resolve.
    `depth_remaining` is how many generations the parent allows below the child, before the
    child's own `agents.max_depth` is composed in."""

    model_config = ConfigDict(extra="forbid")

    alias: str
    instance: str
    bundle: dict[str, Any]
    source_dir: str
    depth_remaining: int = Field(ge=0)
    parent: ParentLink | None = None


@dataclass(frozen=True)
class Started:
    """A running child: the runner's opaque `handle` (what a lineage row keeps) and the
    address of its Agent API."""

    handle: str
    api: str


class Runner(ABC):
    """How a child comes to run, is asked about, spoken to and stopped."""

    def locate(self, workdir: Path) -> str:
        """The handle a child started in `workdir` is found by, known before it starts, so the
        supervisor can write its lineage row first and replace this with the handle `start`
        returns. A runner that can name the child before it exists returns that very handle from
        `start` too (`ProcessRunner`: the lock file); the default names the folder only."""
        return json.dumps({"workdir": str(workdir)})

    @abstractmethod
    async def start(self, launch: Launch, *, workdir: Path) -> Started:
        """Start the child and return once its Agent API answers `/health`. `workdir` is the
        child's own folder, where the runner may keep what it needs to find the child again.
        Raises `RunnerError` when the child does not come up, leaving nothing running."""

    @abstractmethod
    async def alive(self, handle: str) -> bool:
        """Whether the child `handle` names is running now. Asked of the system the child
        runs on, from the handle alone, so it holds after the parent that started the child is gone."""

    @abstractmethod
    async def stop(self, handle: str) -> int | None:
        """Stop the child and return its exit code when known. Stopping one that is not
        running is not an error. Raises `RunnerError` when it is still running after being killed."""

    @abstractmethod
    def client(self, handle: str, api: str) -> httpx.AsyncClient:
        """A client of the child's Agent API, which the caller closes."""


def child_env(parent: ParentLink | None) -> dict[str, str]:
    """The environment a child starts with: this process's, except for the parent link, which is
    the child's own parent's or none. One inherited from this process's own parent would point
    a grandchild's reports at its grandparent."""
    env = {k: v for k, v in os.environ.items() if k not in (PARENT_API_ENV, PARENT_ADAPTER_ENV)}
    if parent is not None:
        env[PARENT_API_ENV], env[PARENT_ADAPTER_ENV] = parent.api, parent.adapter
    return env


def _lock_held(path: str) -> bool:
    """Whether some process holds the flock on `path`: the OS drops it when its holder dies,
    a crash included, and a recycled pid cannot hold it, so the child's liveness is exactly
    that of the process that took it (the cycle lock's own trick, `storage/cycle_lock.py`)."""
    import fcntl

    try:
        fd = os.open(path, os.O_RDWR)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)  # closing drops a lock this call took
    return False


def _reap_zombie(pid: int) -> int | None:
    """The exit code of `pid` when it is our own child and has ended, else `None` (not our
    child, still running, or already reaped)."""
    try:
        done, status = os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        return None
    return os.waitstatus_to_exitcode(status) if done == pid else None


def _recorded_pid(lock: str) -> int | None:
    """The pid written in the lock file (by the parent that started the child, and again by the
    child), for a handle that names the child by its lock alone."""
    try:
        text = Path(lock).read_text().strip()
    except OSError:
        return None
    return int(text) if text.isdigit() else None


class ProcessRunner(Runner):
    """One OS process per child, in a session of its own so a signal to the parent does not
    reach it, serving its Agent API on a loopback socket the parent bound before the start (no
    port race) and passed down. The parent also locks the child's lock file before the start and
    hands the locked descriptor down, so the child is alive to `alive` from the moment it exists,
    whether or not its parent lives on. The handle is the lock file, and the child's pid once known."""

    def __init__(self, *, start_timeout: float = 60.0, grace: float = 5.0) -> None:
        self._start_timeout = start_timeout
        self._grace = grace

    def locate(self, workdir: Path) -> str:
        return json.dumps({"lock": str(workdir / LOCK_NAME)})

    async def start(self, launch: Launch, *, workdir: Path) -> Started:
        try:
            import fcntl
        except ImportError as exc:  # POSIX only, as the cycle lock: refused, never run unguarded
            raise RunnerError(f"a child process needs fcntl, which this platform ({sys.platform}) lacks") from exc
        workdir.mkdir(parents=True, exist_ok=True)
        lock_path, log_path = workdir / LOCK_NAME, workdir / LOG_NAME
        env = child_env(launch.parent)
        lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RunnerError(f"a child already runs in {workdir}: its lock is held") from exc
            sock.bind(("127.0.0.1", 0))
            sock.listen(128)
            port = sock.getsockname()[1]
            with open(log_path, "ab") as log:
                proc = subprocess.Popen(
                    [sys.executable, "-m", "loom.core.child", "--fd", str(sock.fileno()), "--lock-fd", str(lock_fd)],
                    stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT, env=env,
                    pass_fds=(sock.fileno(), lock_fd), start_new_session=True,
                )
            os.ftruncate(lock_fd, 0)  # a persistent child's folder holds its predecessor's pid
            os.pwrite(lock_fd, str(proc.pid).encode(), 0)
        finally:
            sock.close()  # the child holds its own descriptor; connections queue on it meanwhile
            os.close(lock_fd)  # and so does the lock: the child's copy keeps it held, its death drops it
        assert proc.stdin is not None
        try:
            proc.stdin.write(launch.model_dump_json().encode())
            proc.stdin.close()
        except OSError:
            pass  # the child already ended: the wait below reports why
        api = f"http://127.0.0.1:{port}"
        handle = json.dumps({"pid": proc.pid, "lock": str(lock_path)})
        try:
            await self._await_health(proc, api, log_path)
        except BaseException:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5)
            raise
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            del proc  # the child outlives this call on purpose: it is found again by its lock, not by this object
        return Started(handle=handle, api=api)

    async def _await_health(self, proc: subprocess.Popen, api: str, log_path: Path) -> None:
        deadline = time.monotonic() + self._start_timeout
        async with httpx.AsyncClient(trust_env=False) as probe:
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RunnerError(
                        f"child exited with code {proc.returncode} before it answered /health:\n{_tail(log_path)}"
                    )
                try:
                    # A connection to the bound socket waits in its queue until the child serves,
                    # so a probe is bounded by what is left of the deadline, never by its own timeout.
                    left = max(deadline - time.monotonic(), 0.01)
                    if (await probe.get(f"{api}/health", timeout=min(2.0, left))).status_code == 200:
                        return
                except httpx.TransportError:
                    pass
                await asyncio.sleep(0.05)
        raise RunnerError(f"child did not answer /health within {self._start_timeout}s:\n{_tail(log_path)}")

    async def alive(self, handle: str) -> bool:
        info = json.loads(handle)
        if "pid" in info:  # a child this process started: reap it if it ended, so none lingers as a zombie
            _reap_zombie(info["pid"])
        return _lock_held(info["lock"])

    async def stop(self, handle: str) -> int | None:
        info = json.loads(handle)
        lock = info["lock"]
        if not _lock_held(lock):
            return _reap_zombie(info["pid"]) if "pid" in info else None
        pid = info.get("pid") or await self._await_recorded_pid(lock)
        # Its whole process group (it leads one): whatever the child started goes with it.
        await self._signal_group(pid, signal.SIGTERM, self._grace, lock)
        if _lock_held(lock):
            await self._signal_group(pid, signal.SIGKILL, 5.0, lock)
        if _lock_held(lock):
            raise RunnerError(f"child {pid} is still running after SIGKILL")
        return _reap_zombie(pid)

    @staticmethod
    async def _await_recorded_pid(lock: str) -> int:
        """The pid of a child found by its lock alone, which the child or its starter writes into
        the lock file within moments of its start."""
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            pid = _recorded_pid(lock)
            if pid is not None:
                return pid
            await asyncio.sleep(0.05)
        raise RunnerError(f"the child holding {lock} has not recorded its pid there")

    @staticmethod
    async def _signal_group(pid: int, sig: signal.Signals, wait: float, lock: str) -> None:
        try:
            os.killpg(pid, sig)
        except ProcessLookupError:
            return
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline and _lock_held(lock):
            _reap_zombie(pid)
            await asyncio.sleep(0.05)

    def client(self, handle: str, api: str) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=api, trust_env=False)


def _tail(path: Path, lines: int = 20) -> str:
    try:
        return "\n".join(path.read_text(errors="replace").splitlines()[-lines:])
    except OSError:
        return "(no log)"


class InProcessRunner(Runner):
    """For tests only: a child's app served inside this process, reached through ASGI. It is
    not isolated (a crash is the caller's, its environment is the caller's, so it carries no
    parent link) and "stopping" it closes its store; use `ProcessRunner` for anything real."""

    def __init__(self) -> None:
        self._running: dict[str, tuple[FastAPI, StorageBackend]] = {}

    async def start(self, launch: Launch, *, workdir: Path) -> Started:
        from .child import build_child_app

        app, storage = build_child_app(launch, runner=self, self_api="http://127.0.0.1")
        handle = json.dumps({"id": uuid.uuid4().hex})
        self._running[handle] = (app, storage)
        return Started(handle=handle, api="http://127.0.0.1")

    async def alive(self, handle: str) -> bool:
        return handle in self._running

    async def stop(self, handle: str) -> int | None:
        entry = self._running.pop(handle, None)
        if entry is not None:
            entry[1].close()
        return 0 if entry is not None else None

    def client(self, handle: str, api: str) -> httpx.AsyncClient:
        if handle not in self._running:
            raise RunnerError("that child is not running")
        app, _ = self._running[handle]
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=api)

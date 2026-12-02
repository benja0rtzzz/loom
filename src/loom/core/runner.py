"""Running a child: the runner interface and its two implementations (DESIGN.md §10).

A parent never holds a child, only a `Runner` and the opaque handle it gave back. The
`InProcessRunner` serves each child's app inside the parent's own process, over a store of its
own, and is the default (`core.children` says why). The `ProcessRunner` starts one OS process per
child (`python -m loom.core.child`), so a crash in a child takes nothing of its parent's down, and
a handle names that process well enough for a *restarted* parent to find it again: liveness is
asked of the runner, from the operating system, never remembered by the parent (ADR 0007 §2,
lineage). Either way a child is named by its lock file alone, which the runner locks before the
child exists, so there is no instant at which a child runs that a lineage row written first could
not find (`Runner.locate`).

What crosses to a child is one JSON `Launch`, once, and from then on only its own Agent API
(`POST /observations`, `POST /cycles`): no shared store, object or environment. Where the child
reports back is in the `Launch` too (`parent`), one per child.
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
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
from pydantic import BaseModel, ConfigDict, Field

from ..errors import LoomError

if TYPE_CHECKING:
    from fastapi import FastAPI

    from ..storage.backend import StorageBackend

__all__ = ["ForeignChild", "InProcessRunner", "Launch", "ParentLink", "ProcessRunner", "Runner", "RunnerError", "Started"]

LOCK_NAME = "child.lock"
LOG_NAME = "child.log"
#: What an in-process child writes in its lock file in place of a pid: the process that runs it is its parent's own, which
#: no runner may ever signal, and `ProcessRunner` reads this as "not mine" at once instead of waiting for a pid.
IN_PROCESS = "in-process"


class RunnerError(LoomError):
    """A child could not be started, or would not stop."""


class ForeignChild(RunnerError):
    """A live child that is not this runner's to stop: it runs in another process, or was started by the other kind
    of runner (a handle is `{"lock", "pid"}` for a child process and `{"lock", "id"}` for one in-process). Asking whether
    it lives is fine (that is its lock); stopping it is its own runner's, in its own process."""


class ParentLink(BaseModel):
    """Where a child reports back: its parent's Agent API address, the `trigger: push`
    adapter there that takes its results as observations, and the bearer token the parent
    accepts from this child alone (`api/tokens.py`), which the child sends on every reply."""

    model_config = ConfigDict(extra="forbid")

    api: str
    adapter: str
    token: str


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

    #: Whether a child goes on running when the process that started it ends. When it does not, the
    #: process that finds such a child gone starts it again from its lineage row (`core.children`)
    #: instead of closing the row: its state is in its own store, which is all a restart needs.
    survives_parent: bool = True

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
    def client(self, handle: str, api: str, token: str) -> httpx.AsyncClient:
        """A client of the child's Agent API, which the caller closes. It signs in with `token`, the one
        the parent issued to the child (`api/tokens.py`), on every request."""

    def parent_client(self, api: str, token: str) -> httpx.AsyncClient:
        """A client of the Agent API at `api`, the address a child of this runner was told to report to,
        which the caller closes. It signs in with `token`, the one the parent issued to this child. The
        parent is reached over the network unless it is itself one of this runner's children."""
        return httpx.AsyncClient(
            base_url=api, trust_env=False, timeout=5.0, verify=api.startswith("https://"),
            headers=_bearer(token),
        )


def _bearer(token: str) -> dict[str, str]:
    """The header that signs a client in as the caller `token` names (ADR 0003 §3, `api/tokens.py`)."""
    return {"Authorization": f"Bearer {token}"}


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


def _lock_text(lock: str) -> str:
    """What the lock file says its holder is: the pid of a child process (written by the parent that started it, and
    again by the child) or `IN_PROCESS`; empty before either is written."""
    try:
        return Path(lock).read_text().strip()
    except OSError:
        return ""


class ProcessRunner(Runner):
    """One OS process per child, in a session of its own so a signal to the parent does not
    reach it, serving its Agent API on a loopback socket the parent bound before the start (no
    port race) and passed down. The parent also locks the child's lock file before the start and
    hands the locked descriptor down, so the child is alive to `alive` from the moment it exists,
    whether or not its parent lives on. The handle is the lock file, and the child's pid once known."""

    survives_parent = True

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
        lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RunnerError(f"a child already runs in {workdir}: its lock is held") from exc
            os.ftruncate(lock_fd, 0)  # the file holds a predecessor's pid, which a held lock must never be read to name
            sock.bind(("127.0.0.1", 0))
            sock.listen(128)
            port = sock.getsockname()[1]
            with open(log_path, "ab") as log:
                proc = subprocess.Popen(
                    [sys.executable, "-m", "loom.core.child", "--fd", str(sock.fileno()), "--lock-fd", str(lock_fd)],
                    stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
                    pass_fds=(sock.fileno(), lock_fd), start_new_session=True,
                )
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
        if "id" in info:  # an in-process child's handle: its holder is a Loom, whose pid is not a child's to signal
            raise ForeignChild("that child runs inside another Loom process, which is the one to stop it")
        pid = info.get("pid") or await self._await_recorded_pid(lock)
        if pid == os.getpgrp():  # whatever a lock or a handle says, this process's own group is never a child's to signal
            raise ForeignChild(f"{pid} is this process's own group, not a child's")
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
        the lock file within moments of its start. A lock that says `IN_PROCESS` is not a child process's."""
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            text = _lock_text(lock)
            if text == IN_PROCESS:
                raise ForeignChild("that child runs inside another Loom process, which is the one to stop it")
            if text.isdigit():
                return int(text)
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

    def client(self, handle: str, api: str, token: str) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=api, trust_env=False, headers=_bearer(token))


def _tail(path: Path, lines: int = 20) -> str:
    try:
        return "\n".join(path.read_text(errors="replace").splitlines()[-lines:])
    except OSError:
        return "(no log)"


class _PatientTransport(httpx.ASGITransport):
    """An ASGI transport that treats a request as a socket does: when its caller stops waiting (the read
    timeout), the call raises `httpx.ReadTimeout` and the app goes on with the request. The request lives
    in `calls` until it ends, or until the child is stopped."""

    def __init__(self, app: FastAPI, calls: set[asyncio.Future]) -> None:
        super().__init__(app=app)
        self._calls = calls

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        call = asyncio.ensure_future(super().handle_async_request(request))
        self._calls.add(call)
        # (a request nobody awaits any more must not leave an unretrieved exception behind)
        call.add_done_callback(lambda done: (self._calls.discard(done), done.cancelled() or done.exception()))
        finished, _ = await asyncio.wait({call}, timeout=request.extensions.get("timeout", {}).get("read"))
        if not finished:
            raise httpx.ReadTimeout("the child has not answered yet and goes on with the request", request=request)
        return call.result()


@dataclass
class _Child:
    app: FastAPI
    storage: StorageBackend
    origin: str
    lock_fd: int
    calls: set[asyncio.Future] = field(default_factory=set)


class InProcessRunner(Runner):
    """Each child's app served inside this process, reached through ASGI: its own bundle, store, cycles
    and registry, and nothing shared with its parent but the JSON that crosses (`Launch` in, the
    child's Agent API, the parent's push adapter back). A child is found by its lock file, as a
    process child is: held by this process while the child runs, and by no one once the process that ran
    it is gone, which is how a restarted parent knows the child must be started again (`survives_parent`).
    Nothing isolates a child from its parent: its code runs on the parent's event loop, and `stop`
    cancels what it is doing and closes its store."""

    survives_parent = False

    def __init__(self) -> None:
        self._running: dict[str, _Child] = {}

    def locate(self, workdir: Path) -> str:
        return json.dumps({"lock": str(workdir / LOCK_NAME)})

    async def start(self, launch: Launch, *, workdir: Path) -> Started:
        try:
            import fcntl
        except ImportError as exc:  # POSIX only, as the cycle lock: refused, never run unguarded
            raise RunnerError(f"a child needs fcntl, which this platform ({sys.platform}) lacks") from exc
        from .child import build_child_app

        workdir.mkdir(parents=True, exist_ok=True)
        lock_path = workdir / LOCK_NAME
        lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RunnerError(f"a child already runs in {workdir}: its lock is held") from exc
            os.ftruncate(lock_fd, 0)  # (before anything is written: a longer predecessor's pid must leave no digits behind)
            os.pwrite(lock_fd, IN_PROCESS.encode(), 0)  # never this process's pid: `ProcessRunner.stop` signals the one a lock names
            origin = f"http://{uuid.uuid4().hex}.in-process.invalid"  # (never resolves: only this runner answers it)
            try:
                app, storage = build_child_app(launch, runner=self, self_api=origin)
            except Exception as exc:  # a child's bundle is a trust boundary: whatever it does, the child did not come up
                raise RunnerError(f"child {launch.alias!r} did not come up: {type(exc).__name__}: {exc}") from exc
        except BaseException:
            os.close(lock_fd)
            raise
        handle = json.dumps({"lock": str(lock_path), "id": uuid.uuid4().hex})
        self._running[handle] = _Child(app, storage, origin, lock_fd)
        return Started(handle=handle, api=origin)

    async def alive(self, handle: str) -> bool:
        return _lock_held(json.loads(handle)["lock"])

    async def stop(self, handle: str) -> int | None:
        entry = self._running.pop(handle, None)
        if entry is None:
            if _lock_held(json.loads(handle)["lock"]):  # held, and not by a child of this runner (a child process's, or another Loom's)
                raise ForeignChild("that child runs in another process, which is the one to stop it")
            return None
        here = asyncio.get_running_loop()
        calls = [c for c in entry.calls if not c.done() and c.get_loop() is here]
        for call in calls:
            call.cancel()
        await asyncio.gather(*calls, return_exceptions=True)
        entry.storage.close()
        os.close(entry.lock_fd)  # drops the lock
        return 0

    def client(self, handle: str, api: str, token: str) -> httpx.AsyncClient:
        entry = self._running.get(handle)
        if entry is None:
            raise RunnerError("that child is not running here")
        return httpx.AsyncClient(
            transport=_PatientTransport(entry.app, entry.calls), base_url=api, headers=_bearer(token),
        )

    def parent_client(self, api: str, token: str) -> httpx.AsyncClient:
        entry = next((c for c in self._running.values() if c.origin == api), None)
        if entry is None:
            return super().parent_client(api, token)
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=entry.app), base_url=api, headers=_bearer(token))

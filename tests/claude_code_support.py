"""Rigs for the Claude Code plugin tests (`clients/claude-code/`): the API server over a bundle with a push adapter (the one
its README documents), served in this process, the plugin's MCP server as a process spoken to line by line, its hook run
the way Claude Code runs it (the command `hooks.json` declares, through a shell, the event JSON on stdin), both under the
`python3` Claude Code would find outside this venv, and a loopback server standing in for Loom. A test of what a tool answers or
what the hook records, not of the process, calls the script's own function in this process instead (`McpHere`, `run_hook_here`):
a launch costs ten times a call. Not a test module: pytest collects nothing here.
"""

from __future__ import annotations

import contextlib
import functools
import io
import json
import os
import queue
import re
import runpy
import shutil
import socket
import subprocess
import sys
import threading
import time
import types
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest import mock

import httpx
import pytest
import yaml

from loom.api import __main__ as api_main_module
from loom.api.__main__ import main as api_main
from loom.api.tokens import issue, namespace_for
from loom.contracts import Bundle
from loom.secrets import FileSecretBackend
from loom.storage import SqliteStorageBackend

from .children_support import free_port, inference, serving, write_json

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "clients" / "claude-code"
COLUMNS = ["source", "id", "type", "timestamp", "fields", "tags", "extracted", "unextracted"]


def documented_adapter() -> dict[str, Any]:
    """The push adapter the plugin's README tells a bundle author to declare: its one yaml block."""
    [block] = re.findall(r"```yaml\n(.*?)```", (PLUGIN / "README.md").read_text(), re.S)
    [adapter] = yaml.safe_load(block)
    return adapter


ADAPTER = documented_adapter()["name"]
#: The token a test gives a plugin script whose Loom is a stand-in that checks none (a sink), or is not reached at all.
ANY_TOKEN = "any.stand-in-token"


def bundle_dict(store: Path) -> dict[str, Any]:
    """A bundle that counts the session events its documented adapter takes."""
    return {
        "name": "plugin-test-agent",
        "schema_version": "v1",
        "goal": {"objectives": {"noop": "m.events >= 0"}},
        "measures": {"events": {"aggregation": "count", "filter": "type == 'session_event'", "default": 0}},
        "behavior": {"directive": "a test bundle"},
        "adapters": [documented_adapter()],
        "inference": inference(None),
        "storage": {"options": {"path": str(store / "plugin.sqlite3")}},
    }


class Loom:
    """The API server for `bundle_dict`, built by its own `main()` and served on a loopback port in this process; with `store=False` its
    store is not made yet, so every command is a 503 (ADR 0005 §10). The plugin's scripts run as processes of their own (that launch is
    what is under test) and reach it over HTTP like any client."""

    def __init__(self, tmp: Path, *, store: bool = True) -> None:
        data = bundle_dict(tmp)
        if store:
            SqliteStorageBackend(Bundle.model_validate(data)).close()
        # The API reads its callers' tokens from the working folder while it serves (`python -m loom.api`). Both Looms of this
        # module (`loom`, `bare`) live at once, so they share the folder above their stores, each under its own caller id:
        # a token issued here is the one the plugin's scripts send.
        self._cwd = pytest.MonkeyPatch()
        self._cwd.chdir(tmp.parent)
        self.token = issue(
            FileSecretBackend(), namespace_for(Bundle.model_validate(data).name), f"claude-code-{tmp.name}",
        )
        served = {}
        patch = pytest.MonkeyPatch()
        patch.setattr(api_main_module, "_serve", lambda app, *, host, port, stopping: served.update(app=app))
        try:
            assert api_main([str(write_json(tmp / "bundle.json", data)), "--port", "8000"]) == 0
        finally:
            patch.undo()
        self.context = serving(served["app"])
        self.base = self.context.__enter__()
        self.client = httpx.Client(base_url=self.base, trust_env=False, headers={"Authorization": f"Bearer {self.token}"})

    def rows(self, where: str | None = None) -> list[dict[str, Any]]:
        """The observation log as Loom serves it to any client, every column, oldest first."""
        params: dict[str, Any] = {"select": COLUMNS, "limit": 1000}
        if where:
            params["filter"] = where
        return self.client.get("/observations", params=params, timeout=10).json()["rows"]

    def stop(self) -> None:
        self.client.close()
        self.context.__exit__(None, None, None)
        self._cwd.undo()


@pytest.fixture(scope="module")
def loom(tmp_path_factory):
    server = Loom(tmp_path_factory.mktemp("loom"))
    yield server
    server.stop()


@pytest.fixture(scope="module")
def bare(tmp_path_factory):
    server = Loom(tmp_path_factory.mktemp("bare"), store=False)
    yield server
    server.stop()


def _outside_the_venv() -> str:
    """This process's PATH without the directories of the virtualenv it runs in, so that `python3` is the one
    Claude Code would find, not the suite's."""
    venvs = {Path(p).resolve() for p in (sys.prefix, os.environ.get("VIRTUAL_ENV")) if p and sys.prefix != sys.base_prefix}
    keep = [d for d in os.environ.get("PATH", "").split(os.pathsep)
            if d and not any(v == Path(d).resolve() or v in Path(d).resolve().parents for v in venvs)]
    return os.pathsep.join(keep)


def _system_python() -> tuple[str | None, str]:
    """(the first `python3` outside the venv, why there is none to use): the plugin runs under 3.9 to 3.13."""
    found = shutil.which("python3", path=_outside_the_venv())
    if found is None:
        return None, "no python3 outside the venv, so the tests cannot run the plugin as Claude Code would"
    version = subprocess.run(
        [found, "-c", "import sys; print('%d.%d' % sys.version_info[:2])"], capture_output=True, text=True
    ).stdout.strip()
    if version not in {f"3.{minor}" for minor in range(9, 14)}:
        return None, f"the first python3 outside the venv ({found}) is {version or 'unreadable'}, not 3.9 to 3.13"
    return found, ""


SYSTEM_PYTHON, WHY_NOT = _system_python()
needs_system_python = pytest.mark.skipif(SYSTEM_PYTHON is None, reason=WHY_NOT)


def plugin_env(**extra: str) -> dict[str, str]:
    """What a Claude Code session has: this environment without any LOOM_ name and without the venv on PATH
    (so `python3` is the system's), then `extra`."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("LOOM_")}
    return {**env, "PATH": _outside_the_venv(), **extra}


def dead_proxy_env() -> dict[str, str]:
    """Every proxy variable pointing at a port nothing listens on, and no host exempt from them."""
    dead = f"http://127.0.0.1:{free_port()}"
    return {**{name: dead for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")},
            "NO_PROXY": "", "no_proxy": ""}


class Sink:
    """A loopback server standing in for Loom: it counts connections, keeps each request line and body, and
    answers `{}` with 200 after `delay` seconds; with `drip` it answers one byte every 0.3 s for 18 s instead,
    so that no single wait ever runs out."""

    def __init__(self, *, drip: bool = False, delay: float = 0.0) -> None:
        self.drip, self.delay, self.requests, self.bodies, self.connections = drip, delay, [], [], 0
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.sock.settimeout(0.2)
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        self.closed = threading.Event()
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self) -> None:
        while not self.closed.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                continue
            self.connections += 1
            threading.Thread(target=self.answer, args=(conn,), daemon=True).start()

    def answer(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(5)
            try:
                data = b""
                while b"\r\n\r\n" not in data:
                    data += conn.recv(65536)
                head, _, body = data.partition(b"\r\n\r\n")
                length = re.search(rb"(?i)content-length: (\d+)", head)
                while len(body) < (int(length.group(1)) if length else 0):
                    body += conn.recv(65536)
                self.requests.append(head.split(b"\r\n")[0].decode())
                self.bodies.append(body)
                time.sleep(self.delay)
                if self.drip:
                    for _ in range(60):
                        conn.sendall(b"H")
                        time.sleep(0.3)
                else:
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
            except OSError:
                pass


@contextmanager
def sink(*, drip: bool = False, delay: float = 0.0) -> Iterator[Sink]:
    server = Sink(drip=drip, delay=delay)
    try:
        yield server
    finally:
        server.closed.set()
        server.sock.close()


class Mcp:
    """The plugin's MCP server, started as `.mcp.json` declares it, over pipes. Every wait is bounded."""

    def __init__(self, **env: str) -> None:
        spec = json.loads((PLUGIN / ".mcp.json").read_text())["mcpServers"]["loom"]
        argv = [spec["command"], *(a.replace("${CLAUDE_PLUGIN_ROOT}", str(PLUGIN)) for a in spec["args"])]
        self.proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=plugin_env(**env)
        )
        self.lines: queue.Queue[bytes] = queue.Queue()
        threading.Thread(target=lambda: [self.lines.put(line) for line in self.proc.stdout], daemon=True).start()
        self.sent = 0

    def raw(self, line: str | bytes) -> None:
        self.proc.stdin.write((line.encode() if isinstance(line, str) else line) + b"\n")
        self.proc.stdin.flush()

    def send(self, method: str, params: Any = None) -> int:
        """Send a request without waiting for its reply; return its id."""
        self.sent += 1
        self.raw(json.dumps({"jsonrpc": "2.0", "id": self.sent, "method": method, "params": {} if params is None else params}))
        return self.sent

    def reply(self, timeout: float = 30) -> dict[str, Any]:
        return json.loads(self.lines.get(timeout=timeout))

    def ask(self, method: str, params: Any = None) -> dict[str, Any]:
        ident = self.send(method, params)
        reply = self.reply()
        assert reply["id"] == ident
        return reply

    def call(self, tool: str, /, **arguments: Any) -> tuple[bool, str]:
        """(isError, text) of a tool call that reached its tool; a protocol error fails here."""
        reply = self.ask("tools/call", {"name": tool, "arguments": arguments})
        assert "error" not in reply, reply
        [part] = reply["result"]["content"]
        assert part["type"] == "text"
        return reply["result"]["isError"], part["text"]

    def close(self) -> str:
        """Close its stdin, as Claude Code does at the end of a session; return what it wrote to stderr."""
        self.proc.stdin.close()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
        return self.proc.stderr.read().decode()


@contextmanager
def mcp_session(**env: str) -> Iterator[Mcp]:
    """An `Mcp` for the body, closed after it; a server that wrote to stderr fails the test that ran it."""
    client = Mcp(**env)
    try:
        yield client
    finally:
        wrote = client.close()
    assert wrote == ""


@functools.cache
def _script(*path: str) -> dict[str, Any]:
    """A plugin script's names, read once (its `main()` does not run): what a test of its functions calls in this process."""
    return runpy.run_path(str(PLUGIN.joinpath(*path)))


@contextmanager
def _session_env(env: dict[str, str]) -> Iterator[None]:
    """This process's environment as a Claude Code session has it for a plugin script: the two names it reads are those given or
    absent (the rest, the suite's own LOOM_ names included, are left where they are), then `env`."""
    held = {name: os.environ.pop(name) for name in ("LOOM_URL", "LOOM_ADAPTER", "LOOM_TOKEN") if name in os.environ}
    kept = {name: os.environ.get(name) for name in env}
    os.environ.update(env)
    try:
        yield
    finally:
        for name, value in kept.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        os.environ.update(held)


class McpHere:
    """The MCP server's `handle` (one message in, its reply out) called in this process under `env`: `Mcp`'s `ask` and `call`, for a test of
    what a tool answers. The pipes, the exit and what the server writes to stderr are `Mcp`'s."""

    def __init__(self, **env: str) -> None:
        self.env, self.sent = env, 0

    def ask(self, method: str, params: Any = None) -> dict[str, Any]:
        self.sent += 1
        with _session_env(self.env):
            reply = _script("mcp", "loom_mcp.py")["handle"]({"jsonrpc": "2.0", "id": self.sent, "method": method, "params": {} if params is None else params})
        assert reply["id"] == self.sent
        return reply

    call = Mcp.call


@contextmanager
def mcp_here(**env: str) -> Iterator[McpHere]:
    yield McpHere(**env)


def event(name: str, session: str, **more: Any) -> dict[str, Any]:
    """Claude Code's event JSON for `name`: the fields every event carries, then the event's own."""
    return {
        "session_id": session,
        "transcript_path": f"/Users/dev/.claude/projects/p/{session}.jsonl",
        "cwd": "/Users/dev/work/private-project",
        "permission_mode": "default",
        "hook_event_name": name,
        **more,
    }


def run_hook(item: dict[str, Any] | str, *, command_of: str | None = None, timeout: float = 15, **env: str):
    """The hook Claude Code runs for `item` (its event JSON, or raw text): the command `hooks.json` declares for
    `command_of` (default: the event's own), through a shell, with `item` on stdin."""
    declared = json.loads((PLUGIN / "hooks" / "hooks.json").read_text())["hooks"]
    name = command_of or item["hook_event_name"]
    command = declared[name][0]["hooks"][0]["command"].replace("${CLAUDE_PLUGIN_ROOT}", str(PLUGIN))
    return subprocess.run(
        command, shell=True, input=item if isinstance(item, str) else json.dumps(item),
        capture_output=True, text=True, env=plugin_env(**env), timeout=timeout,
    )


class _Mine(io.StringIO):
    """A stream that keeps what the thread that made it writes; another thread's writes (a server's, in this process) go where they were going."""

    def __init__(self, elsewhere: Any) -> None:
        super().__init__()
        self.elsewhere, self.owner = elsewhere, threading.get_ident()

    def write(self, text: str) -> int:
        return super().write(text) if threading.get_ident() == self.owner else self.elsewhere.write(text)


def run_hook_here(item: dict[str, Any] | str, **env: str) -> subprocess.CompletedProcess:
    """What `run_hook` returns, from the hook's `main()` called in this process: the event JSON on its stdin, `env` in its environment, what
    it prints caught. Its wall-clock bound (a timer that exits the process) is the launched hook's to prove, so here it exits nothing."""
    stdin = types.SimpleNamespace(buffer=io.BytesIO((item if isinstance(item, str) else json.dumps(item)).encode()))
    out, err = _Mine(sys.stdout), _Mine(sys.stderr)
    with _session_env(env), mock.patch.object(sys, "stdin", stdin), mock.patch.object(os, "_exit", lambda code: None), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        _script("hooks", "loom_hook.py")["main"]()
    return subprocess.CompletedProcess([], 0, out.getvalue(), err.getvalue())

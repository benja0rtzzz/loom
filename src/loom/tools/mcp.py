"""``McpServer`` -- the bridge: Loom's one client of an MCP tool server, so a tool a server already offers runs as a
capability and nothing is rebuilt.

A bundle's own handler code declares a server (``fs = McpServer(("mcp-server-filesystem", "{workspace}"))``) and a
capability binds one of its tools: ``handler: "pkg.module:fs.read_text_file"``, ``workspace: true``. The registry resolves
that path through ``__getattr__``, which asks the server what it offers and refuses a tool it does not, at build, before
any model can propose it. The handler it returns is async and takes the tool's arguments as keywords plus ``workspace=``.

Each call starts its own server process, confined to the folder Loom hands it (its working directory, ``{workspace}`` in
its arguments and environment, an environment of ``PATH`` and the locale and what the author names; ADR 0008 §1), and ends
it with its whole process group when the call ends, however it ends. Nothing is kept between calls. The wire is MCP's
stdio transport (newline-delimited JSON-RPC 2.0) spoken directly, as ``loom.inference.http`` speaks chat-completions
rather than a vendor's SDK. A call returns ``{"text": str, "truncated": bool}``; every failure is an ``McpError``.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import importlib.metadata
import json
import os
import shutil
import tempfile
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import Any, TypeVar

from ..errors import LoomError
from ..util.procgroup import end_group

__all__ = [
    "CALL_TIMEOUT",
    "MAX_RESULT_CHARS",
    "McpError",
    "McpProtocolError",
    "McpRpcError",
    "McpServer",
    "McpServerDied",
    "McpServerNotFound",
    "McpTimeout",
    "McpToolError",
    "McpToolNotOffered",
]

#: Seconds a whole call -- start, handshake and the tool -- may take before the server is killed.
CALL_TIMEOUT = 60.0
#: Characters of a tool's text a result keeps; the rest is cut and the result says so.
MAX_RESULT_CHARS = 20_000
#: The longest single message the bridge reads from a server; a longer one is a protocol error.
MAX_MESSAGE_BYTES = 4 * 1024 * 1024
#: Newest first: the bridge offers the first and accepts any of them in the server's reply.
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
#: What a server inherits from Loom's environment; the author adds the rest by name.
INHERITED_ENV = ("PATH", "LANG", "LC_ALL", "LC_CTYPE")
WORKSPACE_TOKEN = "{workspace}"

_STDERR_TAIL_BYTES = 2000
_STDERR_GRACE = 0.5
_MAX_PAGES = 100

_T = TypeVar("_T")


class McpError(LoomError):
    """A tool server that could not give a tool's result."""


class McpServerNotFound(McpError):
    """The server's command is not on PATH, or not executable."""


class McpTimeout(McpError):
    """The server did not finish the call within its bound and was killed."""


class McpServerDied(McpError):
    """The server's process ended before it answered."""


class McpProtocolError(McpError):
    """The server sent something that is not MCP: a line that is not JSON-RPC, a reply nobody asked for, a malformed result."""


class McpRpcError(McpError):
    """The server answered a request with a JSON-RPC error."""

    def __init__(self, message: str, *, code: int) -> None:
        super().__init__(message)
        self.code = code


class McpToolError(McpError):
    """The tool ran and reported an error result."""


class McpToolNotOffered(McpError):
    """The server does not offer the tool a capability binds."""


def _fill(text: str, folder: Path) -> str:
    return text.replace(WORKSPACE_TOKEN, str(folder))


def _cut(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return f"{text[:limit]}\n[cut: {len(text)} characters in all, the first {limit} kept]", True


def _well_formed(message: Any) -> bool:
    """A JSON-RPC 2.0 message of the three shapes MCP uses: a request or notification, a result, an error."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return False
    if "method" in message:
        return isinstance(message["method"], str)
    if "id" not in message or ("result" in message) == ("error" in message):
        return False
    if "result" in message:
        return True
    error = message["error"]
    return isinstance(error, dict) and isinstance(error.get("code"), int) and isinstance(error.get("message"), str)


def _text_of(tool: str, reply: Any) -> tuple[str, bool]:
    """A ``tools/call`` result as text, and whether the tool called it an error. A block that is not text is named, not dropped."""
    if not isinstance(reply, dict):
        raise McpProtocolError(f"mcp tool {tool!r} answered with {type(reply).__name__}, not a result object")
    failed = reply.get("isError", False)
    content = reply.get("content")
    if not isinstance(failed, bool) or not isinstance(content, list) or not all(isinstance(b, dict) for b in content):
        raise McpProtocolError(f"mcp tool {tool!r} answered with a malformed result: {json.dumps(reply)[:200]}")
    parts = []
    for block in content:
        if block.get("type") != "text":
            parts.append(f"[{block.get('type')} content left out]")
        elif isinstance(block.get("text"), str):
            parts.append(block["text"])
        else:
            raise McpProtocolError(f"mcp tool {tool!r} sent a text block without text: {json.dumps(block)[:200]}")
    if not parts and "structuredContent" in reply:
        parts.append(json.dumps(reply["structuredContent"]))
    return "\n".join(parts), failed


async def _drain(stream: asyncio.StreamReader, tail: bytearray) -> None:
    """Read a server's stderr to its end, so a chatty server never blocks on a full pipe, keeping only the last bytes."""
    while chunk := await stream.read(4096):
        tail += chunk
        del tail[:-_STDERR_TAIL_BYTES]


class _Session:
    """One server process for one call: started on entry, its whole process group ended on exit, whatever happened between."""

    def __init__(self, name: str, argv: Sequence[str], folder: Path, env: Mapping[str, str]) -> None:
        self._name, self._argv, self._folder, self._env = name, argv, folder, env
        self._ids = 0
        self._stderr = bytearray()

    async def __aenter__(self) -> _Session:
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *self._argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, cwd=self._folder, env=dict(self._env),
                start_new_session=True,  # its own process group: `end_group` ends it and what it started
                limit=MAX_MESSAGE_BYTES,
            )
        except OSError as exc:
            raise McpError(f"mcp server {self._name!r} could not be started in {self._folder}: {exc}") from exc
        self._drain = asyncio.create_task(_drain(self._proc.stderr, self._stderr))
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self._drain.cancel()
        await end_group(self._proc)
        await asyncio.wait({self._drain})

    async def _gone(self, what: str) -> McpServerDied:
        code = await self._proc.wait()
        await asyncio.wait({self._drain}, timeout=_STDERR_GRACE)
        tail = self._stderr.decode(errors="replace").strip()
        return McpServerDied(f"mcp server {self._name!r} {what} (exit code {code})" + (f"; stderr: {tail}" if tail else ""))

    async def _send(self, message: dict[str, Any]) -> None:
        line = json.dumps(message, separators=(",", ":"), allow_nan=False).encode() + b"\n"
        try:
            self._proc.stdin.write(line)
            await self._proc.stdin.drain()
        except ConnectionError:  # a broken pipe, a reset
            raise await self._gone("closed its input") from None

    async def _receive(self) -> dict[str, Any]:
        try:
            line = await self._proc.stdout.readline()
        except ValueError:  # the stream's own limit: a line longer than MAX_MESSAGE_BYTES
            raise McpProtocolError(f"mcp server {self._name!r} sent a message over {MAX_MESSAGE_BYTES} bytes") from None
        if not line.endswith(b"\n"):
            raise await self._gone("closed its output before it answered")
        try:
            message = json.loads(line)
        except ValueError:
            raise McpProtocolError(
                f"mcp server {self._name!r} sent a line that is not JSON: {line[:200].decode(errors='replace')!r}"
            ) from None
        if not _well_formed(message):
            raise McpProtocolError(f"mcp server {self._name!r} sent a malformed JSON-RPC message: {line[:200].decode(errors='replace')!r}")
        return message

    async def request(self, method: str, params: dict[str, Any]) -> Any:
        """Send one request and return its result. The server may speak first meanwhile: a notice is dropped, a ``ping``
        answered, and any other request of its own refused, since the bridge offers it nothing."""
        self._ids += 1
        await self._send({"jsonrpc": "2.0", "id": self._ids, "method": method, "params": params})
        while True:
            message = await self._receive()
            if "method" in message:
                if "id" in message:
                    if message["method"] == "ping":
                        await self._send({"jsonrpc": "2.0", "id": message["id"], "result": {}})
                    else:
                        await self._send({
                            "jsonrpc": "2.0", "id": message["id"],
                            "error": {"code": -32601, "message": f"this client offers no {message['method']!r}"},
                        })
                continue
            if message["id"] != self._ids:
                raise McpProtocolError(f"mcp server {self._name!r} answered request {message['id']!r}, but {self._ids} is the one asked")
            if "error" in message:
                error = message["error"]
                raise McpRpcError(f"mcp server {self._name!r} refused {method}: {error['message']} (code {error['code']})", code=error["code"])
            return message["result"]

    async def handshake(self) -> dict[str, Any]:
        """``initialize`` and ``notifications/initialized``; the capabilities the server declared."""
        try:
            version = importlib.metadata.version("loom")
        except importlib.metadata.PackageNotFoundError:
            version = "0"
        reply = await self.request("initialize", {
            "protocolVersion": PROTOCOL_VERSIONS[0], "capabilities": {}, "clientInfo": {"name": "loom", "version": version},
        })
        if not isinstance(reply, dict) or reply.get("protocolVersion") not in PROTOCOL_VERSIONS:
            raise McpProtocolError(
                f"mcp server {self._name!r} answered initialize with protocol "
                f"{reply.get('protocolVersion') if isinstance(reply, dict) else reply!r}; the bridge speaks {', '.join(PROTOCOL_VERSIONS)}"
            )
        await self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        capabilities = reply.get("capabilities")
        return capabilities if isinstance(capabilities, dict) else {}

    async def tool_names(self, capabilities: Mapping[str, Any]) -> list[str]:
        """Every tool name the server offers, across its pages."""
        if "tools" not in capabilities:
            return []
        names: list[str] = []
        cursor = None
        for _ in range(_MAX_PAGES):
            reply = await self.request("tools/list", {"cursor": cursor} if cursor else {})
            tools = reply.get("tools") if isinstance(reply, dict) else None
            if not isinstance(tools, list) or not all(isinstance(t, dict) and isinstance(t.get("name"), str) for t in tools):
                raise McpProtocolError(f"mcp server {self._name!r} answered tools/list with {json.dumps(reply)[:200]}")
            names += [t["name"] for t in tools]
            cursor = reply.get("nextCursor")
            if not cursor:
                return names
        raise McpProtocolError(f"mcp server {self._name!r} never reached the last page of tools/list")


def _blocking(coroutine: Coroutine[Any, Any, _T]) -> _T:
    """Run ``coroutine`` to its end on a loop of its own, in a helper thread: the registry resolves a handler in plain
    code, which may sit inside a running loop that ``asyncio.run`` would refuse."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coroutine).result()


class McpServer:
    """A tool server, declared by the command that starts it. Holds configuration only: every call makes, uses and ends
    its own process. ``{workspace}`` in an argument (not the program) or an ``env`` value becomes the folder Loom hands
    the call; ``timeout`` bounds a whole call and ``max_result`` the characters of text a result keeps. Its own
    attributes are private, so no tool name can shadow one."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        timeout: float = CALL_TIMEOUT,
        max_result: int = MAX_RESULT_CHARS,
    ) -> None:
        argv = tuple(command)
        if not argv or not argv[0] or not all(isinstance(a, str) for a in argv):
            raise McpError(f"an mcp server needs a command of strings, a program first: {command!r}")
        if timeout <= 0 or max_result <= 0:
            raise McpError(f"an mcp server needs a positive timeout and max_result: {timeout!r}, {max_result!r}")
        self._command = argv
        self._env = MappingProxyType(dict(env or {}))
        self._timeout = timeout
        self._max_result = max_result
        self._name = os.path.basename(argv[0])

    def __getattr__(self, tool: str) -> Callable[..., Awaitable[dict[str, Any]]]:
        if tool.startswith("_"):
            raise AttributeError(tool)
        self._require_offered(tool)

        async def handler(*, workspace: str | Path, **arguments: Any) -> dict[str, Any]:
            return await self._call(tool, arguments, Path(workspace))

        handler.__name__ = handler.__qualname__ = f"{self._name}.{tool}"
        return handler

    def _require_offered(self, tool: str) -> None:
        """Ask the server for its tools in an empty folder made for the question and removed after it."""
        with tempfile.TemporaryDirectory(prefix="loom-mcp-") as scratch:
            names = _blocking(self._converse(Path(scratch).resolve(), "listing its tools", _Session.tool_names))
        if tool not in names:
            raise McpToolNotOffered(
                f"mcp server {self._name!r} does not offer tool {tool!r} (it offers: {', '.join(sorted(names)[:20]) or 'nothing'})"
            )

    async def _converse(self, folder: Path, doing: str, work: Callable[[_Session, Mapping[str, Any]], Awaitable[_T]]) -> _T:
        env = {k: os.environ[k] for k in INHERITED_ENV if k in os.environ}
        env.update({k: _fill(v, folder) for k, v in self._env.items()})
        program = shutil.which(self._command[0], path=env.get("PATH"))
        if program is None:
            raise McpServerNotFound(f"mcp server command {self._command[0]!r} is not on PATH, or not executable")
        argv = [os.path.abspath(program), *(_fill(a, folder) for a in self._command[1:])]
        try:
            async with _Session(self._name, argv, folder, env) as session:
                async with asyncio.timeout(self._timeout):
                    return await work(session, await session.handshake())
        except TimeoutError:
            raise McpTimeout(
                f"mcp server {self._name!r} did not finish {doing} within {self._timeout}s; its process group was killed"
            ) from None

    async def _call(self, tool: str, arguments: dict[str, Any], workspace: Path) -> dict[str, Any]:
        async def invoke(session: _Session, _capabilities: Mapping[str, Any]) -> Any:
            return await session.request("tools/call", {"name": tool, "arguments": arguments})

        text, failed = _text_of(tool, await self._converse(workspace.resolve(), f"the call to {tool!r}", invoke))
        shown, cut = _cut(text, self._max_result)
        if failed:
            raise McpToolError(f"mcp tool {tool!r} of {self._name!r} reported an error: {shown or '(no message)'}")
        return {"text": shown, "truncated": cut}

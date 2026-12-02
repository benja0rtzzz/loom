"""Rigs for the children tests: bundle dicts written to disk as a parent and its child sit
beside each other, a real model endpoint (an OpenAI-compatible HTTP server with canned
replies, in a thread), and any FastAPI app served over a real loopback socket in a thread.
The children run inside the test's own process (`core.runner.InProcessRunner`), over real stores, and `children_settled` fails a test
that leaves one or its work going. Not a test module: pytest collects nothing here.
"""

from __future__ import annotations

import asyncio
import functools
import json
import os
import socket
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi import FastAPI, Request

from loom.contracts import Bundle
from loom.core.runner import InProcessRunner
from loom.storage import SqliteStorageBackend
from loom.storage.sqlite_backend import _resolve_db_path
from loom.tools.claude_cli import run_claude

REPORT = {
    "proposals": [{
        "method": "report",
        "params": {"records": [{"task": "t1", "result": "done"}]},
        "rationale": "the task is done",
    }],
    "output": {"recommendation": "report back", "rationale": "the task is done"},
}
QUIET = {"proposals": [], "output": {"recommendation": "nothing", "rationale": "nothing to do"}}
CRASH = {
    "proposals": [{"method": "crash", "params": {}, "rationale": "the worker falls over"}],
    "output": {"recommendation": "crash", "rationale": "r"},
}


def crash() -> None:
    """A capability handler that takes its whole process down, mid-cycle."""
    os._exit(7)


async def run_program(binary: str, argument: str) -> None:
    """A capability handler that runs a program as a harness call does (`run_claude`) and waits for it."""
    await run_claude([argument], binary=binary, timeout=120.0)


def with_parent(records, *, parent=None):
    """A capability handler that takes the `parent` keyword the engine passes it, and says which it got."""
    return parent


def model_parent(parent):
    """A capability handler whose `parent` is the model's own parameter: the engine passes it nothing."""
    return parent


def child_client(supervisor, row):
    """A client of the child `row` names, signed in as the parent that spawned it: the token the supervisor sends."""
    return supervisor._runner.client(row.handle, row.api, supervisor._child_token(row.instance))


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@contextmanager
def serving(app: FastAPI, port: int = 0) -> Iterator[str]:
    """`app` served on a loopback port (a free one unless `port` is named) in a thread; yields its base URL."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", port))
    sock.listen(128)
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    thread = threading.Thread(target=lambda: asyncio.run(server.serve(sockets=[sock])), daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started, "the test server did not start"
    try:
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    finally:
        server.should_exit = True
        thread.join(10)
        sock.close()


class Host:
    """One loopback Loom server for a test file, started once and stopped with the file (a module-scoped fixture): the app behind it is
    the test's own (`use`), so each test has a store of its own while the address, which children are told to report to, stays. `loop`
    is the event loop the server runs on, where whatever runs in the served process (a parent's children, say) runs too."""

    def __init__(self) -> None:
        self.app: Any = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self._serving = serving(self)
        self.url = self._serving.__enter__()
        self.port = int(self.url.rsplit(":", 1)[1])

    def __enter__(self) -> Host:
        return self

    def __exit__(self, *exc: object) -> None:
        self._serving.__exit__(None, None, None)

    def use(self, app: Any) -> str:
        """Serve `app` from now on (none: refuse every request), and return the address."""
        self.app = app
        return self.url

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "lifespan":
            self.loop = asyncio.get_running_loop()
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                else:
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        elif self.app is not None:
            await self.app(scope, receive, send)
        elif scope["type"] == "http":
            await send({"type": "http.response.start", "status": 503, "headers": [(b"content-length", b"0")]})
            await send({"type": "http.response.body", "body": b""})


def model_app(replies: list[dict[str, Any]], calls: list[Any] | None = None, delay: float = 0.0) -> FastAPI:
    """An OpenAI-compatible `/v1/chat/completions` that answers each call, after `delay` seconds,
    with the next of `replies` (the last one repeats), as JSON text, recording the requests in `calls`."""
    app = FastAPI()
    seen = calls if calls is not None else []

    @app.post("/v1/chat/completions")
    async def complete(request: Request) -> dict[str, Any]:
        seen.append(await request.json())
        await asyncio.sleep(delay)
        reply = replies[min(len(seen), len(replies)) - 1]
        return {"model": "fake", "choices": [{"message": {"role": "assistant", "content": json.dumps(reply)}}]}

    return app


def inference(model_url: str | None) -> dict[str, Any]:
    spec: dict[str, Any] = {"provider": "local", "model": "m", "location": "local", "structured_output": "prompt_fallback"}
    spec["endpoint"] = "http://127.0.0.1:8080/v1" if model_url is None else f"{model_url}/v1"
    return spec


def push_adapter(name: str, type_: str) -> dict[str, Any]:
    return {"name": name, "trigger": {"mode": "push"}, "normalize": {"mode": "passthrough", "type": type_}}


def child_bundle(model_url: str | None = None, **over: Any) -> dict[str, Any]:
    """A worker: a task arrives on its push adapter `inbox` (so `idle` fails), and its one
    capability `report` hands results to the parent that spawned it."""
    data: dict[str, Any] = {
        "name": "worker",
        "schema_version": "v1",
        "goal": {"objectives": {"idle": "m.tasks == 0"}},
        "measures": {"tasks": {"aggregation": "count", "filter": "type == 'task'", "default": 0}},
        "behavior": {"directive": "do the task, then report"},
        "adapters": [push_adapter("inbox", "task")],
        "capabilities": [{
            "method": "report", "risk": "mutating", "approval": "auto",
            "params_schema": {
                "type": "object",
                "properties": {"records": {"type": "array", "items": {"type": "object"}}},
                "required": ["records"], "additionalProperties": False,
            },
            "handler": "loom.tools.children:report_to_parent",
        }],
        "inference": inference(model_url),
    }
    data.update(over)
    return data


def spawn_capability(**over: Any) -> dict[str, Any]:
    """The parent's capability that asks for a child: the engine's own `spawn_child` handler."""
    cap: dict[str, Any] = {
        "method": "spawn_worker", "risk": "mutating", "approval": "auto",
        "params_schema": {
            "type": "object",
            "properties": {
                "child": {"type": "string"}, "task": {"type": "array", "items": {"type": "object"}},
                "tag": {"type": "string"},
            },
            "required": ["child"], "additionalProperties": False,
        },
        "handler": "loom.tools.children:spawn_child",
    }
    cap.update(over)
    return cap


def parent_bundle(store: Path, children: dict[str, Any], model_url: str | None = None, **over: Any) -> dict[str, Any]:
    """A parent that wants one result to arrive (`got_result` fails until one does), with a
    push adapter `results` for its children to report to and the `spawn_worker` capability."""
    data: dict[str, Any] = {
        "name": "boss",
        "schema_version": "v1",
        "goal": {"objectives": {"got_result": "m.results >= 1"}},
        "measures": {"results": {"aggregation": "count", "filter": "type == 'result'", "default": 0}},
        "behavior": {"directive": "get the work done by a worker"},
        "adapters": [push_adapter("results", "result")],
        "capabilities": [spawn_capability()],
        "agents": {"children": children},
        "storage": {"options": {"path": str(store / "boss.sqlite3")}},
        "inference": inference(model_url),
    }
    data.update(over)
    return data


@functools.cache
def _blank_store() -> bytes:
    """An empty store file as `SqliteStorageBackend` leaves one it just made."""
    with tempfile.TemporaryDirectory() as folder:
        bundle = Bundle.model_validate(parent_bundle(Path(folder), {}))
        SqliteStorageBackend(bundle).close()
        return Path(bundle.storage.options["path"]).read_bytes()


def open_store(bundle: Bundle, base_dir: Path | None = None, **options: Any) -> SqliteStorageBackend:
    """`SqliteStorageBackend(bundle, base_dir)` over a store file that is already made, empty: a test that is not about making a store
    opens it this way, since the schema's twenty statements on a new file are most of what opening one costs."""
    path = _resolve_db_path(bundle, base_dir)
    if not path.exists():
        path.write_bytes(_blank_store())
    return SqliteStorageBackend(bundle, base_dir, **options)


def write_json(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    return path


async def left_running(runner: Any) -> list[str]:
    """What an in-process `runner` still ran when this was called, named: each child, and each request a child was serving. All of it is
    ended here, so the next test starts clean (a detached child outlives its parent's cycle on purpose, and a child's own children run
    in the same runner). `[]`: nothing was left. A process runner's children are proven gone by their pids (`test_core_runner_e2e.py`)."""
    if not isinstance(runner, InProcessRunner):
        return []
    entries = dict(runner._running)
    left = [f"child {h}" for h in entries] + [f"request of {h}" for h, e in entries.items() for c in e.calls if not c.done()]
    for handle in entries:
        await runner.stop(handle)
    return left


@pytest.fixture
async def children_settled(monkeypatch):
    """For a test file's `pytestmark`: the test's children run inside its loop, and at the end of every test none is left, of any runner
    it made: no child running, no request a child served pending, no task the test started still going. It is set up first and torn
    down last, so it sees what the file's own teardown left. A leak fails the test; it is stopped all the same."""
    runners: list[InProcessRunner] = []
    real_init = InProcessRunner.__init__

    def init(self) -> None:
        real_init(self)
        runners.append(self)

    monkeypatch.setattr(InProcessRunner, "__init__", init)
    before = asyncio.all_tasks()
    yield
    left = [item for runner in runners for item in await left_running(runner)]
    await asyncio.sleep(0)  # (a task just cancelled gets its turn to end)
    tasks = [t for t in asyncio.all_tasks() - before if t is not asyncio.current_task() and not t.done()]
    assert not left, f"left running: {left}"
    assert not tasks, f"tasks left going: {tasks}"


def until(condition, *, timeout: float = 20.0, what: str = "the condition") -> None:
    """Poll `condition()` until true, failing (never hanging) after `timeout` seconds."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.05)
    raise AssertionError(f"{what} did not hold within {timeout}s")


async def eventually(condition, *, timeout: float = 20.0, what: str = "the condition") -> None:
    """`until` for a test whose children run on its own event loop: it waits by yielding the loop, so they go on while it waits."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"{what} did not hold within {timeout}s")

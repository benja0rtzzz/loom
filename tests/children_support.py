"""Rigs for the children tests: bundle dicts written to disk as a parent and its child sit
beside each other, a real model endpoint (an OpenAI-compatible HTTP server with canned
replies, in a thread), and any FastAPI app served over a real loopback socket in a thread.
The child processes themselves are real (`core.runner.ProcessRunner`), over real stores.
Not a test module: pytest collects nothing here.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, Request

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
    if model_url is not None:
        spec["endpoint"] = f"{model_url}/v1"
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


def write_json(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    return path


def until(condition, *, timeout: float = 20.0, what: str = "the condition") -> None:
    """Poll `condition()` until true, failing (never hanging) after `timeout` seconds."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.05)
    raise AssertionError(f"{what} did not hold within {timeout}s")

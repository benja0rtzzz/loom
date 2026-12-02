"""`python -m loom.api` end to end, as a real OS process against a real TCP
port (start `python -m loom.api`, call `/health`,
open the stream WebSocket).

`tests/test_api*.py` already cover every route in-process via `TestClient` --
that proves the routes, not the entry point. This file is what proves the
entry point itself: `__main__.py`'s guarded `import uvicorn`/lazy
`create_app`, and, below, `PendingStorage`'s own DoD -- a second
real `loom.core` process creating the store out from under an already-
running, already-`/stream`-connected `loom.api` one, which only two real
processes (never an in-process `TestClient` + hand-built
`SqliteStorageBackend`, as `tests/test_api_stream.py` uses for the route/
plumbing shape) can prove `PendingStorage` (`loom/api/lazy_storage.py`)
actually picks up. A start over an existing store is the viewer e2e's.
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from websockets.sync.client import connect as ws_connect

from loom.config import load_bundle

from .one_certificate import one_certificate  # noqa: F401  (a fixture)
from .support import issue_on_disk
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_BUNDLE_YAML = """\
name: e2e-server-test-agent
schema_version: v1
goal:
  objectives:
    noop: "1 == 1"
behavior:
  directive: "a test bundle"
inference:
  provider: local
  model: m
  endpoint: http://127.0.0.1:8080/v1
  location: local
  structured_output: prompt_fallback
storage:
  options:
    path: "{db_path}"
"""


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_for_health(proc: subprocess.Popen, port: int, *, timeout: float = 10.0) -> httpx.Response:
    """Poll `/health` until it answers or `proc` exits first -- shared by
    every real-process test below so a startup failure always fails loudly
    with the subprocess's own output, never a bare connection-refused."""
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            pytest.fail(f"server exited early (rc={proc.returncode}):\n{proc.stdout.read()}")
        try:
            return httpx.get(f"http://127.0.0.1:{port}/health", timeout=0.5)
        except httpx.TransportError as e:
            last_error = e
            time.sleep(0.1)
    pytest.fail(f"server never came up: {last_error}")


def test_server_no_store_cycle_one(tmp_path: Path):
    """`python -m loom.api` must start against a
    bundle whose store does not exist yet, serve `/definition` and empty
    `/status`/`/proposals` meanwhile, and `WS /stream` -- already connected,
    from before the store existed -- must receive the first `python -m
    loom.core` cycle's own events once that cycle creates the file. The
    bundle is on-target (`1 == 1`, no `transport` needed, confirmed by hand:
    `build_transport` raises for provider `local` with no endpoint, so
    `core/__main__.py::_run` continues with `transport=None` and never
    reasons) so the cycle writes nothing but its own `status` row -- the one
    stage this trivial cycle has, which is exactly what the stream must
    still catch."""
    db_path = tmp_path / "first-cycle.sqlite3"
    bundle_path = tmp_path / "bundle.yaml"
    bundle_path.write_text(_BUNDLE_YAML.format(db_path=db_path))
    assert not db_path.exists()

    port = _free_port()
    headers = issue_on_disk(load_bundle(bundle_path), tmp_path)  # the caller's token, in the folder the server runs from
    proc = subprocess.Popen(
        [sys.executable, "-m", "loom.api", str(bundle_path), "--port", str(port)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        cwd=tmp_path,
    )
    try:
        resp = _wait_for_health(proc, port)
        assert resp.status_code == 200
        # The API itself never creates the
        # store -- starting up and answering `/health` must not have either.
        assert not db_path.exists()

        base_url = f"http://127.0.0.1:{port}"
        definition = httpx.get(f"{base_url}/definition", timeout=2.0, headers=headers)
        assert definition.status_code == 200
        assert definition.json()["name"] == "e2e-server-test-agent"

        status = httpx.get(f"{base_url}/status", timeout=2.0, headers=headers)
        assert status.status_code == 200
        assert status.json()["objectives"] == []

        proposals = httpx.get(f"{base_url}/proposals", timeout=2.0, headers=headers)
        assert proposals.status_code == 200
        assert proposals.json() == []

        token = headers["Authorization"].removeprefix("Bearer ")
        with ws_connect(f"ws://127.0.0.1:{port}/stream", subprotocols=["loom.bearer", token], open_timeout=5) as ws:
            # Connecting the stream itself must not create the file either.
            assert not db_path.exists()

            core = subprocess.run(
                [sys.executable, "-m", "loom.core", str(bundle_path)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert core.returncode == 0, core.stdout + core.stderr
            assert db_path.exists()

            deadline = time.monotonic() + 15.0
            saw_status = False
            events: list[dict] = []
            while time.monotonic() < deadline:
                remaining = max(deadline - time.monotonic(), 0.1)
                try:
                    raw = ws.recv(timeout=remaining)
                except TimeoutError:
                    break
                event = json.loads(raw)
                events.append(event)
                if event["kind"] == "status" and event["data"]["objective"] == "noop":
                    saw_status = True
                    break
            assert saw_status, f"the already-connected stream never saw cycle 1's status update; saw {events!r}"

        status_after = httpx.get(f"{base_url}/status", timeout=2.0, headers=headers)
        assert [o["objective"] for o in status_after.json()["objectives"]] == ["noop"]
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

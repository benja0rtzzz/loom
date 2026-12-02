"""The live viewer's DoD, end to end against a real `python -m
loom.api` process over a real SQLite file -- not `TestClient`, not a mock.
`tests/test_api_server_e2e.py` already proves the entry point comes up;
this proves the scenario the viewer page itself drives: a live reasoning
cycle (`core.loop.run_cycle`, scripted transport only for the model) streams
every stage of a parked proposal grouped by its own `cycle` field
to a client connected before the cycle ran; approving releases it and
the execution appears on the same stream; rejecting never does.

The cycle is driven from this test process directly against the same SQLite
file while the subprocess independently serves `/stream`/`/proposals` over
it -- the same two-process shape a real deployment's `python -m loom.core`
(writer) and `python -m loom.api` (reader) already are (mirrors
`test_api_server_e2e.py`'s own bundle-bootstrap convention).
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from websockets.sync.client import connect as ws_connect

from loom.config import load_bundle
from loom.contracts.action import Principal, PrincipalKind
from loom.core.loop import run_cycle
from loom.inference import ChatTransport, Completion
from loom.safety.executor import Executor
from loom.safety.registry import Registry
from loom.storage import SqliteStorageBackend

from .one_certificate import one_certificate  # noqa: F401  (a fixture)
from .support import issue_on_disk
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_REPO_ROOT = Path(__file__).resolve().parents[1]

_ACTOR = Principal(id="scheduler", kind=PrincipalKind.schedule, roles=[], authenticated=True)

# `transfer`'s handler: an echo, like `tests/test_api_lifecycle.py`'s own
# `_echo_handler` -- the DoD is "its execution appears" (a ledger/stream
# fact), not any particular handler side effect. Imported by the SUBPROCESS
# (its own `Registry(bundle)` resolves this string fresh), which is why it
# must be a real, importable module-level function, not a closure.
def _echo_handler(**kwargs):
    return {"echo": kwargs}


_BUNDLE_YAML = """\
name: viewer-e2e-agent
schema_version: v1
goal:
  objectives:
    has_x: "m.count_x > 0"
measures:
  count_x:
    aggregation: count
    filter: "type == 'x'"
    default: 0
behavior:
  directive: "a test agent for the live viewer"
capabilities:
  - method: transfer
    risk: dangerous
    approval: human
    params_schema:
      type: object
      properties:
        amount: {{ type: number }}
      required: ["amount"]
    handler: "tests.test_api_viewer_e2e:_echo_handler"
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


class _ScriptedTransport(ChatTransport):
    """One canned reply per call -- the "scripted transport is fine for the
    model" half of the DoD (the issue's own wording); everything downstream
    of it (gate, ledger, API, viewer) is the real thing."""

    def __init__(self, replies: list[str]) -> None:
        self._replies = list(replies)
        self._calls = 0

    async def complete(self, messages, *, temperature=None, max_tokens=None) -> Completion:
        reply = self._replies[self._calls]
        self._calls += 1
        return Completion(text=reply)


def _emission(amount: float) -> str:
    return json.dumps(
        {
            "proposals": [
                {"method": "transfer", "params": {"amount": amount}, "rationale": "needs a human"}
            ],
            "output": {"recommendation": "flag", "rationale": "off target"},
        }
    )


@pytest.fixture(scope="module")
def bundle_path(tmp_path_factory) -> Path:
    tmp_path = tmp_path_factory.mktemp("viewer-e2e")
    db_path = tmp_path / "viewer-e2e.sqlite3"
    path = tmp_path / "bundle.yaml"
    path.write_text(_BUNDLE_YAML.format(db_path=db_path))
    # Not required for the subprocess to start
    # (`PendingStorage` tolerates a missing file) -- bootstrapped anyway so
    # `_run_a_cycle` below has a real file to open a writer against; this
    # test's own scenario is approve/reject on an already-running agent, not
    # the missing-store case (`test_api_server_e2e.py` covers that one).
    bundle = load_bundle(path)
    SqliteStorageBackend(bundle).close()
    return path


# One server for the module: its tests share it, and only the live cycle writes.
@pytest.fixture(scope="module")
def server(bundle_path):
    port = _free_port()
    # The caller's token, in the store the server reads from its working folder (the bundle's folder).
    headers = issue_on_disk(load_bundle(bundle_path), bundle_path.parent)
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "loom.api", str(bundle_path),
            "--port", str(port),
            # The opt-in: nothing serves
            # `/viewer` unless named explicitly, so the real process under
            # test must be the one that names it, same as any real deployment
            # would via this exact flag.
            "--viewer", str(_REPO_ROOT / "clients" / "viewer"),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        cwd=bundle_path.parent,  # the token store is cwd-relative; the viewer and `tests` resolve by absolute path
        env={**os.environ, "PYTHONPATH": os.pathsep.join([str(_REPO_ROOT), os.environ.get("PYTHONPATH", "")])},
    )
    try:
        deadline = time.monotonic() + 10.0
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                pytest.fail(f"server exited early (rc={proc.returncode}):\n{proc.stdout.read()}")
            try:
                resp = httpx.get(f"http://127.0.0.1:{port}/health", timeout=0.5)
                if resp.status_code == 200:
                    break
            except httpx.TransportError as e:
                last_error = e
                time.sleep(0.1)
        else:
            pytest.fail(f"server never came up: {last_error}")
        yield port, headers
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def _run_a_cycle(bundle_path: Path, storage: SqliteStorageBackend, amount: float) -> str:
    """One off-target cycle through the REAL pipeline (`run_cycle` ->
    `Registry`/`Executor` built fresh, same convention as `core/__main__.py`
    and every `run_cycle` test) -- `transfer`'s `approval: human` parks it,
    writing `inferred`/`proposed`/`validated(outcome=pending)` ledger rows
    the subprocess's own poll loop then picks up. Returns the minted
    `proposal_id`."""
    bundle = load_bundle(bundle_path)
    registry = Registry(bundle)
    executor = Executor(registry, storage)
    transport = _ScriptedTransport([_emission(amount)])
    result = asyncio.run(
        run_cycle(bundle, storage, registry, executor, actor=_ACTOR, transport=transport)
    )
    assert len(result.executions) == 1
    execution = result.executions[0]
    assert execution.checkpoint_stage.value == "validated"
    assert execution.outcome.value == "pending"
    return execution.proposal_id


def _drain_until(ws, predicate, *, timeout: float = 10.0) -> list[dict]:
    """Reads `/stream` messages until `predicate(events)` is true, returning
    everything seen -- bounded so a genuinely broken poll loop fails this
    test loudly instead of hanging the suite (`DEFAULT_POLL_INTERVAL` is a
    real 1s tick here, unlike the injected-fast-poll in-process tests)."""
    deadline = time.monotonic() + timeout
    events: list[dict] = []
    while time.monotonic() < deadline:
        remaining = max(deadline - time.monotonic(), 0.1)
        try:
            raw = ws.recv(timeout=remaining)
        except TimeoutError:
            break
        events.append(json.loads(raw))
        if predicate(events):
            return events
    pytest.fail(f"predicate never satisfied; saw {events!r}")


def test_live_cycle_approve_reject(bundle_path, server):
    port, headers = server
    token = headers["Authorization"].removeprefix("Bearer ")
    bundle = load_bundle(bundle_path)
    writer = SqliteStorageBackend(bundle)
    base_url = f"http://127.0.0.1:{port}"

    try:
        with httpx.Client(base_url=base_url, timeout=5.0, headers=headers) as http:
            # The page's own first call: identify the agent before showing
            # anything it does (`GET /definition`).
            definition = http.get("/definition")
            assert definition.status_code == 200
            assert definition.json()["name"] == bundle.name

            with ws_connect(f"ws://127.0.0.1:{port}/stream", subprotocols=["loom.bearer", token], open_timeout=5) as ws:
                # --- scenario 1: approve releases the parked proposal -------
                proposal_id = _run_a_cycle(bundle_path, writer, amount=100)

                def _has_parked_gate(events: list[dict]) -> bool:
                    return any(
                        e["kind"] == "gate"
                        and e["data"]["proposal_id"] == proposal_id
                        and e["data"]["checkpoint_stage"] == "validated"
                        for e in events
                    )

                events = _drain_until(ws, _has_parked_gate)
                # Every event this one cycle wrote shares its own `cycle`
                # -- the live feed's own grouping key.
                cycles = {e["data"]["cycle"] for e in events}
                assert None not in cycles
                assert len(cycles) == 1

                pending = http.get("/proposals").raise_for_status().json()
                assert [p["proposal_id"] for p in pending] == [proposal_id]
                assert pending[0]["method"] == "transfer"
                assert pending[0]["params"] == {"amount": 100}

                approved = http.post(f"/proposals/{proposal_id}/approve")
                assert approved.status_code == 200, approved.text
                body = approved.json()
                assert body["checkpoint_stage"] == "executed"
                assert body["outcome"] == "success"
                assert body["result"] == {"echo": {"amount": 100}}

                # The release's own execution appears on the SAME stream the
                # page was already watching -- no reload, no second connect.
                def _has_executed_gate(events: list[dict]) -> bool:
                    return any(
                        e["kind"] == "gate"
                        and e["data"]["proposal_id"] == proposal_id
                        and e["data"]["checkpoint_stage"] == "executed"
                        for e in events
                    )

                _drain_until(ws, _has_executed_gate)
                assert http.get("/proposals").raise_for_status().json() == []

                # --- scenario 2: reject writes nothing (no execution) -------
                rejected_id = _run_a_cycle(bundle_path, writer, amount=200)

                def _has_parked_gate_2(events: list[dict]) -> bool:
                    return any(
                        e["kind"] == "gate"
                        and e["data"]["proposal_id"] == rejected_id
                        and e["data"]["checkpoint_stage"] == "validated"
                        for e in events
                    )

                _drain_until(ws, _has_parked_gate_2)

                rejected = http.post(f"/proposals/{rejected_id}/reject")
                assert rejected.status_code == 200, rejected.text
                rejected_body = rejected.json()
                assert rejected_body["checkpoint_stage"] == "failed"
                assert rejected_body["outcome"] == "rejected"
                assert rejected_body["result"] is None  # the handler was never invoked

                def _has_failed_gate(events: list[dict]) -> bool:
                    return any(
                        e["kind"] == "gate"
                        and e["data"]["proposal_id"] == rejected_id
                        and e["data"]["checkpoint_stage"] == "failed"
                        for e in events
                    )

                tail = _drain_until(ws, _has_failed_gate)
                # "Writes nothing" is an execution fact, not a ledger-silence
                # one -- the release itself is always recorded (the audit
                # trail). What must never appear, for this proposal, is an
                # `executed` stage: that would mean the handler ran anyway.
                assert not any(
                    e["kind"] == "gate"
                    and e["data"]["proposal_id"] == rejected_id
                    and e["data"]["checkpoint_stage"] == "executed"
                    for e in tail
                )
                assert http.get("/proposals").raise_for_status().json() == []
    finally:
        writer.close()


def test_viewer_same_real_process(server):
    port, _ = server
    # Served beside the API: the live
    # process that already answers `/health`/`/stream` also answers
    # `/viewer/`, same host, same port, no second server.
    resp = httpx.get(f"http://127.0.0.1:{port}/viewer/", timeout=5.0)
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]


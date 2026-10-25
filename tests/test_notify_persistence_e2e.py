"""Cooldown survives a restart (ADR 0005 §7), proved literally: two consecutive `python -m loom.core`
runs, in **separate OS processes**, against the same bundle/database, with a
standing notification rule and an unelapsed `cooldown`.

`python -m loom.core` turns one cycle and exits; cooldown state is caller-
threaded/in-memory (`core/loop.py`) and `_run` never re-threads it across
invocations, so only a real process boundary — not an in-process two-
`run_cycle`-call test (see `tests/test_core_loop.py`) — can rule out state
silently surviving somewhere. `build_transport` needs something real to
reach each cycle, so a tiny local HTTP server stands in for an OpenAI-
compatible endpoint; both subprocesses talk to the same instance.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from loom.config import load_bundle
from loom.storage import SqliteStorageBackend

from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_EMISSION = {
    "proposals": [],
    "output": {"recommendation": "flag", "rationale": "standing off-target condition"},
}


class _FixedReplyHandler(BaseHTTPRequestHandler):
    """One canned OpenAI-compatible chat-completions reply to every POST,
    regardless of path — the subprocess's `HttpChatTransport` only ever
    calls `<endpoint>/chat/completions`."""

    def do_POST(self) -> None:  # noqa: N802 (BaseHTTPRequestHandler's own naming)
        body = json.dumps({"choices": [{"message": {"content": json.dumps(_EMISSION)}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # keep pytest output clean
        pass


@pytest.fixture
def mock_llm_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FixedReplyHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def _write_bundle(tmp_path: Path, *, port: int, db_path: Path) -> Path:
    bundle = {
        "name": "cooldown-e2e",
        "schema_version": "v1",
        # Always false -> always off-target -> reasons (and so evaluates
        # notifications) every single cycle, forever -- the "standing
        # condition" the DoD names.
        "goal": {"objectives": {"always_off": "1 == 0"}},
        "behavior": {"directive": "terse test agent"},
        "inference": {
            "provider": "test",
            "model": "test-model",
            "endpoint": f"http://127.0.0.1:{port}/v1",
            "structured_output": "prompt_fallback",
        },
        "notifications": {
            "standing": {
                "when": "out.recommendation == 'flag'",
                "severity": "warning",
                "cooldown": "1h",
            }
        },
        # Absolute path: both subprocess invocations must resolve to the
        # exact same file regardless of each process's own cwd.
        "storage": {"options": {"path": str(db_path)}},
    }
    path = tmp_path / "bundle.json"
    path.write_text(json.dumps(bundle))
    return path


def _run_cli(bundle_path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "loom.core", str(bundle_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_cooldown_across_two_processes(tmp_path, mock_llm_server):
    port = mock_llm_server.server_address[1]
    db_path = tmp_path / "cooldown.sqlite3"
    bundle_path = _write_bundle(tmp_path, port=port, db_path=db_path)

    first = _run_cli(bundle_path)
    assert first.returncode == 0, first.stderr
    assert "notification[warning] standing:" in first.stdout

    # A fresh `python -m loom.core` process, no state threaded from the
    # first invocation except the shared database file -- exactly the
    # deployed shape (`deploy/launchd/com.loom.core.plist`: a fresh process
    # every `StartInterval`). If cooldown were still purely in-memory (the
    # bug this unit fixes), this would notify again.
    second = _run_cli(bundle_path)
    assert second.returncode == 0, second.stderr
    assert "notification[warning] standing:" not in second.stdout

    # The table holds exactly one row for the firing, matching what was
    # actually emitted -- not merely "a row can be written" (ADR 0005 §7).
    loaded = load_bundle(str(bundle_path))
    backend = SqliteStorageBackend(loaded, read_only=True)
    try:
        rows = backend.query_notifications()
        assert len(rows) == 1
        assert rows[0].rule == "standing"
        assert rows[0].severity.value == "warning"
        assert rows[0].context["recommendation"] == "flag"
    finally:
        backend.close()

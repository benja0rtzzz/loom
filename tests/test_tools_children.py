"""`report_to_parent`, the handler a child reports with (DESIGN.md §5): every way a report can
fail, against a real loopback server that answers as the parent's Agent API would. The server is
scripted per connection (answer, or drop the connection), so a retry is a second connection
the test can count. The happy path through a parent and its child is `tests/test_core_children_e2e.py`.
"""

from __future__ import annotations

import json
import socketserver
import threading
from collections.abc import Iterator
from contextlib import contextmanager

import pytest

from loom.tools import children
from loom.tools.children import Parent, ParentRefused, ParentUnreachable, report_to_parent

from .one_certificate import one_certificate  # noqa: F401  (a fixture)

RECORDS = [{"task": "t1"}, {"task": "t2"}]
STORED = {"records": [{"index": 0, "status": "stored", "reason": None}, {"index": 1, "status": "stored", "reason": None}]}


class _Parent(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, script: list) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.script = list(script)
        self.connections = 0
        self.requests: list[tuple[str, dict]] = []
        self._lock = threading.Lock()


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server: _Parent = self.server  # type: ignore[assignment]
        with server._lock:
            server.connections += 1
            step = server.script.pop(0) if len(server.script) > 1 else server.script[0]
        if step is None:
            return  # the connection is dropped with no answer: a transport error to the caller
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = self.request.recv(65536)
            if not chunk:
                return
            data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        length = int(next(line.split(b":")[1] for line in head.split(b"\r\n") if line.lower().startswith(b"content-length")))
        while len(body) < length:
            body += self.request.recv(65536)
        with server._lock:
            server.requests.append((head.split(b"\r\n")[0].decode(), json.loads(body)))
        status, payload = step
        out = json.dumps(payload).encode()
        self.request.sendall(
            b"HTTP/1.1 %d X\r\nContent-Type: application/json\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % (status, len(out)) + out
        )


@contextmanager
def parent(script: list) -> Iterator[_Parent]:
    server = _Parent(script)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


@pytest.fixture(autouse=True)
def quick_retries(monkeypatch):
    monkeypatch.setattr(children, "_REPORT_PAUSE", 0.01)


def _link(server: _Parent, adapter: str = "results") -> Parent:
    return Parent(api=f"http://127.0.0.1:{server.server_address[1]}", adapter=adapter)


async def test_a_report_is_posted_to_the_adapter():
    with parent([(200, STORED)]) as server:
        assert await report_to_parent(RECORDS, parent=_link(server)) == {"stored": 2}
    assert server.requests == [("POST /observations HTTP/1.1", {"adapter": "results", "records": RECORDS})]


async def test_no_parent_link_nothing_to_report():
    with pytest.raises(ParentUnreachable, match="no parent to report to"):
        await report_to_parent(RECORDS)  # (half a link is not spellable: a `Parent` has its address and its adapter)
    with pytest.raises(ParentUnreachable, match="no parent to report to"):
        await report_to_parent(RECORDS, parent=None)


async def test_a_gate_refusal_fails_the_report():
    refused = {"records": [
        {"index": 0, "status": "stored", "reason": None},
        {"index": 1, "status": "refused", "reason": "the gate wants a `task` field"},
    ]}
    with parent([(200, refused)]) as server:
        with pytest.raises(ParentRefused, match=r"refused 1 record\(s\).*the gate wants a `task` field"):
            await report_to_parent(RECORDS, parent=_link(server))  # a 200 that stored nothing of one record is not a delivered report


async def test_an_error_status_fails_the_report():
    with parent([(503, {"detail": "the parent has no store yet"})]) as server:
        with pytest.raises(ParentRefused, match="503.*no store yet"):
            await report_to_parent(RECORDS, parent=_link(server))
    assert server.connections == 1  # an answer, even a refusal, is not retried


async def test_a_late_parent_is_retried():
    with parent([None, None, (200, STORED)]) as server:
        assert await report_to_parent(RECORDS, parent=_link(server)) == {"stored": 2}  # the third try lands
    assert server.connections == 3


async def test_a_silent_parent_is_unreachable():
    with parent([None]) as server:
        with pytest.raises(ParentUnreachable, match="did not answer 3 times"):
            await report_to_parent(RECORDS, parent=_link(server))
    assert server.connections == 3

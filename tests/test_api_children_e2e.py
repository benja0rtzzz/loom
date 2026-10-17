"""`python -m loom.api` serving a parent that declares children, as a real OS process on a real
socket (DESIGN.md §5, §12). A cycle is started over `POST /cycles`, the parent's model (a real
HTTP endpoint with canned replies) asks its `spawn_worker` capability for a child, the child is
a process of its own over its own store, and its report lands as an observation on the parent's
push adapter, read back over `GET /observations`. A bad child refuses the serve. Every wait is
bounded; whatever children the served parent leaves are stopped and checked gone at teardown.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from loom.contracts import Bundle
from loom.core.runner import ProcessRunner
from loom.storage import SqliteStorageBackend

from .children_support import (
    QUIET, REPORT, child_bundle, free_port, model_app, parent_bundle, serving, until, write_json,
)

ROOT = Path(__file__).resolve().parent.parent
SPAWN = {
    "proposals": [{
        "method": "spawn_worker", "params": {"child": "worker", "task": [{"job": "t1"}]}, "rationale": "r",
    }],
    "output": {"recommendation": "spawn", "rationale": "r"},
}


class ServedParent:
    """A parent bundle and its child on disk, the parent's store made (as `python -m loom.core` makes
    it), and `python -m loom.api` for it started on demand."""

    def __init__(self, tmp_path: Path, parent_url: str, child_url: str, **ref) -> None:
        self.tmp_path = tmp_path
        self.conf = tmp_path / "conf"
        (tmp_path / "store").mkdir()
        write_json(self.conf / "worker.json", child_bundle(child_url))
        children = {"worker": {"bundle": "worker.json", "on_parent_exit": "detach", **ref}}
        self.data = parent_bundle(tmp_path / "store", children, parent_url)
        write_json(self.conf / "boss.json", self.data)
        self.bundle = Bundle.model_validate(self.data)
        SqliteStorageBackend(self.bundle).close()
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.log = tmp_path / "api.log"
        self.proc: subprocess.Popen | None = None
        self.pids: set[int] = set()

    def start(self) -> subprocess.Popen:
        with open(self.log, "wb") as log:
            self.proc = subprocess.Popen(
                [sys.executable, "-m", "loom.api", str(self.conf / "boss.json"), "--port", str(self.port)],
                stdout=log, stderr=subprocess.STDOUT, cwd=ROOT,
            )
        return self.proc

    def wait_healthy(self) -> None:
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            assert self.proc is not None
            if self.proc.poll() is not None:
                pytest.fail(f"the API exited with {self.proc.returncode}:\n{self.log.read_text()}")
            try:
                if httpx.get(f"{self.base}/health", timeout=1).status_code == 200:
                    return
            except httpx.TransportError:
                time.sleep(0.1)
        pytest.fail(f"the API never answered:\n{self.log.read_text()}")

    def lineage(self):
        store = SqliteStorageBackend(self.bundle, read_only=True)
        try:
            return store.query_lineage()
        finally:
            store.close()

    def results(self) -> list[dict]:
        resp = httpx.get(
            f"{self.base}/observations", params={"select": ["source", "fields"], "filter": "type == 'result'"}, timeout=10
        )
        return resp.json()["rows"]

    def stop(self) -> None:
        runner = ProcessRunner(grace=3.0)
        for row in self.lineage():
            self.pids.add(json.loads(row.handle)["pid"])
            if row.reaped_at is None:
                asyncio.run(runner.stop(row.handle))
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)


def _gone(pid: int) -> bool:
    try:
        os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


@pytest.fixture
def served(tmp_path):
    made = []
    contexts = []

    def build(**ref) -> ServedParent:
        urls = []
        for replies in ([SPAWN], [REPORT]):
            ctx = serving(model_app(replies))
            urls.append(ctx.__enter__())
            contexts.append(ctx)
        made.append(ServedParent(tmp_path, urls[0], urls[1], **ref))
        return made[-1]

    yield build
    leaked = []
    for parent in made:
        parent.stop()
        for pid in parent.pids:
            deadline = time.monotonic() + 5
            while not _gone(pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            if not _gone(pid):
                leaked.append(pid)
    for ctx in reversed(contexts):
        ctx.__exit__(None, None, None)
    assert not leaked, f"children left running: {leaked}"


def test_a_served_parent_hears_its_child(served):
    parent = served()
    api = parent.start()
    parent.wait_healthy()

    cycle = httpx.post(f"{parent.base}/cycles", json={"key": "k1"}, timeout=90)

    assert cycle.status_code == 200 and cycle.json()["error"] is None, parent.log.read_text()
    until(parent.results, what="the child's report as an observation on the served parent")
    assert parent.results()[0]["fields"] == {"task": "t1", "result": "done"}
    [row] = parent.lineage()
    pid = json.loads(row.handle)["pid"]
    assert row.alias == "worker" and row.reaped_at is None and pid not in (os.getpid(), api.pid)
    assert asyncio.run(ProcessRunner().alive(row.handle))  # a process of its own, started by the served API


def test_a_bad_child_refuses_the_serve(tmp_path):
    conf = tmp_path / "conf"
    (tmp_path / "store").mkdir()
    write_json(conf / "worker.json", child_bundle(None))
    children = {"worker": {"bundle": "worker.json", "deny": ["nuke"]}}
    write_json(conf / "boss.json", parent_bundle(tmp_path / "store", children))
    port = free_port()
    log = tmp_path / "api.log"
    with open(log, "wb") as out:
        proc = subprocess.Popen(
            [sys.executable, "-m", "loom.api", str(conf / "boss.json"), "--port", str(port)],
            stdout=out, stderr=subprocess.STDOUT, cwd=ROOT,
        )
    try:
        code = proc.wait(timeout=40)  # a server that started would still be here
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
        pytest.fail("the API started although a child could not spawn")
    assert code != 0 and "restricts capabilities ['nuke']" in log.read_text()
    with pytest.raises(httpx.TransportError):
        httpx.get(f"http://127.0.0.1:{port}/health", timeout=1)
    assert not (tmp_path / "store" / "boss.sqlite3").exists()  # and no store was made for it

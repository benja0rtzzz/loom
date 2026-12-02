"""A child's token travels in its stdin `Launch` alone: never in its argv or its environment. The process is a double (`Popen` is
faked and the health wait is skipped), so the test reads what the runner hands the operating system, not what a child does with it."""

from __future__ import annotations

import os

import pytest
from pydantic import ValidationError

from loom.core import runner as runner_module
from loom.core.runner import Launch, ParentLink, ProcessRunner

TOKEN = "parent.s3cret-token-value"


class FakeStdin:
    def __init__(self) -> None:
        self.data = b""
        self.closed = False

    def write(self, data: bytes) -> None:
        self.data += data

    def close(self) -> None:
        self.closed = True


class FakeProcess:
    def __init__(self, args, kwargs) -> None:
        self.args, self.kwargs = args, kwargs
        self.stdin = FakeStdin()
        self.pid = 4242

    def poll(self):
        return None


async def test_token_only_in_stdin_launch(tmp_path, monkeypatch):
    procs: list[FakeProcess] = []

    def fake_popen(args, **kwargs):
        procs.append(FakeProcess(args, kwargs))
        return procs[-1]

    async def healthy(self, proc, api, log_path):
        return None

    monkeypatch.setattr(runner_module.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(ProcessRunner, "_await_health", healthy)
    launch = Launch(
        alias="worker", instance="i1", bundle={"name": "worker"}, source_dir=str(tmp_path), depth_remaining=0,
        parent=ParentLink(api="http://127.0.0.1:9", adapter="results", token=TOKEN),
    )

    await ProcessRunner().start(launch, workdir=tmp_path / "child")

    [proc] = procs
    assert TOKEN not in " ".join(proc.args)  # not in argv
    assert not any(TOKEN in str(value) for value in proc.kwargs.values())  # not in what the child is started with
    assert not any(TOKEN in value for value in os.environ.values())  # not in this process's environment either
    assert TOKEN in proc.stdin.data.decode()  # only the stdin Launch carries it
    assert Launch.model_validate_json(proc.stdin.data).parent.token == TOKEN
    assert proc.stdin.closed


def test_parent_link_token_is_required():
    with pytest.raises(ValidationError):
        ParentLink(api="http://127.0.0.1:9", adapter="results")

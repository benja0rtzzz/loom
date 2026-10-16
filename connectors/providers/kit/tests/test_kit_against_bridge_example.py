"""End-to-end: the kit driving the real `bridge-example` console script as
a subprocess HTTP server. This is the suite's proof that the kit's wire
contract and bridge-example's implementation agree -- the same role
`test_kit_against_tap_example.py` plays in `connectors/adapters/kit`, adapted from a
stdio subprocess to an HTTP subprocess.
"""

from __future__ import annotations

import socket
import subprocess
import time

import pytest

from loom_bridge_kit import assert_bridge_conforms
from loom_bridge_kit.client import post_json


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_until_ready(base_url: str, *, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = post_json(
            f"{base_url}/chat/completions",
            {"model": "m", "messages": [{"role": "user", "content": "ping"}]},
            timeout=1.0,
        )
        if result.connected:
            return
        time.sleep(0.1)
    raise RuntimeError(f"bridge-example never came up at {base_url}")


@pytest.fixture()
def bridge_example_url():
    port = _free_port()
    proc = subprocess.Popen(
        ["bridge-example", "--port", str(port)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        _wait_until_ready(base_url)
        yield base_url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5.0)


def test_bridge_example_conforms(bridge_example_url):
    # assert_bridge_conforms raises AssertionError (with every failing
    # check's detail) if anything fails -- nothing further to assert here.
    assert_bridge_conforms(bridge_example_url, "bridge-example")

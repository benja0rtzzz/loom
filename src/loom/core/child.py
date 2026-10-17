"""A child agent, as the process a parent starts: the module `loom.core.child` run with `--fd N --lock-fd M`.

The runner (`core.runner.ProcessRunner`) starts this with a listening loopback socket on
descriptor N and the child's `Launch` JSON on stdin, and the child serves its own Agent API
(`create_app`, DESIGN.md §12) there over its own store until it is stopped. Descriptor M is its
lock file, already flocked by the runner before the child existed: the child only keeps it open
for as long as it lives, and that lock is how a parent, even a restarted one, asks whether it
still runs. Nothing but that API and the environment the runner set reaches it afterwards.
Nothing here is an operator's entry point; the API module serves a bundle someone runs by hand.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import socket
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from ..contracts.bundle import Bundle
from ..storage import SqliteStorageBackend, StorageBackend
from .children import Supervision
from .runner import Launch, Runner

if TYPE_CHECKING:
    from fastapi import FastAPI

__all__ = ["build_child_app", "main"]


def build_child_app(launch: Launch, *, runner: Runner, self_api: str) -> tuple[FastAPI, StorageBackend]:
    """A child's Agent API app over its own store (created here, in the folder `launch`
    placed it in) and the store, whose lifetime is the caller's. `runner` is the one the child's
    own children would start under and `self_api` the address this app is served at, which
    they reply to."""
    # Lazy: the server libraries are absent on an iOS host (ADR 0012 §1), which never serves a child.
    from ..api.app import create_app
    from .__main__ import build_commands

    bundle = Bundle.model_validate(launch.bundle)
    Path(bundle.storage.options["path"]).parent.mkdir(parents=True, exist_ok=True)
    storage = SqliteStorageBackend(bundle, shared_across_threads=True)
    supervision = Supervision(
        base_dir=Path(launch.source_dir), handed_depth=launch.depth_remaining, self_api=self_api, runner=runner,
    )
    commands = build_commands(bundle, storage, supervision=supervision)
    return create_app(bundle, storage, commands=commands), storage


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m loom.core.child")
    parser.add_argument("--fd", type=int, required=True, help="the listening socket the parent bound")
    parser.add_argument(
        "--lock-fd", type=int, required=True, help="the lock file, locked by the parent, whose lock says this child lives"
    )
    args = parser.parse_args(argv)
    launch = Launch.model_validate_json(sys.stdin.read())
    lock = args.lock_fd
    os.ftruncate(lock, 0)
    os.pwrite(lock, str(os.getpid()).encode(), 0)  # so a parent that knows only the lock can stop this child
    # Lazy as above; `ProcessRunner` is what this child's own children would start under.
    import uvicorn

    from .runner import ProcessRunner

    sock = socket.socket(fileno=args.fd)
    self_api = f"http://127.0.0.1:{sock.getsockname()[1]}"
    app, storage = build_child_app(launch, runner=ProcessRunner(), self_api=self_api)
    try:
        asyncio.run(uvicorn.Server(uvicorn.Config(app, log_level="warning")).serve(sockets=[sock]))
    finally:
        storage.close()
        os.close(lock)
    return 0


if __name__ == "__main__":
    sys.exit(main())

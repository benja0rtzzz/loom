"""A child agent's app, and the process that serves one: the module `loom.core.child` run with `--fd N --lock-fd M`.

`build_child_app` is the child: its own bundle, store, registry and cycles behind its own Agent API
(`create_app`, DESIGN.md §12), whichever runner serves it. `core.runner.InProcessRunner` serves the app
inside the parent's process; `core.runner.ProcessRunner` starts this module in a process of its own, with
a listening loopback socket on descriptor N and the child's `Launch` JSON on stdin, and it serves the same
app there until it is stopped. Descriptor M is its lock file, already flocked by the runner before the child
existed: the child only keeps it open for as long as it lives, and that lock is how a parent, even a restarted
one, asks whether it still runs. Nothing but that API reaches it afterwards.
Nothing here is an operator's entry point; the API module serves a bundle someone runs by hand.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import socket
import sys
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from ..contracts.bundle import Bundle
from ..secrets import FileSecretBackend
from ..storage import SqliteStorageBackend, StorageBackend
from ..tools.children import Parent
from .children import Supervision, child_secrets
from .runner import Launch, Runner

if TYPE_CHECKING:
    from fastapi import FastAPI

__all__ = ["build_child_app", "main"]


def build_child_app(launch: Launch, *, runner: Runner, self_api: str) -> tuple[FastAPI, StorageBackend]:
    """A child's Agent API app over its own store (created here, in the folder `launch`
    placed it in) and the store, whose lifetime is the caller's. `runner` is the one the child's
    own children would start under and `self_api` the address this app is served at, which
    they reply to. The child reports to the parent `launch` names through `runner`."""
    # Lazy: the server libraries are absent on an iOS host (ADR 0012 §1), which never serves a child.
    from ..api.app import LOOPBACK_HOSTS, create_app
    from ..api.tokens import TokenCheck, namespace_for
    from .__main__ import build_commands

    bundle = Bundle.model_validate(launch.bundle)
    folder = Path(bundle.storage.options["path"]).parent
    folder.mkdir(parents=True, exist_ok=True)
    storage = SqliteStorageBackend(bundle, shared_across_threads=True)
    try:
        supervision = Supervision(
            base_dir=Path(launch.source_dir), handed_depth=launch.depth_remaining, self_api=self_api, runner=runner,
            secrets=child_secrets(folder),
        )
        link = launch.parent
        parent = (
            Parent(link.api, link.adapter, partial(runner.parent_client, link.api, link.token)) if link is not None else None
        )
        commands = build_commands(bundle, storage, supervision=supervision, parent=parent)
        # (the app admits the name it is served at, as `--host` does for the API server: ADR 0008)
        allowed = list(dict.fromkeys([*LOOPBACK_HOSTS, urlsplit(self_api).hostname]))
        # The callers this child checks are the ones its parent issued into its own folder (`core.children`).
        signin = TokenCheck(child_secrets(folder), namespace_for(bundle.name))
        return create_app(bundle, storage, signin=signin, commands=commands, allowed_hosts=allowed, secrets=FileSecretBackend()), storage
    except BaseException:
        storage.close()
        raise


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
    # Lazy as above. A child of a process child is a process too: a reap of the child finds each by its row and its lock.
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

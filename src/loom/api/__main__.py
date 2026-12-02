"""`python -m loom.api <bundle.yaml|.json>` — serve `create_app`'s full agent
API (`/health` `/info` `/status` `/observations` `/reports` `/proposals`,
DESIGN.md §12) for one bundle, over the SQLite file `python -m loom.core` (or
a real deployment's scheduler) writes to — `storage` is a `PendingStorage`
(`lazy_storage.py`), so this starts even before that file exists; see its
docstring for what it answers until then. Not a scheduler itself: nothing here
turns the heartbeat loop on a cadence — but `POST /proposals/{id}/approve` does
execute on demand, when an operator releases a proposal the gate parked, and
`POST /cycles` and `POST /observations` act, on a store `python -m loom.core` created.

`uvicorn`/`.app` are `sys_platform != 'ios'` (ADR 0012 §1), so a missing host gets
this module's own one-line reason, never a bare `import uvicorn` traceback.
The import stays at module scope (not deferred into `main()`) so `uvicorn`/
`create_app`/`LOOPBACK_HOSTS` stay patchable (`test_instructions_security.py`);
`__init__.py`'s lazy `create_app` keeps plain `import loom.api` clear of it.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from ..config import load_bundle
from ..core.__main__ import build_commands
from ..core.children import Supervision
from ..core.commands import LazyCommands
from ..secrets import FileSecretBackend
from .lazy_storage import PendingStorage

_SERVER_LIBS = ("uvicorn", "fastapi", "starlette")

try:
    import uvicorn

    from .app import LOOPBACK_HOSTS, create_app
    from .tokens import TokenCheck, namespace_for

    _SERVER_IMPORT_ERROR: ModuleNotFoundError | None = None
except ModuleNotFoundError as _exc:
    # A bare `except ImportError` also swallowed an
    # unrelated import bug inside `.app` on a host that HAS the server libs
    # (CLAUDE.md: fail loudly on the interior) -- narrowed to the one
    # exception type a genuinely missing top-level package raises, and only
    # for these three names; anything else re-raises with its own traceback.
    if (_exc.name or "").split(".")[0] not in _SERVER_LIBS:
        raise
    uvicorn = None  # type: ignore[assignment]
    LOOPBACK_HOSTS = None  # type: ignore[assignment]
    create_app = None  # type: ignore[assignment]
    TokenCheck = namespace_for = None  # type: ignore[assignment,misc]
    _SERVER_IMPORT_ERROR = _exc


def _supervision(bundle, bundle_path: str, host: str, port: int, secrets: FileSecretBackend) -> Supervision | None:
    """What a parent served from here needs to supervise its children: where their bundles sit
    (beside its own file), the address they report back to, which only a fixed port names, and the
    secret store its own API checks callers in, where it issues the token each child reports with.
    Built with the first command, like the rest of the wiring, so a bundle that cannot be wired is
    a 503 saying why, and the server still starts."""
    if not bundle.agents.children:
        return None
    if port == 0:
        raise ValueError("a bundle that declares agents.children needs a fixed --port: its children report back to it there")
    reply_host = "127.0.0.1" if host == "0.0.0.0" else host  # children reach this server from the machine it runs on
    return Supervision(
        base_dir=Path(bundle_path).resolve().parent, self_api=f"http://{reply_host}:{port}", secrets=secrets,
    )


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if _SERVER_IMPORT_ERROR is not None:
        print(
            f"python -m loom.api: server libraries not installed ({_SERVER_IMPORT_ERROR}) -- "
            "this host has no fastapi/uvicorn (an iOS embed skips them); "
            "the API server cannot run here",
            file=sys.stderr,
        )
        return 1
    parser = argparse.ArgumentParser(prog="python -m loom.api")
    parser.add_argument("bundle_path")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--allow-host",
        action="append",
        default=[],
        metavar="NAME",
        help="also admit this Host header (repeatable), e.g. a LAN IP behind --host 0.0.0.0",
    )
    parser.add_argument(
        "--viewer",
        default=None,
        metavar="DIR",
        help="serve the live viewer page (clients/viewer/) at /viewer, from this directory; "
        "omit for a headless API with no /viewer route",
    )
    args = parser.parse_args(argv)
    if ":" in args.host or any(":" in h for h in args.allow_host):
        # Starlette's TrustedHostMiddleware splits Host on the first ":", so a
        # bracketed IPv6 Host header ("[::1]:8000") can never match: every
        # request would 400. Refuse up front instead of serving a dead port.
        parser.error("--host/--allow-host must be IPv4 addresses or hostnames (IPv6 is refused)")
    if any("*" in h for h in args.allow_host):
        # Starlette reads "*" as allow-any and "*.x" as a domain wildcard; the
        # flag names concrete hosts only, or it reopens DNS rebinding (ADR 0008).
        parser.error("--allow-host takes a concrete host name, not a wildcard")
    viewer_dir: Path | None = None
    if args.viewer is not None:
        viewer_dir = Path(args.viewer)
        if not viewer_dir.is_dir():
            # Refused at startup with a reason -- never silently skipped, which would serve a headless
            # API with no indication the flag was even noticed.
            parser.error(f"--viewer is not a directory: {viewer_dir}")

    # A parent that declares children is refused here, by `load_bundle`, if any could not spawn.
    bundle = load_bundle(args.bundle_path)
    # No fail-fast probe here anymore: a bundle whose
    # loop has never run once was previously refused at startup, which also
    # refused the one thing a connected viewer most wants -- watching that
    # very first cycle live. `PendingStorage` carries the probe instead,
    # lazily, per call, becoming the real (writable -- `POST
    # /proposals/{id}/approve|reject`, the lifecycle surface, needs
    # to write) backend itself the moment `python -m loom.core` creates it.
    storage = PendingStorage(bundle)
    # The bound `--host` is admitted on top of the loopback names, so a
    # deliberate non-loopback bind stays reachable under that address; a
    # wildcard bind admits only what `--allow-host` names (ADR 0008, fail-closed).
    allowed = list(dict.fromkeys([*LOOPBACK_HOSTS, args.host, *args.allow_host]))
    # `POST /cycles` and `POST /observations` run with the dependencies `python -m loom.core`
    # builds (shared), built on the first command: the server starts as it always did, however
    # they turn out.
    # Every route but liveness refuses a request without a token this agent issued (`python -m loom.api.tokens`).
    secrets = FileSecretBackend()
    commands = LazyCommands(
        lambda: build_commands(
            bundle, storage, supervision=_supervision(bundle, args.bundle_path, args.host, args.port, secrets),
        )
    )
    signin = TokenCheck(secrets, namespace_for(bundle.name))
    if not signin.callers():
        print(
            "python -m loom.api: no caller holds a token for this agent yet; issue one with "
            f"`python -m loom.api.tokens issue {args.bundle_path} <caller-id>`",
            file=sys.stderr,
        )
    app = create_app(bundle, storage, signin=signin, allowed_hosts=allowed, viewer_dir=viewer_dir, commands=commands, secrets=secrets)
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())

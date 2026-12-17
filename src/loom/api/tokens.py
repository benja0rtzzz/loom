"""Bearer tokens for the Agent API: which calling app a request is, by a secret only it holds.

A token is ``<caller-id>.<secret>``: the caller id names the calling app (letters, digits, ``_``,
``-``), the secret is ``secrets.token_urlsafe(32)``. Loom keeps only the secret's SHA-256 hex with
the caller's kind and roles, as JSON at ``vault://<namespace>/<caller-id>`` in the secret store
(ADR 0008), so the token itself is shown once, by ``issue``, and never stored. A check reads that
one ref on every request and never caches, so a revoke takes effect at once. The caller it names
is the actor a capability condition reads (ADR 0003 §3).

``python -m loom.api.tokens issue <bundle.yaml> <caller-id> [--kind human|service] [--role R ...]``
prints the token, and nothing else, on stdout. ``... revoke <bundle.yaml> <caller-id>`` deletes it.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import re
import secrets
import sys
from collections.abc import Callable, Sequence
from typing import Annotated

from fastapi import Header, HTTPException

from ..config import load_bundle
from ..contracts.action import Principal, PrincipalKind
from ..delegated.caller import is_run_caller
from ..secrets import FileSecretBackend, SecretResolutionError, namespace_for

__all__ = [
    "SUBPROTOCOL", "CallerExists", "TokenCheck", "bearer_caller", "held", "hold", "issue", "main",
    "namespace_for", "revoke", "unhold", "websocket_token",
]

# The WebSocket's offered subprotocols are ``["loom.bearer", <token>]``; the server accepts with the first.
SUBPROTOCOL = "loom.bearer"

_CALLER_ID_RE = re.compile(r"[A-Za-z0-9_-]+")
_TOKEN_BYTES = 32


class CallerExists(Exception):
    """``issue`` names a caller that already holds a token: revoke it first, so no token is replaced silently."""


def _ref(namespace: str, caller_id: str) -> str:
    return f"vault://{namespace}/{caller_id}"


def _check_caller_id(caller_id: str) -> None:
    if not _CALLER_ID_RE.fullmatch(caller_id):
        raise ValueError(f"caller id {caller_id!r}: letters, digits, '_' and '-' only")


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def issue(
    backend: FileSecretBackend,
    namespace: str,
    caller_id: str,
    *,
    kind: PrincipalKind = PrincipalKind.service,
    roles: Sequence[str] = (),
    replace: bool = False,
) -> str:
    """Store a new caller's record and return its token, the only time the secret exists in clear.
    `replace` revokes a record the caller already holds first (a child started again, or a folder
    a persistent child reuses), so a token is replaced on purpose and never silently."""
    _check_caller_id(caller_id)
    if caller_id in backend.names(namespace):
        if not replace:
            raise CallerExists(f"caller {caller_id!r} already holds a token; revoke it first")
        revoke(backend, namespace, caller_id)
    secret = secrets.token_urlsafe(_TOKEN_BYTES)
    record = {"kind": kind.value, "roles": list(roles), "secret_sha256": _digest(secret)}
    backend.put(_ref(namespace, caller_id), json.dumps(record, sort_keys=True))
    return f"{caller_id}.{secret}"


def revoke(backend: FileSecretBackend, namespace: str, caller_id: str) -> bool:
    """Delete a caller's record; False when it held none."""
    _check_caller_id(caller_id)
    return backend.remove(_ref(namespace, caller_id))


def hold(backend: FileSecretBackend, namespace: str, name: str, text: str) -> None:
    """Keep text an agent must send again (a token it was issued, and what goes with it) under `name`
    in its own store: the token's digest is kept by the caller that checks it, never this text."""
    _check_caller_id(name)
    backend.put(_ref(namespace, name), text)


def held(backend: FileSecretBackend, namespace: str, name: str) -> str | None:
    """What `hold` kept under `name`, or None when nothing is kept there."""
    _check_caller_id(name)
    try:
        return backend.resolve(_ref(namespace, name))
    except SecretResolutionError:
        return None


def unhold(backend: FileSecretBackend, namespace: str, name: str) -> bool:
    """Forget what `hold` kept under `name`; False when nothing was."""
    _check_caller_id(name)
    return backend.remove(_ref(namespace, name))


class TokenCheck:
    """Which caller a bearer token names, read from the store on every call."""

    def __init__(self, backend: FileSecretBackend, namespace: str) -> None:
        self._backend = backend
        self._namespace = namespace

    def callers(self) -> list[str]:
        return self._backend.names(self._namespace)

    def authenticate(self, token: str | None) -> Principal | None:
        """The actor a valid token names, or None for a missing, malformed, unknown, revoked or wrong one."""
        if not token:
            return None
        caller_id, dot, secret = token.partition(".")
        if not dot or not secret or not _CALLER_ID_RE.fullmatch(caller_id):
            return None
        try:
            raw = self._backend.resolve(_ref(self._namespace, caller_id))
        except SecretResolutionError:
            return None
        try:
            record = json.loads(raw)
            kind = PrincipalKind(record["kind"])
            roles = [str(role) for role in record["roles"]]
            expected = str(record["secret_sha256"])
        except (ValueError, KeyError, TypeError):
            return None
        if not hmac.compare_digest(_digest(secret).encode("ascii"), expected.encode("utf-8")):
            return None
        return Principal(id=caller_id, kind=kind, roles=roles, authenticated=True)


def _bearer_token(authorization: str | None) -> str | None:
    if authorization is None:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token or " " in token:
        return None
    return token


def websocket_token(offered: Sequence[str]) -> str | None:
    """The token a WebSocket client offers: the second of ``["loom.bearer", <token>]``."""
    return offered[1] if len(offered) == 2 and offered[0] == SUBPROTOCOL else None


def bearer_caller(check: TokenCheck, *, runs: bool = False) -> Callable[..., Principal]:
    """A FastAPI dependency: the caller a request's ``Authorization: Bearer`` names, else 401.
    The 401 never echoes the token it refused. A run's token (`delegated.caller.is_run_caller`) is refused
    with 403 unless the route admits runs (`runs`): a run opens only the routes it needs, and releases nothing."""

    # (a credential is no argument of any call: the public listing leaves the header out, so no tool takes it as one)
    def caller(authorization: Annotated[str | None, Header(include_in_schema=False)] = None) -> Principal:
        principal = check.authenticate(_bearer_token(authorization))
        if principal is None:
            raise HTTPException(
                status_code=401,
                detail="a valid bearer token is required",
                headers={"WWW-Authenticate": "Bearer"},
            )
        if not runs and is_run_caller(principal.id):
            raise HTTPException(status_code=403, detail="a run's token opens only the routes its run needs")
        return principal

    return caller


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m loom.api.tokens")
    commands = parser.add_subparsers(dest="command", required=True)
    issue_cmd = commands.add_parser("issue", help="print a new token for a calling app, once")
    issue_cmd.add_argument("bundle_path")
    issue_cmd.add_argument("caller_id")
    issue_cmd.add_argument("--kind", choices=["human", "service"], default="service")
    issue_cmd.add_argument("--role", action="append", default=[], dest="roles", metavar="R")
    revoke_cmd = commands.add_parser("revoke", help="delete a calling app's token")
    revoke_cmd.add_argument("bundle_path")
    revoke_cmd.add_argument("caller_id")
    args = parser.parse_args(argv)
    if args.command == "issue" and is_run_caller(args.caller_id):
        # `run-` names a delegated run's own token, minted by the run itself (`issue` is shared, so the check is here)
        print(f"python -m loom.api.tokens: caller id {args.caller_id!r} is reserved for a run's own token", file=sys.stderr)
        return 1

    namespace = namespace_for(load_bundle(args.bundle_path).name)
    backend = FileSecretBackend()
    try:
        if args.command == "issue":
            token = issue(
                backend, namespace, args.caller_id,
                kind=PrincipalKind(args.kind), roles=args.roles,
            )
            print(token)
            return 0
        if not revoke(backend, namespace, args.caller_id):
            print(f"no token for caller {args.caller_id!r}", file=sys.stderr)
            return 1
        print(f"revoked {args.caller_id}")
        return 0
    except (ValueError, CallerExists) as exc:
        print(f"python -m loom.api.tokens: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

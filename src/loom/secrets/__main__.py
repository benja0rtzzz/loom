"""``python -m loom.secrets`` — store, list and remove the secrets a bundle's ``secret_ref``
resolves to, in the default file store (``./.loom/secrets``, the store the API and bundles
share when started from one folder; ADR 0008).

    set vault://<namespace>/<name>     store the secret read from standard input
    list <namespace>                   the names stored under a namespace, never values
    delete vault://<namespace>/<name>  remove one secret

The value is read from standard input and never taken from an argument, so it stays out of
shell history. One trailing newline is stripped; empty input is refused. Nothing the command
prints or raises carries a value: a refused ref is reported by the backend's own error, and a
stray extra argument is refused with the usage line, never echoed.
"""

from __future__ import annotations

import sys

from .backend import SecretResolutionError
from .file_backend import FileSecretBackend

_USAGE = (
    "usage: python -m loom.secrets set vault://<namespace>/<name> < secret\n"
    "       python -m loom.secrets list <namespace>\n"
    "       python -m loom.secrets delete vault://<namespace>/<name>"
)


def _set(backend: FileSecretBackend, ref: str) -> int:
    value = sys.stdin.read()
    if value.endswith("\n"):
        value = value[:-1]
    if not value:
        print("loom.secrets: empty input; nothing stored", file=sys.stderr)
        return 1
    backend.put(ref, value)
    print(f"stored {ref}")
    return 0


def _delete(backend: FileSecretBackend, ref: str) -> int:
    if not backend.remove(ref):
        print(f"loom.secrets: no secret stored at {ref!r}", file=sys.stderr)
        return 1
    print(f"deleted {ref}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Run one subcommand; return the process exit code (0 on success, 1 on a refused or
    failed store operation, 2 on a usage error)."""
    if argv is None:
        argv = sys.argv[1:]
    if len(argv) != 2 or argv[0] not in ("set", "list", "delete"):
        print(_USAGE, file=sys.stderr)
        return 2
    command, target = argv
    backend = FileSecretBackend()
    try:
        if command == "set":
            return _set(backend, target)
        if command == "list":
            for name in backend.names(target):
                print(name)
            return 0
        return _delete(backend, target)
    except (SecretResolutionError, OSError) as exc:
        print(f"loom.secrets: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

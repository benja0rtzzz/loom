"""``FileSecretBackend`` — the v0 secrets store: a file inside Loom's own data
directory (CLAUDE.md "Loom is a tenant"), one file per resolved ref, 0600
permissions on the file and 0700 on its containing directory. No OS keychain
in v0 (maintainer ruling, 2026-08-01) and no encryption at rest: a headless
agent has no interactive moment to supply a passphrase, and a
key stored beside the data it protects adds no protection (the bootstrap
problem — real encryption-at-rest becomes meaningful once a v2 external
backend, e.g. Keychain, can hold the master key). File permissions are v0's
actual, honestly-scoped protection; see ADR 0008.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from .backend import SecretBackend, SecretResolutionError

DEFAULT_SECRETS_DIR = Path(".loom") / "secrets"

# vault://<namespace>/<name> -- exactly two path segments, alnum/-/_ only. No
# '.' in the charset means '..' has no spelling: a traversal segment is
# unrepresentable rather than rejected by a runtime check (house style,
# CLAUDE.md "illegal states unspellable").
_REF_RE = re.compile(r"vault://([A-Za-z0-9_-]+)/([A-Za-z0-9_-]+)")
_NAMESPACE_RE = re.compile(r"[A-Za-z0-9_-]+")


def _parse_ref(ref: str) -> tuple[str, str]:
    match = _REF_RE.fullmatch(ref)
    if not match:
        raise SecretResolutionError(
            f"malformed secret_ref {ref!r}: expected 'vault://<namespace>/<name>'"
        )
    return match.group(1), match.group(2)


class FileSecretBackend(SecretBackend):
    """``<base_dir>/<namespace>/<name>`` holds the raw credential text.
    ``base_dir`` defaults to ``./.loom/secrets`` — the same Loom-owned-namespace
    convention as ``loom.storage.sqlite_backend.DEFAULT_DATA_DIR``.
    """

    def __init__(self, base_dir: Path | str | None = None) -> None:
        self._base_dir = Path(base_dir) if base_dir is not None else DEFAULT_SECRETS_DIR

    def resolve(self, ref: str) -> str:
        namespace, name = _parse_ref(ref)
        path = self._base_dir / namespace / name
        try:
            return path.read_text(encoding="utf-8").rstrip("\n")
        except FileNotFoundError:
            raise SecretResolutionError(f"no secret stored at {ref!r}") from None
        except OSError as exc:
            raise SecretResolutionError(f"secret at {ref!r} is unreadable: {exc}") from None

    def put(self, ref: str, value: str) -> None:
        """Write ``value`` for ``ref`` — the v0 dev/test seeding path; no CLI
        ships one in this unit (out of scope). Uses ``os.open`` with
        an explicit 0600 create-mode so the file is never briefly
        world-readable between creation and a later ``chmod`` (umask can only
        remove bits from a requested mode, never add them, so 0600 requested
        is 0600 or tighter regardless of umask)."""
        namespace, name = _parse_ref(ref)
        dir_path = self._base_dir / namespace
        dir_path.mkdir(parents=True, exist_ok=True)
        dir_path.chmod(0o700)
        path = dir_path / name
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(value)
        path.chmod(0o600)  # belt-and-suspenders: a pre-existing file's mode may predate this write

    def names(self, namespace: str) -> list[str]:
        """The names stored under ``namespace``, sorted; empty when none is. The one listing the
        bearer-token store needs to say whether an agent has any caller yet (`api/tokens.py`)."""
        if not _NAMESPACE_RE.fullmatch(namespace):
            raise SecretResolutionError(f"malformed secret namespace {namespace!r}")
        directory = self._base_dir / namespace
        if not directory.is_dir():
            return []
        return sorted(p.name for p in directory.iterdir() if p.is_file())

    def remove(self, ref: str) -> bool:
        """Delete the secret at ``ref``; False when none is stored there. Revoking a bearer token
        is this call (`api/tokens.py`), so the file goes and nothing of the secret is kept."""
        namespace, name = _parse_ref(ref)
        try:
            (self._base_dir / namespace / name).unlink()
        except FileNotFoundError:
            return False
        return True

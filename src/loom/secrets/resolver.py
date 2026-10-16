"""``write_ephemeral_auth_config`` — the injection helper: hands a launched
adapter its resolved credential via a 0600 temp JSON file, passed as
``--config <path>``, never argv (argv is visible to any co-resident process
via ``ps``/``/proc``). File delivery, not an env var: a live reproduction
found singer-sdk's env-config parser flattens nested keys (tap-gmail's OAuth
fields), so env-only credential delivery silently resolves to nothing for a
real credentialed tap. The default backend is
:class:`~loom.secrets.file_backend.FileSecretBackend` (v0's only backend);
passing ``backend`` explicitly is how a v2 caller — or a test — swaps it.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from ..contracts.adapter import AuthSpec, AuthType
from .backend import SecretBackend, SecretResolutionError
from .file_backend import FileSecretBackend

__all__ = ["SecretResolutionError", "write_ephemeral_auth_config"]


def write_ephemeral_auth_config(auth: AuthSpec, backend: SecretBackend | None = None) -> Path | None:
    """Resolve ``auth.secret_ref`` and write its material verbatim to a fresh
    temp file (``tempfile.mkstemp`` — 0600 by construction, no separate
    ``chmod`` needed). Returns ``None`` for ``AuthType.none`` (nothing to
    deliver). Raises :class:`SecretResolutionError` when the ref doesn't
    resolve; the caller (``SingerAdapter.fetch``) decides what that means for
    its own cycle. Deleting the file once the subprocess is done is the
    caller's job — this function only ever creates one."""
    if auth.type is AuthType.none:
        return None
    assert auth.secret_ref is not None  # AuthSpec's own validator guarantees this
    backend = backend if backend is not None else FileSecretBackend()
    material = backend.resolve(auth.secret_ref)  # raises before any file touches disk

    fd, name = tempfile.mkstemp(prefix="loom-secret-", suffix=".json")
    path = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(material)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path

"""Secrets — resolving a bundle's ``secret_ref`` pointers to credential
material for a launched adapter.

v0 backend is :class:`FileSecretBackend`: a file inside Loom's own data
directory, 0600/0700 permissions, no OS keychain and no encryption at rest
(the master-key bootstrap problem; ADR 0008). :class:`SecretBackend` is the
seam a v2 backend (Keychain, a user-supplied location) implements without
touching callers. ``write_ephemeral_auth_config`` is the one wired consumer
today: it hands a launched adapter (``SingerAdapter``) its resolved
credential via a 0600 temp ``--config`` file, never argv or an env var
(env-var config delivery flattens tap-gmail's nested OAuth fields). See
DESIGN.md §3.
"""

from .backend import SecretBackend, SecretResolutionError, namespace_for
from .file_backend import DEFAULT_SECRETS_DIR, FileSecretBackend
from .resolver import write_ephemeral_auth_config

__all__ = [
    "DEFAULT_SECRETS_DIR",
    "FileSecretBackend",
    "SecretBackend",
    "SecretResolutionError",
    "namespace_for",
    "write_ephemeral_auth_config",
]

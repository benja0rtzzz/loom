"""``SecretBackend`` — the secrets-resolution interface.

v0 ships exactly one concrete backend
(:class:`~loom.secrets.file_backend.FileSecretBackend`); the interface exists
so a v2 backend (macOS Keychain, a user-supplied location) can implement the
same surface later without touching callers — additive, not a rewrite
(maintainer ruling, 2026-08-01). See DESIGN.md §3.
"""

from __future__ import annotations

import hashlib
import re
from abc import ABC, abstractmethod

from ..errors import LoomError


class SecretResolutionError(LoomError):
    """A ``secret_ref`` did not resolve — malformed URI, no matching entry, or
    an unreadable store. The message names the *ref*, never the value (there
    is none to leak here by construction: resolution failed before any
    credential material existed)."""


class SecretBackend(ABC):
    """Resolves a ``secret_ref`` URI to its credential material. Implementations
    never log or echo the resolved value — only the caller decides where it
    goes (an ephemeral config file for a launched adapter, today's only wired
    consumer, ``loom.secrets.resolver.write_ephemeral_auth_config``)."""

    @abstractmethod
    def resolve(self, ref: str) -> str:
        """Return the credential material ``ref`` points to, or raise
        :class:`SecretResolutionError`."""


def namespace_for(bundle_name: str) -> str:
    """The secret namespace of one agent. Its name with each character the ref charset refuses
    replaced by ``_``, and a hash of the exact name, so two names that map alike never share a store."""
    readable = re.sub(r"[^A-Za-z0-9_-]", "_", bundle_name)
    return f"{readable}-{hashlib.sha256(bundle_name.encode('utf-8')).hexdigest()[:12]}"

"""``SecretBackend`` — the secrets-resolution interface.

v0 ships exactly one concrete backend
(:class:`~loom.secrets.file_backend.FileSecretBackend`); the interface exists
so a v2 backend (macOS Keychain, a user-supplied location) can implement the
same surface later without touching callers — additive, not a rewrite
(maintainer ruling, 2026-08-01). See DESIGN.md §3.
"""

from __future__ import annotations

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

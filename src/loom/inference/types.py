"""Wire-neutral chat types shared by every transport.

The shapes mirror the OpenAI chat-completions vocabulary (the lingua franca of
the inference seam, DESIGN.md §5) without carrying anything vendor-specific:
messages in, one completion out. ``Completion.raw`` keeps the transport's full
response so sufficient statistics survive for later analysis — callers decide
what to persist; this layer never throws signal away.
"""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ..errors import LoomError


class Role(str, Enum):
    system = "system"
    user = "user"
    assistant = "assistant"


class Message(BaseModel):
    """One chat turn, in OpenAI wire shape."""

    role: Role
    content: str


class TokenUsage(BaseModel):
    """Token accounting when the transport surfaces it (the codex-cli transport
    does not — that gap is a verified, accepted constraint, not a TODO). Every
    count is what the provider reported, never estimated; ``None`` when it did not
    report one. ``prompt_tokens`` is the whole prompt, cached parts included, on
    every provider; the cache and reasoning counts are parts reported beside it."""

    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    reasoning_tokens: int | None = None


class SessionRef(BaseModel):
    """A call made in a kept session (`inference.session: keep`), passed explicitly with each
    call: ``id`` names the session to resume, ``None`` begins a new one. A call with no
    ``SessionRef`` is stateless, as it always was."""

    model_config = ConfigDict(frozen=True)

    id: str | None = None


class Completion(BaseModel):
    """One model reply. ``raw`` is the transport's unreduced response payload. ``session``
    is the session the reply came from, to resume next, when the call was made in one
    and the transport could name it."""

    text: str
    model: str | None = None
    usage: TokenUsage | None = None
    raw: dict[str, Any] = Field(default_factory=dict)
    session: str | None = None


class InferenceError(LoomError):
    """Base for everything this package raises."""


class TransportError(InferenceError):
    """The transport failed to produce a completion (HTTP error, bad payload,
    subprocess failure). Distinct from validation failure, which is retried.
    ``session`` is the kept session the failed call used when it is known (a call
    that timed out keeps it), so the next call can resume it."""

    def __init__(self, message: str, *, session: str | None = None) -> None:
        super().__init__(message)
        self.session = session


class SessionLost(TransportError):
    """The session a call asked to resume is gone (lost or expired in the agent's own
    store): the caller begins a new one with the whole context."""

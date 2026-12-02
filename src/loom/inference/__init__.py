"""Inference — provider abstraction over an OpenAI-compatible interface.

Maps the "schema-valid output" capability to each provider (grammar-constrained
locally, native structured output for cloud, prompt+validate+retry fallback).
Validation is mandatory regardless of generation method. See DESIGN.md §5.

Five chat transports behind one :class:`ChatTransport` interface —
OpenAI-compatible HTTP (:mod:`.http`), Anthropic's Messages API
(:mod:`.anthropic`), the ``codex-cli`` subprocess (:mod:`.codex`), the
``claude`` (Claude Code CLI) subprocess (:mod:`.claude`), and the in-process
``mlx-lm`` transport (:mod:`.mlx`) — selected from ``InferenceConfig`` by
:func:`build_transport`. :func:`request_emission` is
the structured-output entry point (nothing un-validated leaves it), and
:class:`LocalEmbedder` is the separate, optional-extra embeddings path.
"""

from .claude import ClaudeCliTransport
from .codex import CodexCliTransport
from .embeddings import DEFAULT_EMBEDDING_MODEL, EmbeddingsUnavailable, LocalEmbedder
from .http import HttpChatTransport
from .mlx import MlxChatTransport, MlxTransportUnavailable
from .schema import emission_json_schema, output_json_schema
from .structured import (
    CycleEmission,
    EmissionInvalid,
    EmissionResult,
    UnsupportedStructuredOutputMode,
    parse_emission,
    request_emission,
)
from .transport import ChatTransport, build_transport
from .types import (
    Completion,
    InferenceError,
    Message,
    Role,
    SessionLost,
    SessionRef,
    TokenUsage,
    TransportError,
)

__all__ = [
    "ChatTransport",
    "ClaudeCliTransport",
    "CodexCliTransport",
    "Completion",
    "CycleEmission",
    "DEFAULT_EMBEDDING_MODEL",
    "EmbeddingsUnavailable",
    "EmissionInvalid",
    "EmissionResult",
    "HttpChatTransport",
    "InferenceError",
    "LocalEmbedder",
    "Message",
    "MlxChatTransport",
    "MlxTransportUnavailable",
    "Role",
    "SessionLost",
    "SessionRef",
    "TokenUsage",
    "TransportError",
    "UnsupportedStructuredOutputMode",
    "build_transport",
    "emission_json_schema",
    "output_json_schema",
    "parse_emission",
    "request_emission",
]

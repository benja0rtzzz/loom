"""``ChatTransport`` — one interface, N ways to reach a model.

Five implementations today: OpenAI-compatible HTTP (:mod:`loom.inference.http`),
Anthropic's Messages API (:mod:`loom.inference.anthropic`), the ``codex-cli``
subprocess (:mod:`loom.inference.codex`), the ``claude`` (Claude Code CLI)
subprocess (:mod:`loom.inference.claude`), and the in-process ``mlx-lm``
transport (:mod:`loom.inference.mlx`). Everything above this seam
(structured output, the core loop) sees only this interface, so a bundle swaps
brains by config alone (``InferenceConfig.provider``).
"""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from typing import ClassVar, Sequence

from ..contracts.bundle import InferenceConfig, SessionMode
from ..secrets import SecretBackend, SecretResolutionError
from .types import Completion, Message, SessionRef, TransportError

#: Providers with a well-known OpenAI-compatible base URL. Deliberately short —
#: anything else (local mlx_lm.server, vLLM, a self-hosted proxy) states its
#: ``endpoint`` explicitly in the bundle.
_DEFAULT_ENDPOINTS = {
    "anthropic": "https://api.anthropic.com/v1",
    "openai": "https://api.openai.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
}

#: The provider name that routes to the subprocess transport instead of HTTP.
#: Must match the spelling bundles declare (`provider: codex-cli`) — an unmatched
#: name silently falls through to the HTTP branch; the regression test pins this
#: to the real reference bundle.
CODEX_PROVIDER = "codex-cli"

#: The provider name that routes to the ``claude`` (Claude Code CLI) subprocess
#: transport instead of HTTP. Same failure mode as `CODEX_PROVIDER` if the
#: spelling drifts from what a bundle declares (`provider: claude-cli`).
CLAUDE_PROVIDER = "claude-cli"

#: The provider name that routes to the Anthropic Messages API transport instead of the
#: OpenAI-compatible HTTP one (its wire protocol differs, so the HTTP branch would mis-speak it).
ANTHROPIC_PROVIDER = "anthropic"

#: The provider name that routes to the in-process mlx-lm transport
#: instead of HTTP. `endpoint` is meaningless here — there is no server — so
#: `InferenceConfig` refuses it at load, as for the two CLI providers above.
MLX_PROVIDER = "mlx"


class ChatTransport(ABC):
    """Messages in, one :class:`Completion` out. Implementations are async —
    network and subprocess I/O is where asyncio earns its place.

    ``keeps_sessions`` is whether the transport can serve a call made in a kept session
    (``complete(..., session=SessionRef(...))``): the two coding-agent CLIs can, nothing
    else is ever passed one."""

    keeps_sessions: ClassVar[bool] = False

    @abstractmethod
    async def complete(
        self,
        messages: Sequence[Message],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        session: SessionRef | None = None,
    ) -> Completion:
        """Return the model's reply. Raise :class:`~loom.inference.types.TransportError`
        on failure — never return a half-result. With a ``session`` (only a transport that
        ``keeps_sessions`` takes one) the call continues the session ``session.id`` names,
        or begins one; ``messages`` then carry only what the session has not seen, and the
        reply names its session (:attr:`Completion.session`). A session that cannot be
        resumed raises :class:`~loom.inference.types.SessionLost`."""

    async def aclose(self) -> None:
        """Release transport resources. Default: nothing to release."""

    async def probe(self) -> None:
        """Verify the transport can actually serve :meth:`complete` before any
        reasoning happens, and raise :class:`~loom.inference.types.TransportError`
        loudly if not — never a silent mid-run surprise. Default: nothing to
        check (HTTP transports have no local prerequisite; a bad endpoint/key
        already fails loudly on the first real request)."""
        return None


def build_transport(
    config: InferenceConfig, *, api_key: str | None = None, secrets: SecretBackend | None = None
) -> ChatTransport:
    """Map an ``InferenceConfig`` to a concrete transport.

    ``provider: codex-cli`` and ``provider: claude-cli`` each select their own
    subprocess transport; ``provider: mlx`` selects the in-process mlx-lm
    transport (``endpoint`` is refused at load for all three — no server);
    everything else is OpenAI-compatible HTTP at ``endpoint`` (or a well-known
    default). With ``inference.secret_ref`` set, the key comes from ``secrets`` (the caller's
    backend, required): resolved here so a missing secret fails the start, and again on every
    call so a revoked one fails that call (:class:`TransportError` naming the ref, never the
    value). Unset, ``api_key`` or ``<PROVIDER>_API_KEY`` in the environment is used — key
    *material* never lives in a bundle.
    """
    ref = config.secret_ref
    key_source = None
    if ref is not None:
        if config.provider in (CODEX_PROVIDER, CLAUDE_PROVIDER, MLX_PROVIDER):
            raise ValueError(
                f"inference.secret_ref is a model key, and provider {config.provider!r} takes none"
            )
        if secrets is None:
            raise ValueError(f"inference.secret_ref {ref!r} needs a secret backend to resolve it")
        secrets.resolve(ref)  # raises SecretResolutionError: a missing secret stops the start

        def key_source() -> str:
            try:
                return secrets.resolve(ref)
            except SecretResolutionError as exc:
                raise TransportError(f"the model key {ref!r} did not resolve: {exc}") from None
    # Local imports: the concrete modules import this ABC, so importing them at
    # module top would be circular.
    if config.provider == CODEX_PROVIDER:
        from .codex import CodexCliTransport

        return CodexCliTransport(model=config.model, for_session=config.session is SessionMode.keep)

    if config.provider == CLAUDE_PROVIDER:
        from .claude import ClaudeCliTransport

        return ClaudeCliTransport(model=config.model)

    if config.provider == MLX_PROVIDER:
        from .mlx import MlxChatTransport

        return MlxChatTransport(model=config.model)

    if config.provider == ANTHROPIC_PROVIDER:
        from .anthropic import AnthropicChatTransport

        env_key = os.environ.get(f"{ANTHROPIC_PROVIDER.upper()}_API_KEY")
        # A key is required: the start fails here, as a missing secret does, not on the first call.
        if key_source is None and not (api_key or env_key):
            raise ValueError(
                "provider 'anthropic' needs a key: set inference.secret_ref, or ANTHROPIC_API_KEY "
                "in the environment"
            )
        return AnthropicChatTransport(
            endpoint=config.endpoint or _DEFAULT_ENDPOINTS[ANTHROPIC_PROVIDER],
            model=config.model,
            api_key=api_key or env_key,
            api_key_source=key_source,
            prompt_cache=config.prompt_cache,
        )

    endpoint = config.endpoint or _DEFAULT_ENDPOINTS.get(config.provider)
    if endpoint is None:
        raise ValueError(
            f"provider {config.provider!r} has no default endpoint; set `inference.endpoint` "
            "(e.g. a local mlx_lm.server / vLLM address, or the provider's OpenAI-compatible URL)"
        )
    from .http import HttpChatTransport

    return HttpChatTransport(
        endpoint=endpoint,
        model=config.model,
        api_key=api_key or os.environ.get(f"{config.provider.upper()}_API_KEY"),
        api_key_source=key_source,
    )

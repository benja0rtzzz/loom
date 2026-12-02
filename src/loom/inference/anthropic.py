"""Anthropic Messages API transport: the target of provider ``anthropic``.

One POST to ``<endpoint>/messages`` over plain httpx, no vendor SDK (DESIGN.md §5). Built by
:func:`~loom.inference.transport.build_transport`.
"""

from __future__ import annotations

from typing import Any, Callable, Sequence

import httpx
from pydantic import ValidationError

from .http import _detail
from .transport import ChatTransport
from .types import Completion, Message, Role, SessionRef, TokenUsage, TransportError

_VERSION = "2023-06-01"
#: The API requires ``max_tokens``; this is sent when the caller names none.
_DEFAULT_MAX_TOKENS = 16000
#: The stop reasons of a whole answer: any other cut it short or refused it.
_WHOLE = ("end_turn", "stop_sequence")


def _token_usage(usage: dict[str, Any], *, cached: bool) -> TokenUsage:
    """``input_tokens`` counts only the uncached part, so the whole prompt is it plus the two
    cache counts the provider reported. With caching off the cache counts stay empty. The API
    reports no combined total."""
    fresh = _detail(usage, "input_tokens")
    written = _detail(usage, "cache_creation_input_tokens")
    read = _detail(usage, "cache_read_input_tokens")
    return TokenUsage(
        prompt_tokens=None if fresh is None else fresh + (written or 0) + (read or 0),
        completion_tokens=_detail(usage, "output_tokens"),
        cache_read_tokens=read if cached else None,
        cache_write_tokens=written if cached else None,
        reasoning_tokens=_detail(usage.get("output_tokens_details"), "thinking_tokens"),
    )


class AnthropicChatTransport(ChatTransport):
    """Chat against Anthropic's Messages API at ``endpoint``.

    ``http_client`` is injectable (tests pass one built on ``httpx.MockTransport``); when
    omitted the transport owns its client and ``aclose()`` releases it. ``api_key_source``,
    when given, is asked for the key on every call and replaces ``api_key``. With
    ``prompt_cache`` the last system block is marked as a cache breakpoint.
    """

    def __init__(
        self,
        *,
        endpoint: str,
        model: str,
        api_key: str | None = None,
        api_key_source: Callable[[], str] | None = None,
        prompt_cache: bool = False,
        timeout: float = 120.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.api_key_source = api_key_source
        self.prompt_cache = prompt_cache
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=timeout)

    async def complete(
        self,
        messages: Sequence[Message],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        session: SessionRef | None = None,
    ) -> Completion:
        system: list[dict[str, Any]] = [
            {"type": "text", "text": m.content} for m in messages if m.role is Role.system
        ]
        payload: dict[str, Any] = {
            "model": self.model,
            "max_tokens": _DEFAULT_MAX_TOKENS if max_tokens is None else max_tokens,
            "messages": [m.model_dump(mode="json") for m in messages if m.role is not Role.system],
        }
        if system:
            if self.prompt_cache:
                system[-1]["cache_control"] = {"type": "ephemeral"}
            payload["system"] = system
        if temperature is not None:
            payload["temperature"] = temperature

        key = self.api_key_source() if self.api_key_source is not None else self.api_key
        headers = {"x-api-key": key or "", "anthropic-version": _VERSION}
        try:
            response = await self._client.post(f"{self.endpoint}/messages", json=payload, headers=headers)
        except httpx.HTTPError as exc:
            raise TransportError(f"chat request to {self.endpoint} failed: {exc}") from exc
        except UnicodeEncodeError:
            # httpx sends header values as ASCII: a key with other characters fails here. Its text
            # is never quoted, since it is the key itself.
            raise TransportError(
                f"chat request to {self.endpoint} failed: the API key has a non-ASCII character"
            ) from None
        if response.status_code >= 400:
            raise TransportError(
                f"chat request to {self.endpoint} returned {response.status_code}: "
                f"{response.text[:500]}"
            )

        # The provider's body is the boundary: a malformed one is loud, never coerced.
        try:
            data = response.json()
            if data.get("error"):
                raise self._provider_error(data["error"])
            stop = data["stop_reason"]
            if stop not in _WHOLE:
                raise TransportError(
                    f"chat request to {self.endpoint} returned {stop}: the answer is not whole"
                )
            parts = [block["text"] for block in data["content"] if block["type"] == "text"]
            if not parts:
                raise TransportError("messages response had no text content")
            text = "".join(parts)
        except (ValueError, LookupError, TypeError, AttributeError) as exc:
            raise TransportError(f"malformed messages response from {self.endpoint}: {exc}") from exc

        usage = data.get("usage")
        try:
            return Completion(
                text=text,
                model=data.get("model"),
                usage=_token_usage(usage, cached=self.prompt_cache) if isinstance(usage, dict) else None,
                raw=data,
            )
        except ValidationError as exc:
            raise TransportError(f"malformed messages response from {self.endpoint}: {exc}") from exc

    def _provider_error(self, error: Any) -> TransportError:
        fields = error if isinstance(error, dict) else {"message": error}
        return TransportError(
            f"chat request to {self.endpoint} returned {fields.get('type') or 'an error'}: "
            f"{str(fields.get('message') or fields)[:500]}"
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

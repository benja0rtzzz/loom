"""HTTP transport — one POST to an OpenAI-compatible ``/chat/completions``.

Serves OpenRouter today and any future OpenAI-compatible target
(``mlx_lm.server``, vLLM, llama.cpp server) unchanged: nothing vendor-specific
lives here, per the no-lock-in seam (DESIGN.md §5). Deliberately the wire
protocol via httpx rather than the ``openai`` SDK — the seam is the protocol,
and the SDK's machinery buys nothing at this size.
"""

from __future__ import annotations

from typing import Any, Callable, Mapping, Sequence

import httpx

from .transport import ChatTransport
from .types import Completion, Message, TokenUsage, TransportError


def _detail(block: Any, key: str) -> int | None:
    """One count out of a provider's ``*_details`` block (OpenAI and OpenRouter
    report cached and reasoning tokens there). Absent, or a block or value of
    the wrong shape, reads as ``None``: the count was not reported, so it is
    never guessed, and a malformed block never costs the completion."""
    if not isinstance(block, dict):
        return None
    value = block.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _token_usage(usage: dict[str, Any]) -> TokenUsage:
    prompt_details = usage.get("prompt_tokens_details")
    completion_details = usage.get("completion_tokens_details")
    return TokenUsage(
        prompt_tokens=usage.get("prompt_tokens"),
        completion_tokens=usage.get("completion_tokens"),
        total_tokens=usage.get("total_tokens"),
        cache_read_tokens=_detail(prompt_details, "cached_tokens"),
        cache_write_tokens=_detail(prompt_details, "cache_write_tokens"),
        reasoning_tokens=_detail(completion_details, "reasoning_tokens"),
    )


class HttpChatTransport(ChatTransport):
    """Chat against ``<endpoint>/chat/completions``.

    ``http_client`` is injectable (tests pass one built on ``httpx.MockTransport``);
    when omitted the transport owns its client and ``aclose()`` releases it.
    ``api_key_source``, when given, is asked for the key on every call (it raises
    :class:`TransportError` when the key is gone) and replaces ``api_key``.
    """

    def __init__(
        self,
        *,
        endpoint: str,
        model: str,
        api_key: str | None = None,
        api_key_source: Callable[[], str] | None = None,
        timeout: float = 120.0,
        extra_headers: Mapping[str, str] | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.model = model
        headers = {"Content-Type": "application/json", **(extra_headers or {})}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=timeout)
        self._headers = headers
        self._key_source = api_key_source

    async def complete(
        self,
        messages: Sequence[Message],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> Completion:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [m.model_dump(mode="json") for m in messages],
        }
        if temperature is not None:
            payload["temperature"] = temperature
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens

        headers = self._headers
        if self._key_source is not None:
            headers = {**headers, "Authorization": f"Bearer {self._key_source()}"}
        try:
            response = await self._client.post(
                f"{self.endpoint}/chat/completions", json=payload, headers=headers
            )
        except httpx.HTTPError as exc:
            raise TransportError(f"chat request to {self.endpoint} failed: {exc}") from exc
        if response.status_code >= 400:
            raise TransportError(
                f"chat request to {self.endpoint} returned {response.status_code}: "
                f"{response.text[:500]}"
            )

        # A provider HTTP response body is the boundary (CLAUDE.md "tolerate at the
        # boundary"); a malformed one is loud (TransportError), never coerced.
        data: Any = None
        try:
            data = response.json()
            choice = data["choices"][0]
            # A choice that ended in error is one, whatever content it carries.
            if isinstance(choice, dict) and choice.get("error"):
                raise self._provider_error(choice["error"])
            text = choice["message"]["content"]
        except (ValueError, LookupError, TypeError) as exc:
            # A provider can answer 200 with its error where ``choices`` belong
            # (OpenRouter does); its own words, worded as the >=400 branch, so a
            # limit reads as one to whoever reads the message.
            if isinstance(data, dict) and data.get("error"):
                raise self._provider_error(data["error"]) from exc
            raise TransportError(
                f"malformed chat-completions response from {self.endpoint}: {exc}"
            ) from exc
        if not isinstance(text, str):
            raise TransportError("chat-completions response had non-text content")

        usage = data.get("usage")
        return Completion(
            text=text,
            model=data.get("model"),
            usage=_token_usage(usage) if isinstance(usage, dict) else None,
            raw=data,
        )

    def _provider_error(self, error: Any) -> TransportError:
        # Worded by the error's code, else its type, else "an error"; a bare number is the code.
        if isinstance(error, int):
            error = {"code": error}
        fields = error if isinstance(error, dict) else {"message": error}
        label = fields.get("code") or fields.get("type") or "an error"
        return TransportError(
            f"chat request to {self.endpoint} returned {label}: "
            f"{str(fields.get('message') or fields)[:500]}"
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

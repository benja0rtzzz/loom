"""``provider: mlx`` — in-process mlx-lm transport, no spawned server.

Loom activates the declared model itself (installing mlx-lm stays
the user's ``loom[mlx]`` extra; activating it is Loom's) — sync, run, done,
and hidden states stay reachable in-process for goal 2's faithful LeJEPA
stats, which an OpenAI-compatible HTTP server could never expose. ``model``
is a HF repo id or a local path (``~`` expanded, the FilesystemPollAdapter
idiom) — load happens in :meth:`probe`, at loop startup, never lazily inside
the first :meth:`complete`. A smoke test found the pinned reference model
is a *thinking* variant whose template swallows a JSON-only reply in a
"Thinking Process:" preamble; disabled here via the template's
``enable_thinking`` switch, falling back when a template doesn't accept it.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Sequence

from .transport import ChatTransport
from .types import Completion, Message, TokenUsage, TransportError


class MlxTransportUnavailable(TransportError):
    """The ``loom[mlx]`` extra (mlx-lm) is not installed."""


class MlxChatTransport(ChatTransport):
    """In-process mlx-lm chat: model + tokenizer load once, in :meth:`probe`.

    ``max_tokens_default`` is this transport's own ceiling when a caller
    passes none — conservative, deliberately not model-maxed (matching the
    bundle schema's own default convention elsewhere, e.g. its retry/backoff
    defaults).
    """

    def __init__(self, *, model: str, max_tokens_default: int = 2048) -> None:
        self.model_id = model
        self.max_tokens_default = max_tokens_default
        self._model: Any = None
        self._tokenizer: Any = None

    def _resolve_model_path(self) -> str:
        """``~`` expands to a local path (the FilesystemPollAdapter idiom,
        ``src/loom/adapters/filesystem.py``); a HF repo id has no leading
        ``~`` and passes through unchanged for ``mlx_lm.load``'s own
        cache/download resolution."""
        return str(Path(self.model_id).expanduser())

    async def probe(self) -> None:
        """Load model + tokenizer now (idempotent) — activation happens
        here, at loop startup (``src/loom/core/__main__.py`` calls this right
        after construction, before any reasoning), never inside the first
        :meth:`complete`. Loud and specific on failure: names the exact
        id/path that could not load, never a bare stack trace."""
        if self._model is not None:
            return
        try:
            from mlx_lm import load
        except ImportError as exc:
            raise MlxTransportUnavailable(
                "in-process mlx transport needs the optional extra: install "
                "`loom[mlx]` (pulls mlx-lm; Apple Silicon only, kept out of "
                "the base install so non-mac deployments don't pay for it)"
            ) from exc

        resolved = self._resolve_model_path()
        try:
            self._model, self._tokenizer = await asyncio.to_thread(load, resolved)
        except Exception as exc:
            # Boundary (CLAUDE.md "tolerate at trust boundaries"): mlx_lm's own
            # loader failure modes (bad repo id, corrupt local dir, missing
            # weights) aren't ours to enumerate -- wrap once, loudly, never retry.
            raise TransportError(
                f"mlx transport could not load model {self.model_id!r} "
                f"(resolved to {resolved!r}): {exc}"
            ) from exc

    def _apply_chat_template(self, wire_messages: list[dict[str, str]]) -> Any:
        """Qwen3's chat template reads ``enable_thinking`` to skip the
        "Thinking Process:" preamble that otherwise swallows a JSON-only
        reply (smoke-test datum, maintainer's M4, 2026-08-02, pinned
        ``mlx-community/Qwen3.5-4B-MLX-4bit``). Not every template accepts
        the kwarg; a ``TypeError`` there falls back to the template's
        default rather than failing the whole cycle over a cosmetic switch.
        """
        try:
            return self._tokenizer.apply_chat_template(
                wire_messages, add_generation_prompt=True, enable_thinking=False
            )
        except TypeError:
            return self._tokenizer.apply_chat_template(wire_messages, add_generation_prompt=True)

    async def complete(
        self,
        messages: Sequence[Message],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> Completion:
        await self.probe()  # idempotent; complete() never assumes the loop already probed
        from mlx_lm import stream_generate
        from mlx_lm.sample_utils import make_sampler

        wire_messages = [m.model_dump(mode="json") for m in messages]
        prompt = self._apply_chat_template(wire_messages)

        kwargs: dict[str, Any] = {"max_tokens": max_tokens or self.max_tokens_default}
        if temperature is not None:
            kwargs["sampler"] = make_sampler(temp=temperature)

        def _run() -> tuple[str, Any]:
            text_parts: list[str] = []
            last = None
            for response in stream_generate(self._model, self._tokenizer, prompt, **kwargs):
                text_parts.append(response.text)
                last = response
            return "".join(text_parts), last

        try:
            text, last = await asyncio.to_thread(_run)
        except Exception as exc:
            # Same boundary as probe(): a third-party generation failure (OOM,
            # a bad sampler config) is wrapped once, loudly, never swallowed.
            raise TransportError(f"mlx generate failed for model {self.model_id!r}: {exc}") from exc

        usage = None
        raw: dict[str, Any] = {}
        if last is not None:
            # `raw` keeps the transport's full response (types.py's own contract)
            # so goal 2's faithful stats have tok/s and peak memory to draw on
            # even before hidden-state capture exists.
            raw = {
                "finish_reason": last.finish_reason,
                "peak_memory_gb": last.peak_memory,
                "prompt_tps": last.prompt_tps,
                "generation_tps": last.generation_tps,
            }
            if last.prompt_tokens is not None or last.generation_tokens is not None:
                total = (
                    last.prompt_tokens + last.generation_tokens
                    if last.prompt_tokens is not None and last.generation_tokens is not None
                    else None
                )
                usage = TokenUsage(
                    prompt_tokens=last.prompt_tokens,
                    completion_tokens=last.generation_tokens,
                    total_tokens=total,
                )

        return Completion(text=text, model=self.model_id, usage=usage, raw=raw)

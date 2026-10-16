"""Local embeddings — the proxy substrate for the LeJEPA shape stats.

A fixed, local, open HF sentence-transformers model (reproducible, no cloud-API
drift) whose output is **float32** — the raw measurement substrate is never
quantized here; storage optimization, if ever, happens downstream of the raw
log (ADR 0006). Default model is the pinned
``mixedbread-ai/mxbai-embed-large-v1``.

``sentence-transformers`` (and its torch backend) is the optional
``loom[embeddings]`` extra: imported lazily, so OpenRouter-path deployments
never pay for torch. Calls are synchronous on purpose — encoding is
compute-bound, not I/O-bound; a caller inside the event loop wraps it in
``asyncio.to_thread``.
"""

from __future__ import annotations

import importlib.util
import sys
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any, Sequence

from .types import InferenceError

if TYPE_CHECKING:  # only for annotations; numpy arrives with the extra
    import numpy as np

#: Pinned default (ADR 0006 — why float32/pinned/local): 1024-d float32, Apache-2.0.
DEFAULT_EMBEDDING_MODEL = "mixedbread-ai/mxbai-embed-large-v1"


class EmbeddingsUnavailable(InferenceError):
    """The ``loom[embeddings]`` extra is not installed."""


def embeddings_importable() -> bool:
    """Whether the ``loom[embeddings]`` extra is present here — the stats
    refusals' question, asked like the re2 probe's (ADR 0012 §2): by
    importability, never by platform name, so a host that ships the extra
    later needs no Loom change. Answered without importing: a real import
    drags torch into every process that only loads the bundle (the API
    server, `python -m loom.config`), which the desktop never paid before.
    A `sys.modules` entry decides as an import would: `None` blocks it, any
    other object satisfies it."""
    if "sentence_transformers" in sys.modules:
        return sys.modules["sentence_transformers"] is not None
    try:
        return importlib.util.find_spec("sentence_transformers") is not None
    except (ImportError, ValueError):
        return False


class Embedder(ABC):
    """One string in, one float32 vector out — the seam a test fake substitutes
    for :class:`LocalEmbedder` (mirrors :class:`~loom.inference.transport.ChatTransport`'s
    own ABC seam). A real ``sentence-transformers`` load busts the test suite's
    60s budget by an order of magnitude, so callers needing
    determinism inject a fake here instead of exercising ``LocalEmbedder`` itself."""

    @abstractmethod
    def embed_one(self, text: str) -> "np.ndarray":
        """Embed a single string into a ``(d,)`` float32 vector."""


class LocalEmbedder(Embedder):
    """Text in, ``(n, d)`` float32 matrix out. The model loads lazily on first
    use and is cached for the embedder's lifetime."""

    def __init__(self, model: str = DEFAULT_EMBEDDING_MODEL, *, device: str | None = None) -> None:
        self.model_name = model
        self.device = device
        self._model: Any = None

    def _load(self) -> Any:
        if self._model is None:
            try:
                from sentence_transformers import SentenceTransformer
            except ImportError as exc:
                raise EmbeddingsUnavailable(
                    "local embeddings need the optional extra: install `loom[embeddings]` "
                    "(pulls sentence-transformers + torch; kept out of the base install "
                    "so HTTP-only deployments don't pay for it)"
                ) from exc
            self._model = self._construct(SentenceTransformer)
        return self._model

    def _construct(self, sentence_transformer: Any) -> Any:
        """Cache first, Hub only for a model not on disk: a Hub attempt
        on a refused network dies instead of falling back to a cached copy."""
        try:
            return sentence_transformer(self.model_name, device=self.device, local_files_only=True)
        except OSError:  # not (fully) cached — HF raises OSError/FileNotFoundError
            pass
        try:
            return sentence_transformer(self.model_name, device=self.device)
        except Exception as exc:  # third-party boundary: surface the fetch step
            raise InferenceError(
                f"embedding model {self.model_name!r} is not in the local Hugging Face "
                f"cache and the Hub fetch failed ({exc}); download it once with "
                f"`uv run hf download {self.model_name}`"
            ) from exc

    @property
    def dimension(self) -> int:
        """Embedding width (loads the model if needed)."""
        return int(self._load().get_sentence_embedding_dimension())

    def embed(self, texts: Sequence[str]) -> "np.ndarray":
        """Embed ``texts`` into an ``(n, d)`` **float32** array.

        float32 is the contract: whatever dtype the backend hands back is cast,
        never passed through, so the stats substrate cannot silently change
        precision under a library upgrade.
        """
        vectors = self._load().encode(list(texts), convert_to_numpy=True)
        if vectors.dtype.name != "float32":
            vectors = vectors.astype("float32")
        return vectors

    def embed_one(self, text: str) -> "np.ndarray":
        """Embed a single string into a ``(d,)`` float32 vector."""
        return self.embed([text])[0]

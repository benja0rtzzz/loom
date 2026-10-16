"""In-process mlx-lm transport (`provider: mlx`) — offline except
real-inference tier (marker-deselected by default).

Dispatch/config-validation and the not-installed failure path run everywhere
(this env genuinely has no `mlx_lm` — verified cold); probe()/complete()'s
actual generation logic is exercised against a fully faked `mlx_lm` module
(the embeddings tier's `fake_sentence_transformers` idiom in
tests/test_inference.py) so a real load never happens in the fast suite. The
real-inference tier (marked `real_inference`) loads the pinned model
via probe()/complete(); skips visibly when excluded by default config, runs
when explicitly selected via `-m real_inference`.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

from loom.contracts.bundle import InferenceConfig
from loom.inference import (
    Message,
    MlxChatTransport,
    MlxTransportUnavailable,
    Role,
    TransportError,
    build_transport,
)
from loom.inference.transport import MLX_PROVIDER

from .support import mlx_lm_importable

MODEL_ID = "mlx-community/Qwen3.5-4B-MLX-4bit"  # HF model for transport unit tests


# --- dispatch / config-validation -- run everywhere --------------------------


def test_build_transport_mlx():
    cfg = InferenceConfig(provider="mlx", model=MODEL_ID, location="local")
    transport = build_transport(cfg)
    assert isinstance(transport, MlxChatTransport)
    assert transport.model_id == MODEL_ID


def test_mlx_provider_constant():
    # Same regression shape as test_build_transport_reference_codex in
    # tests/test_inference.py: the dispatch constant must
    # equal the exact spelling a bundle declares (`provider: mlx`).
    assert MLX_PROVIDER == "mlx"


def test_mlx_endpoint_refused_at_load():
    # The check moved from `build_transport` to the contract: the config
    # never exists, so no transport can be built from it.
    with pytest.raises(ValueError, match="endpoint"):
        InferenceConfig(
            provider="mlx", model=MODEL_ID, location="local", endpoint="http://127.0.0.1:8080/v1"
        )


# --- model-id / path resolution (pure logic, no mlx_lm needed) --------------


def test_resolve_model_path_expands_home():
    transport = MlxChatTransport(model="~/models/qwen3.5-4b")
    assert transport._resolve_model_path() == str(Path.home() / "models" / "qwen3.5-4b")


def test_resolve_model_path_hf_repo_id():
    transport = MlxChatTransport(model=MODEL_ID)
    assert transport._resolve_model_path() == MODEL_ID


# --- not-installed failure path -- runs everywhere (this env has no mlx_lm) -


async def test_probe_unavailable_without_mlx_lm():
    if mlx_lm_importable():
        pytest.skip("mlx_lm IS importable in this env; this test targets the absent-extra path")
    transport = MlxChatTransport(model=MODEL_ID)
    with pytest.raises(MlxTransportUnavailable, match=r"loom\[mlx\]"):
        await transport.probe()


async def test_complete_unavailable_without_mlx():
    # complete() must reach the same clear error, not an AttributeError on a
    # never-loaded self._model -- it probes first, every call, unconditionally.
    if mlx_lm_importable():
        pytest.skip("mlx_lm IS importable in this env; this test targets the absent-extra path")
    transport = MlxChatTransport(model=MODEL_ID)
    with pytest.raises(MlxTransportUnavailable):
        await transport.complete([Message(role=Role.user, content="hi")])


# --- fully faked mlx_lm -- exercises real probe()/complete() logic offline --


class FakeGenerationResponse:
    """Just enough of mlx_lm's `GenerationResponse` surface for the transport's
    usage/raw aggregation: text plus the fields it reads off the *last* chunk."""

    def __init__(
        self,
        text: str,
        *,
        finish_reason: str | None = None,
        prompt_tokens: int | None = None,
        generation_tokens: int | None = None,
        peak_memory: float | None = None,
        prompt_tps: float | None = None,
        generation_tps: float | None = None,
    ) -> None:
        self.text = text
        self.finish_reason = finish_reason
        self.prompt_tokens = prompt_tokens
        self.generation_tokens = generation_tokens
        self.peak_memory = peak_memory
        self.prompt_tps = prompt_tps
        self.generation_tps = generation_tps


class FakeTokenizer:
    """Stands in for mlx_lm's `TokenizerWrapper`. `accepts_enable_thinking=False`
    reproduces a chat template that has no `enable_thinking` switch -- the
    transport's fallback path (thinking must be disabled for
    the pinned reference model, but not every template accepts the kwarg)."""

    def __init__(self, accepts_enable_thinking: bool = True) -> None:
        self.accepts_enable_thinking = accepts_enable_thinking
        self.last_kwargs: dict | None = None
        self.last_messages: list | None = None

    def apply_chat_template(self, messages, add_generation_prompt=True, **kwargs):
        if "enable_thinking" in kwargs and not self.accepts_enable_thinking:
            raise TypeError("apply_chat_template() got an unexpected keyword argument 'enable_thinking'")
        self.last_messages = messages
        self.last_kwargs = kwargs
        return f"PROMPT:{messages!r}"


@pytest.fixture
def fake_mlx_lm(monkeypatch):
    """Inject a minimal fake `mlx_lm` (+ `mlx_lm.sample_utils`) into
    sys.modules -- mirrors tests/test_inference.py's `fake_sentence_transformers`
    fixture so probe()/complete()'s real logic runs, but no real model or
    library is ever touched."""
    calls: dict[str, list] = {"load": [], "stream_generate": [], "make_sampler": []}
    tokenizer = FakeTokenizer()
    model = object()

    def load(path_or_hf_repo):
        calls["load"].append(path_or_hf_repo)
        return model, tokenizer

    def stream_generate(m, t, prompt, **kwargs):
        calls["stream_generate"].append((m, t, prompt, kwargs))
        assert m is model and t is tokenizer
        yield FakeGenerationResponse("hello ")
        yield FakeGenerationResponse(
            "world",
            finish_reason="stop",
            prompt_tokens=10,
            generation_tokens=2,
            peak_memory=1.5,
            prompt_tps=100.0,
            generation_tps=50.0,
        )

    def make_sampler(temp):
        calls["make_sampler"].append(temp)
        return f"sampler(temp={temp})"

    mlx_lm_module = types.ModuleType("mlx_lm")
    mlx_lm_module.load = load
    mlx_lm_module.stream_generate = stream_generate

    sample_utils_module = types.ModuleType("mlx_lm.sample_utils")
    sample_utils_module.make_sampler = make_sampler
    mlx_lm_module.sample_utils = sample_utils_module

    monkeypatch.setitem(sys.modules, "mlx_lm", mlx_lm_module)
    monkeypatch.setitem(sys.modules, "mlx_lm.sample_utils", sample_utils_module)
    return types.SimpleNamespace(calls=calls, tokenizer=tokenizer, model=model, module=mlx_lm_module)


async def test_probe_loads_model_and_tokenizer(fake_mlx_lm):
    transport = MlxChatTransport(model=MODEL_ID)
    await transport.probe()
    assert fake_mlx_lm.calls["load"] == [MODEL_ID]
    assert transport._model is fake_mlx_lm.model
    assert transport._tokenizer is fake_mlx_lm.tokenizer


async def test_probe_is_idempotent(fake_mlx_lm):
    transport = MlxChatTransport(model=MODEL_ID)
    await transport.probe()
    await transport.probe()
    assert len(fake_mlx_lm.calls["load"]) == 1  # second probe() is a no-op, not a re-load


async def test_probe_resolves_local_path_first(fake_mlx_lm):
    transport = MlxChatTransport(model="~/models/qwen3.5-4b")
    await transport.probe()
    assert fake_mlx_lm.calls["load"] == [str(Path.home() / "models" / "qwen3.5-4b")]


async def test_probe_wraps_loader_failure(monkeypatch):
    def broken_load(path_or_hf_repo):
        raise OSError("no such repo")

    module = types.ModuleType("mlx_lm")
    module.load = broken_load
    monkeypatch.setitem(sys.modules, "mlx_lm", module)

    transport = MlxChatTransport(model="mlx-community/does-not-exist")
    with pytest.raises(TransportError, match="mlx-community/does-not-exist"):
        await transport.probe()


async def test_complete_disables_thinking(fake_mlx_lm):
    # Smoke-test datum: the pinned reference model is a thinking variant
    # whose default template swallows a JSON-only reply -- disabled here.
    transport = MlxChatTransport(model=MODEL_ID)
    await transport.complete([Message(role=Role.user, content="hi")])
    assert fake_mlx_lm.tokenizer.last_kwargs.get("enable_thinking") is False


async def test_complete_template_rejects_thinking(fake_mlx_lm):
    fake_mlx_lm.tokenizer.accepts_enable_thinking = False
    transport = MlxChatTransport(model=MODEL_ID)
    result = await transport.complete([Message(role=Role.user, content="hi")])
    assert "enable_thinking" not in (fake_mlx_lm.tokenizer.last_kwargs or {})
    assert result.text == "hello world"


async def test_complete_aggregates_stream_usage(fake_mlx_lm):
    transport = MlxChatTransport(model=MODEL_ID)
    result = await transport.complete([Message(role=Role.user, content="hi")], max_tokens=64)
    assert result.text == "hello world"
    assert result.model == MODEL_ID
    assert result.usage.prompt_tokens == 10
    assert result.usage.completion_tokens == 2
    assert result.usage.total_tokens == 12
    assert result.raw["finish_reason"] == "stop"
    assert result.raw["peak_memory_gb"] == 1.5
    assert result.raw["prompt_tps"] == 100.0
    assert result.raw["generation_tps"] == 50.0
    call = fake_mlx_lm.calls["stream_generate"][0]
    assert call[3]["max_tokens"] == 64


async def test_complete_max_tokens_default(fake_mlx_lm):
    transport = MlxChatTransport(model=MODEL_ID, max_tokens_default=99)
    await transport.complete([Message(role=Role.user, content="hi")])
    call = fake_mlx_lm.calls["stream_generate"][0]
    assert call[3]["max_tokens"] == 99


async def test_complete_temperature_to_sampler(fake_mlx_lm):
    transport = MlxChatTransport(model=MODEL_ID)
    await transport.complete([Message(role=Role.user, content="hi")], temperature=0.7)
    assert fake_mlx_lm.calls["make_sampler"] == [0.7]
    call = fake_mlx_lm.calls["stream_generate"][0]
    assert call[3]["sampler"] == "sampler(temp=0.7)"


async def test_complete_no_sampler_without_temp(fake_mlx_lm):
    transport = MlxChatTransport(model=MODEL_ID)
    await transport.complete([Message(role=Role.user, content="hi")])
    assert fake_mlx_lm.calls["make_sampler"] == []
    call = fake_mlx_lm.calls["stream_generate"][0]
    assert "sampler" not in call[3]


async def test_complete_wraps_generation_failure(fake_mlx_lm):
    def broken_stream_generate(m, t, prompt, **kwargs):
        raise RuntimeError("boom")

    fake_mlx_lm.module.stream_generate = broken_stream_generate
    transport = MlxChatTransport(model=MODEL_ID)
    with pytest.raises(TransportError, match="boom"):
        await transport.complete([Message(role=Role.user, content="hi")])


# --- real-inference tier: pinned model, marker-deselected by default --------


# Pin the reference model to the documented location
REAL_INFERENCE_MODEL = "~/models/Qwen3-4B-4bit"


@pytest.mark.real_inference
@pytest.mark.skipif(
    not mlx_lm_importable(),
    reason=(
        "real-inference tier: requires loom[mlx] extra (Apple Silicon only). "
        "Unset/not-importable means skip, never a failure."
    ),
)
async def test_real_inference_via_mlx_transport():
    """Real completion against the pinned reference model through provider: mlx.

    This is the real-inference tier: loads the pinned model at
    ~/models/Qwen3-4B-4bit and completes a real task. Selected via pytest marker
    `real_inference`, deselected by default via pyproject config. Must skip
    visibly when the extra is absent, green when selected and present.
    """
    # Ensure the model weights are available (human's step zero, per brief)
    model_path = Path.home() / "models" / "Qwen3-4B-4bit"
    if not model_path.exists():
        pytest.skip(f"pinned model not found at {model_path}")

    transport = MlxChatTransport(model=REAL_INFERENCE_MODEL)
    await transport.probe()
    result = await transport.complete(
        [Message(role=Role.user, content="Reply with exactly: OK")], max_tokens=16
    )
    assert isinstance(result.text, str)
    assert result.text.strip() != ""

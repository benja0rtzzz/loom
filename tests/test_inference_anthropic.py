"""The Anthropic Messages API transport, over ``httpx.MockTransport``: what it sends, what it
reads, how each failure ends, and a turn whose counts reach the audit row. The one
``real_inference`` test asks Anthropic itself and skips without ``ANTHROPIC_API_KEY``.
"""

from __future__ import annotations

import json
import os

import httpx
import pytest

from loom.audit import CheckpointStage
from loom.contracts import InferenceConfig, Locality
from loom.inference import Message, Role, TokenUsage, TransportError, build_transport
from loom.inference.anthropic import AnthropicChatTransport

from .support import wire
from .test_chat_actions import _CALLS, _bundle, _cap, _emission, _proposal, _turn
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_ENDPOINT = "https://api.anthropic.test/v1"
_USAGE = {
    "input_tokens": 10, "cache_creation_input_tokens": 20, "cache_read_input_tokens": 30,
    "output_tokens": 7, "output_tokens_details": {"thinking_tokens": 3},
}
_MESSAGES = [
    Message(role=Role.system, content="format"),
    Message(role=Role.system, content="behave"),
    Message(role=Role.user, content="hi"),
    Message(role=Role.assistant, content="yes?"),
    Message(role=Role.user, content="pay"),
]


def _body(text: str = "hello", **over) -> dict:
    return {
        "type": "message", "model": "claude-x", "stop_reason": "end_turn",
        "content": [{"type": "thinking", "thinking": "hm"}, {"type": "text", "text": text}],
        "usage": _USAGE, **over,
    }


def _make(answer, **kwargs) -> AnthropicChatTransport:
    """A transport whose requests `answer` serves."""
    return AnthropicChatTransport(
        endpoint=_ENDPOINT, model="claude-x", http_client=httpx.AsyncClient(transport=httpx.MockTransport(answer)),
        **{"api_key": "sk-test", **kwargs},
    )


async def _sent(**kwargs) -> httpx.Request:
    seen: list[httpx.Request] = []

    def answer(request):
        seen.append(request)
        return httpx.Response(200, json=_body())

    await _make(answer, **kwargs).complete(_MESSAGES)
    return seen[0]


async def test_request_is_a_messages_call():
    request = await _sent()
    assert str(request.url) == f"{_ENDPOINT}/messages"
    assert request.headers["x-api-key"] == "sk-test"
    assert request.headers["anthropic-version"] == "2023-06-01"
    assert json.loads(request.content) == {
        "model": "claude-x",
        "max_tokens": 16000,
        "system": [{"type": "text", "text": "format"}, {"type": "text", "text": "behave"}],
        "messages": [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "yes?"},
            {"role": "user", "content": "pay"},
        ],
    }


async def test_given_limits_are_sent():
    seen = []

    def answer(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=_body())

    await _make(answer).complete(_MESSAGES[2:3], temperature=0.0, max_tokens=64)
    assert (seen[0]["temperature"], seen[0]["max_tokens"]) == (0.0, 64)
    assert "system" not in seen[0]


async def test_cache_marks_last_system_block():
    sent = json.loads((await _sent(prompt_cache=True)).content)
    assert sent["system"][-1]["cache_control"] == {"type": "ephemeral"}
    assert json.dumps(sent).count("cache_control") == 1


async def test_key_source_asked_every_call():
    keys, seen = iter(["first", "second"]), []

    def answer(request):
        seen.append(request.headers["x-api-key"])
        return httpx.Response(200, json=_body())

    transport = _make(answer, api_key="stale", api_key_source=lambda: next(keys))
    await transport.complete(_MESSAGES)
    await transport.complete(_MESSAGES)
    assert seen == ["first", "second"]


async def test_reply_joins_text_blocks():
    content = [{"type": "text", "text": "a"}, {"type": "thinking", "thinking": "x"}, {"type": "text", "text": "b"}]
    done = await _make(lambda r: httpx.Response(200, json=_body(content=content))).complete(_MESSAGES)
    assert (done.text, done.model) == ("ab", "claude-x")


@pytest.mark.parametrize("cached,read,written", [(True, 30, 20), (False, None, None)])
async def test_usage_is_the_whole_prompt(cached, read, written):
    done = await _make(lambda r: httpx.Response(200, json=_body()), prompt_cache=cached).complete(_MESSAGES)
    assert done.usage == TokenUsage(
        prompt_tokens=60, completion_tokens=7, cache_read_tokens=read, cache_write_tokens=written, reasoning_tokens=3,
    )


async def test_unreported_counts_stay_empty():
    done = await _make(
        lambda r: httpx.Response(200, json=_body(usage={"cache_read_input_tokens": 4})), prompt_cache=True
    ).complete(_MESSAGES)
    assert done.usage == TokenUsage(cache_read_tokens=4)
    bare = _body()
    del bare["usage"]
    assert (await _make(lambda r: httpx.Response(200, json=bare)).complete(_MESSAGES)).usage is None


@pytest.mark.parametrize("response,words", [
    (httpx.Response(401, text="invalid x-api-key"), "returned 401: invalid x-api-key"),
    (httpx.Response(529, text="overloaded_error"), "returned 529: overloaded_error"),
    (httpx.Response(500, text="boom"), "returned 500"),
    (httpx.Response(200, json={"type": "error", "error": {"type": "overloaded_error", "message": "busy"}}),
     "returned overloaded_error: busy"),
    (httpx.Response(200, json=_body(stop_reason="max_tokens")), "returned max_tokens"),
    (httpx.Response(200, json=_body(stop_reason="refusal")), "returned refusal"),
    (httpx.Response(200, json=_body(stop_reason="model_context_window_exceeded")), "not whole"),
    (httpx.Response(200, text="<html>"), "malformed"),
    (httpx.Response(200, json=[1]), "malformed"),
    (httpx.Response(200, json={"stop_reason": "end_turn"}), "malformed"),
    (httpx.Response(200, json=_body(content=[{"type": "text", "text": 5}])), "malformed"),
    (httpx.Response(200, json=_body(content=["text"])), "malformed"),
    (httpx.Response(200, json=_body(content=[])), "no text content"),
    (httpx.Response(200, json=_body(model=5)), "malformed"),
])
async def test_bad_answer_is_a_transport_error(response, words):
    with pytest.raises(TransportError, match=words):
        await _make(lambda r: response).complete(_MESSAGES)


async def test_non_ascii_key_is_a_transport_error():
    key = "sk-café-secret"
    with pytest.raises(TransportError, match="non-ASCII") as caught:
        await _make(lambda r: httpx.Response(200, json=_body()), api_key=key).complete(_MESSAGES)
    assert key not in str(caught.value) and "secret" not in str(caught.value)


async def test_timeout_is_a_transport_error():
    def answer(request):
        raise httpx.ReadTimeout("timed out", request=request)

    with pytest.raises(TransportError, match="failed: timed out"):
        await _make(answer).complete(_MESSAGES)


async def test_aclose_releases_owned_client():
    owned = AnthropicChatTransport(endpoint=_ENDPOINT, model="claude-x")
    await owned.aclose()
    assert owned._client.is_closed
    lent = _make(lambda r: httpx.Response(200))
    await lent.aclose()
    assert not lent._client.is_closed


async def test_turn_counts_reach_audit_row(tmp_path):
    _CALLS.clear()
    replies = [_emission("working", [_proposal("pay")]), _emission("paid")]
    transport = _make(lambda r: httpx.Response(200, json=_body(replies.pop(0))), prompt_cache=True)
    bundle = _bundle(_cap("pay", "pay_handler"))
    storage, registry, executor = wire(tmp_path, bundle)

    result = await _turn(bundle, storage, registry, executor, transport)

    assert result.reply == "paid" and _CALLS == ["pay"]
    calls = [e for e in storage.query_audit() if e.checkpoint_stage is CheckpointStage.inferred]
    assert [(
        e.gen_ai_usage_input_tokens, e.gen_ai_usage_output_tokens, e.gen_ai_usage_cache_read_input_tokens,
        e.gen_ai_usage_cache_creation_input_tokens, e.gen_ai_usage_reasoning_output_tokens,
    ) for e in calls] == [(60, 7, 30, 20, 3)] * 2


@pytest.mark.real_inference
@pytest.mark.skipif(
    not os.environ.get("ANTHROPIC_API_KEY"),
    reason="real Anthropic test: needs ANTHROPIC_API_KEY in the environment; select with -m real_inference",
)
async def test_real_anthropic_turn_proposes(tmp_path):
    _CALLS.clear()
    transport = build_transport(
        InferenceConfig(provider="anthropic", model="claude-haiku-5-5", location=Locality.remote)
    )
    bundle = _bundle(_cap("pay", "pay_handler"))
    storage, registry, executor = wire(tmp_path, bundle)
    try:
        result = await _turn(
            bundle, storage, registry, executor, transport, text="Please pay an amount of 5 now, using `pay`."
        )
    finally:
        await transport.aclose()

    assert [(a["method"], a["outcome"]) for a in result.actions] == [("pay", "success")]
    assert result.reply
    calls = [e for e in storage.query_audit() if e.checkpoint_stage is CheckpointStage.inferred]
    assert calls and all(e.gen_ai_usage_input_tokens and e.gen_ai_usage_output_tokens for e in calls)

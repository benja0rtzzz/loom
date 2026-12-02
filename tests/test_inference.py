"""Inference seam: transports, structured output, embeddings — fully offline.

HTTP is exercised against ``httpx.MockTransport``; the codex-cli and
claude-cli transports against fake ``codex``/``claude`` executables on disk;
embeddings against a fake ``sentence_transformers`` module. Nothing here
touches the network, except the opt-in real-CLI/real-model smoke tests
(``LOOM_CLAUDE_CLI_TEST=1``, ``LOOM_EMBEDDINGS_TEST=1``).
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import stat
import sys
import types
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from loom.contracts.action import ActionProposal, ApprovalMode, RiskTier
from loom.contracts.bundle import (
    Capability,
    InferenceConfig,
    OutputField,
    OutputFieldType,
    OutputSchema,
    StructuredOutputMode,
)
from loom.harness.native import _LIMIT
from loom.inference import (
    DEFAULT_EMBEDDING_MODEL,
    ChatTransport,
    ClaudeCliTransport,
    CodexCliTransport,
    Completion,
    EmbeddingsUnavailable,
    EmissionInvalid,
    HttpChatTransport,
    InferenceError,
    LocalEmbedder,
    Message,
    Role,
    TransportError,
    UnsupportedStructuredOutputMode,
    build_transport,
    emission_json_schema,
    output_json_schema,
    parse_emission,
    request_emission,
)
from loom.inference.claude import MIN_CLAUDE_VERSION
from loom.inference.claude import flatten_messages as flatten_claude_messages
from loom.inference.codex import MIN_CODEX_VERSION, flatten_messages
from loom.inference.structured import _extract_json
from loom.tools import (
    ClaudeCliError,
    ClaudeCliNotFound,
    ClaudeCliTimeout,
    CodexCliError,
    CodexCliNotFound,
    CodexCliTimeout,
    run_claude,
    run_codex,
)

from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)
from .cheap_spawns import spawn_without_fork  # noqa: F401  (a fixture)
from .one_certificate import one_certificate, stands_aside  # noqa: F401  (a fixture)


def test_a_real_model_keeps_every_cert():
    def item(module, real):
        return type("Item", (), {"module": module, "get_closest_marker": lambda self, name: real or None})()
    here = object()
    assert stands_aside([item(object(), False), item(here, True)], here)
    assert not stands_aside([item(here, False), item(object(), True)], here)

MESSAGES = [
    Message(role=Role.system, content="You are terse."),
    Message(role=Role.user, content="Status?"),
]

SCHEMA = OutputSchema.model_validate(
    {
        "fields": {
            "severity": {"type": "enum", "values": ["low", "high"], "description": "x", "required": True},
            "count": {"type": "integer", "description": "x"},
            "tags": {"type": "array", "item_type": "string", "description": "x"},
            "due": {"type": "date", "description": "x"},
        }
    }
)

VALID_EMISSION = {
    "proposals": [{"method": "append_feedback", "params": {"note": "hi"}, "rationale": "why"}],
    "output": {
        "recommendation": "do X",
        "rationale": "because Y",
        "severity": "low",
        "tags": ["a", "b"],
    },
}

CAPABILITIES = [
    Capability(
        method="append_feedback",
        risk=RiskTier.mutating,
        approval=ApprovalMode.auto,
        params_schema={"type": "object", "properties": {"note": {"type": "string"}}},
    ),
    Capability(
        method="escalate",
        risk=RiskTier.dangerous,
        approval=ApprovalMode.human,
        params_schema={"type": "object", "properties": {"reason": {"type": "string"}}},
    ),
]


def chat_response(text: str, *, usage: bool = True) -> dict:
    body = {
        "id": "cmpl-1",
        "model": "test-model",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": text}}],
    }
    if usage:
        body["usage"] = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
    return body


def http_transport(handler) -> HttpChatTransport:
    return HttpChatTransport(
        endpoint="https://example.test/v1",
        model="test-model",
        api_key="sk-test",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


# --- HTTP transport ----------------------------------------------------------


async def test_http_complete_happy_path():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("Authorization")
        seen["payload"] = json.loads(request.content)
        return httpx.Response(200, json=chat_response("hello"))

    completion = await http_transport(handler).complete(MESSAGES, temperature=0.2, max_tokens=64)

    assert seen["url"] == "https://example.test/v1/chat/completions"
    assert seen["auth"] == "Bearer sk-test"
    assert seen["payload"]["model"] == "test-model"
    assert seen["payload"]["messages"][0] == {"role": "system", "content": "You are terse."}
    assert seen["payload"]["temperature"] == 0.2
    assert seen["payload"]["max_tokens"] == 64
    assert completion.text == "hello"
    assert completion.usage and completion.usage.total_tokens == 15
    assert completion.raw["id"] == "cmpl-1"  # raw payload preserved (sufficient statistics)


async def test_http_error_status_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="slow down")

    with pytest.raises(TransportError, match="429"):
        await http_transport(handler).complete(MESSAGES)


async def test_http_malformed_body_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": []})

    with pytest.raises(TransportError, match="malformed"):
        await http_transport(handler).complete(MESSAGES)


@pytest.mark.parametrize("error, said", [
    ({"code": 503, "message": "upstream overloaded"}, "returned 503: upstream overloaded"),
    ("model is loading", "returned an error: model is loading"),
    ({"code": 400}, "returned 400: {'code': 400}"),
], ids=["object", "string", "no message"])
async def test_http_200_error_body_raises(error, said):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"error": error})

    with pytest.raises(TransportError) as raised:
        await http_transport(handler).complete(MESSAGES)
    assert said in str(raised.value) and "malformed" not in str(raised.value)


@pytest.mark.parametrize("error, limit", [
    ({"code": 429, "message": "Rate limit exceeded"}, True),
    ({"code": 429, "message": "Provider returned error"}, True),
    ("Rate limit exceeded, retry later", True),
    ({"message": "You exceeded your current quota", "code": "insufficient_quota"}, True),
    ({"code": 503, "message": "upstream overloaded"}, False),
    ({"code": 401, "message": "No auth credentials found"}, False),
    ({"type": "rate_limit_error", "message": "slow down"}, True),  # typed, with no code
    (429, True),  # a bare code
    ({"type": "server_error", "message": "try later"}, False),
    (503, False),
], ids=["429", "429 any words", "string", "quota", "overloaded", "revoked key", "typed", "bare 429", "typed other", "bare 503"])
async def test_http_200_limit_reads_as_limit(error, limit):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"error": error})

    with pytest.raises(TransportError) as raised:
        await http_transport(handler).complete(MESSAGES)
    assert bool(_LIMIT.search(str(raised.value))) is limit


def choice_ended(error, content="") -> dict:
    return {"choices": [{"error": error, "finish_reason": "error", "message": {"content": content}}]}


@pytest.mark.parametrize("body, said, limit", [
    (choice_ended({"code": 429, "message": "Rate limit exceeded"}), "returned 429: Rate limit exceeded", True),
    (choice_ended({"code": 503, "message": "upstream overloaded"}), "returned 503: upstream overloaded", False),
    (choice_ended({"code": 503, "message": "upstream overloaded"}, None), "returned 503: upstream overloaded", False),
    (choice_ended({"code": 503, "message": "upstream overloaded"}, "half an answ"), "returned 503: upstream overloaded", False),
    ({"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}}, "returned rate_limit_error: slow down", True),
], ids=["choice limit", "choice empty", "choice null", "choice partial", "typed wrapper"])
async def test_http_200_body_reads_as_error(body, said, limit):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    with pytest.raises(TransportError) as raised:
        await http_transport(handler).complete(MESSAGES)  # an error in a choice never passes as a completion
    assert said in str(raised.value) and bool(_LIMIT.search(str(raised.value))) is limit


async def test_http_200_error_is_cut_to_500():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"error": {"code": 503, "message": "x" * 2000}})

    with pytest.raises(TransportError) as raised:
        await http_transport(handler).complete(MESSAGES)
    assert str(raised.value) == f"chat request to https://example.test/v1 returned 503: {'x' * 500}"


@pytest.mark.parametrize("body", [{"id": "cmpl-1"}, {"error": None}, {"error": ""}, ["error"], "error"], ids=["neither", "null", "empty", "list", "string"])
async def test_http_200_neither_is_malformed(body):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    with pytest.raises(TransportError, match="malformed"):
        await http_transport(handler).complete(MESSAGES)


async def test_http_network_failure_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    with pytest.raises(TransportError, match="failed"):
        await http_transport(handler).complete(MESSAGES)


async def test_http_non_text_content_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        body = chat_response("ignored")
        body["choices"][0]["message"]["content"] = None  # e.g. tool-call-only reply
        return httpx.Response(200, json=body)

    with pytest.raises(TransportError, match="non-text"):
        await http_transport(handler).complete(MESSAGES)


async def test_http_usage_absent_none():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=chat_response("hi", usage=False))

    completion = await http_transport(handler).complete(MESSAGES)
    assert completion.text == "hi"
    assert completion.usage is None


async def test_http_usage_malformed_dropped():
    # A provider putting garbage in `usage` must not cost us the completion text.
    def handler(request: httpx.Request) -> httpx.Response:
        body = chat_response("hi", usage=False)
        body["usage"] = "lots"  # not an object
        return httpx.Response(200, json=body)

    completion = await http_transport(handler).complete(MESSAGES)
    assert completion.text == "hi"
    assert completion.usage is None
    assert completion.raw["usage"] == "lots"  # raw signal still preserved


async def test_http_usage_partial_keys_none():
    def handler(request: httpx.Request) -> httpx.Response:
        body = chat_response("hi", usage=False)
        body["usage"] = {"prompt_tokens": 7}  # no completion/total
        return httpx.Response(200, json=body)

    completion = await http_transport(handler).complete(MESSAGES)
    assert completion.usage is not None
    assert completion.usage.prompt_tokens == 7
    assert completion.usage.completion_tokens is None
    assert completion.usage.total_tokens is None


async def test_http_details_counts_recorded():
    # OpenRouter's cached/cache-written/reasoning counts land beside the totals, as reported.
    def handler(request: httpx.Request) -> httpx.Response:
        body = chat_response("hi", usage=False)
        body["usage"] = {
            "prompt_tokens": 40, "completion_tokens": 9, "total_tokens": 49,
            "prompt_tokens_details": {"cached_tokens": 30, "cache_write_tokens": 4},
            "completion_tokens_details": {"reasoning_tokens": 6},
        }
        return httpx.Response(200, json=body)

    usage = (await http_transport(handler).complete(MESSAGES)).usage
    assert usage is not None
    assert (usage.prompt_tokens, usage.completion_tokens, usage.total_tokens) == (40, 9, 49)
    assert (usage.cache_read_tokens, usage.cache_write_tokens, usage.reasoning_tokens) == (30, 4, 6)


async def test_http_details_absent_stay_none():
    # No details block reports nothing: the counts are None, never 0 and never estimated.
    completion = await http_transport(lambda r: httpx.Response(200, json=chat_response("hi"))).complete(MESSAGES)
    assert completion.usage is not None
    assert completion.usage.cache_read_tokens is None
    assert completion.usage.cache_write_tokens is None
    assert completion.usage.reasoning_tokens is None


@pytest.mark.parametrize("details", [
    {"prompt_tokens_details": "cached"},
    {"prompt_tokens_details": None},
    {"prompt_tokens_details": {"cached_tokens": "30", "cache_write_tokens": 3.5}},
    {"prompt_tokens_details": {"cached_tokens": True}},
    {"completion_tokens_details": ["reasoning_tokens"]},
    {"completion_tokens_details": {"reasoning_tokens": None}},
], ids=["block text", "block null", "value text or float", "value bool", "block list", "value null"])
async def test_http_malformed_details_none(details):
    # A malformed details block costs the count, never the completion or the totals.
    def handler(request: httpx.Request) -> httpx.Response:
        body = chat_response("hi", usage=False)
        body["usage"] = {"prompt_tokens": 40, "completion_tokens": 9, **details}
        return httpx.Response(200, json=body)

    completion = await http_transport(handler).complete(MESSAGES)
    assert completion.text == "hi"
    assert completion.usage is not None
    assert (completion.usage.prompt_tokens, completion.usage.completion_tokens) == (40, 9)
    assert (completion.usage.cache_read_tokens, completion.usage.cache_write_tokens, completion.usage.reasoning_tokens) == (None, None, None)


async def test_http_revoked_key_401_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"code": 401, "message": "No auth credentials found"}})

    with pytest.raises(TransportError, match="401"):
        await http_transport(handler).complete(MESSAGES)


async def test_http_timeout_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    with pytest.raises(TransportError, match="failed"):
        await http_transport(handler).complete(MESSAGES)


async def test_http_non_json_body_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>upstream gateway</html>")

    with pytest.raises(TransportError, match="malformed"):
        await http_transport(handler).complete(MESSAGES)


async def test_http_no_api_key_no_auth():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("Authorization")
        return httpx.Response(200, json=chat_response("hi"))

    transport = HttpChatTransport(
        endpoint="https://example.test/v1",
        model="test-model",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    await transport.complete(MESSAGES)
    assert seen["auth"] is None  # no key -> no Authorization header, not "Bearer None"


# --- codex-cli primitive + transport ----------------------------------------

FAKE_CODEX = """#!/usr/bin/env python3
import os, sys

args = sys.argv[1:]
if "--version" in args:
    print("codex-cli " + os.environ.get("FAKE_CODEX_VERSION", "0.144.1"))
    sys.exit(0)
prompt = sys.stdin.read()
mode = os.environ.get("FAKE_CODEX_MODE", "ok")
if mode == "fail":
    sys.stderr.write("simulated codex failure\\n")
    sys.exit(3)
if mode == "fail-quiet":
    sys.exit(2)  # non-zero exit with NOTHING on stderr
if mode == "hang":
    import time
    time.sleep(60)
reply = os.environ.get("FAKE_CODEX_REPLY", "pong")
if "--output-last-message" in args:
    path = args[args.index("--output-last-message") + 1]
    if mode == "killed-mid-write":
        with open(path, "w") as f:
            f.write(reply[: max(1, len(reply) // 2)])  # truncated reply on disk
        sys.stderr.write("terminated\\n")
        sys.exit(137)
    if mode != "no-file":
        with open(path, "w") as f:
            f.write(reply)
print("codex log noise; prompt bytes:", len(prompt))  # stdout must NOT be parsed as the reply
print("args:", " ".join(args))
"""


@pytest.fixture
def fake_codex(tmp_path: Path) -> Path:
    path = tmp_path / "codex"
    path.write_text(FAKE_CODEX)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def codex_env(**extra: str) -> dict[str, str]:
    return {**os.environ, **extra}


async def test_run_codex_captures_streams(fake_codex: Path):
    result = await run_codex(["exec"], stdin="ping", binary=str(fake_codex), env=codex_env())
    assert result.returncode == 0
    assert "prompt bytes: 4" in result.stdout


async def test_run_codex_stderr_only_failure(fake_codex: Path):
    # The CLI logs to stderr; a failure with no stdout must still explain itself.
    with pytest.raises(CodexCliError) as exc:
        await run_codex(["exec"], binary=str(fake_codex), env=codex_env(FAKE_CODEX_MODE="fail"))
    assert exc.value.returncode == 3
    assert "simulated codex failure" in exc.value.stderr


async def test_run_codex_empty_stderr_explained(fake_codex: Path):
    with pytest.raises(CodexCliError, match="<no stderr>"):
        await run_codex(
            ["exec"], binary=str(fake_codex), env=codex_env(FAKE_CODEX_MODE="fail-quiet")
        )


async def test_codex_reads_last_not_stdout(fake_codex: Path):
    transport = CodexCliTransport(
        model="gpt-5.5", binary=str(fake_codex), env=codex_env(FAKE_CODEX_REPLY="the answer")
    )
    completion = await transport.complete(MESSAGES)
    assert completion.text == "the answer"  # from --output-last-message, not stdout noise
    assert completion.usage is None  # accepted constraint: CLI surfaces no accounting
    assert "--sandbox read-only" in completion.raw["stdout"]
    assert "--model gpt-5.5" in completion.raw["stdout"]


async def test_codex_failure_transport_error(fake_codex: Path):
    transport = CodexCliTransport(binary=str(fake_codex), env=codex_env(FAKE_CODEX_MODE="fail"))
    with pytest.raises(TransportError, match="codex-cli"):
        await transport.complete(MESSAGES)


async def test_codex_transport_missing_output_file(fake_codex: Path):
    transport = CodexCliTransport(binary=str(fake_codex), env=codex_env(FAKE_CODEX_MODE="no-file"))
    with pytest.raises(TransportError, match="no last message"):
        await transport.complete(MESSAGES)


async def test_codex_killed_never_partial(fake_codex: Path):
    # The binary wrote a truncated reply file, then died non-zero. The transport must
    # raise — never hand the half-written file back as a completion.
    transport = CodexCliTransport(
        binary=str(fake_codex),
        env=codex_env(FAKE_CODEX_MODE="killed-mid-write", FAKE_CODEX_REPLY="the full reply"),
    )
    with pytest.raises(TransportError, match="codex-cli"):
        await transport.complete(MESSAGES)


async def test_codex_empty_reply_completion(fake_codex: Path):
    # An empty last-message file is a transport success (the CLI wrote its answer:
    # nothing). Rejecting empty text is validation's job, not the transport's.
    transport = CodexCliTransport(binary=str(fake_codex), env=codex_env(FAKE_CODEX_REPLY=""))
    completion = await transport.complete(MESSAGES)
    assert completion.text == ""


async def test_chat_transport_default_probe():
    # ChatTransport.probe() defaults to a no-op — HTTP transports don't override
    # it (a bad endpoint/key already fails loudly on the first real request).
    transport = http_transport(lambda request: httpx.Response(200, json=chat_response("hi")))
    assert await transport.probe() is None


def test_flatten_messages_system_first():
    msgs = [
        Message(role=Role.user, content="u1"),
        Message(role=Role.system, content="s1"),
        Message(role=Role.assistant, content="a1"),
        Message(role=Role.system, content="s2"),
        Message(role=Role.user, content="u2"),
    ]
    # Documented fold: system turns first as plain preamble (in order), then the
    # non-system turns role-tagged, their relative order preserved.
    assert flatten_messages(msgs) == "s1\n\ns2\n\n[user]\nu1\n\n[assistant]\na1\n\n[user]\nu2"


# --- claude-cli primitive + transport -----------------------------------------
#
# Unlike codex, claude-cli's *stdout* IS the reply channel (--output-format json),
# so the fake below writes only valid JSON to stdout on any path that should look
# like a real reply; diagnostics (argv received, stdin length) travel inside that
# JSON body (under "_argv"/"_stdin_len") rather than as stdout noise, and failure
# paths that must NOT parse as JSON (fail/fail-quiet/garbage-stdout) model the
# CLI's genuine pre-reply crash surface (bad flags, broken binary), distinct from
# its in-band "is_error" reply surface (mode "is-error").

FAKE_CLAUDE = """#!/usr/bin/env python3
import json, os, sys

args = sys.argv[1:]
if "--version" in args:
    print(os.environ.get("FAKE_CLAUDE_VERSION", "2.1.229") + " (Claude Code)")
    sys.exit(0)

mode = os.environ.get("FAKE_CLAUDE_MODE", "ok")
if mode == "hang":
    import time
    time.sleep(60)

if mode == "fail":
    sys.stderr.write("simulated claude failure\\n")
    sys.exit(3)

if mode == "fail-quiet":
    sys.exit(2)  # non-zero exit, NOTHING on stdout or stderr

prompt = sys.stdin.read()

if mode == "garbage-stdout":
    print("not json at all")
    sys.exit(0)

if mode == "no-result-field":
    print(json.dumps({"is_error": False, "usage": {"input_tokens": 1, "output_tokens": 1}}))
    sys.exit(0)

reply = os.environ.get("FAKE_CLAUDE_REPLY", "pong")
is_error = mode == "is-error"
body = {
    "is_error": is_error,
    "result": reply,
    "usage": {"input_tokens": len(prompt), "output_tokens": len(reply)},
    "_argv": args,
    "_stdin_len": len(prompt),
}
print(json.dumps(body))
sys.exit(1 if is_error else 0)
"""


@pytest.fixture
def fake_claude(tmp_path: Path) -> Path:
    path = tmp_path / "claude"
    path.write_text(FAKE_CLAUDE)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def claude_env(**extra: str) -> dict[str, str]:
    return {**os.environ, **extra}


async def test_run_claude_captures_streams(fake_claude: Path):
    result = await run_claude(["-p"], stdin="ping", binary=str(fake_claude), env=claude_env())
    assert result.returncode == 0
    body = json.loads(result.stdout)
    assert body["_stdin_len"] == 4


def claude_transport(fake_claude: Path, **env_extra: str) -> ClaudeCliTransport:
    return ClaudeCliTransport(model="sonnet", binary=str(fake_claude), env=claude_env(**env_extra))


async def test_claude_reads_result_not_body(fake_claude: Path):
    transport = claude_transport(fake_claude, FAKE_CLAUDE_REPLY="the answer")
    completion = await transport.complete(MESSAGES)
    assert completion.text == "the answer"
    assert completion.usage is not None
    assert completion.usage.prompt_tokens == completion.raw["_stdin_len"]  # real usage, unlike codex
    assert completion.usage.total_tokens is None  # CLI reports no combined total -- not invented here


async def test_claude_system_prompt_flag(fake_claude: Path):
    # Divergence from codex (module docstring): system turns route through --system-prompt,
    # not folded into the piped prompt body, so the CLI's own default persona never
    # has a chance to answer instead of ours.
    transport = claude_transport(fake_claude)
    completion = await transport.complete(MESSAGES)
    argv = completion.raw["_argv"]
    assert "--system-prompt" in argv
    assert argv[argv.index("--system-prompt") + 1] == "You are terse."
    assert "--model" in argv
    assert argv[argv.index("--model") + 1] == "sonnet"
    assert "--tools" in argv
    assert argv[argv.index("--tools") + 1] == ""  # tool execution disabled


async def test_claude_is_error_transport_error(fake_claude: Path):
    # Divergence from codex (module docstring): failure travels as {"is_error": true, ...}
    # on stdout with an empty stderr and exit 1 -- not a stderr message.
    transport = claude_transport(fake_claude, FAKE_CLAUDE_MODE="is-error", FAKE_CLAUDE_REPLY="bad model")
    with pytest.raises(TransportError, match="bad model"):
        await transport.complete(MESSAGES)


async def test_claude_pre_reply_crash_stderr(fake_claude: Path):
    transport = claude_transport(fake_claude, FAKE_CLAUDE_MODE="fail")
    with pytest.raises(TransportError, match="simulated claude failure"):
        await transport.complete(MESSAGES)


async def test_claude_quiet_pre_reply_crash(fake_claude: Path):
    transport = claude_transport(fake_claude, FAKE_CLAUDE_MODE="fail-quiet")
    with pytest.raises(TransportError, match="no parseable"):
        await transport.complete(MESSAGES)


async def test_claude_non_json_exit_zero(fake_claude: Path):
    transport = claude_transport(fake_claude, FAKE_CLAUDE_MODE="garbage-stdout")
    with pytest.raises(TransportError, match="no parseable"):
        await transport.complete(MESSAGES)


async def test_claude_missing_result_field(fake_claude: Path):
    transport = claude_transport(fake_claude, FAKE_CLAUDE_MODE="no-result-field")
    with pytest.raises(TransportError, match="no text 'result' field"):
        await transport.complete(MESSAGES)


async def test_claude_strips_nested_session_env(fake_claude: Path):
    # Nested-session hazard (module docstring): this worker's own session sets
    # CLAUDECODE=1 etc; the transport must not hand those to the child.
    transport = claude_transport(
        fake_claude,
        CLAUDECODE="1",
        CLAUDE_CODE_SESSION_ID="parent-session",
        AI_AGENT="claude-code_test_agent",
    )
    assert "CLAUDECODE" not in transport._child_env()
    assert "CLAUDE_CODE_SESSION_ID" not in transport._child_env()
    assert "AI_AGENT" not in transport._child_env()


async def test_claude_strip_exact_not_prefix(fake_claude: Path):
    # The module comment on _NESTED_SESSION_ENV_KEYS promises "not a prefix
    # wildcard, an exact, probed list, so an unrelated host-set CLAUDE_*
    # variable survives" -- this asserts the survival half (the removal half
    # is covered above). A prefix-filter regression (stripping anything
    # matching CLAUDE*) would pass the test above but fail this one.
    transport = claude_transport(
        fake_claude,
        CLAUDECODE="1",  # pinned key: must still be stripped
        CLAUDE_UNRELATED_HOST_VAR="keep-me",  # unrelated CLAUDE_* var: must survive
    )
    env = transport._child_env()
    assert "CLAUDECODE" not in env
    assert env.get("CLAUDE_UNRELATED_HOST_VAR") == "keep-me"


def test_flatten_claude_system_separate():
    msgs = [
        Message(role=Role.user, content="u1"),
        Message(role=Role.system, content="s1"),
        Message(role=Role.assistant, content="a1"),
        Message(role=Role.system, content="s2"),
        Message(role=Role.user, content="u2"),
    ]
    system, body = flatten_claude_messages(msgs)
    assert system == "s1\n\ns2"
    assert body == "[user]\nu1\n\n[assistant]\na1\n\n[user]\nu2"


# --- what both CLI transports share: the primitive, the timeout, the startup probe
# --- (declare + probe, never install) -------------------------------------------


@dataclass(frozen=True)
class _Cli:
    script: str  # the fake binary's source
    run: Callable  # the primitive: run_codex / run_claude
    argv: list[str]
    error: type[Exception]
    timeout: type[Exception]
    not_found: type[Exception]
    env: str  # the fake's env prefix
    transport: Callable[..., ChatTransport]
    minimum: tuple[int, ...]


_CLIS = {
    "codex": _Cli(FAKE_CODEX, run_codex, ["exec"], CodexCliError, CodexCliTimeout,
                  CodexCliNotFound, "FAKE_CODEX", CodexCliTransport, MIN_CODEX_VERSION),
    "claude": _Cli(FAKE_CLAUDE, run_claude, ["-p"], ClaudeCliError, ClaudeCliTimeout,
                   ClaudeCliNotFound, "FAKE_CLAUDE",
                   partial(ClaudeCliTransport, model="sonnet"), MIN_CLAUDE_VERSION),
}


@pytest.fixture(params=list(_CLIS), ids=list(_CLIS))
def cli(request, tmp_path: Path) -> tuple[str, _Cli, Path]:
    spec = _CLIS[request.param]
    path = tmp_path / request.param
    path.write_text(spec.script)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return request.param, spec, path


def _fake_env(spec: _Cli, **fake: str) -> dict[str, str]:
    return {**os.environ, **{f"{spec.env}_{k}": v for k, v in fake.items()}}


async def test_cli_nonzero_exit_raises(cli):
    name, spec, binary = cli
    with pytest.raises(spec.error, match=f"simulated {name} failure"):
        await spec.run(spec.argv, binary=str(binary), env=_fake_env(spec, MODE="fail"))


async def test_cli_check_false_fails(cli):
    _, spec, binary = cli
    result = await spec.run(
        spec.argv, binary=str(binary), env=_fake_env(spec, MODE="fail"), check=False
    )
    assert result.returncode == 3
    assert "simulated" in result.stderr


async def test_cli_timeout(cli):
    _, spec, binary = cli
    with pytest.raises(spec.timeout):
        await spec.run(spec.argv, binary=str(binary), env=_fake_env(spec, MODE="hang"), timeout=0.3)


def _pid_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


async def _tree(spec, tmp_path: Path, end: str) -> tuple[asyncio.Future, list[int]]:
    """A call of a program that starts a program of its own (claude to a tool, uv to pytest), which holds the call's pipes as the
    program does; returns the call, started and ended by `end` (`cancel` or `timeout`), and both pids."""
    binary = tmp_path / "tree"
    binary.write_text(f'#!/bin/sh\nsleep 120 &\necho $! > "{tmp_path}/inner"\necho $$ > "{tmp_path}/outer"\nwait\n')
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    call = asyncio.ensure_future(spec.run(spec.argv, binary=str(binary), timeout=120.0 if end == "cancel" else 1.0))
    for _ in range(400):
        if (tmp_path / "outer").exists() and (tmp_path / "outer").read_text().strip():
            break
        await asyncio.sleep(0.02)
    pids = [int((tmp_path / name).read_text()) for name in ("outer", "inner")]
    for pid in pids:
        os.kill(pid, 0)  # both run
    return call, pids


@pytest.mark.parametrize("end", ["cancel", "timeout"])
async def test_cli_call_end_leaves_nothing_running(cli, tmp_path: Path, end: str):
    """A call cancelled mid-flight (its child reaped while the harness runs), or timed out, ends the whole tree it started: a
    descendant holding the pipes would otherwise keep the call from ending at all."""
    _, spec, _ = cli
    call, pids = await _tree(spec, tmp_path, end)
    try:
        if end == "cancel":
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(call, 20)  # (bounded: a stalled cancel fails here, it does not hang the suite)
        else:
            with pytest.raises(spec.timeout):
                await asyncio.wait_for(call, 20)
        for _ in range(100):
            if all(_pid_gone(pid) for pid in pids):
                return
            await asyncio.sleep(0.05)
        pytest.fail(f"processes {pids} are still running after the call ended")
    finally:
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


async def test_cli_missing_binary(cli):
    name, spec, _ = cli
    with pytest.raises(spec.not_found):
        await spec.run(spec.argv, binary=f"/nonexistent/{name}-bin")


async def test_cli_timeout_transport_error(cli):
    name, spec, binary = cli
    transport = spec.transport(binary=str(binary), env=_fake_env(spec, MODE="hang"), timeout=0.3)
    with pytest.raises(TransportError, match=f"{name}-cli transport failed"):
        await transport.complete(MESSAGES)


async def test_cli_probe_healthy_silent(cli):
    _, spec, binary = cli
    transport = spec.transport(binary=str(binary), env=_fake_env(spec))
    assert await transport.probe() is None  # no exception, no return value to check


async def test_cli_probe_absent_binary(cli):
    name, spec, _ = cli
    with pytest.raises(TransportError, match="not found on PATH"):
        await spec.transport(binary=f"/nonexistent/{name}-bin").probe()


async def test_cli_probe_wrong_version(cli):
    _, spec, binary = cli
    old = "0.1.0"
    transport = spec.transport(binary=str(binary), env=_fake_env(spec, VERSION=old))
    with pytest.raises(TransportError) as exc:
        await transport.probe()
    assert old in str(exc.value)
    assert ".".join(map(str, spec.minimum)) in str(exc.value)


async def test_cli_probe_unparseable_raises(cli):
    _, spec, binary = cli
    transport = spec.transport(binary=str(binary), env=_fake_env(spec, VERSION="not-a-version"))
    with pytest.raises(TransportError, match="not understood"):
        await transport.probe()


# --- real claude-cli -- opt-in, skips with reason everywhere else ------------

_REAL_CLAUDE_OPT_IN_ENV = "LOOM_CLAUDE_CLI_TEST"


@pytest.mark.skipif(
    not (os.environ.get(_REAL_CLAUDE_OPT_IN_ENV) == "1" and shutil.which("claude")),
    reason=(
        "real claude-cli smoke test: needs the `claude` binary on PATH, "
        f"authenticated, plus {_REAL_CLAUDE_OPT_IN_ENV}=1; unset/absent means "
        "skip, never a failure -- this unit's own verification stops at the "
        "fake-claude tests above, matching the mlx real-model smoke test's opt-in "
        "shape (test_inference_mlx.py)."
    ),
)
async def test_probe_complete_real_claude_cli():
    transport = ClaudeCliTransport(model="haiku")
    await transport.probe()
    result = await transport.complete(
        [
            Message(role=Role.system, content="Reply with exactly the text you are told, nothing else."),
            Message(role=Role.user, content="Reply with exactly: OK"),
        ]
    )
    assert "OK" in result.text


# --- transport factory -------------------------------------------------------


def test_build_transport_codex():
    cfg = InferenceConfig(provider="codex-cli", model="gpt-5.5", location="remote")
    transport = build_transport(cfg)
    assert isinstance(transport, CodexCliTransport)
    assert transport.model == "gpt-5.5"


def test_build_transport_claude_cli():
    cfg = InferenceConfig(provider="claude-cli", model="sonnet", location="remote")
    transport = build_transport(cfg)
    assert isinstance(transport, ClaudeCliTransport)
    assert transport.model == "sonnet"


def test_build_transport_reference_codex():
    # Regression: `CODEX_PROVIDER` once said "codex" while the shipping reference
    # bundle (tests/bundles/bundle.reference.yaml, validated against the full
    # Bundle schema by test_examples.py) declares `provider: codex-cli` — that
    # bundle silently fell through to the HTTP branch and raised ValueError (no
    # default endpoint for "codex-cli") instead of running codex-cli. Ties the
    # check to the real fixture, not a string literal that can drift again.
    from loom.config import load_config

    bundles_dir = Path(__file__).resolve().parent / "bundles"
    data = load_config(bundles_dir / "bundle.reference.yaml")
    cfg = InferenceConfig.model_validate(data["inference"])
    transport = build_transport(cfg)
    assert isinstance(transport, CodexCliTransport)
    assert transport.model == data["inference"]["model"]


def test_build_transport_openrouter_url(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-1")
    cfg = InferenceConfig(provider="openrouter", model="some/model")
    transport = build_transport(cfg)
    assert isinstance(transport, HttpChatTransport)
    assert transport.endpoint == "https://openrouter.ai/api/v1"
    assert transport._headers["Authorization"] == "Bearer sk-or-1"


def test_build_transport_key_beats_env(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-from-env")
    cfg = InferenceConfig(provider="openrouter", model="some/model")
    transport = build_transport(cfg, api_key="sk-explicit")
    assert transport._headers["Authorization"] == "Bearer sk-explicit"


def test_build_transport_env_provider(monkeypatch):
    # The lookup is <PROVIDER>_API_KEY — another provider's key must not leak in.
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    cfg = InferenceConfig(provider="openrouter", model="some/model")
    transport = build_transport(cfg)
    assert "Authorization" not in transport._headers


def test_local_transport_needs_endpoint():
    # An HTTP provider with no endpoint and no default one is refused at load, so no config
    # reaches `build_transport` without a place to connect.
    with pytest.raises(ValueError, match="no default endpoint"):
        InferenceConfig(provider="local", model="qwen3", location="local")
    cfg = InferenceConfig(
        provider="local", model="qwen3", location="local", endpoint="http://127.0.0.1:8080/v1"
    )
    transport = build_transport(cfg)
    assert isinstance(transport, HttpChatTransport)
    assert transport.endpoint == "http://127.0.0.1:8080/v1"


# --- output schema projection ------------------------------------------------


def test_output_json_schema_shape():
    schema = output_json_schema(SCHEMA)
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {"recommendation", "rationale", "severity"}
    assert schema["properties"]["severity"] == {
        "type": "string", "enum": ["low", "high"], "description": "x",
    }
    assert schema["properties"]["count"]["type"] == "integer"
    assert schema["properties"]["tags"] == {
        "type": "array", "items": {"type": "string"}, "description": "x",
    }
    assert schema["properties"]["due"]["format"] == "date"


def test_emission_schema_from_contract():
    # Drift trap: the `proposals` item schema must be whatever the ActionProposal
    # contract generates *today* — compared live, never restated. If ActionProposal
    # gains a field this test keeps passing (growth is fine); if the projection is
    # ever replaced by a hand-written copy, the copy goes stale and this fails.
    schema = emission_json_schema(SCHEMA)
    expected_proposal = ActionProposal.model_json_schema()
    expected_proposal.pop("title", None)
    assert schema["properties"]["proposals"]["items"] == expected_proposal
    # The output half is the same projection validation uses — one truth, two readers.
    assert schema["properties"]["output"] == output_json_schema(SCHEMA)
    assert set(schema["required"]) == {"proposals", "output"}
    assert schema["additionalProperties"] is False


def test_emission_schema_no_caps_identical():
    # Zero declared capabilities -> schema unchanged from
    # today. Exact equality, not a smoke test — the capabilities arg's empty default
    # must produce the identical dict a caller who never learned the new kwarg gets.
    assert emission_json_schema(SCHEMA, []) == emission_json_schema(SCHEMA)


def test_emission_schema_caps_method_const():
    # Each declared capability is one branch whose `method` is spelled by that name
    # alone (illegal methods unspellable, ADR 0007 §1: one branch per method; the
    # typed params are tests/test_emission_typed_params.py's).
    schema = emission_json_schema(SCHEMA, CAPABILITIES)
    branches = schema["properties"]["proposals"]["items"]["anyOf"]
    expected_proposal = ActionProposal.model_json_schema()
    expected_method = expected_proposal["properties"]["method"]
    assert [b["properties"]["method"] for b in branches] == [
        {**expected_method, "const": "append_feedback"},
        {**expected_method, "const": "escalate"},
    ]


# --- parse_emission: mandatory validation ------------------------------------


def test_parse_emission_valid():
    emission = parse_emission(json.dumps(VALID_EMISSION), SCHEMA)
    assert emission.proposals[0].method == "append_feedback"
    assert emission.output["severity"] == "low"


def test_parse_emission_fences_and_prose():
    text = "Sure! Here you go:\n```json\n" + json.dumps(VALID_EMISSION) + "\n```\nDone."
    assert parse_emission(text, SCHEMA).output["recommendation"] == "do X"


def test_parse_emission_missing_required():
    bad = {
        "proposals": [],
        "output": {"recommendation": "r", "rationale": "r", "invented": 1},
    }
    with pytest.raises(ValueError) as exc:
        parse_emission(json.dumps(bad), SCHEMA)
    msg = str(exc.value)
    assert "severity" in msg  # required field missing
    assert "invented" in msg  # undeclared key rejected, never coerced


def test_parse_emission_bad_types():
    bad = {
        "proposals": [{"params": {}}],  # method + rationale missing
        "output": {
            "recommendation": "r",
            "rationale": "r",
            "severity": "medium",  # not in enum
            "count": "three",  # not an int
            "due": "not-a-date",  # bad date format
        },
    }
    with pytest.raises(ValueError) as exc:
        parse_emission(json.dumps(bad), SCHEMA)
    msg = str(exc.value)
    assert "proposals[0].method" in msg
    assert "severity" in msg and "count" in msg and "due" in msg


def test_parse_emission_no_json():
    with pytest.raises(ValueError, match="no parseable JSON"):
        parse_emission("I could not decide.", SCHEMA)


def test_parse_emission_picks_json_fence():
    # First fence is a non-JSON code block; the emission lives in the second.
    text = (
        "Here is my plan:\n```python\nprint('hi')\n```\nAnd the emission:\n"
        "```json\n" + json.dumps(VALID_EMISSION) + "\n```"
    )
    assert parse_emission(text, SCHEMA).output["severity"] == "low"


def test_parse_emission_json_in_prose():
    text = "After reviewing everything, " + json.dumps(VALID_EMISSION) + " — hope that helps."
    assert parse_emission(text, SCHEMA).output["recommendation"] == "do X"


def test_parse_emission_backticks_in_str():
    # A "```" inside a JSON string truncates the fence match; the outermost-brace
    # fallback must still recover the object.
    emission = json.loads(json.dumps(VALID_EMISSION))
    emission["proposals"][0]["rationale"] = "use ``` fences when replying"
    text = "```json\n" + json.dumps(emission) + "\n```"
    parsed = parse_emission(text, SCHEMA)
    assert parsed.proposals[0].rationale == "use ``` fences when replying"


@pytest.mark.parametrize("reply", ["[1, 2, 3]", '"just a string"', "42"])
def test_parse_emission_rejects_non_object(reply):
    with pytest.raises(ValueError, match="must be a JSON object"):
        parse_emission(reply, SCHEMA)


def test_parse_emission_unknown_top_key():
    bad = dict(VALID_EMISSION, thoughts="hmm")
    with pytest.raises(ValueError, match="unknown top-level"):
        parse_emission(json.dumps(bad), SCHEMA)


def test_parse_emission_missing_output():
    with pytest.raises(ValueError, match="'output' must be a JSON object"):
        parse_emission(json.dumps({"proposals": []}), SCHEMA)


def test_parse_emission_missing_proposals():
    # Pins current tolerance: `proposals` may be omitted and means "none" — the
    # CycleEmission contract's own default. (The advertised emission schema marks it
    # required, i.e. the instruction is stricter than the validation; journaled.)
    body = {"output": dict(VALID_EMISSION["output"])}
    assert parse_emission(json.dumps(body), SCHEMA).proposals == []


def test_parse_emission_rejects_non_list():
    bad = dict(VALID_EMISSION, proposals={"method": "x"})
    with pytest.raises(ValueError, match="must be a list"):
        parse_emission(json.dumps(bad), SCHEMA)


# --- parse_emission: capability-catalog enforcement --------------


def test_parse_emission_declared_method():
    emission = parse_emission(json.dumps(VALID_EMISSION), SCHEMA, CAPABILITIES)
    assert emission.proposals[0].method == "append_feedback"


def test_parse_emission_undeclared_raises():
    # The load-bearing seam (brief Watch): rejection must land in parse_emission's
    # OWN error list, not just decorate the schema dict handed to the model —
    # this is what lets request_emission's retry loop ever see it.
    bad = {
        "proposals": [{"method": "delete_everything", "params": {}, "rationale": "r"}],
        "output": VALID_EMISSION["output"],
    }
    with pytest.raises(ValueError) as exc:
        parse_emission(json.dumps(bad), SCHEMA, CAPABILITIES)
    msg = str(exc.value)
    assert "proposals[0].method" in msg
    assert "delete_everything" in msg
    assert "not a declared capability" in msg


def test_parse_emission_undeclared_refused():
    # A structurally-perfect ActionProposal (valid method type, params, rationale)
    # must still fail when its method isn't in the declared set — proves the enum
    # is enforced past pydantic's own ActionProposal.model_validate, which knows
    # nothing about the bundle's capability set.
    bad = {
        "proposals": [
            {"method": "delete_everything", "params": {"x": 1}, "rationale": "totally valid shape"}
        ],
        "output": VALID_EMISSION["output"],
    }
    proposal = ActionProposal.model_validate(bad["proposals"][0])
    assert proposal.method == "delete_everything"  # sanity: pydantic alone lets this through
    with pytest.raises(ValueError, match="not a declared capability"):
        parse_emission(json.dumps(bad), SCHEMA, CAPABILITIES)


# A capability that pins a value with `const` -- the shape the model misquotes:
# `write_budget_alert`'s `alert_file`.
_PINNED_FILE = "~/.loom/demo-budget-alert"
PINNED_ALERT = Capability(
    method="write_budget_alert",
    risk=RiskTier.dangerous,
    approval=ApprovalMode.human,
    params_schema={
        "type": "object",
        "properties": {"alert_file": {"type": "string", "const": _PINNED_FILE}, "message": {"type": "string"}},
        "required": ["alert_file", "message"],
    },
)


def _alert_proposal(**params) -> dict:
    return {"method": "write_budget_alert", "params": params, "rationale": "over budget"}


def _alert_emission(*proposals: dict) -> dict:
    return {"proposals": list(proposals), "output": VALID_EMISSION["output"]}


def test_parse_emission_param_refused():
    # Params are checked in parse_emission's OWN error list (so the
    # re-ask loop sees them), and the text names the proposal, the param and
    # the schema's own message -- the model is told what to fix, not just "invalid".
    reply = json.dumps(_alert_emission(_alert_proposal(alert_file="/tmp/demo-budget-alert.txt", message="m")))
    with pytest.raises(ValueError) as exc:
        parse_emission(reply, SCHEMA, [PINNED_ALERT])
    msg = str(exc.value)
    assert "proposals[0].params.alert_file: '~/.loom/demo-budget-alert' was expected" in msg
    assert "write_budget_alert" in msg


@pytest.mark.parametrize(
    ("params", "fragment"),
    [
        ({"alert_file": _PINNED_FILE}, "params: 'message' is a required property"),
        ({"alert_file": _PINNED_FILE, "message": 7}, "params.message: 7 is not of type 'string'"),
    ],
)
def test_parse_emission_params_kinds(params, fragment):
    reply = json.dumps(_alert_emission(_alert_proposal(**params)))
    with pytest.raises(ValueError) as exc:
        parse_emission(reply, SCHEMA, [PINNED_ALERT])
    assert f"proposals[0].{fragment}" in str(exc.value)


def test_parse_emission_failed_proposal():
    good = _alert_proposal(alert_file=_PINNED_FILE, message="m")
    bad = _alert_proposal(alert_file="/tmp/x", message="m")
    with pytest.raises(ValueError) as exc:
        parse_emission(json.dumps(_alert_emission(good, bad)), SCHEMA, [PINNED_ALERT])
    assert "proposals[1].params.alert_file" in str(exc.value)
    assert "proposals[0]" not in str(exc.value)


def test_parse_emission_params_own_schema():
    # `append_feedback` and `escalate` declare different params; each proposal is
    # held to the schema of the method it names, not to the first or the last.
    wrong = _alert_emission({"method": "escalate", "params": {"reason": 5}, "rationale": "r"})
    with pytest.raises(ValueError, match="params.reason: 5 is not of type 'string'"):
        parse_emission(json.dumps(wrong), SCHEMA, CAPABILITIES)
    right = _alert_emission({"method": "escalate", "params": {"reason": "r"}, "rationale": "r"})
    assert parse_emission(json.dumps(right), SCHEMA, CAPABILITIES).proposals[0].params == {"reason": "r"}


def test_parse_emission_schemaless_params():
    # The gate's own rule (`params_schema={}` accepts anything): the re-ask is
    # never stricter than `Registry.validate`.
    open_cap = Capability(method="noop", risk=RiskTier.read_only, approval=ApprovalMode.auto)
    reply = json.dumps(_alert_emission({"method": "noop", "params": {"x": [1, 2]}, "rationale": "r"}))
    assert parse_emission(reply, SCHEMA, [open_cap]).proposals[0].params == {"x": [1, 2]}


# --- _extract_json: property-based fuzzing over pathological wrappers --------
#
# The fixed examples above pin specific reply shapes a model has actually sent
# (fence-among-several, backticks-inside-a-string, prose-no-fence). Here we fuzz
# the wrapper space against arbitrary well-formed JSON objects (nested dicts/
# lists, string values that themselves contain brace/backtick/quote characters)
# to pin the CONTRACT `_extract_json` documents, not its three-path
# implementation: when a well-formed object is recoverable, the exact object
# comes back; when it is not, the failure is a clean `ValueError` the retry
# loop in `request_emission` can act on — never a silently wrong parse, never
# some other exception type leaking through. Targets `_extract_json` directly
# (not `parse_emission`) since the contract under test is extraction, not
# schema validation — going through `parse_emission` would conflate the two.

_json_key = st.text(
    alphabet=st.characters(whitelist_categories=("Ll", "Lu", "Nd")), min_size=1, max_size=8
)
# Leaf strings deliberately drawn from an alphabet that includes JSON-syntax
# lookalike characters (braces, brackets, quotes, backslash, backtick) — this is
# the "braces inside strings" pathological case: a string value containing a
# literal '{' must not confuse the outermost-brace-span fallback, since real
# recovery always goes through `json.loads`, never manual brace counting.
_json_leaf = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-1000, max_value=1000),
    st.text(alphabet=st.sampled_from("abcXYZ019 {}[]:,\"'\\`\n"), max_size=15),
)
_json_value = st.recursive(
    _json_leaf,
    lambda children: st.one_of(
        st.lists(children, max_size=3),
        st.dictionaries(_json_key, children, max_size=3),
    ),
    max_leaves=15,
)
# Top level is always a JSON *object* — the shape `_extract_json`'s callers need.
_json_object = st.dictionaries(_json_key, _json_value, max_size=4)

# Prose with no brace/backtick characters: safe filler that can't accidentally
# open a fence or shift the outermost-brace-span fallback's start/end.
_plain_prose = st.text(
    alphabet=st.characters(blacklist_categories=("Cc", "Cs"), blacklist_characters="{}`"),
    max_size=30,
)
# Prose that MAY contain stray braces/backticks — the actually-pathological filler.
_chaotic_prose = st.text(
    alphabet=st.characters(blacklist_categories=("Cc", "Cs")), max_size=30
)


@given(obj=_json_object, leading=st.text(alphabet=" \t\n\r", max_size=5),
       trailing=st.text(alphabet=" \t\n\r", max_size=5))
@settings(max_examples=100, deadline=None)
def test_extract_json_bare_whitespace(obj, leading, trailing):
    text = f"{leading}{json.dumps(obj)}{trailing}"
    assert _extract_json(text) == obj


@given(obj=_json_object, prefix=_plain_prose, suffix=_plain_prose)
@settings(max_examples=100, deadline=None)
def test_extract_json_object_in_prose(obj, prefix, suffix):
    # No fence at all — exercises the outermost-`{`...`}`-span fallback directly.
    # Prefix/suffix are brace-free by construction, so the span it finds is
    # exactly the object's own span; the object's *internal* string values may
    # still contain braces/quotes/backslashes (see _json_leaf) without upsetting
    # a real `json.loads` parse of the correctly-bounded slice.
    text = f"{prefix}{json.dumps(obj)}{suffix}"
    assert _extract_json(text) == obj


# Prose that may contain stray braces (the pathological case a fence protects
# against) but never a backtick, so it can't merge with our deliberate fence.
_prose_no_backtick = st.text(
    alphabet=st.characters(blacklist_categories=("Cc", "Cs"), blacklist_characters="`"),
    max_size=30,
)


@given(obj=_json_object, prefix=_prose_no_backtick, suffix=_prose_no_backtick,
       use_json_tag=st.booleans())
@settings(max_examples=100, deadline=None)
def test_extract_json_fenced_object(
    obj, prefix, suffix, use_json_tag
):
    # Prefix/suffix may themselves contain stray braces (chaotic prose) — a
    # single well-formed fence must still win, since a fence match is tried
    # before the fragile outermost-span fallback ever runs.
    tag = "json" if use_json_tag else ""
    fenced = f"```{tag}\n{json.dumps(obj)}\n```"
    text = f"{prefix}\n{fenced}\n{suffix}"
    assert _extract_json(text) == obj


# A fence body guaranteed to fail `json.loads` regardless of what tag or prose
# surrounds it (an unquoted identifier is never valid JSON) — the deterministic
# "decoy" half of the multiple-fences case.
_UNPARSEABLE_FENCE_BODY = "NOT VALID JSON {{{ ]"


@given(obj=_json_object, prefix=_prose_no_backtick, between=_prose_no_backtick,
       suffix=_prose_no_backtick)
@settings(max_examples=100, deadline=None)
def test_extract_json_skips_bad_fence(
    obj, prefix, between, suffix
):
    # Multiple fences: the first is a code block that fails to parse (e.g. a
    # model that echoed a snippet before its actual answer); the real object is
    # the second. Candidates are tried in the order fences appear, so a failed
    # candidate must not stop the search.
    text = (
        f"{prefix}\n```\n{_UNPARSEABLE_FENCE_BODY}\n```\n{between}\n"
        f"```json\n{json.dumps(obj)}\n```\n{suffix}"
    )
    assert _extract_json(text) == obj


@given(obj=_json_object, prefix=_chaotic_prose, suffix=_chaotic_prose)
@settings(max_examples=200, deadline=None)
def test_extract_json_never_wrong_value(obj, prefix, suffix):
    # The safety net: prefix/suffix here are unconstrained (may contain stray
    # braces or backticks that break the fence/span heuristics — genuinely
    # "unrecoverable" wrapping by the brief's own description). We do not assert
    # recovery always succeeds; we assert the one property that actually
    # matters at this seam: `_extract_json` is either exactly right or it fails
    # loudly. It must never silently hand back a decoy/partial/wrong object,
    # and any failure must be the one exception type the retry loop
    # (`request_emission`) is written to catch — never some other exception
    # leaking out uncaught.
    text = f"{prefix}{json.dumps(obj)}{suffix}"
    try:
        result = _extract_json(text)
    except ValueError:
        return
    assert result == obj


# --- request_emission: the retry loop ----------------------------------------


class ScriptedTransport(ChatTransport):
    """Replays canned replies; records every conversation it was handed."""

    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)
        self.calls: list[list[Message]] = []

    async def complete(self, messages, *, temperature=None, max_tokens=None) -> Completion:
        self.calls.append(list(messages))
        return Completion(text=self.replies[len(self.calls) - 1])


async def test_request_emission_first_try():
    transport = ScriptedTransport([json.dumps(VALID_EMISSION)])
    result = await request_emission(transport, MESSAGES, SCHEMA)
    assert result.attempts == 1
    assert result.emission.output["severity"] == "low"
    # format instruction is prepended as a system message and carries the schema
    first = transport.calls[0][0]
    assert first.role is Role.system and "JSON Schema" in first.content


async def test_request_emission_retry_feeds_back():
    invalid = json.dumps({"proposals": [], "output": {"recommendation": "r"}})
    transport = ScriptedTransport([invalid, json.dumps(VALID_EMISSION)])
    result = await request_emission(transport, MESSAGES, SCHEMA)
    assert result.attempts == 2
    assert len(result.completions) == 2  # every attempt kept (sufficient statistics)
    retry_conversation = transport.calls[1]
    assert retry_conversation[-2].role is Role.assistant  # the invalid reply, replayed
    assert "failed validation" in retry_conversation[-1].content
    assert "rationale" in retry_conversation[-1].content  # the actual error text


async def test_request_emission_exhaustion_raises():
    invalid = json.dumps({"proposals": [], "output": {}})
    transport = ScriptedTransport([invalid] * 3)  # 1 ask + max_retries(2) re-asks
    with pytest.raises(EmissionInvalid) as exc:
        await request_emission(transport, MESSAGES, SCHEMA)
    assert exc.value.attempts == 3
    assert len(transport.calls) == 3  # exactly 1 + max_retries asks, never more
    assert exc.value.errors  # last errors surfaced for the ledger


async def test_request_emission_zero_one_ask():
    schema = SCHEMA.model_copy(update={"max_retries": 0})
    transport = ScriptedTransport([json.dumps({"proposals": [], "output": {}})] * 2)
    with pytest.raises(EmissionInvalid) as exc:
        await request_emission(transport, MESSAGES, schema)
    assert exc.value.attempts == 1
    assert len(transport.calls) == 1  # no re-ask at max_retries=0


async def test_request_emission_zero_valid_first():
    schema = SCHEMA.model_copy(update={"max_retries": 0})
    transport = ScriptedTransport([json.dumps(VALID_EMISSION)])
    result = await request_emission(transport, MESSAGES, schema)
    assert result.attempts == 1


async def test_request_emission_last_attempt_ok():
    schema = SCHEMA.model_copy(update={"max_retries": 1})
    invalid = json.dumps({"proposals": [], "output": {}})
    transport = ScriptedTransport([invalid, json.dumps(VALID_EMISSION)])
    result = await request_emission(transport, MESSAGES, schema)
    assert result.attempts == 2
    assert len(result.completions) == 2


async def test_request_emission_retry_history():
    invalid = json.dumps({"proposals": [], "output": {}})
    transport = ScriptedTransport([invalid, invalid, json.dumps(VALID_EMISSION)])
    await request_emission(transport, MESSAGES, SCHEMA)
    third = transport.calls[2]
    # format system + the 2 caller messages + 2 x (assistant reply, user correction)
    assert len(third) == 1 + len(MESSAGES) + 4
    assert [m.role for m in third[-4:]] == [Role.assistant, Role.user, Role.assistant, Role.user]
    # the caller's context is intact at the front, format instruction first
    assert third[0].role is Role.system
    assert third[1:3] == MESSAGES


async def test_request_emission_undeclared_retry():
    # DoD proof: a fake transport answers with an undeclared method on
    # attempt one, a declared one on attempt two. This must fail if the rejection
    # only ever happened downstream at the executor -- request_emission itself has
    # to retry it, inside the emission validation loop.
    wrong = {
        "proposals": [{"method": "delete_everything", "params": {}, "rationale": "r"}],
        "output": VALID_EMISSION["output"],
    }
    transport = ScriptedTransport([json.dumps(wrong), json.dumps(VALID_EMISSION)])
    result = await request_emission(transport, MESSAGES, SCHEMA, capabilities=CAPABILITIES)
    assert result.attempts == 2
    assert result.emission.proposals[0].method == "append_feedback"
    correction = transport.calls[1][-1]
    assert correction.role is Role.user
    assert "delete_everything" in correction.content
    assert "not a declared capability" in correction.content


async def test_request_emission_misquoted_param():
    # At the request_emission seam: attempt one misquotes a
    # `const` param, attempt two quotes it right. Fails if params are only checked
    # downstream at the gate, where a wrong param ends the proposal with no retry.
    wrong = _alert_emission(_alert_proposal(alert_file="/tmp/demo-budget-alert.txt", message="m"))
    right = _alert_emission(_alert_proposal(alert_file=_PINNED_FILE, message="m"))
    transport = ScriptedTransport([json.dumps(wrong), json.dumps(right)])
    result = await request_emission(transport, MESSAGES, SCHEMA, capabilities=[PINNED_ALERT])
    assert result.attempts == 2
    assert result.emission.proposals[0].params["alert_file"] == _PINNED_FILE
    correction = transport.calls[1][-1]
    assert correction.role is Role.user
    assert "proposals[0].params.alert_file: '~/.loom/demo-budget-alert' was expected" in correction.content
    assert "write_budget_alert" in correction.content


async def test_request_emission_uncorrected_raises():
    wrong = _alert_emission(_alert_proposal(alert_file="/tmp/demo-budget-alert.txt", message="m"))
    transport = ScriptedTransport([json.dumps(wrong)] * 3)  # 1 ask + max_retries(2) re-asks
    with pytest.raises(EmissionInvalid) as exc:
        await request_emission(transport, MESSAGES, SCHEMA, capabilities=[PINNED_ALERT])
    assert exc.value.attempts == 3
    assert len(transport.calls) == 3  # the same budget, never more
    assert "params.alert_file" in exc.value.errors[0]


async def test_request_emission_caps_in_format():
    transport = ScriptedTransport([json.dumps(VALID_EMISSION)])
    await request_emission(transport, MESSAGES, SCHEMA, capabilities=CAPABILITIES)
    first = transport.calls[0][0]
    assert first.role is Role.system
    # The schema the model is handed carries one branch per declared capability,
    # its method spelled alone and its params typed by the capability's own schema.
    embedded = json.loads(first.content[first.content.index("{") :])
    branches = embedded["properties"]["proposals"]["items"]["anyOf"]
    assert [b["properties"]["method"]["const"] for b in branches] == [
        "append_feedback",
        "escalate",
    ]
    assert [b["properties"]["params"] for b in branches] == [
        c.params_schema for c in CAPABILITIES
    ]


async def test_request_emission_unsupported_mode():
    transport = ScriptedTransport([])
    with pytest.raises(UnsupportedStructuredOutputMode):
        await request_emission(transport, MESSAGES, SCHEMA, mode=StructuredOutputMode.grammar)


# --- DoD: validated {proposals, output} over BOTH transports -----------------


async def test_emission_over_http_transport():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=chat_response(json.dumps(VALID_EMISSION)))

    result = await request_emission(http_transport(handler), MESSAGES, SCHEMA)
    assert result.emission.proposals[0].method == "append_feedback"
    assert result.emission.output["recommendation"] == "do X"


async def test_emission_over_codex_transport(fake_codex: Path):
    transport = CodexCliTransport(
        binary=str(fake_codex), env=codex_env(FAKE_CODEX_REPLY=json.dumps(VALID_EMISSION))
    )
    result = await request_emission(transport, MESSAGES, SCHEMA)
    assert result.emission.proposals[0].method == "append_feedback"
    assert result.emission.output["severity"] == "low"


async def test_emission_over_claude_transport(fake_claude: Path):
    transport = ClaudeCliTransport(
        model="sonnet",
        binary=str(fake_claude),
        env=claude_env(FAKE_CLAUDE_REPLY=json.dumps(VALID_EMISSION)),
    )
    result = await request_emission(transport, MESSAGES, SCHEMA)
    assert result.emission.proposals[0].method == "append_feedback"
    assert result.emission.output["severity"] == "low"


# --- embeddings --------------------------------------------------------------


class FakeArray:
    """Just enough ndarray surface for the float32 contract: dtype, astype, row access."""

    def __init__(self, dtype_name: str) -> None:
        self.dtype = types.SimpleNamespace(name=dtype_name)

    def astype(self, dtype: str) -> "FakeArray":
        return FakeArray(dtype)

    def __getitem__(self, index: int) -> "FakeArray":
        return FakeArray(self.dtype.name)  # a row keeps the matrix dtype


@pytest.fixture
def fake_sentence_transformers(monkeypatch):
    module = types.ModuleType("sentence_transformers")

    class SentenceTransformer:
        def __init__(self, name, device=None, **kwargs):
            self.name = name

        def encode(self, texts, convert_to_numpy=True):
            assert convert_to_numpy
            return FakeArray("float64")  # deliberately NOT float32

        def get_sentence_embedding_dimension(self):
            return 1024

    module.SentenceTransformer = SentenceTransformer
    monkeypatch.setitem(sys.modules, "sentence_transformers", module)
    return module


def test_embedder_casts_to_float32(fake_sentence_transformers):
    vectors = LocalEmbedder().embed(["hello", "world"])
    assert vectors.dtype.name == "float32"  # backend gave float64; the contract casts


def test_embedder_embed_one_is_float32_too(fake_sentence_transformers):
    assert LocalEmbedder().embed_one("hello").dtype.name == "float32"


def test_embedder_dimension_default_model(fake_sentence_transformers):
    embedder = LocalEmbedder()
    assert embedder.model_name == "mixedbread-ai/mxbai-embed-large-v1"
    assert embedder.dimension == 1024


def test_embedder_missing_extra_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)  # forces ImportError
    with pytest.raises(EmbeddingsUnavailable, match=r"loom\[embeddings\]"):
        LocalEmbedder().embed(["x"])


def test_embeddings_importable_sys_modules(monkeypatch):
    from loom.inference.embeddings import embeddings_importable

    monkeypatch.setitem(sys.modules, "sentence_transformers", None)  # an import is blocked
    assert embeddings_importable() is False

    class Poison:  # present, and any attribute access raises: the probe never reads it
        def __getattr__(self, name):
            raise AssertionError(f"sentence_transformers.{name} touched")

    monkeypatch.setitem(sys.modules, "sentence_transformers", Poison())
    assert embeddings_importable() is True


def test_embeddings_importable_find_spec(monkeypatch):
    """Absent from `sys.modules`, the answer is the import system's, asked
    without importing (a real import would pull torch into a process that
    only loads the bundle)."""
    import importlib.util

    from loom.inference.embeddings import embeddings_importable

    monkeypatch.delitem(sys.modules, "sentence_transformers", raising=False)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    assert embeddings_importable() is False
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    assert embeddings_importable() is True
    assert "sentence_transformers" not in sys.modules  # never imported to find out


def _refusing_network_sentence_transformers(monkeypatch, *, cached: bool):
    """A stub whose Hub path fails the way a refused network does,
    and whose cache path succeeds only when the model is ``cached``."""
    calls: list[dict] = []
    module = types.ModuleType("sentence_transformers")

    class SentenceTransformer:
        def __init__(self, name, device=None, local_files_only=False):
            calls.append({"name": name, "local_files_only": local_files_only})
            if local_files_only and not cached:
                raise OSError(f"{name} is not in the cached files")
            if not local_files_only:
                raise RuntimeError("Cannot send a request, as the client has been closed.")

        def get_sentence_embedding_dimension(self):
            return 1024

    module.SentenceTransformer = SentenceTransformer
    monkeypatch.setitem(sys.modules, "sentence_transformers", module)
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    return calls


def test_embedder_loads_cached_offline(monkeypatch):
    calls = _refusing_network_sentence_transformers(monkeypatch, cached=True)
    assert LocalEmbedder().dimension == 1024  # no HF_HUB_OFFLINE, no Hub touch
    assert calls == [{"name": DEFAULT_EMBEDDING_MODEL, "local_files_only": True}]


def test_embedder_hub_fallback_uncached(monkeypatch):
    calls = _refusing_network_sentence_transformers(monkeypatch, cached=False)
    with pytest.raises(InferenceError, match=r"hf download mixedbread-ai/mxbai-embed-large-v1"):
        LocalEmbedder().dimension
    assert [c["local_files_only"] for c in calls] == [True, False]


@pytest.mark.skipif(
    os.environ.get("LOOM_EMBEDDINGS_TEST") != "1",
    reason="real-model embedding test: needs loom[embeddings] + model download; "
    "opt in with LOOM_EMBEDDINGS_TEST=1",
)
def test_embedder_real_model_float32():
    vectors = LocalEmbedder().embed(["a float32 vector, please"])
    assert vectors.dtype.name == "float32"
    assert vectors.shape == (1, LocalEmbedder().dimension)

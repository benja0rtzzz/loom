"""`secret_ref` resolved at runtime (goal 12, ADR 0008): a model key by `inference.secret_ref`,
a handler's key by `Capability.secret_ref`, both from the one `SecretBackend` the caller passes.
The material is never parsed, and never reaches the audit ledger or an error text."""

from __future__ import annotations

import json

import httpx
import pytest
from pydantic import ValidationError

from loom.api import create_app
from loom.contracts import ActionProposal, ApprovalMode, BehaviorSpec, Bundle, Capability, InferenceConfig, RiskTier
from loom.core.commands import Commands
from loom.inference import ChatTransport, Completion
from loom.inference.transport import build_transport
from loom.inference.types import Message, TransportError
from loom.safety.executor import Executor
from loom.safety.gate import GateDecision
from loom.safety.registry import CapabilityRegistrationError, Registry
from loom.secrets import FileSecretBackend, SecretResolutionError
from loom.storage import SqliteStorageBackend

from .support import make_bundle, signin
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

REF = "vault://keys/api"
KEY = "sk-live-NEVER-IN-A-LEDGER"
SEEN: list[str] = []


def takes_secret(*, secret: str, **params):
    SEEN.append(secret)
    return {"ok": True}


def echoes_secret(*, secret: str, **params):
    raise RuntimeError(f"upstream refused {secret}")


def echoes_escaped(*, secret: str, **params):
    raise KeyError(secret)


def returns_escaped(*, secret: str, **params):
    return {"repr": repr(secret), "json": json.dumps(secret), "raw": secret}


def returns_secret(*, secret: str, **params):
    return {"echo": secret, "note": f"key={secret}!", "rows": [secret, 1]}


def takes_no_secret(**_unused) -> None:
    raise AssertionError("not reached")


def takes_no_secret_strict(msg: str) -> None:
    raise AssertionError("not reached")


def _cap(handler: str = "takes_secret", schema: dict | None = None) -> Capability:
    return Capability(
        method="call", risk=RiskTier.mutating, approval=ApprovalMode.auto, secret_ref=REF,
        params_schema=schema or {"type": "object", "properties": {}, "additionalProperties": False},
        handler=f"tests.test_secret_refs:{handler}",
    )


def _bundle(name: str = "b", cap: Capability | None = None) -> Bundle:
    return make_bundle(name, capabilities=[cap or _cap()], secrets={"namespaces": ["keys"]})


def _store(tmp_path) -> FileSecretBackend:
    store = FileSecretBackend(tmp_path / "secrets")
    store.put(REF, KEY)
    return store


def _run(tmp_path, store, cap=None):
    bundle = _bundle(cap=cap)
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path / "data")
    executor = Executor(Registry(bundle), storage, secrets=store)
    proposal = ActionProposal(method="call", params={}, rationale="r")
    return executor, storage, proposal


async def test_cap_gets_secret_keyword(tmp_path):
    SEEN.clear()
    executor, _, proposal = _run(tmp_path, _store(tmp_path))
    result = await executor.run(proposal, "p", GateDecision(mode=ApprovalMode.auto))
    assert result.outcome == "success" and SEEN == [KEY]


async def test_cap_malformed_material_untouched(tmp_path):
    SEEN.clear()
    odd = ' {"k": [1,\n  é = "x" \t'
    store = FileSecretBackend(tmp_path / "secrets")
    store.put(REF, odd)
    executor, _, proposal = _run(tmp_path, store)
    await executor.run(proposal, "p", GateDecision(mode=ApprovalMode.auto))
    assert SEEN == [odd]


async def test_cap_secret_absent_from_audit(tmp_path):
    executor, storage, proposal = _run(tmp_path, _store(tmp_path), _cap("echoes_secret"))
    result = await executor.run(proposal, "p", GateDecision(mode=ApprovalMode.auto))
    assert result.outcome == "handler_error" and "[secret]" in result.errors[0]
    everything = "".join(r.model_dump_json() for r in storage.query_audit(proposal_id="p"))
    assert KEY not in everything and KEY not in "".join(result.errors)


async def test_cap_result_secret_scrubbed(tmp_path):
    executor, storage, proposal = _run(tmp_path, _store(tmp_path), _cap("returns_secret"))
    result = await executor.run(proposal, "p", GateDecision(mode=ApprovalMode.auto))
    want = {"echo": "[secret]", "note": "key=[secret]!", "rows": ["[secret]", 1]}
    assert result.outcome == "success" and result.result == want
    rows = storage.query_audit(proposal_id="p")
    assert rows[-1].validation_result == {"result": want}
    assert KEY not in "".join(r.model_dump_json() for r in rows)


async def test_cap_secret_deleted_after_start(tmp_path):
    SEEN.clear()
    store = _store(tmp_path)
    executor, storage, proposal = _run(tmp_path, store)
    assert store.remove(REF)
    result = await executor.run(proposal, "p", GateDecision(mode=ApprovalMode.auto))
    assert result.outcome == "handler_error" and SEEN == []
    assert REF in result.errors[0] and KEY not in result.errors[0]
    assert [r.outcome for r in storage.query_audit(proposal_id="p")][-1] == "handler_error"


def test_handler_without_secret_refused():
    with pytest.raises(CapabilityRegistrationError, match="takes no keyword `secret`"):
        Registry(_bundle(cap=_cap("takes_no_secret_strict")))
    Registry(_bundle(cap=_cap("takes_no_secret")))  # **kwargs takes it


def test_secret_param_in_schema_refused():
    schema = {"type": "object", "properties": {"secret": {"type": "string"}}}
    with pytest.raises(CapabilityRegistrationError, match="must not declare a `secret` param"):
        Registry(_bundle(cap=_cap(schema=schema)))


def test_executor_needs_secrets(tmp_path):
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    with pytest.raises(CapabilityRegistrationError, match="without `secrets`"):
        Executor(Registry(bundle), storage)


def _inference(**extra) -> InferenceConfig:
    return InferenceConfig(
        provider="local", model="m", endpoint="http://127.0.0.1:8080/v1", location="local", **extra
    )


def test_two_bundles_share_a_namespace(tmp_path):
    store = _store(tmp_path)
    seen = []
    for name in ("one", "two"):
        bundle = make_bundle(name, secrets={"namespaces": ["keys"]}, inference=_inference(secret_ref=REF))
        seen.append(build_transport(bundle.inference, secrets=store))
    assert [t._key_source() for t in seen] == [KEY, KEY]


def test_refs_load_and_storage_stays_refused():
    _bundle()
    make_bundle("m", secrets={"namespaces": ["keys"]}, inference=_inference(secret_ref=REF))
    with pytest.raises(ValidationError, match="storage.secret_ref has no runtime reader"):
        make_bundle("s", secrets={"namespaces": ["keys"]}, storage={"secret_ref": REF})


# --- the model key -------------------------------------------------------------


def _mocked(transport, seen: list[str]):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization", ""))
        return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}}]})

    transport._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return transport


async def test_model_key_sent_as_bearer(tmp_path):
    seen: list[str] = []
    t = _mocked(build_transport(_inference(secret_ref=REF), secrets=_store(tmp_path)), seen)
    await t.complete([Message(role="user", content="x")])
    assert seen == [f"Bearer {KEY}"]


def test_model_key_missing_at_build(tmp_path):
    with pytest.raises(SecretResolutionError, match=REF):
        build_transport(_inference(secret_ref=REF), secrets=FileSecretBackend(tmp_path))


def test_model_key_needs_a_backend():
    with pytest.raises(ValueError, match="needs a secret backend"):
        build_transport(_inference(secret_ref=REF))


async def test_model_key_deleted_after_start(tmp_path):
    seen: list[str] = []
    store = _store(tmp_path)
    t = _mocked(build_transport(_inference(secret_ref=REF), secrets=store), seen)
    store.remove(REF)
    with pytest.raises(TransportError, match=REF) as caught:
        await t.complete([Message(role="user", content="x")])
    assert seen == [] and KEY not in str(caught.value)


async def test_model_key_env_fallback_kept(monkeypatch):
    monkeypatch.setenv("LOCAL_API_KEY", "from-env")
    seen: list[str] = []
    t = _mocked(build_transport(_inference()), seen)
    await t.complete([Message(role="user", content="x")])
    assert seen == ["Bearer from-env"]


_ANSWER = {"type": "message", "stop_reason": "end_turn", "content": [{"type": "text", "text": "hi"}]}


def _anthropic(**extra) -> InferenceConfig:
    return InferenceConfig(provider="anthropic", model="claude-x", location="remote", **extra)


def _answering(transport, seen: list[str]):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("x-api-key", ""))
        return httpx.Response(200, json=_ANSWER)

    transport._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return transport


async def test_anthropic_key_from_secret_ref(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    seen: list[str] = []
    t = _answering(build_transport(_anthropic(secret_ref=REF), secrets=_store(tmp_path)), seen)
    await t.complete([Message(role="user", content="x")])
    assert seen == [KEY]


async def test_anthropic_env_key_in_header(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "from-env")
    seen: list[str] = []
    t = _answering(build_transport(_anthropic()), seen)
    await t.complete([Message(role="user", content="x")])
    assert seen == ["from-env"]


@pytest.mark.parametrize(
    "provider, location", [("claude-cli", "remote"), ("codex-cli", "remote"), ("mlx", "local"), ("host", "local")]
)
def test_keyless_provider_refused_at_load(provider, location):
    with pytest.raises(ValidationError, match="is not read by provider"):
        InferenceConfig(provider=provider, model="m", location=location, secret_ref=REF)


# --- through the API -------------------------------------------------------------


def test_app_without_secrets_refused(tmp_path):
    bundle = _bundle()
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path, shared_across_threads=True)
    check, _ = signin(bundle)
    with pytest.raises(CapabilityRegistrationError, match="without `secrets`"):
        create_app(bundle, storage, signin=check)


class _Queue(ChatTransport):
    def __init__(self, *replies: str) -> None:
        self.replies = list(replies)

    async def complete(self, messages, *, temperature=None, max_tokens=None, session=None) -> Completion:
        return Completion(text=self.replies.pop(0))


async def test_chat_turn_handler_gets_key(tmp_path):
    SEEN.clear()
    store = _store(tmp_path)
    bundle = make_bundle(
        "chat-keys", goal=None, kind="chat", channels=[{"name": "web", "identity": "web-widget"}],
        behavior=BehaviorSpec(directive="a terse test agent"), secrets={"namespaces": ["keys"]},
        capabilities=[_cap()],
    )
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path / "data", shared_across_threads=True)
    registry = Registry(bundle)
    executor = Executor(registry, storage, audit=bundle.audit, secrets=store)
    ask = {"proposals": [{"method": "call", "params": {}, "rationale": "asked"}], "output": {"reply": "ok"}}
    done = {"proposals": [], "output": {"reply": "done"}}
    transport = _Queue(json.dumps(ask), json.dumps(done))
    commands = Commands(bundle, storage, registry, executor, transport=transport)
    check, headers = signin(bundle)
    app = create_app(bundle, storage, signin=check, commands=commands, secrets=store)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1", headers=headers
    ) as client:
        conv = (await client.post("/conversations", json={"channel": "web", "customer": "c1"})).json()["id"]
        resp = await client.post(
            f"/conversations/{conv}/turns", json={"text": "go", "channel": "web", "customer": "c1"}
        )
    assert resp.status_code == 200 and SEEN == [KEY], resp.text
    assert KEY not in resp.text


TRICKY = 'k"ey\\tail\'x'


def _tricky(tmp_path, handler):
    store = FileSecretBackend(tmp_path / "secrets")
    store.put(REF, TRICKY)
    return _run(tmp_path, store, _cap(handler)), TRICKY


async def test_escaped_secret_scrubbed_in_error(tmp_path):
    (executor, storage, proposal), _ = _tricky(tmp_path, "echoes_escaped")
    result = await executor.run(proposal, "p", GateDecision(mode=ApprovalMode.auto))
    assert result.outcome == "handler_error" and "[secret]" in result.errors[0]
    assert "tail" not in result.errors[0]
    assert "tail" not in "".join(r.model_dump_json() for r in storage.query_audit(proposal_id="p"))


async def test_escaped_secret_scrubbed_in_result(tmp_path):
    (executor, storage, proposal), _ = _tricky(tmp_path, "returns_escaped")
    result = await executor.run(proposal, "p", GateDecision(mode=ApprovalMode.auto))
    assert result.result == {"repr": "'[secret]'", "json": '"[secret]"', "raw": "[secret]"}
    assert "tail" not in "".join(r.model_dump_json() for r in storage.query_audit(proposal_id="p"))

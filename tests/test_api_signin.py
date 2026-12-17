"""Bearer tokens on the Agent API (`loom.api.tokens`): a request without a valid token is refused, the
caller a token names is the actor a capability condition reads (ADR 0003 §3), and a revoke takes effect
at once. Liveness and the viewer's static files stay open; a WebSocket is refused with 1008 before it
accepts. The per-route call sites of the suite send their token through `tests/support.py`."""

from __future__ import annotations

import asyncio
import json
import queue
import re
import threading
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.routing import Mount, WebSocketRoute
from starlette.websockets import WebSocketDisconnect

from loom.api import create_app
from loom.api.lifecycle import ReleaseRequest
from loom.api.stream import build_router as build_stream_router
from loom.api.tokens import TokenCheck, issue, main as tokens_main, namespace_for, revoke
from loom.contracts import Capability
from loom.contracts.action import PrincipalKind
from loom.core.commands import Commands
from loom.inference import ChatTransport, Completion
from loom.safety.executor import Executor
from loom.safety.registry import Registry
from loom.secrets import DEFAULT_SECRETS_DIR, FileSecretBackend
from loom.storage import SqliteStorageBackend

from .support import SIGNIN_CALLER, MemorySecrets, SignedInClient, make_bundle, park, storage, transfer_cap, wire

CLIENTS_VIEWER = Path(__file__).resolve().parents[1] / "clients" / "viewer"
CONDITION = "actor.id == 'tester' && actor.kind == 'service' && actor.authenticated"


@pytest.fixture
def bundle():
    return make_bundle("signin-agent", capabilities=[transfer_cap(condition=CONDITION)])


def _app(bundle, storage, check, *, commands: bool = True, **kwargs) -> FastAPI:
    registry = Registry(bundle)
    executor = Executor(registry, storage)
    built = Commands(bundle, storage, registry, executor) if commands else None
    return create_app(bundle, storage, signin=check, commands=built, **kwargs)


def _issued(bundle) -> tuple[MemorySecrets, str, str]:
    """(store, namespace, the token `SIGNIN_CALLER` was issued)."""
    backend = MemorySecrets()
    namespace = namespace_for(bundle.name)
    return backend, namespace, issue(backend, namespace, SIGNIN_CALLER)


# --- a request without a valid token is refused ----------------------------------------------------

ROUTES = [
    ("GET", "/info"),  # a read
    ("GET", "/status"),  # a read
    ("POST", "/conversations"),  # a command
    ("POST", "/proposals/p-1/approve"),  # a lifecycle route
]
CASES = [
    "none", "scheme", "empty", "extra", "no-dot", "unknown", "wrong", "revoked",
]


def _header(case: str, token: str) -> dict[str, str]:
    secret = token.partition(".")[2]
    headers = {
        "none": {},
        "scheme": {"Authorization": f"Basic {secret}"},
        "empty": {"Authorization": "Bearer "},
        "extra": {"Authorization": f"Bearer {token} extra"},
        "no-dot": {"Authorization": f"Bearer {secret}"},
        "unknown": {"Authorization": f"Bearer ghost.{secret}"},
        "wrong": {"Authorization": f"Bearer {SIGNIN_CALLER}.not-the-secret"},
        "revoked": {"Authorization": f"Bearer {token}"},
    }
    return headers[case]


@pytest.mark.parametrize("method,path", ROUTES)
@pytest.mark.parametrize("case", CASES)
def test_invalid_token_is_401(bundle, storage, method, path, case):
    backend, namespace, token = _issued(bundle)
    if case == "revoked":
        assert revoke(backend, namespace, SIGNIN_CALLER)
    client = TestClient(_app(bundle, storage, TokenCheck(backend, namespace)), base_url="http://127.0.0.1")

    resp = client.request(method, path, headers=_header(case, token))

    assert resp.status_code == 401
    assert resp.headers["www-authenticate"] == "Bearer"
    assert token.partition(".")[2] not in resp.text  # the refusal never echoes the secret


def test_health_answers_without_a_token(bundle, storage):
    backend, namespace, _ = _issued(bundle)
    client = TestClient(_app(bundle, storage, TokenCheck(backend, namespace)), base_url="http://127.0.0.1")
    assert client.get("/health").json() == {"status": "ok"}


def test_viewer_files_answer_without_a_token(bundle, storage):
    backend, namespace, _ = _issued(bundle)
    app = _app(bundle, storage, TokenCheck(backend, namespace), viewer_dir=CLIENTS_VIEWER)
    assert TestClient(app, base_url="http://127.0.0.1").get("/viewer/").status_code == 200


def test_valid_token_reads_the_status(bundle, storage):
    backend, namespace, token = _issued(bundle)
    client = TestClient(_app(bundle, storage, TokenCheck(backend, namespace)), base_url="http://127.0.0.1")
    assert client.get("/status", headers={"Authorization": f"Bearer {token}"}).status_code == 200


# --- the WebSocket: 1008 before accept, streams with a token ---------------------------------------


def _stream_app(bundle, storage, check) -> FastAPI:
    app = FastAPI()
    app.include_router(build_stream_router(storage, check, poll_interval=0.02))
    return app


def test_stream_without_a_token_closes_1008(bundle, storage):
    backend, namespace, _ = _issued(bundle)
    app = _stream_app(bundle, storage, TokenCheck(backend, namespace))
    with pytest.raises(WebSocketDisconnect) as refused:
        with TestClient(app).websocket_connect("/stream"):
            pass
    assert refused.value.code == 1008


def test_stream_wrong_token_is_1008(bundle, storage):
    backend, namespace, _ = _issued(bundle)
    app = _stream_app(bundle, storage, TokenCheck(backend, namespace))
    with pytest.raises(WebSocketDisconnect) as refused:
        with TestClient(app).websocket_connect("/stream", subprotocols=["loom.bearer", f"{SIGNIN_CALLER}.nope"]):
            pass
    assert refused.value.code == 1008


def test_stream_with_a_token_streams(bundle, storage):
    backend, namespace, token = _issued(bundle)
    app = _stream_app(bundle, storage, TokenCheck(backend, namespace))
    with SignedInClient(app, headers={"Authorization": f"Bearer {token}"}).websocket_connect("/stream") as ws:
        assert ws.accepted_subprotocol == "loom.bearer"


# --- the caller is the actor a capability condition reads ------------------------------------------


def test_condition_holds_for_its_caller_only(bundle, storage):
    backend, namespace = MemorySecrets(), namespace_for(bundle.name)
    tester = issue(backend, namespace, SIGNIN_CALLER)
    other = issue(backend, namespace, "other", kind=PrincipalKind.human, roles=["ops"])
    asyncio.run(park(Executor(Registry(bundle), storage), "p-held"))
    asyncio.run(park(Executor(Registry(bundle), storage), "p-mine"))
    client = TestClient(_app(bundle, storage, TokenCheck(backend, namespace)), base_url="http://127.0.0.1")

    refused = client.post("/proposals/p-held/approve", headers={"Authorization": f"Bearer {other}"})
    assert refused.status_code == 200 and refused.json()["outcome"] == "rejected"  # the condition does not hold

    granted = client.post("/proposals/p-mine/approve", headers={"Authorization": f"Bearer {tester}"})
    assert granted.status_code == 200 and granted.json()["outcome"] == "success"
    trail = json.dumps([row.model_dump(mode="json") for row in storage.query_audit(proposal_id="p-mine")])
    assert SIGNIN_CALLER in trail and "released_by" in trail  # the approve records its caller


def test_approve_body_naming_an_actor_is_422(bundle, storage):
    backend, namespace, token = _issued(bundle)
    asyncio.run(park(Executor(Registry(bundle), storage), "p-1"))
    client = TestClient(_app(bundle, storage, TokenCheck(backend, namespace)), base_url="http://127.0.0.1")

    resp = client.post(
        "/proposals/p-1/approve",
        headers={"Authorization": f"Bearer {token}"},
        json={"actor": {"id": "root", "kind": "human", "authenticated": True}},
    )
    assert resp.status_code == 422
    assert ReleaseRequest.model_fields == {}
    with pytest.raises(ValidationError):
        ReleaseRequest.model_validate({"actor": {"id": "root"}})


# --- the token store and its command ---------------------------------------------------------------


def test_stored_record_holds_no_token_text(bundle):
    backend, namespace, token = _issued(bundle)
    stored = backend.resolve(f"vault://{namespace}/{SIGNIN_CALLER}")
    assert token.partition(".")[2] not in stored
    assert json.loads(stored)["kind"] == "service"


def test_non_json_record_is_refused(bundle):
    backend, namespace, token = _issued(bundle)
    backend.put(f"vault://{namespace}/{SIGNIN_CALLER}", "not json at all")
    assert TokenCheck(backend, namespace).authenticate(token) is None


def test_namespace_keeps_dotted_names_apart():
    assert namespace_for("a.b") != namespace_for("a_b")
    assert re.fullmatch(r"[A-Za-z0-9_-]+", namespace_for("a.b"))


def test_issue_then_revoke_through_main(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)  # the store is cwd-relative, as `python -m loom.api` reads it
    bundle = make_bundle("cli-agent")
    monkeypatch.setattr("loom.api.tokens.load_bundle", lambda path: bundle)
    assert tokens_main(["issue", "bundle.yaml", SIGNIN_CALLER]) == 0
    token = capsys.readouterr().out
    assert token.endswith("\n") and token.count("\n") == 1 and token.strip().startswith(f"{SIGNIN_CALLER}.")
    token = token.strip()
    stored = (tmp_path / DEFAULT_SECRETS_DIR / namespace_for(bundle.name) / SIGNIN_CALLER).read_text()
    assert token.partition(".")[2] not in stored

    store = SqliteStorageBackend(bundle, base_dir=tmp_path, shared_across_threads=True)
    try:
        app = create_app(bundle, store, signin=TokenCheck(FileSecretBackend(), namespace_for(bundle.name)))
        client = TestClient(app, base_url="http://127.0.0.1")
        assert client.get("/status", headers={"Authorization": f"Bearer {token}"}).status_code == 200

        assert tokens_main(["issue", "bundle.yaml", SIGNIN_CALLER]) == 1  # a caller that exists is refused
        assert tokens_main(["revoke", "bundle.yaml", SIGNIN_CALLER]) == 0
        assert "revoked" in capsys.readouterr().out
        assert client.get("/status", headers={"Authorization": f"Bearer {token}"}).status_code == 401
        assert tokens_main(["revoke", "bundle.yaml", SIGNIN_CALLER]) == 1  # nothing left to revoke
    finally:
        store.close()


def test_cli_refuses_a_run_caller_id(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    bundle = make_bundle("cli-run-agent")
    monkeypatch.setattr("loom.api.tokens.load_bundle", lambda path: bundle)
    assert tokens_main(["issue", "bundle.yaml", "run-00000000"]) == 1
    assert "reserved for a run's own token" in capsys.readouterr().err
    assert not (tmp_path / DEFAULT_SECRETS_DIR).exists()  # nothing was stored
    # the delegation mints a run's token through `issue` itself, which keeps working
    backend = FileSecretBackend(base_dir=tmp_path)
    assert issue(backend, namespace_for(bundle.name), "run-00000000").startswith("run-00000000.")


# --- every route refuses an unsigned caller ---------------------------------------------------------

OPEN_ROUTES = {"/health"}  # liveness; the viewer's files are a mount, skipped below


def _walked(routes):
    """Each route the app serves, through an included router kept whole as one route, if FastAPI does so."""
    for route in routes:
        inner = getattr(route, "original_router", None)
        if inner is not None:
            yield from _walked(inner.routes)
        else:
            yield route


def test_every_route_but_health_needs_token(bundle, storage):
    backend, namespace, _ = _issued(bundle)
    app = _app(bundle, storage, TokenCheck(backend, namespace), viewer_dir=CLIENTS_VIEWER)
    client = TestClient(app, base_url="http://127.0.0.1")
    seen = set()
    for route in _walked(app.routes):
        if isinstance(route, Mount) or route.path in OPEN_ROUTES:
            continue
        concrete = re.sub(r"\{[^}]+\}", "x", route.path)
        if isinstance(route, WebSocketRoute):
            with pytest.raises(WebSocketDisconnect) as refused:
                with client.websocket_connect(f"ws://127.0.0.1{concrete}"):
                    pass
            assert refused.value.code == 1008, route.path
            seen.add(("WS", route.path))
        elif isinstance(route, APIRoute):
            for method in sorted(route.methods):
                resp = client.request(method, concrete)
                assert resp.status_code == 401, (method, route.path, resp.status_code)
                seen.add((method, route.path))
        else:
            pytest.fail(f"a route of a kind this test does not read: {route!r}")
    assert {("POST", "/proposals/{proposal_id}/approve"), ("WS", "/stream"), ("GET", "/observations")} <= seen


def test_docs_and_schema_urls_are_not_served(bundle, storage):
    backend, namespace, _ = _issued(bundle)
    client = TestClient(_app(bundle, storage, TokenCheck(backend, namespace)), base_url="http://127.0.0.1")
    for path in ("/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404, path


# --- a revoke closes an open stream -----------------------------------------------------------------


def _pump(ws, frames: queue.Queue) -> None:
    """Reads the socket on its own thread into `frames`, a close as a frame of kind ``close``."""
    try:
        while True:
            frames.put(ws.receive_json())
    except WebSocketDisconnect as exc:
        frames.put({"kind": "close", "code": exc.code})
    except Exception:  # the test left the socket: nothing more to read
        return


def test_revoked_token_closes_open_stream(bundle, storage):
    backend, namespace, token = _issued(bundle)
    app = _stream_app(bundle, storage, TokenCheck(backend, namespace))
    frames: queue.Queue = queue.Queue()
    with TestClient(app).websocket_connect("/stream", subprotocols=["loom.bearer", token]) as ws:
        threading.Thread(target=_pump, args=(ws, frames), daemon=True).start()
        asyncio.run(park(Executor(Registry(bundle), storage), "p-live"))
        assert frames.get(timeout=5)["kind"] != "close"  # the stream streams while the token holds
        assert revoke(backend, namespace, SIGNIN_CALLER)
        asyncio.run(park(Executor(Registry(bundle), storage), "p-revoked"))
        while True:  # events queued before the revoke may still arrive; the close must
            frame = frames.get(timeout=5)  # a stream that never closes fails here, not by hanging
            if frame["kind"] == "close":
                break
    assert frame["code"] == 1008


# --- the caller is the actor of a turn over HTTP ----------------------------------------------------

TURN_CONDITION = "actor.id == 'tester'"


class _Replies(ChatTransport):
    def __init__(self, *texts) -> None:
        self.texts = list(texts)

    async def complete(self, messages, *, temperature=None, max_tokens=None, session=None) -> Completion:
        return Completion(text=self.texts.pop(0))


def _emission(reply: str, proposals: list | None = None) -> str:
    return json.dumps({"proposals": proposals or [], "output": {"reply": reply}})


def test_turn_condition_holds_for_caller(tmp_path):
    cap = Capability(
        method="transfer", risk="mutating", approval="auto",
        params_schema={"type": "object", "properties": {"amount": {"type": "number"}}, "required": ["amount"]},
        handler="tests.support:echo_handler", condition=TURN_CONDITION,
    )
    bundle = make_bundle("signin-turn", capabilities=[cap])
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    backend, namespace = MemorySecrets(), namespace_for(bundle.name)
    tester = issue(backend, namespace, SIGNIN_CALLER)
    other = issue(backend, namespace, "other", kind=PrincipalKind.human)
    proposal = [{"method": "transfer", "params": {"amount": 5}, "rationale": "asked"}]
    transport = _Replies(_emission("paid", proposal), _emission("done"), _emission("paid", proposal), _emission("refused"))
    commands = Commands(bundle, storage, registry, executor, transport=transport)
    app = create_app(bundle, storage, signin=TokenCheck(backend, namespace), commands=commands)
    client = TestClient(app, base_url="http://127.0.0.1")
    mine = {"Authorization": f"Bearer {tester}"}
    theirs = {"Authorization": f"Bearer {other}"}

    mine_conv = client.post("/conversations", headers=mine).json()["id"]
    theirs_conv = client.post("/conversations", headers=theirs).json()["id"]
    granted = client.post(f"/conversations/{mine_conv}/turns", json={"text": "pay"}, headers=mine).json()
    refused = client.post(f"/conversations/{theirs_conv}/turns", json={"text": "pay"}, headers=theirs).json()

    assert granted["actions"][0]["outcome"] == "success"
    assert refused["actions"][0]["outcome"] == "rejected"
    assert "evaluated false" in " ".join(refused["actions"][0]["errors"])
    opened = dict(storage._conn.execute("SELECT id, opened_by FROM conversations").fetchall())
    assert opened == {mine_conv: SIGNIN_CALLER, theirs_conv: "other"}


def test_reject_body_naming_an_actor_is_422(bundle, storage):
    backend, namespace, token = _issued(bundle)
    client = TestClient(_app(bundle, storage, TokenCheck(backend, namespace)), base_url="http://127.0.0.1")

    resp = client.post(
        "/proposals/p-1/reject",
        headers={"Authorization": f"Bearer {token}"},
        json={"actor": {"id": "root", "kind": "human", "authenticated": True}},
    )
    assert resp.status_code == 422

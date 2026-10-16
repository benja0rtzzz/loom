"""``GmailAdapter`` tests. Every request is served by ``httpx.MockTransport``
with Gmail-shaped JSON -- no real mailbox is ever contacted (the
real-mailbox acceptance step is the maintainer's).

Async tests run via ``asyncio.run`` directly (stdlib) rather than a
pytest-asyncio marker -- the scope's "no new dependency" rule reads as
covering dev/test deps too, and a plain-function wrapper needs none.
"""

from __future__ import annotations

import asyncio
import base64
import json

import httpx
import pytest
from loom.contracts import (
    AdapterConfig,
    IdentitySpec,
    IdentityStrategy,
    NormalizeMode,
    NormalizeSpec,
    Transport,
    TriggerMode,
    TriggerSpec,
)

from loom_adapter_gmail import GmailKeyRefused, RefusalKind
from loom_adapter_gmail.adapter import GmailAdapter, _extract_text, _html_to_text


def _run(coro):
    return asyncio.run(coro)


def _config(**overrides) -> AdapterConfig:
    fields = dict(
        name="gmail",
        transport=Transport.host,
        trigger=TriggerSpec(mode=TriggerMode.poll, interval="5m"),
        normalize=NormalizeSpec(
            mode=NormalizeMode.passthrough,
            type="email",
            timestamp_from="$.internal_date",
            identity=IdentitySpec(strategy=IdentityStrategy.natural_key, key=["$.id"]),
        ),
    )
    fields.update(overrides)
    return AdapterConfig(**fields)


class _TokenCounter:
    """Async token callable that counts calls and remembers nothing else --
    stands in for the host's refresh-and-hand-back-a-token contract."""

    def __init__(self, value: str = "test-access-token") -> None:
        self.value = value
        self.calls = 0

    async def __call__(self) -> str:
        self.calls += 1
        return self.value


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def _message(message_id: str, internal_date_ms: int, *, subject: str, text: str) -> dict:
    return {
        "id": message_id,
        "threadId": f"thread-{message_id}",
        "labelIds": ["INBOX"],
        "snippet": text[:20],
        "internalDate": str(internal_date_ms),
        "payload": {
            "headers": [
                {"name": "Subject", "value": subject},
                {"name": "From", "value": "sender@example.com"},
                {"name": "To", "value": "me@example.com"},
            ],
            "mimeType": "text/plain",
            "body": {"data": _b64(text)},
        },
    }


def _html_message(message_id: str, internal_date_ms: int, *, html: str) -> dict:
    return {
        "id": message_id,
        "threadId": f"thread-{message_id}",
        "labelIds": ["INBOX"],
        "snippet": "",
        "internalDate": str(internal_date_ms),
        "payload": {
            "headers": [{"name": "Subject", "value": "html mail"}],
            "mimeType": "multipart/alternative",
            "body": {},
            "parts": [{"mimeType": "text/html", "body": {"data": _b64(html)}}],
        },
    }


class _Mailbox:
    """Records every request it serves; branches on path + params. A fixed
    reply regardless of `q` -- deliberately, so a test can tell the
    difference between "the server filtered" and "the adapter filtered"."""

    def __init__(self, messages: dict[str, dict], *, pages: list[list[str]] | None = None) -> None:
        self.messages = messages
        self.pages = pages if pages is not None else [list(messages)]
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        # `request.url.path` is the full path (base_url included), not a
        # path relative to the client's base_url -- compare suffixes.
        self.requests.append(request)
        path = request.url.path
        if path.endswith("/messages"):
            page_token = request.url.params.get("pageToken")
            index = 0 if not page_token else int(page_token)
            ids = self.pages[index]
            body: dict = {"messages": [{"id": i} for i in ids]}
            if index + 1 < len(self.pages):
                body["nextPageToken"] = str(index + 1)
            return httpx.Response(200, json=body)
        if path.endswith("/profile"):
            return httpx.Response(200, json={"emailAddress": "me@example.com"})
        message_id = path.rsplit("/", 1)[-1]
        if message_id in self.messages:
            return httpx.Response(200, json=self.messages[message_id])
        return httpx.Response(404, json={"error": "not found"})


def _client_for(mailbox: _Mailbox) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url="https://gmail.googleapis.com/gmail/v1/users/me",
        transport=httpx.MockTransport(mailbox.handler),
    )


def _list_requests(mailbox: _Mailbox) -> list[httpx.Request]:
    return [r for r in mailbox.requests if r.url.path.endswith("/messages")]


def _detail_requests(mailbox: _Mailbox) -> list[httpx.Request]:
    return [
        r
        for r in mailbox.requests
        if not r.url.path.endswith("/messages") and not r.url.path.endswith("/profile")
    ]


# --- construction -------------------------------------------------------------


def test_constructor_requires_host_transport(tmp_path):
    config = _config(transport=Transport.native, options={"path": "inbox"})
    with pytest.raises(ValueError, match="transport 'host'"):
        GmailAdapter(config, token=_TokenCounter(), state_path=tmp_path / "s.json")


def test_discover_returns_declared_catalog(tmp_path):
    config = _config(catalog={"email": {"subject": "string"}})
    adapter = GmailAdapter(config, token=_TokenCounter(), state_path=tmp_path / "s.json")
    assert _run(adapter.discover()) == {"email": {"subject": "string"}}


# --- healthcheck ---------------------------------------------------------------


def test_healthcheck_true_on_200(tmp_path):
    mailbox = _Mailbox({})
    adapter = GmailAdapter(
        _config(), token=_TokenCounter(), state_path=tmp_path / "state.json", client=_client_for(mailbox)
    )
    assert _run(adapter.healthcheck()) is True


def test_healthcheck_false_transport_error(tmp_path):
    def _boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no network")

    client = httpx.AsyncClient(
        base_url="https://gmail.googleapis.com/gmail/v1/users/me",
        transport=httpx.MockTransport(_boom),
    )
    adapter = GmailAdapter(_config(), token=_TokenCounter(), state_path=tmp_path / "state.json", client=client)
    assert _run(adapter.healthcheck()) is False


# --- fetch: the main path -------------------------------------------------------


def test_fetch_one_envelope_per_message_id(tmp_path):
    mailbox = _Mailbox(
        {
            "m1": _message("m1", 1_000, subject="first", text="hello"),
            "m2": _message("m2", 2_000, subject="second", text="world"),
        }
    )
    adapter = GmailAdapter(
        _config(),
        token=_TokenCounter(),
        query="is:unread",
        state_path=tmp_path / "a.json",
        client=_client_for(mailbox),
    )
    envelopes = _run(_collect(adapter))
    assert {e.fields["id"] for e in envelopes} == {"m1", "m2"}
    assert {e.fields["subject"] for e in envelopes} == {"first", "second"}
    # natural_key identity on the message id: same id -> same Envelope.id,
    # deterministically, across adapter instances (ADR 0001 §4).
    other = GmailAdapter(
        _config(),
        token=_TokenCounter(),
        query="is:unread",
        state_path=tmp_path / "b.json",
        client=_client_for(_Mailbox(mailbox.messages)),
    )
    other_envelopes = _run(_collect(other))
    by_id = {e.fields["id"]: e.id for e in envelopes}
    for e in other_envelopes:
        assert e.id == by_id[e.fields["id"]]


def test_fetch_reduces_html_only_body(tmp_path):
    mailbox = _Mailbox({"m1": _html_message("m1", 1_000, html="<p>Hello <b>world</b></p>")})
    adapter = GmailAdapter(
        _config(), token=_TokenCounter(), state_path=tmp_path / "state.json", client=_client_for(mailbox)
    )
    [envelope] = _run(_collect(adapter))
    assert envelope.fields["text"] == "Hello world"


def test_token_fresh_per_request_never_kept(tmp_path):
    mailbox = _Mailbox({"m1": _message("m1", 1_000, subject="s", text="t")})
    token = _TokenCounter()
    adapter = GmailAdapter(_config(), token=token, state_path=tmp_path / "state.json", client=_client_for(mailbox))
    _run(_collect(adapter))
    # One call per HTTP request this fetch made (one list + one detail get).
    assert token.calls == 2
    assert not any("token" in name.lower() and name != "_token" for name in vars(adapter))
    auth_headers = {r.headers.get("authorization") for r in mailbox.requests}
    assert auth_headers == {f"Bearer {token.value}"}


# --- "nothing outside the query" ------------------------------------------------


def test_fetch_sends_q_gets_only_listed_ids(tmp_path):
    mailbox = _Mailbox(
        {
            "m1": _message("m1", 1_000, subject="a", text="a"),
            "m2": _message("m2", 2_000, subject="b", text="b"),
            "m3": _message("m3", 3_000, subject="c", text="c"),
        },
        pages=[["m1", "m2"], ["m3"]],
    )
    adapter = GmailAdapter(
        _config(),
        token=_TokenCounter(),
        query="is:unread",
        state_path=tmp_path / "state.json",
        client=_client_for(mailbox),
    )
    _run(_collect(adapter))

    list_requests = _list_requests(mailbox)
    assert len(list_requests) == 2  # one per page
    assert all(r.url.params.get("q") == "is:unread" for r in list_requests)

    detail_ids = {r.url.path.rsplit("/", 1)[-1] for r in _detail_requests(mailbox)}
    assert detail_ids == {"m1", "m2", "m3"}  # exactly the ids the list returned


def test_fetch_sends_q_with_no_query_set(tmp_path):
    mailbox = _Mailbox({"m1": _message("m1", 1_000, subject="a", text="a")})
    adapter = GmailAdapter(
        _config(), token=_TokenCounter(), state_path=tmp_path / "state.json", client=_client_for(mailbox)
    )
    _run(_collect(adapter))
    [list_request] = _list_requests(mailbox)
    assert "q" in list_request.url.params


# --- "restart adds nothing" -----------------------------------------------------


def test_restart_adds_nothing(tmp_path):
    state_path = tmp_path / "gmail.json"
    messages = {
        "m1": _message("m1", 1_000, subject="a", text="a"),
        "m2": _message("m2", 2_000, subject="b", text="b"),
        "m3": _message("m3", 3_000, subject="c", text="c"),
    }

    first_mailbox = _Mailbox(dict(messages))
    first = GmailAdapter(
        _config(),
        token=_TokenCounter(),
        query="is:unread",
        state_path=state_path,
        client=_client_for(first_mailbox),
    )
    first_envelopes = _run(_collect(first))
    assert len(first_envelopes) == 3
    assert json.loads(state_path.read_text())["internal_date_ms"] == 3_000

    # A fresh instance -- a restart -- pointed at the same state path and the
    # same (unchanged) mailbox. Even though the fake server ignores `q` and
    # hands back every message again, the persisted cursor must suppress all
    # three on the client side.
    second_mailbox = _Mailbox(dict(messages))
    second = GmailAdapter(
        _config(),
        token=_TokenCounter(),
        query="is:unread",
        state_path=state_path,
        client=_client_for(second_mailbox),
    )
    second_envelopes = _run(_collect(second))
    assert second_envelopes == []

    # A genuinely new message (newer internal_date) still comes through.
    second_mailbox.messages["m4"] = _message("m4", 4_000, subject="d", text="d")
    second_mailbox.pages = [["m1", "m2", "m3", "m4"]]
    third_envelopes = _run(_collect(second))
    assert {e.fields["id"] for e in third_envelopes} == {"m4"}


async def _collect(adapter: GmailAdapter) -> list:
    return [envelope async for envelope in adapter.fetch()]


# --- pure helpers ----------------------------------------------------------------


def test_extract_text_prefers_plain():
    payload = {
        "mimeType": "multipart/alternative",
        "parts": [
            {"mimeType": "text/plain", "body": {"data": _b64("plain text")}},
            {"mimeType": "text/html", "body": {"data": _b64("<p>html text</p>")}},
        ],
    }
    assert _extract_text(payload) == "plain text"


def test_extract_text_falls_back_to_html():
    payload = {
        "mimeType": "multipart/alternative",
        "parts": [{"mimeType": "text/html", "body": {"data": _b64("<p>only <i>html</i></p>")}}],
    }
    assert _extract_text(payload) == "only html"


def test_extract_text_empty_without_body():
    assert _extract_text({"mimeType": "multipart/mixed", "parts": []}) == ""


def test_html_to_text_strips_tags():
    assert _html_to_text("<div>a <span>b</span> c</div>") == "a b c"


# --- a refused key, other failures, the host's own token callable ---------
#
# Three cases a host tells apart: Google refused the key (GmailKeyRefused, with
# its kind), anything else that goes wrong over HTTP (today's behavior), and
# the host's own token callable failing (never rewritten by the adapter).
#
# A key is refused on a 401, or a 403 that Google says is about scope. The
# shapes below are the ones errors.py cites; a 403 for quota, policy or an API
# that is not enabled is NOT a refused key -- reconnecting cannot fix it.


def _endpoint_of(request: httpx.Request) -> str:
    path = request.url.path
    if path.endswith("/profile"):
        return "profile"
    return "list" if path.endswith("/messages") else "detail"


def _answering(mailbox: _Mailbox, *, endpoint: str, answer) -> httpx.AsyncClient:
    """A client where ``endpoint`` gives ``answer()`` and every other endpoint
    answers from ``mailbox`` -- so a refusal on one endpoint can't be mistaken
    for a refusal on all of them."""

    def handler(request: httpx.Request) -> httpx.Response:
        if _endpoint_of(request) == endpoint:
            return answer()
        return mailbox.handler(request)

    return httpx.AsyncClient(
        base_url="https://gmail.googleapis.com/gmail/v1/users/me",
        transport=httpx.MockTransport(handler),
    )


def _one_message_mailbox() -> _Mailbox:
    return _Mailbox({"m1": _message("m1", 1_000, subject="s", text="t")})


def _google_error(status: int, *, errors=None, details=None, status_name=None) -> dict:
    """A Google-style JSON error body; only the parts a case sets are present."""
    error: dict = {"code": status, "message": "Google says no."}
    if errors is not None:
        error["errors"] = errors
    if status_name is not None:
        error["status"] = status_name
    if details is not None:
        error["details"] = details
    return {"error": error}


def _reply(status: int, body=None, *, text: str | None = None, headers: dict[str, str] | None = None):
    def answer() -> httpx.Response:
        if text is not None:
            return httpx.Response(status, text=text, headers=headers)
        return httpx.Response(status, json=body, headers=headers)

    return answer


def _legacy_reason(reason: str, domain: str) -> list[dict]:
    return [{"message": reason, "domain": domain, "reason": reason}]


def _error_info(reason: str) -> list[dict]:
    return [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason, "domain": "googleapis.com"}]


_SCOPE_CHALLENGE = {
    "www-authenticate": (
        'Bearer realm="https://accounts.google.com/", error="insufficient_scope", scope="https://mail.google.com/"'
    )
}

# Each scope signal alone is enough (header only, details reason only, errors
# reason only), and the whole response a real Google API sends carries all three.
_REFUSED = [
    pytest.param(_reply(401, _google_error(401)), RefusalKind.unauthorized, id="401"),
    pytest.param(
        _reply(403, _google_error(403), headers=_SCOPE_CHALLENGE),
        RefusalKind.insufficient_scope,
        id="403-scope-header",
    ),
    pytest.param(
        _reply(403, _google_error(403, details=_error_info("ACCESS_TOKEN_SCOPE_INSUFFICIENT"))),
        RefusalKind.insufficient_scope,
        id="403-scope-details-reason",
    ),
    pytest.param(  # the scope reason need not be the first details entry
        _reply(403, _google_error(403, details=[{"@type": "type.googleapis.com/google.rpc.Help"}]
                                  + _error_info("ACCESS_TOKEN_SCOPE_INSUFFICIENT"))),
        RefusalKind.insufficient_scope,
        id="403-scope-details-reason-not-first",
    ),
    pytest.param(
        _reply(403, _google_error(403, errors=_legacy_reason("insufficientPermissions", "global"))),
        RefusalKind.insufficient_scope,
        id="403-scope-errors-reason",
    ),
    pytest.param(
        _reply(
            403,
            _google_error(
                403,
                errors=_legacy_reason("insufficientPermissions", "global"),
                status_name="PERMISSION_DENIED",
                details=_error_info("ACCESS_TOKEN_SCOPE_INSUFFICIENT"),
            ),
            headers=_SCOPE_CHALLENGE,
        ),
        RefusalKind.insufficient_scope,
        id="403-scope-full-response",
    ),
]

# Not a refused key. The API-not-enabled body matches the scope body in status
# (PERMISSION_DENIED) and details domain, and differs only in its reasons --
# so a rule keyed on status or domain would wrongly call it a refused key.
_API_NOT_ENABLED = _google_error(
    403,
    errors=_legacy_reason("accessNotConfigured", "usageLimits"),
    status_name="PERMISSION_DENIED",
    details=_error_info("SERVICE_DISABLED"),
)


def _403_for(reason: str, domain: str):
    return _reply(403, _google_error(403, errors=_legacy_reason(reason, domain)))


_NOT_A_REFUSED_KEY = [
    pytest.param(_403_for("rateLimitExceeded", "usageLimits"), id="403-rateLimitExceeded"),
    pytest.param(_403_for("userRateLimitExceeded", "usageLimits"), id="403-userRateLimitExceeded"),
    pytest.param(_403_for("dailyLimitExceeded", "usageLimits"), id="403-dailyLimitExceeded"),
    pytest.param(_403_for("domainPolicy", "global"), id="403-domainPolicy"),
    pytest.param(_reply(403, _API_NOT_ENABLED), id="403-api-not-enabled"),
    pytest.param(_reply(403, text="<html>Forbidden</html>"), id="403-body-is-not-json"),
    pytest.param(_reply(403, ["not", "an", "object"]), id="403-json-is-not-an-object"),
    pytest.param(_reply(403, {"error": "forbidden"}), id="403-error-is-not-an-object"),
    pytest.param(_reply(429, _google_error(429)), id="429"),
    pytest.param(_reply(500, _google_error(500)), id="500"),
]


@pytest.mark.parametrize("endpoint", ["list", "detail"])
@pytest.mark.parametrize("answer, kind", _REFUSED)
def test_fetch_names_a_refused_key(tmp_path, endpoint, answer, kind):
    adapter = GmailAdapter(
        _config(),
        token=_TokenCounter(),
        state_path=tmp_path / "state.json",
        client=_answering(_one_message_mailbox(), endpoint=endpoint, answer=answer),
    )
    with pytest.raises(GmailKeyRefused) as refused:
        _run(_collect(adapter))
    assert refused.value.kind is kind


@pytest.mark.parametrize("answer, kind", _REFUSED)
def test_healthcheck_names_a_refused_key(tmp_path, answer, kind):
    adapter = GmailAdapter(
        _config(),
        token=_TokenCounter(),
        state_path=tmp_path / "state.json",
        client=_answering(_one_message_mailbox(), endpoint="profile", answer=answer),
    )
    with pytest.raises(GmailKeyRefused) as refused:
        _run(adapter.healthcheck())
    assert refused.value.kind is kind


@pytest.mark.parametrize("endpoint", ["list", "detail"])
@pytest.mark.parametrize("answer", _NOT_A_REFUSED_KEY)
def test_fetch_http_error_if_key_not_refused(tmp_path, endpoint, answer):
    adapter = GmailAdapter(
        _config(),
        token=_TokenCounter(),
        state_path=tmp_path / "state.json",
        client=_answering(_one_message_mailbox(), endpoint=endpoint, answer=answer),
    )
    with pytest.raises(httpx.HTTPStatusError) as failed:
        _run(_collect(adapter))
    assert failed.value.response.status_code == answer().status_code


@pytest.mark.parametrize("answer", _NOT_A_REFUSED_KEY)
def test_healthcheck_false_key_not_refused(tmp_path, answer):
    adapter = GmailAdapter(
        _config(),
        token=_TokenCounter(),
        state_path=tmp_path / "state.json",
        client=_answering(_one_message_mailbox(), endpoint="profile", answer=answer),
    )
    assert _run(adapter.healthcheck()) is False


def test_fetch_raises_network_error_as_is(tmp_path):
    def _boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no network")

    client = httpx.AsyncClient(
        base_url="https://gmail.googleapis.com/gmail/v1/users/me",
        transport=httpx.MockTransport(_boom),
    )
    adapter = GmailAdapter(_config(), token=_TokenCounter(), state_path=tmp_path / "state.json", client=client)
    with pytest.raises(httpx.ConnectError):
        _run(_collect(adapter))


class _HostSignInLapsed(Exception):
    """A host-defined error: only the host knows what it means."""


def _refresh_endpoint_said_401() -> httpx.HTTPStatusError:
    """What a host's own token refresh over httpx raises when *its* endpoint
    answers 401 -- it must not be mistaken for Gmail refusing the key."""
    request = httpx.Request("POST", "https://sign-in.example/token")
    return httpx.HTTPStatusError("refresh refused", request=request, response=httpx.Response(401, request=request))


_HOST_TOKEN_ERRORS = [
    pytest.param(lambda: _HostSignInLapsed("sign in again"), id="host-defined"),
    pytest.param(lambda: httpx.ConnectError("refresh offline"), id="httpx-network-error"),
    pytest.param(_refresh_endpoint_said_401, id="httpx-401-from-the-hosts-own-endpoint"),
]


class _RaisingToken:
    def __init__(self, error: Exception) -> None:
        self.error = error

    async def __call__(self) -> str:
        raise self.error


@pytest.mark.parametrize("make_error", _HOST_TOKEN_ERRORS)
def test_fetch_token_error_propagates(tmp_path, make_error):
    mailbox = _one_message_mailbox()
    error = make_error()
    adapter = GmailAdapter(
        _config(), token=_RaisingToken(error), state_path=tmp_path / "state.json", client=_client_for(mailbox)
    )
    with pytest.raises(Exception) as raised:
        _run(_collect(adapter))
    assert raised.value is error
    assert mailbox.requests == []  # no request went out without a token


@pytest.mark.parametrize("make_error", _HOST_TOKEN_ERRORS)
def test_healthcheck_token_error_propagates(tmp_path, make_error):
    mailbox = _one_message_mailbox()
    error = make_error()
    adapter = GmailAdapter(
        _config(), token=_RaisingToken(error), state_path=tmp_path / "state.json", client=_client_for(mailbox)
    )
    with pytest.raises(Exception) as raised:
        _run(adapter.healthcheck())
    assert raised.value is error
    assert mailbox.requests == []

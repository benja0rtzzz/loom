"""Gmail on a real mailbox: the maintainer's opt-in run, and the same cases offline.

A `real` case skips unless both variables are set: LOOM_GMAIL_ACCESS_TOKEN (an OAuth
access token for the read-only scope https://www.googleapis.com/auth/gmail.readonly,
e.g. from developers.google.com/oauthplayground) and LOOM_GMAIL_SENDER (one address in
that mailbox). A run only reads: GET, the 5 newest from that sender, state in tmp_path,
the token never written or printed.

    read -rs LOOM_GMAIL_ACCESS_TOKEN; export LOOM_GMAIL_ACCESS_TOKEN
    LOOM_GMAIL_SENDER=<address> uv run --offline --package loom-adapter-gmail \\
        pytest -q -rs connectors/adapters/gmail/tests/test_real_mailbox.py

Each case also runs on Gmail-shaped fixtures (the `offline` id, which never skips), so a
broken assertion shows without a mailbox. Only `real` settles what Gmail itself does:
`from:` and `after:`, bodies arriving transfer-decoded, HTML parts as markup.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from email.utils import parseaddr

import httpx
import pytest

from loom_adapter_gmail.adapter import GmailAdapter
from test_adapter import _collect, _config, _Mailbox, _run, _TokenCounter
from test_host_values import _mail, _part

_TOKEN_VAR, _SENDER_VAR = "LOOM_GMAIL_ACCESS_TOKEN", "LOOM_GMAIL_SENDER"
_OPT_IN = (
    f"real-mailbox run is opt-in: set {_TOKEN_VAR} (an OAuth access token for the read-only Gmail scope) "
    f"and {_SENDER_VAR} (one sender address in that mailbox)"
)
_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
_PREFIX = "/gmail/v1/users/me"
_READABLE = re.compile(r"/(?:profile|messages(?:/[\w-]+)?)")  # what the adapter reads, nothing else
_FRAMING = {"content-length", "content-encoding", "transfer-encoding"}
_PAGE = 5


def _address(value: str) -> str:
    return parseaddr(value)[1].lower()


class _EnvToken:
    """The access token the maintainer exported: held, handed to the adapter, never shown."""

    def __init__(self, value: str) -> None:
        self._value = value

    async def __call__(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "<access token>"


class _ReadOnlyTransport(httpx.AsyncBaseTransport):
    """The only road to Gmail in this module: GET on the endpoints the adapter reads, one
    page of ``_PAGE`` messages (``maxResults`` added, ``nextPageToken`` dropped), and a copy
    of what each list and message reply held, so a case checks the adapter against Gmail's own
    answer."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner
        self.queries: list[str] = []
        self.listed: list[list[str]] = []
        self.messages: dict[str, dict] = {}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix(_PREFIX)
        if request.method != "GET" or not _READABLE.fullmatch(path):
            raise AssertionError(f"read-only run: refused {request.method} {path}")
        is_list = path == "/messages"
        if is_list:
            request.url = request.url.copy_merge_params({"maxResults": str(_PAGE)})
            self.queries.append(request.url.params.get("q", ""))
        reply = await self.inner.handle_async_request(request)
        await reply.aread()
        body = reply.content
        if reply.status_code == 200 and path != "/profile":
            data = reply.json()
            if is_list:
                data.pop("nextPageToken", None)
                self.listed.append([m["id"] for m in data.get("messages") or []])
                body = json.dumps(data).encode()
            else:
                self.messages[data["id"]] = data
        headers = [(k, v) for k, v in reply.headers.multi_items() if k.lower() not in _FRAMING]
        return httpx.Response(reply.status_code, headers=headers, content=body, request=request)

    async def aclose(self) -> None:
        await self.inner.aclose()


# --- the offline mailbox: Gmail-shaped, and searchable the way a list is ---------------

_SENDER = "orders@shop.example"
_SHOP, _OTHER = f"Shop <{_SENDER}>", "Noise <noise@other.example>"
_T0 = 1_700_000_000_000
_MARKUP = '<table><tr><td class="amt">45,00&nbsp;&euro;</td><td>Café</td></tr></table>'.encode("iso-8859-1")


class _SearchMailbox(_Mailbox):
    """A list answers as Gmail's search does: newest first, ``from:`` and ``after:`` honored
    (epoch seconds, the boundary second included: the case a cursor must survive),
    ``maxResults`` cutting the page and ``nextPageToken`` saying more exist."""

    def handler(self, request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/messages"):
            return super().handler(request)
        self.requests.append(request)
        q = request.url.params.get("q", "")
        who, after = re.search(r"from:(\S+)", q), re.search(r"after:(\d+)", q)
        ids = [
            i
            for i, m in sorted(self.messages.items(), key=lambda kv: -int(kv[1]["internalDate"]))
            if (not who or who[1].lower() in _from_header(m).lower())
            and (not after or int(m["internalDate"]) // 1000 >= int(after[1]))
        ]
        limit, start = int(request.url.params.get("maxResults", 100)), int(request.url.params.get("pageToken", 0))
        body: dict = {"messages": [{"id": i} for i in ids[start : start + limit]]}
        if len(ids) > start + limit:
            body["nextPageToken"] = str(start + limit)
        return httpx.Response(200, json=body)


def _from_header(message: dict) -> str:
    return next(h["value"] for h in message["payload"]["headers"] if h["name"] == "From")


def _by(who: str, mail: dict) -> dict:
    headers = mail["payload"]["headers"]
    mail["payload"]["headers"] = [{**h, "value": who} if h["name"] == "From" else h for h in headers]
    return mail


def _offline_messages() -> dict[str, dict]:
    plain = _part("text/plain", b"Paid 45,00 at Acme", charset="utf-8")
    folded = _part("text/plain", b"Total = 45,00 at Acme; " * 5, charset="utf-8", transfer="quoted-printable")
    html = _part("text/html", _MARKUP, charset="iso-8859-1", transfer="quoted-printable")
    rows = [  # oldest first; the 5 newest overall are not the 5 newest from the sender
        ("s1", _SHOP, [plain]), ("n1", _OTHER, [plain]), ("s2", _SHOP, [plain]), ("s3", _SHOP, [plain]),
        ("n2", _OTHER, [plain]), ("s4", _SHOP, [folded]), ("s5", _SHOP, [html]), ("s6", _SHOP, [plain, html]),
        ("n3", _OTHER, [plain]), ("s7", _SHOP, [plain]), ("n4", _OTHER, [plain]),
    ]
    return {i: _by(who, _mail(i, _T0 + n * 60_000, *parts)) for n, (i, who, parts) in enumerate(rows, 1)}


# --- what a case runs against -------------------------------------------------------------


@dataclass(frozen=True)
class _Target:
    sender: str
    offline: bool
    token: Callable[[], Awaitable[str]] = field(repr=False)
    transport: Callable[[], _ReadOnlyTransport] = field(repr=False)
    mailbox: _Mailbox | None = field(default=None, repr=False)


def _offline_target() -> _Target:
    mailbox = _SearchMailbox(_offline_messages())
    handler = mailbox.handler
    return _Target(_SENDER, True, _TokenCounter(), lambda: _ReadOnlyTransport(httpx.MockTransport(handler)), mailbox)


def _real_target(env: Mapping[str, str]) -> _Target:
    token, sender = env.get(_TOKEN_VAR, ""), _address(env.get(_SENDER_VAR, ""))
    if not token or "@" not in sender:
        pytest.skip(_OPT_IN)
    return _Target(sender, False, _EnvToken(token), lambda: _ReadOnlyTransport(httpx.AsyncHTTPTransport()))


@pytest.fixture(params=["offline", "real"])
def target(request) -> _Target:
    if request.param == "offline":
        return _offline_target()
    return _real_target(os.environ)


@contextlib.asynccontextmanager
async def _open(target: _Target, state_path, hook=None):
    transport = target.transport()
    async with httpx.AsyncClient(base_url=_BASE, transport=transport, timeout=30.0) as client:
        adapter = GmailAdapter(
            _config(), token=target.token, query=f"from:{target.sender}", state_path=state_path,
            client=client, host_values=hook,
        )
        yield adapter, transport


async def _fetch(target: _Target, state_path, hook=None):
    async with _open(target, state_path, hook) as (adapter, transport):
        return await _collect(adapter), transport


def _need(target: _Target, ok: bool, why: str) -> None:
    """A mailbox that lacks what a case needs skips it, saying why; the offline fixture lacking it is a failure."""
    if not ok:
        (pytest.fail if target.offline else pytest.skip)(why)


def _ids(envelopes) -> set[str]:
    return {e.fields["id"] for e in envelopes}


# --- what the raw payload says, read without the adapter ------------------------------------


def _walk(part: dict):
    yield part
    for child in part.get("parts") or []:
        yield from _walk(child)


def _text_parts(payload: dict) -> list[dict]:
    return [p for p in _walk(payload) if p.get("mimeType") in ("text/plain", "text/html") and p.get("body", {}).get("data")]


def _raw(part: dict) -> bytes:
    data = part["body"]["data"]
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _encoding(part: dict) -> str:
    return next((h["value"].strip().lower() for h in part.get("headers") or [] if h["name"].lower() == "content-transfer-encoding"), "")


def _qp_would_show(raw: bytes) -> bool:
    """Whether a quoted-printable body undecoded would differ from this decoded one: it holds a
    character the encoding escapes ('=' or non-ASCII) or a line it folds. Else the body proves nothing."""
    return b"=" in raw or any(b > 127 for b in raw) or any(len(line) > 76 for line in raw.splitlines())


def _qp_candidates(payload: dict) -> list[dict]:
    """Parts labelled quoted-printable, or HTML with no label (a header Gmail may omit), that would show it."""
    return [
        p for p in _text_parts(payload)
        if (_encoding(p) == "quoted-printable" or (_encoding(p) == "" and p["mimeType"] == "text/html"))
        and _qp_would_show(_raw(p))
    ]


def _qp_artefacts(value: str) -> list[str]:
    found = {"=3D": "=3D" in value, "a soft line break": re.search(r"=\r?\n", value) is not None}
    return [name for name, present in found.items() if present]


class _Spy:
    """A host hook that records the view of each message it is handed and adds nothing."""

    def __init__(self) -> None:
        self.seen: dict[str, dict] = {}

    def __call__(self, view: dict) -> None:
        self.seen[view["id"]] = view


# --- the cases ---------------------------------------------------------------------------------


def test_only_that_sender_comes_back(target, tmp_path):
    envelopes, transport = _run(_fetch(target, tmp_path / "state.json"))
    assert envelopes, f"nothing came back for from:{target.sender}: is it an address in this mailbox?"
    senders = {_address(e.fields["from"]) for e in envelopes}
    assert senders == {target.sender}, f"a from:{target.sender} query returned mail from {sorted(senders)}"
    assert len(envelopes) <= _PAGE
    assert _ids(envelopes) == set(transport.listed[0]), "the adapter dropped a message the list returned"


def test_a_restart_adds_nothing(target, tmp_path):
    state = tmp_path / "state.json"
    first, served = _run(_fetch(target, state))
    _need(target, first, f"no mail from {target.sender}: nothing for a restart to skip")
    cursor = json.loads(state.read_text())["internal_date_ms"]
    assert cursor == max(int(m["internalDate"]) for m in served.messages.values()), "the cursor is not the newest delivered"

    again, restarted = _run(_fetch(target, state))  # a new adapter and client on the same state file
    assert f"after:{cursor // 1000}" in restarted.queries[0], "the restart did not ask from the cursor"
    assert not _ids(first) & _ids(again), "a restart delivered mail again"
    older = [i for i in _ids(again) if int(restarted.messages[i]["internalDate"]) <= cursor]
    assert not older, "a restart delivered mail older than the cursor"  # newer mail would be genuinely new


def test_aclose_mid_stream_writes_no_cursor(target, tmp_path):
    state = tmp_path / "state.json"

    async def stop_after_one():
        async with _open(target, state) as (adapter, transport):
            stream = adapter.fetch()
            try:
                first = await anext(stream)
            except StopAsyncIteration:  # no mail at all: the precondition below skips it
                return None, transport.listed[0] if transport.listed else []
            await stream.aclose()
            await stream.aclose()  # closing twice is quiet
            with pytest.raises(StopAsyncIteration):
                await anext(stream)
            return first, transport.listed[0]

    first, listed = _run(stop_after_one())
    _need(target, len(listed) >= 2, f"fewer than 2 messages from {target.sender}: the stream has no middle")
    assert not state.exists(), "closing the iterator mid-stream still wrote a cursor"
    again, _ = _run(_fetch(target, state))
    assert first.fields["id"] in _ids(again), "a fresh fetch after aclose did not deliver the interrupted message"


def test_text_arrives_transfer_decoded(target, tmp_path):
    spy = _Spy()
    envelopes, transport = _run(_fetch(target, tmp_path / "state.json", spy))
    chosen = [i for i, m in transport.messages.items() if _qp_candidates(m["payload"])]
    _need(target, chosen, f"no quoted-printable or HTML message among the {_PAGE} newest from {target.sender}")
    text = {e.fields["id"]: e.fields["text"] for e in envelopes}
    stuck = {
        f"{i} {where}": found
        for i in chosen
        for where, value in (("text", text[i]), ("html", spy.seen[i]["html"] or ""))
        if (found := _qp_artefacts(value))
    }
    assert not stuck, f"quoted-printable artefacts left in the body, so Gmail's data is not transfer-decoded: {stuck}"


def test_hook_gets_html_markup(target, tmp_path):
    spy = _Spy()
    envelopes, transport = _run(_fetch(target, tmp_path / "state.json", spy))
    has_html = {i for i, m in transport.messages.items() if any(p["mimeType"] == "text/html" for p in _text_parts(m["payload"]))}
    _need(target, has_html, f"no message with an HTML part among the {_PAGE} newest from {target.sender}")
    bare = [i for i in has_html if not re.search(r"<[a-zA-Z][^<>]*>", spy.seen[i]["html"] or "")]
    assert not bare, f"the hook got no HTML markup for {bare}, which have an HTML part"
    assert all(spy.seen[i]["html"] is None for i in set(transport.messages) - has_html)
    assert all("html" not in e.fields for e in envelopes), "the stored record gained the hook's html"


# --- the run proves its own plumbing offline -------------------------------------------------------


@pytest.mark.parametrize(
    "method, path",
    [("POST", "/messages/send"), ("DELETE", "/messages/s1"), ("GET", "/labels"), ("GET", "/messages/s1/modify")],
)
def test_the_run_is_read_only(method, path):
    reached: list[httpx.Request] = []

    def inner(request: httpx.Request) -> httpx.Response:
        reached.append(request)
        return httpx.Response(200, json={})

    async def attempt():
        transport = _ReadOnlyTransport(httpx.MockTransport(inner))
        async with httpx.AsyncClient(base_url=_BASE, transport=transport) as client:
            with pytest.raises(AssertionError, match="read-only"):
                await client.request(method, path)

    _run(attempt())
    assert reached == []


def test_a_run_reads_one_capped_page(tmp_path):
    target = _offline_target()
    envelopes, transport = _run(_fetch(target, tmp_path / "state.json"))
    assert transport.listed == [[e.fields["id"] for e in envelopes]]  # one list, nothing after it
    assert _ids(envelopes) == {"s7", "s6", "s5", "s4", "s3"}  # 7 from the sender, the 5 newest
    assert target.mailbox.requests[0].url.params["maxResults"] == str(_PAGE)


@pytest.mark.parametrize(
    "env",
    [{}, {_TOKEN_VAR: "t"}, {_SENDER_VAR: "a@b.example"}, {_TOKEN_VAR: "", _SENDER_VAR: ""}, {_TOKEN_VAR: "t", _SENDER_VAR: "no-at"}],
)
def test_without_opt_in_a_case_skips(env):
    with pytest.raises(pytest.skip.Exception) as skipped:
        _real_target(env)
    assert _TOKEN_VAR in str(skipped.value) and _SENDER_VAR in str(skipped.value)


def test_opt_in_hides_the_token():
    target = _real_target({_TOKEN_VAR: "s3cret-token", _SENDER_VAR: "Shop <Orders@Shop.example>"})
    assert target.sender == "orders@shop.example" and not target.offline
    assert "s3cret-token" not in repr(target) and "s3cret-token" not in repr(target.token)

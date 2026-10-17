"""The host's values hook (``host_values``) on ``GmailAdapter``. Gmail-shaped
JSON through ``httpx.MockTransport``; no real mailbox is contacted.

What Gmail exposes, pinned by these fixtures: a part's ``body.data`` is the
body after its Content-Transfer-Encoding (quoted-printable, base64) was undone,
in the part's declared charset, wrapped in base64url; the part's headers still
name the encoding. A reply carries the whole quoted thread tail, unstripped.
Acceptance against a real mailbox is the maintainer's own step.
"""

from __future__ import annotations

import asyncio
import base64

import httpx
import pytest
from loom.contracts import (
    AdapterConfig,
    ExtractorCascade,
    FieldSource,
    IdentitySpec,
    IdentityStrategy,
    NormalizeMode,
    NormalizeSpec,
    Transport,
    TriggerMode,
    TriggerSpec,
)

from loom_adapter_gmail import GmailKeyRefused
from loom_adapter_gmail.adapter import GmailAdapter, _extract_text
from test_adapter import _Mailbox, _TokenCounter, _client_for, _collect, _config, _message, _run

_IDENTITY = IdentitySpec(strategy=IdentityStrategy.natural_key, key=["$.id"])


def _declared_config() -> AdapterConfig:
    """The shape the driver declares: each host-read field is ``path`` into the
    host's namespace plus a model fallback; ``text`` is what the model reads."""
    spec = NormalizeSpec(
        mode=NormalizeMode.declarative,
        type="email",
        timestamp_from="$.internal_date",
        identity=_IDENTITY,
        fields={
            "subject": FieldSource(path="$.subject"),
            "amount": FieldSource(path="$.host.amount", fallback_extract="the amount paid"),
            "shop": FieldSource(path="$.host.shop", fallback_extract="the shop name"),
        },
        extractor=ExtractorCascade(slm="inference", from_="$.text"),
    )
    return AdapterConfig(
        name="gmail",
        transport=Transport.host,
        trigger=TriggerSpec(mode=TriggerMode.poll, interval="5m"),
        normalize=spec,
        catalog={"email": {"amount": "string", "shop": "string"}},
    )


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _part(mime: str, raw: bytes, *, charset: str | None = None, transfer: str | None = None) -> dict:
    content_type = mime if charset is None else f'{mime}; charset="{charset}"'
    headers = [{"name": "Content-Type", "value": content_type}]
    if transfer is not None:
        headers.append({"name": "Content-Transfer-Encoding", "value": transfer})
    return {"mimeType": mime, "headers": headers, "body": {"size": len(raw), "data": _b64(raw)}}


def _mail(message_id: str, internal_date_ms: int, *parts: dict) -> dict:
    return {
        "id": message_id,
        "threadId": f"thread-{message_id}",
        "labelIds": ["INBOX"],
        "snippet": "",
        "internalDate": str(internal_date_ms),
        "payload": {
            "headers": [
                {"name": "Subject", "value": "Receipt"},
                {"name": "From", "value": "Shop <orders@shop.example>"},
                {"name": "To", "value": "me@example.com"},
            ],
            "mimeType": "multipart/alternative",
            "body": {"size": 0},
            "parts": list(parts),
        },
    }


def _plain_mail(message_id: str, internal_date_ms: int, text: str = "Paid 45,00 at Acme") -> dict:
    return _message(message_id, internal_date_ms, subject="Receipt", text=text)


def _adapter(tmp_path, messages: dict, hook=None, config=None, **kwargs) -> GmailAdapter:
    return GmailAdapter(
        config or _declared_config(),
        token=_TokenCounter(),
        state_path=tmp_path / "state.json",
        client=_client_for(_Mailbox(messages)),
        host_values=hook,
        **kwargs,
    )


class _Hook:
    """Records each record it is handed; replies with ``reply`` (a mapping, or a
    callable of the record)."""

    def __init__(self, reply=None) -> None:
        self.reply = reply
        self.seen: list[dict] = []

    def __call__(self, record):
        self.seen.append(record)
        return self.reply(record) if callable(self.reply) else self.reply


class _HostBug(Exception):
    pass


# --- what the hook is handed ---------------------------------------------------

_DECODED = "Café Ñandú: 45,00 € & tip"
_LATIN1_HTML = "<p>Café Ñandú: <b>45,00</b> &euro; &amp; tip</p>".encode("iso-8859-1")


@pytest.mark.parametrize(
    "raw, charset, transfer",
    [
        pytest.param(_LATIN1_HTML, "iso-8859-1", "quoted-printable", id="qp-latin1"),
        pytest.param(_LATIN1_HTML.decode("iso-8859-1").encode(), "UTF-8", "base64", id="base64-utf8"),
        pytest.param(_LATIN1_HTML.decode("iso-8859-1").encode(), None, None, id="undeclared"),
        pytest.param(_LATIN1_HTML.decode("iso-8859-1").encode(), "us-ascii", "7bit", id="ascii-label-utf8-bytes"),
        pytest.param(_LATIN1_HTML.decode("iso-8859-1").encode(), "x-unknown", None, id="unknown-label"),
        pytest.param(_LATIN1_HTML.decode("iso-8859-1").encode(), "rot13", None, id="not-a-text-codec"),
    ],
)
def test_hook_gets_the_html_decoded(tmp_path, raw, charset, transfer):
    hook = _Hook()
    mail = _mail("m1", 1_000, _part("text/html", raw, charset=charset, transfer=transfer))
    _run(_collect(_adapter(tmp_path, {"m1": mail}, hook)))
    [record] = hook.seen
    assert record["text"] == _DECODED


def test_record_text_honors_the_charset():
    # The hook and the record read one text: no hook, same decode.
    assert _extract_text(_part("text/plain", "café".encode("latin-1"), charset="iso-8859-1")) == "café"


def test_decoded_part_is_not_decoded_twice(tmp_path):
    # The part is already transfer-decoded, so a literal "=3D" is the sender's text.
    hook = _Hook()
    html = b"<p>ref=3Dabc and 5=\nmore</p>"
    mail = _mail("m1", 1_000, _part("text/html", html, charset="utf-8", transfer="quoted-printable"))
    _run(_collect(_adapter(tmp_path, {"m1": mail}, hook)))
    assert hook.seen[0]["text"] == "ref=3Dabc and 5=\nmore"


def test_hook_gets_the_whole_record(tmp_path):
    hook = _Hook()
    _run(_collect(_adapter(tmp_path, {"m1": _plain_mail("m1", 1_000)}, hook)))
    [record] = hook.seen
    assert record == {
        "id": "m1",
        "thread_id": "thread-m1",
        "label_ids": ["INBOX"],
        "snippet": "Paid 45,00 at Acme",
        "subject": "Receipt",
        "from": "sender@example.com",
        "to": "me@example.com",
        "internal_date": "1970-01-01T00:00:01+00:00",
        "text": "Paid 45,00 at Acme",
        "html": None,
    }


_STUB = b"Open this email in a browser."
_MARKUP = '<table><tr><td class="amt">45,00&nbsp;&euro;</td><td>Café</td></tr></table>'


@pytest.mark.parametrize(
    "parts, text",
    [
        pytest.param(
            [_part("text/plain", _STUB, charset="utf-8"),
             _part("text/html", _MARKUP.encode("iso-8859-1"), charset="iso-8859-1", transfer="quoted-printable")],
            _STUB.decode(), id="plain-wins-text",
        ),
        pytest.param(
            [_part("text/html", _MARKUP.encode("iso-8859-1"), charset="iso-8859-1")],
            "45,00\xa0€Café", id="html-only",
        ),
    ],
)
def test_hook_gets_the_html_markup(tmp_path, parts, text):
    hook = _Hook()
    [envelope] = _run(_collect(_adapter(tmp_path, {"m1": _mail("m1", 1_000, *parts)}, hook, _config())))
    [record] = hook.seen
    assert record["html"] == _MARKUP  # decoded for transfer and charset, tags and entities kept
    assert record["text"] == text
    assert envelope.fields["text"] == text and "html" not in envelope.fields  # the record never gains it


@pytest.mark.parametrize(
    "parts, text, html",
    [
        pytest.param([{"mimeType": "text/plain", "body": {"size": 0}}, _part("text/html", b"<p>Hi</p>")],
                     "Hi", "<p>Hi</p>", id="plain-without-data"),
        pytest.param([_part("text/plain", b"Hi"), {"mimeType": "text/html", "body": {"attachmentId": "A"}}],
                     "Hi", None, id="html-without-data"),
        pytest.param([{"mimeType": "text/plain", "body": {"size": 0}}, {"mimeType": "text/html", "body": {}}],
                     "", None, id="neither-has-data"),
    ],
)
def test_a_part_without_data_is_skipped(tmp_path, parts, text, html):
    hook = _Hook()
    _run(_collect(_adapter(tmp_path, {"m1": _mail("m1", 1_000, *parts)}, hook)))
    assert (hook.seen[0]["text"], hook.seen[0]["html"]) == (text, html)


# --- the quoted reply: what text Gmail exposes ---------------------------------

_QUOTE_LINES = "Thanks!\n\nOn Mon, 5 Oct, Shop <orders@shop.example> wrote:\n> Total: 45,00 at Acme\n"
_QUOTE_HTML = (
    b'<div>Thanks!</div><div class="gmail_quote"><blockquote class="gmail_quote">'
    b"Total: 45,00 at Acme</blockquote></div>"
)


@pytest.mark.parametrize(
    "part",
    [
        pytest.param(_part("text/plain", _QUOTE_LINES.encode(), charset="utf-8"), id="plain"),
        pytest.param(_part("text/html", _QUOTE_HTML, charset="utf-8"), id="html"),
    ],
)
def test_quoted_reply_is_exposed_whole(tmp_path, part):
    hook = _Hook()
    [envelope] = _run(_collect(_adapter(tmp_path, {"m1": _mail("m1", 1_000, part)}, hook)))
    # Gmail strips nothing, the adapter strips nothing: a value only the quoted
    # tail holds is in the text the host reads and in the text the model reads
    # and the check (ADR 0001 rule 8) verifies against.
    assert "Total: 45,00 at Acme" in hook.seen[0]["text"]
    assert "Total: 45,00 at Acme" in envelope.pending_extraction.text


# --- the host's value lands where the bundle's path reads it --------------------


def test_host_value_fills_a_path_field(tmp_path):
    hook = _Hook({"amount": "45,00", "shop": "Acme"})
    [envelope] = _run(_collect(_adapter(tmp_path, {"m1": _plain_mail("m1", 1_000)}, hook)))
    assert envelope.fields["amount"] == "45,00"
    assert envelope.fields["shop"] == "Acme"
    assert envelope.pending_extraction is None  # nothing left for a model call


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param({"amount": "45,00"}, id="key-left-out"),
        pytest.param({"amount": "45,00", "shop": None}, id="none"),
        pytest.param({"amount": "45,00", "shop": "  \n"}, id="blank"),
        pytest.param(lambda record: {"amount": "45,00"}, id="callable"),
    ],
)
def test_missing_host_value_falls_back(tmp_path, reply):
    hook = _Hook(reply)
    [envelope] = _run(_collect(_adapter(tmp_path, {"m1": _plain_mail("m1", 1_000)}, hook)))
    assert envelope.fields["amount"] == "45,00"
    assert "shop" not in envelope.fields
    assert envelope.pending_extraction.fields == ["shop"]
    assert envelope.pending_extraction.text == "Paid 45,00 at Acme"


def test_falsy_host_values_are_values(tmp_path):
    hook = _Hook({"amount": 0, "shop": False})
    [envelope] = _run(_collect(_adapter(tmp_path, {"m1": _plain_mail("m1", 1_000)}, hook)))
    assert envelope.fields["amount"] == 0 and envelope.fields["shop"] is False
    assert envelope.pending_extraction is None


@pytest.mark.parametrize("reply", [None, {}, {"shop": None}], ids=["none", "empty", "all-missing"])
def test_a_silent_hook_changes_nothing(tmp_path, reply):
    messages = {"m1": _plain_mail("m1", 1_000)}
    config = _config()  # passthrough: the record itself is the envelope's fields
    plain = _run(_collect(_adapter(tmp_path / "a", messages, None, config)))
    hooked = _run(_collect(_adapter(tmp_path / "b", messages, _Hook(reply), config)))
    assert [e.model_dump(exclude={"ingested_at"}) for e in hooked] == [
        e.model_dump(exclude={"ingested_at"}) for e in plain
    ]
    assert set(plain[0].fields) == {
        "id", "thread_id", "label_ids", "snippet", "subject", "from", "to", "internal_date", "text",
    }


def test_async_hook_is_awaited(tmp_path):
    async def hook(record):
        await asyncio.sleep(0)
        return {"amount": "45,00", "shop": "Acme"}

    [envelope] = _run(_collect(_adapter(tmp_path, {"m1": _plain_mail("m1", 1_000)}, hook)))
    assert envelope.fields["shop"] == "Acme"


# --- the keystone is never the host's --------------------------------------------

_GRAB = {
    "id": "evil", "internal_date": "1999-01-01T00:00:00+00:00", "type": "evil",
    "timestamp": "1999-01-01T00:00:00+00:00", "text": "evil", "subject": "evil", "amount": "45,00",
}


def test_hook_keystone_keys_cannot_win(tmp_path):
    messages = {"m1": _plain_mail("m1", 1_000)}
    [plain] = _run(_collect(_adapter(tmp_path / "a", messages, None)))
    [hooked] = _run(_collect(_adapter(tmp_path / "b", messages, _Hook(_GRAB))))
    assert (hooked.id, hooked.timestamp, hooked.type) == (plain.id, plain.timestamp, plain.type)
    assert hooked.fields["subject"] == "Receipt" and hooked.fields["amount"] == "45,00"
    assert hooked.pending_extraction.text == "Paid 45,00 at Acme"  # not the hook's "evil"


def test_hook_keys_stay_namespaced(tmp_path):
    [envelope] = _run(
        _collect(_adapter(tmp_path, {"m1": _plain_mail("m1", 1_000)}, _Hook(_GRAB), _config()))
    )
    assert envelope.fields["id"] == "m1" and envelope.fields["text"] == "Paid 45,00 at Acme"
    assert envelope.fields["host"] == _GRAB


def test_hook_cannot_edit_the_record(tmp_path):
    def vandal(record):
        record["id"] = "evil"
        record["text"] = "evil"
        record["label_ids"].append("EVIL")
        return {"amount": "45,00"}

    messages = {"m1": _plain_mail("m1", 1_000)}
    [plain] = _run(_collect(_adapter(tmp_path / "a", messages, None, _config())))
    [hooked] = _run(_collect(_adapter(tmp_path / "b", messages, vandal, _config())))
    assert hooked.id == plain.id
    assert {k: v for k, v in hooked.fields.items() if k != "host"} == plain.fields


# --- a hook that is wrong is a host bug: loud, and nothing is skipped -------------


def test_hook_that_raises_fails_the_fetch(tmp_path):
    bug = _HostBug("selector table missing")

    def hook(record):
        if record["id"] == "m2":
            raise bug
        return {"amount": "45,00"}

    messages = {"m1": _plain_mail("m1", 1_000), "m2": _plain_mail("m2", 2_000)}
    adapter = _adapter(tmp_path, messages, hook)
    delivered = []

    async def drain():
        async for envelope in adapter.fetch():
            delivered.append(envelope.fields["amount"])

    with pytest.raises(_HostBug) as raised:
        _run(drain())
    assert raised.value is bug
    assert delivered == ["45,00"]
    # No cursor moved past m2, so the fixed hook gets it next cycle.
    assert not (tmp_path / "state.json").exists()
    fixed = _run(_collect(_adapter(tmp_path, messages, _Hook({"amount": "45,00"}))))
    assert len(fixed) == 2


@pytest.mark.parametrize("reply", ["45,00", ["amount"], 45], ids=["str", "list", "int"])
def test_hook_must_return_a_mapping(tmp_path, reply):
    with pytest.raises(TypeError, match="mapping"):
        _run(_collect(_adapter(tmp_path, {"m1": _plain_mail("m1", 1_000)}, _Hook(reply))))


def test_hook_skips_what_was_delivered(tmp_path):
    messages = {"m1": _plain_mail("m1", 1_000), "m2": _plain_mail("m2", 2_000)}
    first = _Hook({"amount": "1"})
    _run(_collect(_adapter(tmp_path, messages, first)))
    assert [r["id"] for r in first.seen] == ["m1", "m2"]
    messages["m3"] = _plain_mail("m3", 3_000)
    second = _Hook({"amount": "1"})
    _run(_collect(_adapter(tmp_path, messages, second)))
    assert [r["id"] for r in second.seen] == ["m3"]


# --- a token revoked mid-fetch: the iterator and aclose still hold ----------------


def _revoking_client(messages: dict, revoke_on: str) -> httpx.AsyncClient:
    mailbox = _Mailbox(messages)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/{revoke_on}"):
            return httpx.Response(401, json={"error": {"code": 401, "message": "Invalid Credentials"}})
        return mailbox.handler(request)

    return httpx.AsyncClient(
        base_url="https://gmail.googleapis.com/gmail/v1/users/me",
        transport=httpx.MockTransport(handler),
    )


def test_token_revoked_mid_fetch(tmp_path):
    messages = {i: _plain_mail(i, n * 1_000) for n, i in enumerate(["m1", "m2", "m3"], 1)}
    hook = _Hook({"amount": "45,00"})
    adapter = GmailAdapter(
        _declared_config(), token=_TokenCounter(), state_path=tmp_path / "state.json",
        client=_revoking_client(messages, "m2"), host_values=hook,
    )

    async def run():
        fetched = adapter.fetch()
        first = await fetched.__anext__()
        with pytest.raises(GmailKeyRefused):
            await fetched.__anext__()
        await fetched.aclose()  # a finished iterator closes quietly
        with pytest.raises(StopAsyncIteration):
            await fetched.__anext__()
        return first

    first = _run(run())
    assert first.fields["amount"] == "45,00"
    assert [r["id"] for r in hook.seen] == ["m1"]  # the hook was not run for m2 or m3
    assert not (tmp_path / "state.json").exists()  # a restart re-reads from the old cursor


def test_aclose_between_envelopes(tmp_path):
    messages = {i: _plain_mail(i, n * 1_000) for n, i in enumerate(["m1", "m2"], 1)}
    hook = _Hook({"amount": "45,00"})
    adapter = _adapter(tmp_path, messages, hook)

    async def run():
        fetched = adapter.fetch()
        await fetched.__anext__()
        await fetched.aclose()  # the consumer stops after one envelope

    _run(run())
    assert [r["id"] for r in hook.seen] == ["m1"]
    assert not (tmp_path / "state.json").exists()

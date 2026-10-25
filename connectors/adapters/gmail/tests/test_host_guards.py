"""What guards the host's hook and the decode at their edges: a sender's charset
label never raises, the keystone cannot read the hook's values (refused at
construction), only JSON scalars cross, and Loom's own loop spends no extraction
call on a field the host filled. Gmail-shaped JSON; no real mailbox."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from loom.contracts import (
    BehaviorSpec,
    Bundle,
    IdentitySpec,
    IdentityStrategy,
    InferenceConfig,
    Locality,
    NormalizeMode,
    NormalizeSpec,
    ObjectiveSpec,
    StructuredOutputMode,
)
from loom.core.loop import _consume
from loom.inference import ChatTransport, Completion
from loom.storage import SqliteStorageBackend

from loom_adapter_gmail.adapter import GmailAdapter
from test_adapter import _TokenCounter, _collect, _config, _run
from test_host_values import _Hook, _adapter, _mail, _part, _plain_mail

# --- a sender's charset label ---------------------------------------------------

_POISON = [
    "undefined", "idna", "x\x00y", "utf-8\x00", "é", "rot13", "zlib", "base64",
    "ansi_x3.4-1968", "646", "us-ascii",
]


@pytest.mark.parametrize("label", _POISON)
def test_a_charset_label_cannot_poison(tmp_path, label):
    middle = _mail(
        "m2", 2_000,
        _part("text/plain", "café".encode(), charset=label),
        _part("text/html", "<p>café</p>".encode(), charset=label),
    )
    messages = {
        "m1": _plain_mail("m1", 1_000, "one"),
        "m2": middle,
        "m3": _plain_mail("m3", 3_000, "three"),
    }
    hook = _Hook()
    envelopes = _run(_collect(_adapter(tmp_path, messages, hook, _config())))
    assert [e.fields["text"] for e in envelopes] == ["one", "café", "three"]  # any label reads UTF-8
    assert hook.seen[1]["html"] == "<p>café</p>"


# --- the keystone cannot read the hook's values ----------------------------------


def _keystone(*, key=("$.id",), timestamp="$.internal_date", type_from=None, content=False):
    identity = (
        IdentitySpec(strategy=IdentityStrategy.content)
        if content
        else IdentitySpec(strategy=IdentityStrategy.natural_key, key=list(key))
    )
    return _config(
        normalize=NormalizeSpec(
            mode=NormalizeMode.passthrough,
            type=None if type_from else "email",
            type_from=type_from,
            timestamp_from=timestamp,
            identity=identity,
        )
    )


def _construct(tmp_path, config, hook=lambda record: None) -> GmailAdapter:
    return GmailAdapter(config, token=_TokenCounter(), state_path=tmp_path / "s.json", host_values=hook)


_READS_HOST = [
    pytest.param(dict(key=("$.host.id",)), "identity.key", id="identity-key"),
    pytest.param(dict(key=("$.id", "$.host.shop")), "identity.key", id="second-key-part"),
    pytest.param(dict(key=("$['host'].id",)), "identity.key", id="quoted-field"),
    pytest.param(dict(key=("$..id",)), "identity.key", id="descendants"),
    pytest.param(dict(timestamp="$.host.when"), "timestamp_from", id="timestamp"),
    pytest.param(dict(timestamp="$.*"), "timestamp_from", id="wildcard"),
    pytest.param(dict(type_from="$.host.kind"), "type_from", id="type"),
]


@pytest.mark.parametrize("changes, where", _READS_HOST)
def test_keystone_reading_host_is_refused(tmp_path, changes, where):
    with pytest.raises(ValueError, match=f"{where} .*may read the hook's values"):
        _construct(tmp_path, _keystone(**changes))


def test_content_identity_is_refused(tmp_path):
    with pytest.raises(ValueError, match="'content' hashes the whole record"):
        _construct(tmp_path, _keystone(content=True))


@pytest.mark.parametrize(
    "changes",
    [
        dict(), dict(key=("$.thread_id", "$.label_ids[0]")), dict(timestamp="$.internal_date"),
        dict(type_from="$.subject"), dict(key=("$.hosting",)),
    ],
)
def test_plain_keystone_paths_construct(tmp_path, changes):
    _construct(tmp_path, _keystone(**changes))


def test_without_a_hook_nothing_is_refused(tmp_path):
    for config in (_keystone(key=("$.host.id",)), _keystone(content=True)):
        GmailAdapter(config, token=_TokenCounter(), state_path=tmp_path / "s.json")


# --- only JSON scalars cross -------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [Decimal("45.00"), date(2026, 1, 5), b"45", [1], {"a": 1}, (1,), {1}, object()],
    ids=["decimal", "date", "bytes", "list", "dict", "tuple", "set", "object"],
)
def test_hook_values_must_be_scalars(tmp_path, value):
    hook = _Hook({"shop": "Acme", "amount": value})
    with pytest.raises(TypeError, match=r"key 'amount' is a \w+: only str, int, float and bool"):
        _run(_collect(_adapter(tmp_path, {"m1": _plain_mail("m1", 1_000)}, hook)))


def test_hook_keys_must_be_strings(tmp_path):
    with pytest.raises(TypeError, match="key 7 is not a string"):
        _run(_collect(_adapter(tmp_path, {"m1": _plain_mail("m1", 1_000)}, _Hook({7: "x"}))))


def test_scalars_cross_unchanged(tmp_path):
    hook = _Hook({"amount": 45, "rate": 1.5, "paid": True, "shop": "Acme", "gone": None})
    [envelope] = _run(_collect(_adapter(tmp_path, {"m1": _plain_mail("m1", 1_000)}, hook, _config())))
    assert envelope.fields["host"] == {"amount": 45, "rate": 1.5, "paid": True, "shop": "Acme"}


# --- Loom's own loop: the host's value spends no extraction call --------------------

_NOW = datetime(2026, 7, 26, 12, 0, 0, tzinfo=timezone.utc)


class _CountingModel(ChatTransport):
    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls: list[list] = []

    async def complete(self, messages, *, temperature=None, max_tokens=None) -> Completion:
        self.calls.append(list(messages))
        return Completion(text=self.reply)


def _through_the_loop(tmp_path, hook, model):
    bundle = Bundle(
        name="gmail-loop",
        schema_version="v1",
        goal=ObjectiveSpec(objectives={"noop": "1 == 1"}),
        behavior=BehaviorSpec(directive="a test bundle"),
        inference=InferenceConfig(
            provider="local", model="m", endpoint="http://127.0.0.1:8080/v1", location=Locality.local,
            structured_output=StructuredOutputMode.prompt_fallback,
        ),
    )
    messages = {"m1": _plain_mail("m1", 1_000)}
    [probe] = _run(_collect(_adapter(tmp_path / "probe", messages)))  # its id, hook or not
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path / "store")
    adapter = _adapter(tmp_path / "live", messages, hook)
    consumed, *_ = _run(_consume([adapter], storage, bundle=bundle, transport=model, now=_NOW, cycle_id="c1"))
    assert consumed == 1
    return storage.get_envelope("gmail", probe.id)


def test_host_fields_spend_no_extraction(tmp_path):
    model = _CountingModel("{}")
    # The text says 45,00: a host value is a trusted read, so rule 8's check never meets it.
    stored = _through_the_loop(tmp_path, _Hook({"amount": "99,99", "shop": "Acme"}), model)
    assert model.calls == []
    assert stored.fields["amount"] == "99,99" and stored.fields["shop"] == "Acme"
    assert stored.extracted == {} and stored.unextracted == {}


def test_a_left_out_field_spends_one_call(tmp_path):
    model = _CountingModel('{"shop": "Acme"}')
    stored = _through_the_loop(tmp_path, _Hook({"amount": "45,00"}), model)
    [asked] = model.calls
    prompt = " ".join(str(m.content) for m in asked)
    assert "the shop name" in prompt and "the amount paid" not in prompt  # only the miss is asked
    assert stored.fields == {"subject": "Receipt", "amount": "45,00", "shop": "Acme"}
    assert set(stored.extracted) == {"shop"} and stored.unextracted == {}


def test_without_a_hook_the_model_reads_both(tmp_path):
    model = _CountingModel('{"amount": "45,00", "shop": "Acme"}')
    stored = _through_the_loop(tmp_path, None, model)
    assert len(model.calls) == 1
    assert set(stored.extracted) == {"amount", "shop"}

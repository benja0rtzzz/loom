"""The generic normalize gate (ADR 0001) — build modes and the envelope-native path.

Covers what `tests/test_contracts.py` cannot: runtime behavior. Keystone derivation
(identity strategies, timestamp resolution + imputation, type vocabulary), per-field
provenance, envelope-mode validation (the gate validates, never builds), and the
extractor cascade's gate-side half (ADR 0001 §8: which fields await extraction and
from what text -- the extraction call itself is `core/loop.py`'s, see
`tests/test_core_loop.py`).
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from loom.adapters import GateRejection, NormalizeGate, RefusalReason, iter_singer_records
from loom.adapters.gate import _ENGINE_KEYS, content_id
from loom.contracts import (
    AdapterConfig,
    Envelope,
    ExtractorCascade,
    FieldSource,
    IdentitySpec,
    IdentityStrategy,
    NormalizeMode,
    NormalizeSpec,
    TriggerMode,
    TriggerSpec,
)

from .parse_cache import parsed_once  # noqa: F401  (a fixture)

NOW = datetime(2026, 7, 18, 12, 0, tzinfo=timezone.utc)


def _adapter(normalize: NormalizeSpec, *, catalog: dict | None = None, name="test") -> AdapterConfig:
    return AdapterConfig(
        name=name,
        trigger=TriggerSpec(mode=TriggerMode.poll),
        normalize=normalize,
        catalog=catalog or {},
        options={"path": "inbox"},  # native's required option; the gate never reads it
    )


def _gate(normalize: NormalizeSpec, **kwargs) -> NormalizeGate:
    return NormalizeGate(_adapter(normalize, **kwargs))


def _gate_bypassing_load(normalize: NormalizeSpec) -> NormalizeGate:
    # extract / custom are refused at load; the gate keeps its own guard
    # as defence in depth, so reach it past AdapterConfig's refusal.
    return NormalizeGate(
        AdapterConfig.model_construct(
            name="test",
            trigger=TriggerSpec(mode=TriggerMode.poll),
            normalize=normalize,
        )
    )


# --- passthrough ---------------------------------------------------------------


def test_content_id_default_identity():
    # `SkippedRecord.record_id` promises the id a skipped record takes if
    # its stream is declared later with the default identity. Both sides are
    # pinned to the canonical form itself (sha256 of the key-sorted, compact
    # JSON): changing it would silently re-id every stored `content` record.
    import hashlib

    gate = _gate(NormalizeSpec(mode=NormalizeMode.passthrough, type="obs"))
    record = {"y": "two", "x": 1}
    expected = hashlib.sha256(b'{"x":1,"y":"two"}').hexdigest()
    assert content_id(record) == expected
    assert gate.normalize(record, ingested_at=NOW).id == expected


def test_passthrough_identity_stable():
    gate = _gate(NormalizeSpec(mode=NormalizeMode.passthrough, type="obs"))
    a = gate.normalize({"x": 1, "y": "two"}, ingested_at=NOW)
    b = gate.normalize({"y": "two", "x": 1}, ingested_at=NOW)  # key order is irrelevant
    assert a.id == b.id
    assert a.fields == {"x": 1, "y": "two"}
    assert a.type == "obs"
    assert gate.normalize({"x": 2}, ingested_at=NOW).id != a.id


def test_timestamp_from_utc_normalized():
    gate = _gate(
        NormalizeSpec(mode=NormalizeMode.passthrough, type="obs", timestamp_from="$.ts")
    )
    env = gate.normalize({"ts": "2026-01-02T03:04:05+02:00"}, ingested_at=NOW)
    assert env.timestamp == datetime(2026, 1, 2, 1, 4, 5, tzinfo=timezone.utc)
    assert env.timestamp_imputed is False


def test_naive_timestamp_source_zone():
    gate = _gate(
        NormalizeSpec(
            mode=NormalizeMode.passthrough, type="obs",
            timestamp_from="$.ts", source_timezone="America/Mexico_City",
        )
    )
    env = gate.normalize({"ts": "2026-01-02T06:00:00"}, ingested_at=NOW)
    assert env.timestamp == datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)  # CST = UTC-6
    assert env.timestamp_imputed is False


@pytest.mark.parametrize(
    "record",
    [
        {},  # expression resolves to nothing
        {"ts": "not-a-time"},  # unparseable
        {"ts": "2026-01-02T06:00:00"},  # naive with no declared source_timezone
    ],
)
def test_unresolvable_timestamp_imputed(record):
    gate = _gate(
        NormalizeSpec(mode=NormalizeMode.passthrough, type="obs", timestamp_from="$.ts")
    )
    env = gate.normalize(record, ingested_at=NOW)
    assert env.timestamp == NOW
    assert env.timestamp_imputed is True


def test_epoch_seconds_and_millis():
    gate = _gate(
        NormalizeSpec(mode=NormalizeMode.passthrough, type="obs", timestamp_from="$.ts")
    )
    expect = datetime(2026, 7, 9, 16, 36, 53, tzinfo=timezone.utc)
    assert gate.normalize({"ts": 1783615013}, ingested_at=NOW).timestamp == expect
    ms = gate.normalize({"ts": 1783615013129}, ingested_at=NOW).timestamp
    assert ms.replace(microsecond=0) == expect


def test_literal_type_checked_catalog():
    # The catalog is the type vocabulary for *every* mode when present — a literal
    # `type` outside it is rejected at runtime just like a `type_from` value. The
    # schema refuses that pairing at load; the unvalidated copy reaches the gate.
    config = _adapter(
        NormalizeSpec(mode=NormalizeMode.passthrough, type="undeclared"),
        catalog={"undeclared": {}},
    ).model_copy(update={"catalog": {"build_result": {}}})
    gate = NormalizeGate(config)
    with pytest.raises(GateRejection, match="catalog"):
        gate.normalize({"x": 1}, ingested_at=NOW)


def test_boolean_timestamp_not_epoch():
    # bool is an int subclass; True must impute, not parse as epoch second 1.
    gate = _gate(
        NormalizeSpec(mode=NormalizeMode.passthrough, type="obs", timestamp_from="$.ts")
    )
    env = gate.normalize({"ts": True}, ingested_at=NOW)
    assert env.timestamp == NOW
    assert env.timestamp_imputed is True


def test_type_from_vocabulary_enforced():
    spec = NormalizeSpec(mode=NormalizeMode.passthrough, type_from="$.kind")
    gate = _gate(spec, catalog={"build_result": {}})
    assert gate.normalize({"kind": "build_result"}, ingested_at=NOW).type == "build_result"
    with pytest.raises(GateRejection, match="catalog"):
        gate.normalize({"kind": "undeclared"}, ingested_at=NOW)
    with pytest.raises(GateRejection, match="type_from"):
        gate.normalize({"kind": None}, ingested_at=NOW)


def test_natural_key_identity():
    spec = NormalizeSpec(
        mode=NormalizeMode.passthrough,
        type="obs",
        identity=IdentitySpec(strategy=IdentityStrategy.natural_key, key=["$.host", "$.n"]),
    )
    gate = _gate(spec)
    a = gate.normalize({"host": "a", "n": 1, "noise": "x"}, ingested_at=NOW)
    b = gate.normalize({"host": "a", "n": 1, "noise": "y"}, ingested_at=NOW)
    assert a.id == b.id  # same natural key, different payload noise
    assert gate.normalize({"host": "a", "n": 2}, ingested_at=NOW).id != a.id
    with pytest.raises(GateRejection, match="natural key"):
        gate.normalize({"host": "a"}, ingested_at=NOW)  # a missing part must not merge


def test_natural_key_empty_vs_null():
    # Present-but-empty ("") is a real value: hashed deterministically, records
    # with the same empty part merge. A JSON null part resolves like an absent
    # path and must reject — null would otherwise merge distinct records.
    spec = NormalizeSpec(
        mode=NormalizeMode.passthrough,
        type="obs",
        identity=IdentitySpec(strategy=IdentityStrategy.natural_key, key=["$.host"]),
    )
    gate = _gate(spec)
    a = gate.normalize({"host": "", "n": 1}, ingested_at=NOW)
    b = gate.normalize({"host": "", "n": 2}, ingested_at=NOW)
    assert a.id == b.id
    with pytest.raises(GateRejection, match="natural key"):
        gate.normalize({"host": None}, ingested_at=NOW)


def test_ephemeral_identity_unique():
    spec = NormalizeSpec(
        mode=NormalizeMode.passthrough, type="obs",
        identity=IdentitySpec(strategy=IdentityStrategy.ephemeral),
    )
    gate = _gate(spec)
    assert gate.normalize({"x": 1}, ingested_at=NOW).id != gate.normalize({"x": 1}, ingested_at=NOW).id


def test_non_object_record_rejected():
    gate = _gate(NormalizeSpec(mode=NormalizeMode.passthrough, type="obs"))
    with pytest.raises(GateRejection, match="JSON object"):
        gate.normalize([1, 2, 3], ingested_at=NOW)


# --- declarative ----------------------------------------------------------------


def test_declarative_literal_and_path():
    spec = NormalizeSpec(
        mode=NormalizeMode.declarative,
        type="email",
        timestamp_from="$.internal_date",
        fields={
            "channel": FieldSource(literal="gmail"),
            "sender": FieldSource(path="$.from.email"),
            "missing": FieldSource(path="$.labels.important"),
        },
        tags=["inbox"],
    )
    env = _gate(spec).normalize(
        {"from": {"email": "a@b.c"}, "internal_date": "2026-01-01T00:00:00Z"},
        ingested_at=NOW,
    )
    assert env.fields == {"channel": "gmail", "sender": "a@b.c"}  # unresolved path is absent
    assert env.tags == ["inbox"]
    assert env.source == "test"


def test_declarative_slm_other_refused():
    # v1 wires exactly `slm: inference`; any other value stays
    # refused, same defence-in-depth posture the gate has always kept.
    spec = NormalizeSpec(
        mode=NormalizeMode.declarative,
        type="email",
        fields={"urgency": FieldSource(extract="how urgent is this?")},
        extractor={"slm": "some-slm", "from": "$.body"},
    )
    with pytest.raises(NotImplementedError, match="some-slm"):
        _gate_bypassing_load(spec)


def test_declarative_ner_refused():
    # `slm: inference` alone is honored; declaring `ner` too is the one
    # remaining unbuilt half of the cascade (no trained NER path exists).
    spec = NormalizeSpec(
        mode=NormalizeMode.declarative,
        type="email",
        fields={"important": FieldSource(path="$.label", fallback_extract="important?")},
        extractor={"ner": "model-x", "slm": "inference", "from": "$.body"},
    )
    with pytest.raises(NotImplementedError, match="ner"):
        _gate_bypassing_load(spec)


def test_declarative_extract_only_pending():
    # `slm: inference`: the gate builds the deterministic half as
    # always and marks the rest pending -- the typed gate/`_consume` handshake
    # (`Envelope.pending_extraction`), not a different return shape: still a
    # bare `Envelope`, same as every other mode this gate builds.
    spec = NormalizeSpec(
        mode=NormalizeMode.declarative,
        type="purchase",
        fields={
            "amount": FieldSource(extract="the purchase amount"),
            "merchant": FieldSource(extract="the merchant name"),
        },
        extractor=ExtractorCascade(slm="inference", from_="$.body_text"),
    )
    gate = _gate(spec, catalog={"purchase": {"amount": "number", "merchant": "string"}})
    env = gate.normalize({"body_text": "Paid $45.00 to Acme Corp."}, ingested_at=NOW)
    assert env.fields == {}
    assert env.unextracted == {}
    assert env.extracted == {}
    assert env.pending_extraction is not None
    assert set(env.pending_extraction.fields) == {"amount", "merchant"}
    assert env.pending_extraction.text == "Paid $45.00 to Acme Corp."


def test_fallback_pending_only_if_empty():
    # path-else-extract (ADR 0001): a record whose path resolves is fully
    # deterministic and never marked pending; one that doesn't does.
    spec = NormalizeSpec(
        mode=NormalizeMode.declarative,
        type="email",
        fields={"important": FieldSource(path="$.labels.important", fallback_extract="important?")},
        extractor=ExtractorCascade(slm="inference", from_="$.body"),
    )
    gate = _gate(spec, catalog={"email": {"important": "string"}})
    resolved = gate.normalize({"labels": {"important": "yes"}, "body": "irrelevant"}, ingested_at=NOW)
    assert resolved.fields == {"important": "yes"}
    assert resolved.unextracted == {}
    assert resolved.pending_extraction is None
    unresolved = gate.normalize({"body": "please read soon"}, ingested_at=NOW)
    assert unresolved.fields == {}
    assert unresolved.unextracted == {}
    assert unresolved.pending_extraction is not None
    assert unresolved.pending_extraction.fields == ["important"]
    assert unresolved.pending_extraction.text == "please read soon"


def test_custom_mode_never_reaches_the_gate():
    spec = NormalizeSpec(mode=NormalizeMode.custom, handler="pkg.mod:fn")
    with pytest.raises(ValueError, match="custom"):
        _gate_bypassing_load(spec)


def test_invalid_jsonpath_at_construction():
    # Refused at load too; the unvalidated spec reaches the gate's own check.
    spec = NormalizeSpec.model_construct(mode=NormalizeMode.passthrough, type="obs", timestamp_from="$..[")
    with pytest.raises(ValueError, match="JSONPath"):
        _gate_bypassing_load(spec)


# --- envelope mode: validate, never build ----------------------------------------


def _envelope_gate() -> NormalizeGate:
    return _gate(
        NormalizeSpec(mode=NormalizeMode.envelope),
        catalog={"loan_record": {}},
        name="loan-feed",
    )


def _tap_record(**overrides) -> dict:
    record = {
        "id": "019f4ce4-8e70",
        "type": "loan_record",
        "timestamp": "2026-07-10T16:52:48.500Z",
        "timestamp_imputed": False,
        "fields": {"turns": 1},
        "tags": [],
        "raw_ref": "/tmp/rollout.jsonl",
    }
    record.update(overrides)
    return {k: v for k, v in record.items() if v is not ...}


def test_envelope_mode_overwrites_owned():
    env = _envelope_gate().normalize(
        _tap_record(source="tap-lies", ingested_at="1999-01-01T00:00:00Z"), ingested_at=NOW
    )
    assert env.unextracted == {}  # envelope mode never extracts
    assert env.source == "loan-feed"  # engine-owned, tap value overwritten
    assert env.ingested_at == NOW
    assert env.id == "019f4ce4-8e70"
    assert env.timestamp == datetime(2026, 7, 10, 16, 52, 48, 500000, tzinfo=timezone.utc)
    assert env.timestamp_imputed is False
    assert env.fields == {"turns": 1}


def test_envelope_mode_tap_imputed_flag():
    env = _envelope_gate().normalize(_tap_record(timestamp_imputed=True), ingested_at=NOW)
    assert env.timestamp_imputed is True
    env = _envelope_gate().normalize(_tap_record(timestamp_imputed=...), ingested_at=NOW)
    assert env.timestamp_imputed is False  # tap-owned, default false


@pytest.mark.parametrize(
    "overrides, reason",
    [
        ({"type": "undeclared_type"}, "catalog"),
        ({"id": ""}, "non-empty"),
        ({"id": ...}, "non-empty"),
        ({"timestamp": ...}, "timestamp"),
        ({"timestamp": "2026-07-10T16:52:48"}, "timezone-aware"),  # naive: tap bug
        ({"timestamp": "garbage"}, "timezone-aware"),
        ({"summary": "a frozen summary"}, "unknown"),  # unknown keys are loud, not lossy
    ],
)
def test_envelope_mode_rejections(overrides, reason):
    with pytest.raises(GateRejection, match=reason):
        _envelope_gate().normalize(_tap_record(**overrides), ingested_at=NOW)


_MODEL_FILLED_KEYS = {
    "extracted": {"amount": "paid $5"},
    "unextracted": {"amount": "no model this cycle"},
    "unextracted_reason": {"amount": "no_model"},
    "pending_extraction": {"fields": ["amount"], "text": "paid $5"},
}


@pytest.mark.parametrize("key", sorted(_MODEL_FILLED_KEYS))
def test_envelope_mode_refuses_loom_key(key):
    # A tap must never claim checked provenance -- `_validate_envelope`
    # used to accept every Envelope field and silently drop these three
    # (the "loud, not lossy" rule above says refuse). Fails if the refusal is removed.
    with pytest.raises(GateRejection, match=rf"\['{key}'\].*never by a tap"):
        _envelope_gate().normalize(_tap_record(**{key: _MODEL_FILLED_KEYS[key]}), ingested_at=NOW)


def test_refused_keys_are_envelope_fields():
    # A rename in the contract must not leave a stale name here (a tap sending the
    # new one would pass), and a key added to the set needs its own refusal case.
    assert _ENGINE_KEYS == set(_MODEL_FILLED_KEYS)
    assert _ENGINE_KEYS <= set(Envelope.model_fields)


def test_envelope_mode_rejects_non_object():
    with pytest.raises(GateRejection):
        _envelope_gate().normalize("not-a-dict", ingested_at=NOW)


def test_envelope_mode_rejects_bad_fields():
    # Keystone keys can be right while the body is garbage; Envelope validation
    # must still refuse it (as a GateRejection, not a raw pydantic error).
    with pytest.raises(GateRejection, match="envelope shape invalid"):
        _envelope_gate().normalize(_tap_record(fields="not-a-dict"), ingested_at=NOW)


# --- singer reader ---------------------------------------------------------------


def test_iter_singer_records_only():
    lines = [
        '{"type": "SCHEMA", "stream": "s", "schema": {}}',
        '{"type": "RECORD", "stream": "s", "record": {"id": "1"}}',
        "",
        '{"type": "RECORD", "stream": "other", "record": {"id": "2"}}',
        '{"type": "STATE", "value": {}}',
    ]
    assert list(iter_singer_records(lines)) == [{"id": "1"}, {"id": "2"}]
    assert list(iter_singer_records(lines, stream="s")) == [{"id": "1"}]


def _refusal_cases():
    keyed = _gate(NormalizeSpec(
        mode=NormalizeMode.passthrough, type="obs",
        identity=IdentitySpec(strategy=IdentityStrategy.natural_key, key=["$.host"]),
    ))
    typed = _gate(NormalizeSpec(mode=NormalizeMode.passthrough, type_from="$.kind"), catalog={"build_result": {}})
    plain = _gate(NormalizeSpec(mode=NormalizeMode.passthrough, type="obs"))
    tap = _envelope_gate()
    return {
        RefusalReason.not_an_object: [(plain, [1, 2]), (tap, "x")],
        RefusalReason.engine_key: [(tap, _tap_record(unextracted_reason={"amount": "no_model"}))],
        RefusalReason.unknown_key: [(tap, _tap_record(summary="a frozen summary"))],
        RefusalReason.id_missing: [(tap, _tap_record(id="")), (keyed, {"n": 1})],
        RefusalReason.type_unresolved: [(typed, {"kind": None})],
        RefusalReason.type_not_in_catalog: [(typed, {"kind": "undeclared"}), (tap, _tap_record(type="other"))],
        RefusalReason.timestamp_invalid: [(tap, _tap_record(timestamp=...)), (tap, _tap_record(timestamp="2026-07-10T16:52:48"))],
        RefusalReason.shape_invalid: [(tap, _tap_record(fields="not-a-dict"))],
    }


@pytest.mark.parametrize("kind", list(RefusalReason))
def test_each_refusal_has_its_kind(kind):
    cases = _refusal_cases()[kind]

    for gate, record in cases:
        with pytest.raises(GateRejection) as refused:
            gate.normalize(record, ingested_at=NOW)
        assert refused.value.kind is kind and str(refused.value)  # the text stays beside the closed reason

"""Tests for `loom.signals` — the signal shape over the observation seam.

One behavior per test, written and run one at a time (worker protocol). Each
covers a DoD line: closed vocabulary, Envelope projection both directions,
malformed-input rejection, and the ack fold.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from loom.contracts.envelope import Envelope
from loom.signals import (
    SIGNAL_SOURCE,
    Signal,
    SignalError,
    SignalKind,
    fold_acks,
    from_envelope,
    to_envelope,
)

_TS = datetime(2026, 8, 1, 12, 0, 0, tzinfo=timezone.utc)


def _signal(**overrides) -> Signal:
    fields = {
        "kind": SignalKind.note,
        "from": "lead-a",
        "to": "lead-b",
        "correlation_id": "corr-1",
        "body": {"text": "hello"},
        "timestamp": _TS,
    }
    fields.update(overrides)
    return Signal.model_validate(fields)


def test_signal_kind_vocabulary_is_closed():
    assert {k.value for k in SignalKind} == {"signal.note", "signal.ask", "signal.ack"}
    with pytest.raises(ValueError):
        SignalKind("signal.bogus")


def test_to_envelope_keystone_and_fields():
    signal = _signal()
    envelope = to_envelope(signal)

    assert isinstance(envelope, Envelope)
    assert envelope.type == "signal.note"
    assert envelope.source == SIGNAL_SOURCE
    assert envelope.timestamp == _TS
    assert envelope.timestamp_imputed is False
    assert envelope.fields == {
        "from": "lead-a",
        "to": "lead-b",
        "correlation_id": "corr-1",
        "body": {"text": "hello"},
    }
    # kind is never duplicated into fields — it lives only as Envelope.type.
    assert "kind" not in envelope.fields


def test_to_envelope_id_deterministic_dedup():
    a = to_envelope(_signal())
    b = to_envelope(_signal())
    assert a.id == b.id  # same declared fields -> same id (retry-safe dedup, ADR 0001)

    different = to_envelope(_signal(body={"text": "different"}))
    assert different.id != a.id


@pytest.mark.parametrize(
    "overrides",
    [
        {"from": "someone-else"},
        {"to": "someone-else"},
        {"correlation_id": "corr-99"},
        {"kind": SignalKind.ask},
        {"timestamp": _TS.replace(hour=13)},
        {"body": {"text": "different"}},
    ],
    ids=["from", "to", "correlation_id", "kind", "timestamp", "body"],
)
def test_to_envelope_id_every_keystone(overrides):
    """Each of the six fields the id is derived from must independently move
    the id -- a natural key that silently ignores one contributing field
    would let two distinct signals (e.g. same sender/kind/time, different
    `to`/`correlation_id`) collapse onto the same `(source, id)` row, exactly
    the corruption `adapters/gate.py` names a natural key exists to prevent.
    Lead B finding: the prior single-field (`body`-only) check could
    not catch that class of regression."""
    baseline = to_envelope(_signal())
    varied = to_envelope(_signal(**overrides))
    assert varied.id != baseline.id


def test_from_envelope_inverts_to_envelope():
    signal = _signal(kind=SignalKind.ask)
    envelope = to_envelope(signal)
    round_tripped = from_envelope(envelope)
    assert round_tripped == signal


def test_from_envelope_rejects_bad_type():
    envelope = Envelope(
        id="x",
        source="not-signals",
        type="bank_transaction",
        timestamp=_TS,
        ingested_at=_TS,
        fields={"from": "a", "to": "b", "correlation_id": "c"},
    )
    with pytest.raises(SignalError, match="is not a signal kind"):
        from_envelope(envelope)


def test_from_envelope_missing_field():
    envelope = Envelope(
        id="x",
        source=SIGNAL_SOURCE,
        type="signal.note",
        timestamp=_TS,
        ingested_at=_TS,
        fields={"from": "a"},  # missing 'to' and 'correlation_id'
    )
    with pytest.raises(SignalError, match="malformed signal envelope"):
        from_envelope(envelope)


def test_signal_rejects_empty_correlation():
    with pytest.raises(ValidationError):
        _signal(correlation_id="")


def test_signal_rejects_unknown_field():
    with pytest.raises(ValidationError):
        Signal.model_validate(
            {
                "kind": SignalKind.note,
                "from": "lead-a",
                "to": "lead-b",
                "correlation_id": "corr-1",
                "timestamp": _TS,
                "summary": "not allowed",  # ADR 0001: no summary field, ever
            }
        )


def test_fold_acks_splits_acked_from_unacked():
    asked = to_envelope(_signal(kind=SignalKind.ask, correlation_id="corr-asked"))
    noted = to_envelope(_signal(kind=SignalKind.note, correlation_id="corr-unacked"))
    ack = to_envelope(
        _signal(kind=SignalKind.ack, correlation_id="corr-asked", body={})
    )

    result = fold_acks([asked, noted, ack])

    assert result.acked == [asked]
    assert result.unacked == [noted]


def test_fold_acks_excludes_ack_envelopes():
    ack = to_envelope(_signal(kind=SignalKind.ack, correlation_id="corr-1"))
    result = fold_acks([ack])
    assert result.acked == []
    assert result.unacked == []


def test_fold_acks_is_order_independent():
    asked = to_envelope(_signal(kind=SignalKind.ask, correlation_id="corr-asked"))
    ack = to_envelope(_signal(kind=SignalKind.ack, correlation_id="corr-asked"))

    forward = fold_acks([asked, ack])
    backward = fold_acks([ack, asked])

    assert forward.acked == backward.acked == [asked]
    assert forward.unacked == backward.unacked == []

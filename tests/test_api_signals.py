"""`GET /signals` — the typed projection an addressee reads its own
traffic through. Every test fabricates state through a *writing*
`SqliteStorageBackend` first, then serves it with a *read-only* one — the
same Watch `test_api_observations.py` follows.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from loom.contracts import (
    Bundle,
    Envelope,
    OnConflict,
)
from loom.signals import Signal, SignalKind, to_envelope

from .support import make_bundle, read_only_storage, reader_client
from .parse_cache import parsed_once  # noqa: F401  (a fixture)

_T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _bundle(**overrides) -> Bundle:
    return make_bundle("signals-test-agent", **overrides)


def _signal(**overrides) -> Signal:
    fields = {
        "kind": SignalKind.note,
        "from": "lead-a",
        "to": "lead-b",
        "correlation_id": "corr-1",
        "body": {"text": "hello"},
        "timestamp": _T0,
    }
    fields.update(overrides)
    return Signal.model_validate(fields)


@pytest.fixture
def bundle() -> Bundle:
    return _bundle()


def test_returns_addressee_signals(reader_client, read_only_storage):
    writer, _ = read_only_storage
    writer.write_envelope(to_envelope(_signal(to="lead-b")), OnConflict.update)

    with reader_client() as c:
        resp = c.get("/signals", params={"to": "lead-b"})

    assert resp.status_code == 200
    body = resp.json()
    assert len(body) == 1
    assert body[0]["to"] == "lead-b"
    assert body[0]["from"] == "lead-a"
    assert body[0]["kind"] == "signal.note"
    assert body[0]["correlation_id"] == "corr-1"
    assert body[0]["acked"] is False


# (id, signals written, the query, the correlation ids it returns)
_QUERIES = [
    ("other_addressee", [dict(to="lead-b"), dict(to="lead-c", correlation_id="corr-2")],
     {"to": "lead-b"}, ["corr-1"]),
    ("kind", [dict(kind=SignalKind.ask, to="lead-b", correlation_id="corr-ask"),
              dict(kind=SignalKind.note, to="lead-b", correlation_id="corr-note")],
     {"to": "lead-b", "kind": "signal.ask"}, ["corr-ask"]),
    ("correlation_id", [dict(to="lead-b", correlation_id="corr-x"),
                        dict(to="lead-b", correlation_id="corr-y")],
     {"to": "lead-b", "correlation_id": "corr-x"}, ["corr-x"]),
    # A legitimate addressee holding a CEL-meaningful character (`'`) round-trips
    # through the escaping helper.
    ("single_quote", [dict(to="o'brien", correlation_id="corr-quote")],
     {"to": "o'brien"}, ["corr-quote"]),
    # CEL-injection safety: a value crafted to break out of its own string literal
    # must not leak another addressee's signals.
    ("quote_cannot_escape", [dict(to="victim", correlation_id="corr-victim")],
     {"to": "attacker' || fields.to == 'victim"}, []),
    # Regression: a CEL single-quoted literal cannot span lines, so a raw `\n` byte
    # (an ordinary `?to=a%0Ab` over HTTP) ended the literal early and 500'd;
    # `_cel_string_literal` must escape it, not just quote/backslash.
    ("newline", [dict(to="a\nb", correlation_id="corr-newline")],
     {"to": "a\nb"}, ["corr-newline"]),
]


@pytest.mark.parametrize(
    ("signals", "query", "expected"), [c[1:] for c in _QUERIES], ids=[c[0] for c in _QUERIES]
)
def test_signals_query_filters(reader_client, read_only_storage, signals, query, expected):
    writer, _ = read_only_storage
    for fields in signals:
        writer.write_envelope(to_envelope(_signal(**fields)), OnConflict.update)

    with reader_client() as c:
        resp = c.get("/signals", params=query)

    assert resp.status_code == 200
    assert [row["correlation_id"] for row in resp.json()] == expected


def test_acked_true_on_ack_reply(reader_client, read_only_storage):
    """The union-fold's reason for existing: an ack conventionally replies to
    the original *sender*, not the addressee's own inbox (`to="lead-a"` here,
    reversed from the ask's `to="lead-b"`) — this route must still fold it in
    (module docstring)."""
    writer, _ = read_only_storage
    writer.write_envelope(
        to_envelope(_signal(kind=SignalKind.ask, to="lead-b", correlation_id="corr-asked")),
        OnConflict.update,
    )
    writer.write_envelope(
        to_envelope(
            _signal(
                kind=SignalKind.ack,
                **{"from": "lead-b"},
                to="lead-a",  # reversed: reply-addressed back to the original sender
                correlation_id="corr-asked",
                body={},
            )
        ),
        OnConflict.update,
    )

    with reader_client() as c:
        resp = c.get("/signals", params={"to": "lead-b"})

    assert resp.status_code == 200
    body = resp.json()
    assert [row["correlation_id"] for row in body] == ["corr-asked"]
    assert body[0]["acked"] is True


def test_acked_param_filters_state(reader_client, read_only_storage):
    writer, _ = read_only_storage
    writer.write_envelope(
        to_envelope(_signal(kind=SignalKind.ask, to="lead-b", correlation_id="corr-acked")),
        OnConflict.update,
    )
    writer.write_envelope(
        to_envelope(
            _signal(kind=SignalKind.ack, to="lead-b", correlation_id="corr-acked", body={})
        ),
        OnConflict.update,
    )
    writer.write_envelope(
        to_envelope(_signal(kind=SignalKind.note, to="lead-b", correlation_id="corr-unacked")),
        OnConflict.update,
    )

    with reader_client() as c:
        acked_only = c.get("/signals", params={"to": "lead-b", "acked": "true"}).json()
        unacked_only = c.get("/signals", params={"to": "lead-b", "acked": "false"}).json()
        both = c.get("/signals", params={"to": "lead-b"}).json()

    assert [row["correlation_id"] for row in acked_only] == ["corr-acked"]
    assert [row["correlation_id"] for row in unacked_only] == ["corr-unacked"]
    assert {row["correlation_id"] for row in both} == {"corr-acked", "corr-unacked"}


def test_malformed_row_skipped(reader_client, read_only_storage):
    """A row that matches `type`/`fields.to` but does not decode as a `Signal`
    (missing `correlation_id`) is a data-integrity issue upstream, not the
    caller's fault -- skipped so the rest of the page still returns (Watch)."""
    writer, _ = read_only_storage
    writer.write_envelope(to_envelope(_signal(to="lead-b")), OnConflict.update)
    writer.write_envelope(
        Envelope(
            id="malformed-1",
            source="signals",
            type="signal.note",
            timestamp=_T0,
            ingested_at=_T0,
            fields={"to": "lead-b", "from": "someone"},  # missing correlation_id
        ),
        OnConflict.update,
    )

    with reader_client() as c:
        resp = c.get("/signals", params={"to": "lead-b"})

    assert resp.status_code == 200
    body = resp.json()
    assert [row["correlation_id"] for row in body] == ["corr-1"]


@pytest.mark.parametrize(
    "char",
    [chr(i) for i in range(0x00, 0x20)] + ["\x7f", " ", " ", ""],
    ids=lambda ch: f"U+{ord(ch):04X}",
)
def test_addressee_control_chars(reader_client, read_only_storage, char):
    """Broader than the bounce's own repro: every ASCII control character
    (0x00-0x1F, DEL) plus the unicode line-separator lookalikes a future CEL
    grammar change could plausibly treat as a line break -- not just `\\n`,
    per the coordinator's own warning not to take one repro as the complete
    set."""
    writer, _ = read_only_storage
    addressee = f"a{char}b"
    writer.write_envelope(
        to_envelope(_signal(to=addressee, correlation_id="corr-ctrl")), OnConflict.update
    )

    with reader_client() as c:
        resp = c.get("/signals", params={"to": addressee})

    assert resp.status_code == 200
    body = resp.json()
    assert [row["correlation_id"] for row in body] == ["corr-ctrl"]


def test_empty_inbox_empty_200(reader_client):
    with reader_client() as c:
        resp = c.get("/signals", params={"to": "nobody-has-written-anything"})
    assert resp.status_code == 200
    assert resp.json() == []


def test_non_positive_limit_4xx(reader_client):
    # Mirrors observations.py: the route deliberately does not re-validate
    # limit positivity (backend is the one authority) -- proves the
    # backend's ObservationQueryError still surfaces as a 4xx, not a 500.
    with reader_client() as c:
        resp = c.get("/signals", params={"to": "lead-b", "limit": 0})
    assert 400 <= resp.status_code < 500


def test_missing_to_param_is_a_4xx(reader_client):
    with reader_client() as c:
        resp = c.get("/signals")
    assert 400 <= resp.status_code < 500

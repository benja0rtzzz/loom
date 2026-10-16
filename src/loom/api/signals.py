"""``GET /signals`` — the typed projection over the observation log an
addressee reads its own traffic through.

A signal is an Envelope: no new table, no write endpoint,
delivery state derived on every read, never stored (``fold_acks``, ADR 0007
level 2). Rows are ``Signal`` projections, not raw Envelopes — an addressee
wants from/to/kind/correlation_id/body/timestamp plus derived ``acked``, not
Envelope's adapter-facing plumbing.

An ack's own addressing is undecided at the vocabulary layer, so this route
folds the safer superset: signals sent *to* the caller
plus acks the caller itself sent (any ``to``) — acked state comes out right
under either addressing convention a writer picks. ``build_router(storage)``
mirrors ``observations.py``: closes over the caller-owned ``storage``
instance, not a module-level router.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from ..contracts.envelope import Envelope
from ..signals import SignalError, SignalKind, fold_acks, from_envelope
from ..storage.backend import ObservationQueryError, StorageBackend
from .observations import DEFAULT_LIMIT, MAX_LIMIT

__all__ = ["build_router", "SignalView"]

# Every declared signal type, ORed — restricts the scan to signal-shaped rows
# before `from_envelope` ever runs (Watch: the log can hold non-signal
# envelopes; this is a closed, non-caller-supplied vocabulary, so the clause
# is built from literal enum values, not through the escaping helper below).
_ANY_SIGNAL_TYPE = "(" + " || ".join(f"type == '{k.value}'" for k in SignalKind) + ")"


class SignalView(BaseModel):
    """One signal as a `/signals` reader sees it: `Signal`'s own fields plus
    the `acked` state this route derives (never stored)."""

    model_config = ConfigDict(populate_by_name=True)

    id: str
    kind: SignalKind
    from_: str = Field(alias="from")
    to: str
    correlation_id: str
    body: dict[str, Any]
    timestamp: datetime
    acked: bool


# CEL's single-quoted STRING_LIT (celpy's cel.lark) matches an unescaped
# char via `.`, which — like Python's `re` — never matches a raw `\n`
# (DOTALL off): an addressee containing a literal newline (an ordinary
# `?to=a%0Ab` over HTTP) terminated the literal early and failed to compile
# (a previously bounced, unprobed claim). Every control char maps to the grammar's
# own named escape where one exists, else a `\xHH` hex escape — verified
# against the full 0-255 byte range plus several unicode line-separator
# lookalikes (U+2028/2029/0085), not just `\n` (same shortcut that caused
# the bounce).
_CEL_NAMED_ESCAPES = {
    "\\": "\\\\",
    "'": "\\'",
    "\a": "\\a",
    "\b": "\\b",
    "\f": "\\f",
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
    "\v": "\\v",
}


def _cel_string_literal(value: str) -> str:
    """Escape ``value`` as a single-quoted CEL string literal so *any* input
    string produces a syntactically valid literal (see the control-char note
    above). The one place this module builds a CEL fragment from
    caller-supplied (not bundle-declared) input; celpy still renders the
    final verdict (ADR 0004), this only keeps the literal from breaking out
    of its quotes or its own line."""
    out = []
    for ch in value:
        if ch in _CEL_NAMED_ESCAPES:
            out.append(_CEL_NAMED_ESCAPES[ch])
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\x{ord(ch):02x}")
        else:
            out.append(ch)
    return "'" + "".join(out) + "'"


def _build_filter(to: str, kind: SignalKind | None, correlation_id: str | None) -> str:
    """The addressee's inbox: signals with ``fields.to == to``, unioned with
    ``to``'s own outgoing acks (``type == signal.ack && fields.from == to``)
    so `fold_acks` sees them regardless of an ack's own addressing (module
    docstring). ``kind``/``correlation_id`` narrow further when given —
    earned their place from real mailbox usage (both load-bearing in
    live traffic), not added for symmetry with ``/observations``."""
    to_lit = _cel_string_literal(to)
    ack_type_lit = _cel_string_literal(SignalKind.ack.value)
    clauses = [
        _ANY_SIGNAL_TYPE,
        f"(fields.to == {to_lit} || (type == {ack_type_lit} && fields.from == {to_lit}))",
    ]
    if kind is not None:
        clauses.append(f"type == {_cel_string_literal(kind.value)}")
    if correlation_id is not None:
        clauses.append(f"fields.correlation_id == {_cel_string_literal(correlation_id)}")
    return " && ".join(clauses)


def build_router(storage: StorageBackend) -> APIRouter:
    """One route, closed over ``storage`` — the same caller-owned instance
    ``create_app`` was handed; this router never closes it."""
    router = APIRouter()

    @router.get("/signals", response_model=list[SignalView])
    def list_signals(
        to: str = Query(..., min_length=1, description="Addressee reading its own inbox."),
        kind: SignalKind | None = Query(None),
        correlation_id: str | None = Query(None),
        acked: bool | None = Query(None, description="Filter to acked/unacked; omit for both."),
        limit: int = Query(DEFAULT_LIMIT, le=MAX_LIMIT),
    ) -> list[SignalView]:
        # `limit`'s lower bound is deliberately NOT enforced here (`gt=`
        # omitted) — mirrors `observations.py`: a non-positive limit reaches
        # `query_observations` and comes back as the backend's own
        # `ObservationQueryError`, the one authority on that check.
        try:
            page = storage.query_observations(
                select=["id", "source", "type", "timestamp", "ingested_at", "fields"],
                filter=_build_filter(to, kind, correlation_id),
                limit=limit,
            )
        except ObservationQueryError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        # No CELParseError catch: `_build_filter` composes only literals
        # `_cel_string_literal` escapes -- and that helper is complete (every
        # control char maps to a named or `\xHH` escape, not just quote/
        # backslash; see its docstring and tests/test_api_signals.py), so any
        # `str` produces a syntactically valid literal. A parse failure here
        # is therefore a bug in this module, not a client mistake, and should
        # fail loudly (CLAUDE.md: tolerate at the boundary, fail loudly
        # inside), not be laundered into a 4xx.

        envelopes = [
            Envelope(
                id=row["id"],
                source=row["source"],
                type=row["type"],
                timestamp=row["timestamp"],
                ingested_at=row["ingested_at"],
                fields=row["fields"],
            )
            for row in page.rows
        ]
        acked_ids = {e.id for e in fold_acks(envelopes).acked}

        out: list[SignalView] = []
        for envelope in envelopes:
            if envelope.type == SignalKind.ack.value:
                continue  # an outgoing ack fetched only to fold; never an inbox row itself
            try:
                signal = from_envelope(envelope)
            except SignalError:
                # A malformed signal-shaped row is a data-integrity issue
                # upstream, not this reader's fault or the caller's — skip it
                # rather than fail the whole page (Watch: decided deliberately,
                # probed in tests/test_api_signals.py).
                continue
            is_acked = envelope.id in acked_ids
            if acked is not None and is_acked != acked:
                continue
            out.append(
                SignalView(
                    id=envelope.id,
                    kind=signal.kind,
                    from_=signal.from_,
                    to=signal.to,
                    correlation_id=signal.correlation_id,
                    body=signal.body,
                    timestamp=signal.timestamp,
                    acked=is_acked,
                )
            )
        return out

    return router

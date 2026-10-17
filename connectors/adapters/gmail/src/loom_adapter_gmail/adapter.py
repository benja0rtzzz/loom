"""``GmailAdapter`` — an in-app, ``transport: host`` ``Adapter`` (ADR 0012) that
lists and fetches Gmail messages over the Gmail REST API and feeds each one,
as a raw record, through Loom's generic ``NormalizeGate`` (ADR 0001).

Built for a host that can't spawn a subprocess (an iPhone app, PEP 730) —
the adapters charter has why that rules out a
Singer tap here. ``transport: host`` honors no bundle ``options``, so the
query, token callable and state path are constructor arguments the host
supplies directly, never bundle config.

The token callable is called fresh per request, never stored. The cursor
(newest Gmail ``internalDate`` seen) persists at a host-given state path,
the ``SingerAdapter`` state-dir pattern; identity is the bundle's own
``normalize.identity`` natural key on the message id, so this adapter's
cursor filter and the observation log's own dedup both guard a restart.
"""

from __future__ import annotations

import base64
import codecs
import copy
import inspect
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from datetime import datetime, timezone
from email.message import Message
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import httpx
from loom.adapters import GateRejection, NormalizeGate
from loom.contracts import Adapter, AdapterConfig, Envelope, IdentityStrategy, Transport

from .errors import GmailKeyRefused, refusal_kind

__all__ = ["GmailAdapter"]

_log = logging.getLogger(__name__)

_API_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"

TokenProvider = Callable[[], Awaitable[str]]
HostValues = Callable[[dict[str, Any]], Mapping[str, Any] | None | Awaitable[Mapping[str, Any] | None]]


class _TextExtractingParser(HTMLParser):
    """Strips tags, keeps text -- standard library only (SCOPE: no new parser
    dependency). Good enough for reading an HTML email as plain text; it is
    not an HTML sanitizer and makes no such claim."""

    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self._parts.append(data)

    def text(self) -> str:
        return "".join(self._parts)


def _html_to_text(html: str) -> str:
    parser = _TextExtractingParser()
    parser.feed(html)
    return parser.text()


def _decode_body_data(data: str, charset: str = "utf-8") -> str:
    """Gmail's ``body.data`` is unpadded base64url; pad it back out before
    decoding. Undecodable bytes are replaced, never raised -- a malformed
    body degrades to an empty/partial string, it does not drop the message.
    A charset that cannot decode reads as UTF-8: a sender's label never raises."""
    padded = data + "=" * (-len(data) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded)
    except ValueError:
        return ""
    try:
        return raw.decode(charset, errors="replace")
    except (LookupError, ValueError):  # a label with no text codec, or one that cannot decode
        return raw.decode("utf-8", errors="replace")


def _charset(part: dict[str, Any]) -> str:
    """The charset a part declares. A part's ``body.data`` is taken as already undone
    from its Content-Transfer-Encoding (quoted-printable, base64), so the charset is
    all that is left to honor. Undeclared, unknown or any ascii alias reads as UTF-8."""
    message = Message()
    message["Content-Type"] = _header(part.get("headers") or [], "Content-Type")
    try:
        codec = codecs.lookup(message.get_content_charset() or "utf-8").name
    except (LookupError, ValueError):  # an unknown label, or a NUL in it
        return "utf-8"
    return "utf-8" if codec == "ascii" else codec


def _find_part(payload: dict[str, Any], mime_type: str) -> dict[str, Any] | None:
    """First part (depth-first) under ``payload`` that matches ``mime_type``
    and actually carries ``data`` -- a multipart message nests its real
    content under ``parts``, recursively (multipart/alternative inside
    multipart/mixed is common with attachments)."""
    if payload.get("mimeType") == mime_type and payload.get("body", {}).get("data"):
        return payload
    for part in payload.get("parts") or []:
        found = _find_part(part, mime_type)
        if found is not None:
            return found
    return None


def _decode_part(part: dict[str, Any]) -> str:
    return _decode_body_data(part["body"]["data"], _charset(part))


def _extract_html(payload: dict[str, Any]) -> str | None:
    """The first ``text/html`` part as decoded markup, not reduced to text."""
    part = _find_part(payload, "text/html")
    return None if part is None else _decode_part(part)


def _extract_text(payload: dict[str, Any]) -> str:
    """``text/plain`` wins when present; else the first ``text/html`` part,
    reduced to text. Neither present -> empty string (never a GateRejection
    over a bodyless message, e.g. a calendar invite with no text part)."""
    plain = _find_part(payload, "text/plain")
    if plain is not None:
        return _decode_part(plain)
    html = _extract_html(payload)
    return "" if html is None else _html_to_text(html)


def _header(headers: list[dict[str, str]], name: str) -> str:
    lowered = name.lower()
    for entry in headers:
        if entry.get("name", "").lower() == lowered:
            return entry.get("value", "")
    return ""


def _to_record(message: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """One Gmail ``messages.get`` response -> (raw record, internal_date_ms).
    The record is handed to ``NormalizeGate`` unmapped -- which fields become
    ``Envelope.fields`` is the bundle's ``normalize`` spec, not this adapter's
    call (CLAUDE.md: core/bundle discriminator)."""
    payload = message.get("payload", {}) or {}
    headers = payload.get("headers") or []
    internal_date_ms = int(message.get("internalDate", 0) or 0)
    internal_date = datetime.fromtimestamp(internal_date_ms / 1000, tz=timezone.utc)
    record = {
        "id": message["id"],
        "thread_id": message.get("threadId"),
        "label_ids": list(message.get("labelIds") or []),
        "snippet": message.get("snippet", ""),
        "subject": _header(headers, "Subject"),
        "from": _header(headers, "From"),
        "to": _header(headers, "To"),
        "internal_date": internal_date.isoformat(),
        "text": _extract_text(payload),
    }
    return record, internal_date_ms


# A keystone path that stays off `host`: a plain field chain whose first name is not `host`.
# Anything else (`$..id`, `$.*`, `$['host'].id`) cannot be shown to avoid the hook's values.
_PLAIN_PATH = re.compile(r"^\$(?:\.(?P<head>[A-Za-z_][\w-]*)|\[\d+\])(?:\.[A-Za-z_][\w-]*|\[\d+\])*$")


def _refuse_host_keystone(config: AdapterConfig) -> None:
    """With a hook, the keystone (id, timestamp, type) must not read the hook's
    values (ADR 0001 rule 4), and the id must not hash them: refused at
    construction, since only this adapter knows its record layout."""
    spec = config.normalize
    if spec is None:
        return
    if spec.identity.strategy is IdentityStrategy.content:
        raise ValueError(
            f"adapter '{config.name}': identity strategy 'content' hashes the whole record, "
            "the hook's values included; declare natural_key"
        )
    paths = {"identity.key": spec.identity.key, "timestamp_from": [spec.timestamp_from], "type_from": [spec.type_from]}
    for where, expressions in paths.items():
        for expression in filter(None, expressions):
            match = _PLAIN_PATH.match(expression)
            if match is None or match.group("head") == "host":
                raise ValueError(
                    f"adapter '{config.name}': {where} {expression!r} may read the hook's values "
                    "(under 'host'); a keystone path is a plain field chain such as '$.id'"
                )


class GmailAdapter(Adapter):
    """Lists messages matching ``query`` (plus a cursor term once one exists),
    fetches each in full, and yields one ``Envelope`` per message via the
    normalize gate.

    Constructor arguments (all host-supplied; ``transport: host`` reads no
    bundle ``options`` -- ADR 0012):
        - ``config`` -- an ``AdapterConfig`` with ``transport=Transport.host``
          and the bundle's declared ``normalize``/``catalog``.
        - ``token`` -- async callable returning a fresh access token; called
          once per HTTP request, never stored (the host owns refresh). What it
          raises propagates unchanged from ``fetch()`` and ``healthcheck()``;
          a key Google refuses raises ``GmailKeyRefused`` from both.
        - ``query`` -- Gmail search syntax (``options.query`` in the issue's
          language); may be empty. Every ``messages.list`` call carries a
          ``q`` param regardless -- the configured query plus, once a cursor
          exists, an ``after:<epoch-seconds>`` term.
        - ``state_path`` -- required: where the cursor (newest ``internalDate``
          seen) persists between calls. No default: a relative path inside an
          app sandbox would land somewhere unwritable or unexpected, so the host
          names it (on iOS, inside Application Support).
        - ``client`` -- an ``httpx.AsyncClient``; defaults to one this
          instance owns, pointed at the real Gmail API. Tests inject one
          built with ``transport=httpx.MockTransport(...)`` -- no real
          mailbox is ever contacted by this package's own tests.
        - ``host_values`` -- optional hook, sync or async, called once per new
          message with a deep copy of its raw record (``id``, ``thread_id``,
          ``label_ids``, ``snippet``, ``subject``, ``from``, ``to``,
          ``internal_date``, ``text``) plus ``html``: the message's HTML part as
          decoded markup, ``None`` without one. ``text`` is plain, else HTML
          reduced to text; every part is decoded for its charset. The stored
          record never gains ``html``. The hook returns a mapping or ``None``;
          what it returns lands in the record under ``host``, so a bundle
          field reads it as ``path: $.host.<key>``, with ``fallback_extract``
          firing for a key it left out, set to ``None`` or blanked. A value
          is a ``str``, ``int``, ``float`` or ``bool``; any other type is a
          ``TypeError`` naming the key. The values are the host's trusted
          deterministic reads: they skip ADR 0001 rule 8's check against ``text``.
          The keystone is never the hook's: its values live under ``host``, and
          with a hook the constructor refuses a keystone path (``identity.key``,
          ``timestamp_from``, ``type_from``) that is not a plain field chain
          outside ``host`` (``$.id``), and ``identity.strategy: content``,
          whose hash would take in the hook's values. With no hook, or nothing
          returned, the record is unchanged. A hook that raises is the host's
          bug and propagates unchanged from ``fetch()`` (the cursor has not
          moved, so nothing is skipped); a non-mapping reply is a ``TypeError``.
    """

    def __init__(
        self,
        config: AdapterConfig,
        *,
        token: TokenProvider,
        query: str = "",
        state_path: Path | str,
        client: httpx.AsyncClient | None = None,
        host_values: HostValues | None = None,
    ) -> None:
        if config.transport is not Transport.host:
            raise ValueError(
                f"adapter '{config.name}': GmailAdapter requires transport 'host'; "
                f"got '{config.transport.value}'"
            )
        if host_values is not None:
            _refuse_host_keystone(config)
        self.config = config
        self._token = token
        self._query = query
        self._state_path = Path(state_path).expanduser()
        self._client = client if client is not None else httpx.AsyncClient(base_url=_API_BASE)
        self._host_values = host_values
        self._gate = NormalizeGate(config)

    # --- Adapter lifecycle -------------------------------------------------------

    async def discover(self) -> dict[str, Any]:
        """Static declaration, same convention as every other adapter here —
        the catalog is bundle-pinned, not derived from a live call."""
        return dict(self.config.catalog)

    async def healthcheck(self) -> bool:
        """``True`` on a 200 from the profile endpoint; ``False`` on any other
        status or a network failure. Two things are never ``False``: a refused
        key raises ``GmailKeyRefused`` (``False`` would lose the reason), and
        whatever the host's token callable raises propagates unchanged."""
        # The token is fetched outside the `try`: a callable that refreshes over
        # httpx can raise an `httpx.HTTPError`, which must not read as "unhealthy".
        token = await self._token()
        try:
            response = await self._send("/profile", params={}, token=token)
        except httpx.HTTPError:
            return False
        return response.status_code == 200

    async def fetch(self) -> AsyncIterator[Envelope]:
        cursor = self._load_cursor()
        newest_seen = cursor
        q = self._list_query(cursor)
        page_token: str | None = None
        while True:
            params: dict[str, str] = {"q": q}
            if page_token:
                params["pageToken"] = page_token
            list_response = await self._authed_get("/messages", params=params)
            list_response.raise_for_status()
            list_payload = list_response.json()
            message_ids = [m["id"] for m in list_payload.get("messages") or []]

            for message_id in message_ids:
                detail_response = await self._authed_get(
                    f"/messages/{message_id}", params={"format": "full"}
                )
                detail_response.raise_for_status()
                message = detail_response.json()
                record, internal_date_ms = _to_record(message)

                if cursor is not None and internal_date_ms <= cursor:
                    # Already delivered last cycle -- the list's own `q` cursor
                    # term is a performance filter, not relied on for
                    # correctness; this client-side check is what actually
                    # makes a restart add nothing.
                    continue
                if newest_seen is None or internal_date_ms > newest_seen:
                    newest_seen = internal_date_ms

                host = await self._read_host_values(record, message)
                if host:
                    record["host"] = host

                try:
                    yield self._gate.normalize(record)
                except GateRejection as exc:
                    _log.warning(
                        "adapter '%s': Gmail message %s rejected by the gate: %s",
                        self.config.name,
                        message_id,
                        exc,
                    )

            page_token = list_payload.get("nextPageToken")
            if not page_token:
                break

        if newest_seen is not None and newest_seen != cursor:
            self._persist_cursor(newest_seen)

    # --- internal ------------------------------------------------------------------

    async def _read_host_values(self, record: dict[str, Any], message: dict[str, Any]) -> dict[str, Any]:
        """What the host's hook read from one message, minus what it left out
        (``None``, or a blank string): a left-out key leaves its ``path`` empty,
        so ``fallback_extract`` fires (ADR 0001 rule 3). The hook gets a copy of
        the record plus the message's ``html``, so it cannot edit what the gate
        reads. Only scalars cross: a Decimal or a container would fail the store's
        ``json.dumps`` far from its cause."""
        if self._host_values is None:
            return {}
        view = {**copy.deepcopy(record), "html": _extract_html(message.get("payload") or {})}
        returned = self._host_values(view)
        if inspect.isawaitable(returned):
            returned = await returned
        if returned is None:
            return {}
        if not isinstance(returned, Mapping):
            raise TypeError(f"host_values must return a mapping or None, not {type(returned).__name__}")
        values: dict[str, Any] = {}
        for key, value in returned.items():
            if value is None or (isinstance(value, str) and not value.strip()):
                continue
            if not isinstance(key, str):
                raise TypeError(f"host_values key {key!r} is not a string")
            if not isinstance(value, (str, int, float, bool)):
                raise TypeError(
                    f"host_values key {key!r} is a {type(value).__name__}: only str, int, float and bool pass"
                )
            values[key] = value
        return values

    def _list_query(self, cursor: int | None) -> str:
        q = self._query.strip()
        if cursor is not None:
            after_term = f"after:{cursor // 1000}"
            q = f"{q} {after_term}".strip()
        return q

    async def _authed_get(self, path: str, *, params: dict[str, str]) -> httpx.Response:
        return await self._send(path, params=params, token=await self._token())

    async def _send(self, path: str, *, params: dict[str, str], token: str) -> httpx.Response:
        """The one place every Gmail endpoint is called, so a refused key is
        named once for all of them. Any response that is not a refused key (see
        ``refusal_kind``) is returned as-is for the caller's existing handling."""
        response = await self._client.get(path, params=params, headers={"Authorization": f"Bearer {token}"})
        kind = refusal_kind(response)
        if kind is not None:
            raise GmailKeyRefused(kind)
        return response

    def _load_cursor(self) -> int | None:
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        value = raw.get("internal_date_ms") if isinstance(raw, dict) else None
        return int(value) if isinstance(value, (int, float)) else None

    def _persist_cursor(self, internal_date_ms: int) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path.with_suffix(self._state_path.suffix + ".tmp")
        tmp.write_text(json.dumps({"internal_date_ms": internal_date_ms}), encoding="utf-8")
        tmp.replace(self._state_path)  # atomic on POSIX

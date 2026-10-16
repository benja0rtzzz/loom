"""Notification delivery — the two transports ADR 0010 ships in core.

Given fired notifications (`safety/notify.py::FiredNotification`) and the owning
`Bundle`, sends each to every channel its rule names — or, when it names none, the
single default channel (`DEFAULT_NOTIFICATION_CHANNEL`; `Bundle._validate_and_derive`
guarantees at load that this always resolves to a declared channel, so this module
never re-checks). `stdout` writes one line; `webhook` POSTs the notification's JSON
shape, resolving `secret_ref` (a vault pointer, ADR 0008) as a bearer token when set.

`deliver_fired` still only returns outcomes in-memory, this module untouched;
`run_cycle` is the caller that now logs them durably, keyed to each outcome's
`notifications` row (ADR 0010 §1). Whether a failed delivery retries
within the cycle is an explicit open question; this module
attempts each channel exactly once and reports success/failure, never retries.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TextIO

import httpx

from ..contracts.bundle import (
    Bundle,
    NotificationChannel,
    NotificationTransport,
)
from ..secrets import SecretBackend, SecretResolutionError
from .notify import FiredNotification


@dataclass(frozen=True)
class ChannelDeliveryResult:
    """One channel's outcome for one fired notification. `ok=False` carries
    `error` and never raises past this module — a delivery failure degrades that
    channel, not the caller's cycle (boundary tolerance, CLAUDE.md discriminators;
    same posture as adapter secret-resolution failure, ADR 0008)."""

    rule: str
    channel: str
    transport: NotificationTransport
    ok: bool
    error: str | None = None


def _deliver_stdout(fired: FiredNotification, *, stream: TextIO) -> None:
    print(f"[{fired.severity.value}] {fired.rule}: {fired.text}", file=stream)


async def _deliver_webhook(
    fired: FiredNotification,
    channel: NotificationChannel,
    *,
    client: httpx.AsyncClient,
    secrets: SecretBackend | None,
) -> None:
    headers: dict[str, str] = {}
    if channel.secret_ref is not None:
        if secrets is None:
            raise SecretResolutionError(
                f"channel {channel.target!r} needs secret_ref {channel.secret_ref!r} "
                "resolved but no SecretBackend was supplied"
            )
        headers["Authorization"] = f"Bearer {secrets.resolve(channel.secret_ref)}"
    body = {
        "rule": fired.rule,
        "severity": fired.severity.value,
        "text": fired.text,
        "ts": fired.ts.isoformat(),
        "context": dict(fired.context),
    }
    # load-time validator guarantees both that `target` is set (webhook requires it)
    # and that it parses as an http(s) URL with the same parser (`httpx.URL`) this
    # `client.post` uses internally -- so `httpx.InvalidURL` cannot reach the catch
    # below from a bundle that loaded (bug found + fixed at load, schema-gate ruling
    # 2026-08-12; NotificationChannel._shape_by_transport, contracts/bundle.py).
    assert channel.target is not None
    response = await client.post(channel.target, json=body, headers=headers)
    response.raise_for_status()


async def deliver_fired(
    fired: Sequence[FiredNotification],
    bundle: Bundle,
    *,
    secrets: SecretBackend | None = None,
    http_client: httpx.AsyncClient | None = None,
    stream: TextIO | None = None,
) -> list[ChannelDeliveryResult]:
    """Deliver every firing in `fired` to every channel its rule resolves to
    (via rule.resolved_channels). One HTTP client is shared across all webhook deliveries in
    this call when `http_client` is omitted; the caller owns closing an injected
    client (mirrors `HttpChatTransport`'s ownership split, `inference/http.py`)."""
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=30.0)
    out_stream: TextIO = stream if stream is not None else sys.stdout
    results: list[ChannelDeliveryResult] = []
    try:
        for f in fired:
            rule = bundle.notifications[f.rule]
            for label in rule.resolved_channels():
                channel = bundle.notification_channels[label]
                try:
                    if channel.transport is NotificationTransport.stdout:
                        _deliver_stdout(f, stream=out_stream)
                    else:
                        await _deliver_webhook(f, channel, client=client, secrets=secrets)
                    results.append(
                        ChannelDeliveryResult(
                            rule=f.rule, channel=label, transport=channel.transport, ok=True
                        )
                    )
                except (httpx.HTTPError, SecretResolutionError) as e:
                    results.append(
                        ChannelDeliveryResult(
                            rule=f.rule,
                            channel=label,
                            transport=channel.transport,
                            ok=False,
                            error=str(e),
                        )
                    )
    finally:
        if owns_client:
            await client.aclose()
    return results

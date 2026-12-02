"""`safety/deliver.py` — the two ADR 0010 transports, driven by the rules that
fired. Schema-level routing rules (channel existence, stdout/webhook shape) are
`tests/test_contracts.py`'s job; this file proves the DoD: a rule naming one of
several channels delivers to only that one, a rule naming none delivers to the
default, and a webhook failure degrades to a per-channel result rather than
raising.
"""

from __future__ import annotations

import io
from datetime import datetime, timezone

import httpx
import pytest

from loom.contracts.bundle import (
    Bundle,
    NotificationChannel,
    NotificationRule,
    NotificationTransport,
    Severity,
)
from loom.safety.deliver import ChannelDeliveryResult, deliver_fired
from loom.safety.notify import FiredNotification
from loom.secrets import SecretBackend

from .support import make_bundle
from .one_certificate import one_certificate  # noqa: F401  (a fixture)

_NOW = datetime(2026, 8, 6, 12, 0, 0, tzinfo=timezone.utc)


def _bundle(**overrides) -> Bundle:
    return make_bundle(
        "deliver-test", objectives={"trivial": "1 == 1"}, directive="a terse test agent", **overrides
    )


def _fired(rule: str, *, text: str = "hello") -> FiredNotification:
    return FiredNotification(
        rule=rule, severity=Severity.warning, text=text, ts=_NOW, context={"k": "v"}
    )


def test_channels_for_default_stdout():
    rule = NotificationRule(when="1 == 1")
    assert rule.resolved_channels() == ["stdout"]


def test_channels_for_rules_own_list():
    rule = NotificationRule(when="1 == 1", channels=["ops", "console"])
    assert rule.resolved_channels() == ["ops", "console"]


@pytest.mark.asyncio
async def test_rule_one_of_two_channels():
    bundle = _bundle(
        notification_channels={
            "console": NotificationChannel(transport=NotificationTransport.stdout),
            "ops": NotificationChannel(
                transport=NotificationTransport.webhook, target="https://hooks.example/ops"
            ),
        },
        notifications={
            "overspend": NotificationRule(when="1 == 1", channels=["console"]),
        },
    )
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200)

    out = io.StringIO()
    results = await deliver_fired(
        [_fired("overspend")],
        bundle,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        stream=out,
    )
    assert results == [
        ChannelDeliveryResult(
            rule="overspend", channel="console", transport=NotificationTransport.stdout, ok=True
        )
    ]
    assert "overspend: hello" in out.getvalue()
    assert calls == []  # the 'ops' webhook was never named by the rule -- never called


@pytest.mark.asyncio
async def test_rule_webhook_posts_skips_stdout():
    bundle = _bundle(
        notification_channels={
            "console": NotificationChannel(transport=NotificationTransport.stdout),
            "ops": NotificationChannel(
                transport=NotificationTransport.webhook, target="https://hooks.example/ops"
            ),
        },
        notifications={
            "overspend": NotificationRule(when="1 == 1", channels=["ops"]),
        },
    )
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200)

    out = io.StringIO()
    results = await deliver_fired(
        [_fired("overspend")],
        bundle,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        stream=out,
    )
    assert results == [
        ChannelDeliveryResult(
            rule="overspend", channel="ops", transport=NotificationTransport.webhook, ok=True
        )
    ]
    assert out.getvalue() == ""  # 'console' was never named -- stdout never wrote
    assert len(calls) == 1
    assert calls[0].url == httpx.URL("https://hooks.example/ops")
    body = calls[0].content
    assert b'"rule":"overspend"' in body


@pytest.mark.asyncio
async def test_rule_no_channel_default_stdout():
    bundle = _bundle(notifications={"overspend": NotificationRule(when="1 == 1")})
    out = io.StringIO()
    results = await deliver_fired([_fired("overspend")], bundle, stream=out)
    assert results == [
        ChannelDeliveryResult(
            rule="overspend", channel="stdout", transport=NotificationTransport.stdout, ok=True
        )
    ]
    assert "overspend: hello" in out.getvalue()


@pytest.mark.asyncio
async def test_webhook_failure_never_raises():
    bundle = _bundle(
        notification_channels={
            "ops": NotificationChannel(
                transport=NotificationTransport.webhook, target="https://hooks.example/ops"
            )
        },
        notifications={"overspend": NotificationRule(when="1 == 1", channels=["ops"])},
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="down")

    results = await deliver_fired(
        [_fired("overspend")],
        bundle,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    assert len(results) == 1
    result = results[0]
    assert result.ok is False
    assert result.channel == "ops"
    assert result.transport is NotificationTransport.webhook
    assert "503" in result.error


class _FakeSecretBackend(SecretBackend):
    def __init__(self, values: dict[str, str]) -> None:
        self._values = values

    def resolve(self, ref: str) -> str:
        return self._values[ref]


@pytest.mark.asyncio
async def test_webhook_secret_bearer_header():
    bundle = _bundle(
        secrets={"namespaces": ["webhook"]},
        notification_channels={
            "ops": NotificationChannel(
                transport=NotificationTransport.webhook,
                target="https://hooks.example/ops",
                secret_ref="vault://webhook/token",
            )
        },
        notifications={"overspend": NotificationRule(when="1 == 1", channels=["ops"])},
    )
    seen_headers = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update(request.headers)
        return httpx.Response(200)

    secrets = _FakeSecretBackend({"vault://webhook/token": "s3cr3t"})
    results = await deliver_fired(
        [_fired("overspend")],
        bundle,
        secrets=secrets,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    assert results[0].ok is True
    assert seen_headers["authorization"] == "Bearer s3cr3t"


@pytest.mark.asyncio
async def test_webhook_secret_no_backend():
    bundle = _bundle(
        secrets={"namespaces": ["webhook"]},
        notification_channels={
            "ops": NotificationChannel(
                transport=NotificationTransport.webhook,
                target="https://hooks.example/ops",
                secret_ref="vault://webhook/token",
            )
        },
        notifications={"overspend": NotificationRule(when="1 == 1", channels=["ops"])},
    )

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("must not be reached -- secret resolution fails first")

    results = await deliver_fired(
        [_fired("overspend")],
        bundle,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    assert results[0].ok is False
    assert "SecretBackend" in results[0].error

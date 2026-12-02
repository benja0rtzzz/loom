"""Proofs for bundle vocabulary no other test pins one value at a time: each actor kind, each risk tier,
each severity, and the bundle name's one job. Rows of `tests/proofs_bundle.py` name these beside the
tests elsewhere. Load-level: one gate or evaluator call, no cycle.
"""

from __future__ import annotations

import ast
import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from loom.contracts import (
    ActionProposal,
    ApprovalMode,
    Capability,
    InferenceConfig,
    Notification,
    NotificationChannel,
    NotificationRule,
    NotificationTransport,
    OutputField,
    OutputSchema,
    Principal,
    PrincipalKind,
    RiskTier,
    Severity,
)
from loom.api.tokens import TokenCheck, issue, namespace_for
from loom.core import loop, run_cycle
from loom.inference import ClaudeCliTransport, CodexCliTransport, HttpChatTransport
from loom.inference.transport import build_transport
from loom.safety.deliver import deliver_fired
from loom.safety.gate import evaluate_gate
from loom.safety.notify import FiredNotification, evaluate_notifications
from loom.storage import SqliteStorageBackend

from .support import SIGNIN_CALLER, MemorySecrets, make_bundle, wire
from .test_core_loop import _ACTOR, _NOW, _bundle, _ScriptedTransport

_SRC = Path(__file__).resolve().parent.parent / "src"
_T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)

_PROPOSAL = ActionProposal(method="act", rationale="r")


def _gate(condition: str, actor: Principal):
    cap = Capability(method="act", risk=RiskTier.mutating, approval=ApprovalMode.auto, condition=condition)
    return evaluate_gate(cap, actor, {}, _PROPOSAL).mode


def test_every_kind_reads_as_actor_kind():
    for kind in PrincipalKind:
        for actual in PrincipalKind:
            mode = _gate(f"actor.kind == '{kind.value}'", Principal(id="p", kind=actual))
            assert mode is (ApprovalMode.auto if actual is kind else ApprovalMode.deny), (kind, actual)


def test_actor_id_is_bound():
    assert _gate("actor.id == 'cli-1'", Principal(id="cli-1", kind=PrincipalKind.system)) is ApprovalMode.auto
    assert _gate("actor.id == 'cli-1'", Principal(id="cli-2", kind=PrincipalKind.system)) is ApprovalMode.deny


def test_every_risk_tier_sets_its_floor():
    for risk in RiskTier:
        for approval in ApprovalMode:
            spec = dict(method="act", risk=risk, approval=approval)
            if risk is RiskTier.dangerous and approval in (ApprovalMode.auto, ApprovalMode.parent):
                with pytest.raises(ValidationError, match="dangerous"):
                    Capability(**spec)
            else:
                assert Capability(**spec).risk is risk


def test_every_severity_is_carried():
    for severity in Severity:
        rules = {"r": NotificationRule(when="m.n > 0", severity=severity)}
        (fired,) = evaluate_notifications(rules, {"recommendation": "a", "rationale": "b"}, {"n": 1})
        assert fired.severity is severity


def test_name_names_the_store_file(tmp_path):
    store = SqliteStorageBackend(make_bundle("alpha"), base_dir=tmp_path)
    assert store.path == tmp_path / "alpha.sqlite3"
    store.close()
    with pytest.raises(ValidationError, match="plain name"):
        make_bundle("../alpha")


def test_only_three_kinds_are_built():
    # `system` is the CLI heartbeat (tests/test_core_main.py), `service` the default kind of a token and
    # of a drive, `agent` a child app's sign-in to its parent (core/children.py). `human` is not in this
    # scan: the operator's `python -m loom.api.tokens issue --kind human` maps the flag's string to the kind
    # (`PrincipalKind(args.kind)`), so only an operator's token carries it. Every other kind is a value a
    # host or a release request may carry, and no module of Loom builds one. A comparison only reads a kind
    # (core/handoff.py asks whether an operator is `human`), so it is left out.
    built = set()
    for path in _SRC.rglob("*.py"):
        tree = ast.parse(path.read_text())
        compared = {id(n) for c in ast.walk(tree) if isinstance(c, ast.Compare) for n in [c.left, *c.comparators]}
        for node in ast.walk(tree):
            if id(node) in compared:
                continue
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "PrincipalKind":
                built.add(node.attr)
    assert built == {"system", "service", "agent"}


def test_the_api_runs_cycles_as_a_service():
    # The Agent API takes no actor from its body: `POST /cycles` runs as the principal its bearer token names
    # (api/tokens.py `TokenCheck.authenticate`), and a service token names kind `service`. The HTTP route is
    # proven in tests/test_api_commands.py::test_post_cycles_gates_as_the_api_actor.
    backend = MemorySecrets()
    namespace = namespace_for(make_bundle("alpha").name)
    token = issue(backend, namespace, SIGNIN_CALLER)
    actor = TokenCheck(backend, namespace).authenticate(token)
    assert actor == Principal(id=SIGNIN_CALLER, kind=PrincipalKind.service, authenticated=True)
    assert TokenCheck(backend, namespace).authenticate(None) is None


async def test_severity_is_stored_printed_sent(tmp_path):
    channels = {
        "console": NotificationChannel(transport=NotificationTransport.stdout),
        "ops": NotificationChannel(transport=NotificationTransport.webhook, target="https://hooks.example/ops"),
    }
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200)

    printed = io.StringIO()
    storage = None
    for severity in Severity:
        rules = {"r": NotificationRule(when="1 == 1", severity=severity, channels=["console", "ops"])}
        bundle = make_bundle("severity", notification_channels=channels, notifications=rules)
        storage = storage or SqliteStorageBackend(bundle, base_dir=tmp_path)
        (fired,) = evaluate_notifications(rules, {"recommendation": "a", "rationale": "b"}, {})
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        await deliver_fired([fired], bundle, http_client=client, stream=printed)
        storage.write_notification(
            Notification(rule="r", severity=fired.severity, text=fired.text, ts=fired.ts, context={}), cycle_id="c"
        )
    assert [line.split("]")[0] for line in printed.getvalue().splitlines()] == [f"[{s.value}" for s in Severity]
    assert [body["severity"] for body in sent] == [s.value for s in Severity]
    assert [n.severity for n in storage.query_notifications()] == list(Severity)
    storage.close()


def test_cooldown_boundary_and_restart(tmp_path):
    rules = {"r": NotificationRule(when="1 == 1", cooldown="1h")}
    fired = FiredNotification(rule="r", severity=Severity.warning, text="t", ts=_T0, context={})
    bundle = make_bundle("cooldown", notifications=rules)
    first = SqliteStorageBackend(bundle, base_dir=tmp_path)
    first.write_notification(
        Notification(rule="r", severity=Severity.warning, text="t", ts=_T0, context={}), cycle_id="c1"
    )
    first.close()
    restarted = SqliteStorageBackend(bundle, base_dir=tmp_path)
    last = restarted.last_notification_times()  # what a fresh process seeds the debounce from
    restarted.close()
    assert last == {"r": _T0}

    def kept(after: timedelta) -> list:
        return loop._apply_cooldown([fired], rules, last, _T0 + after)[0]

    assert kept(timedelta(hours=1) - timedelta(seconds=1)) == []
    assert kept(timedelta(hours=1)) == [fired]  # exactly the cooldown later: free to fire
    assert kept(timedelta(hours=2)) == [fired]


async def test_output_schema_governs_the_cycle(tmp_path):
    schema = OutputSchema(fields={"level": OutputField(type="string", description="d", required=True)})
    bundle = _bundle(output_schema=schema)
    storage, registry, executor = wire(tmp_path, bundle)
    bare = json.dumps({"proposals": [], "output": {"recommendation": "r", "rationale": "w"}})
    result = await run_cycle(
        bundle, storage, registry, executor, actor=_ACTOR, transport=_ScriptedTransport([bare] * 3), now=_NOW
    )
    assert result.emission is None and result.emission_errors  # the declared field was required
    full = json.dumps({"proposals": [], "output": {"recommendation": "r", "rationale": "w", "level": "high"}})
    result = await run_cycle(
        bundle, storage, registry, executor, actor=_ACTOR, transport=_ScriptedTransport([full]),
        now=_NOW + timedelta(hours=1),
    )
    assert result.emission.output["level"] == "high"


def test_endpoint_beats_the_default():
    explicit = InferenceConfig(provider="openai", model="m", endpoint="http://127.0.0.1:9/v1")
    assert build_transport(explicit).endpoint == "http://127.0.0.1:9/v1"
    assert build_transport(InferenceConfig(provider="openai", model="m")).endpoint == "https://api.openai.com/v1"


def test_provider_picks_the_transport():
    cli = {"model": "m", "location": "remote"}
    assert type(build_transport(InferenceConfig(provider="claude-cli", **cli))) is ClaudeCliTransport
    assert type(build_transport(InferenceConfig(provider="codex-cli", **cli))) is CodexCliTransport
    # any other name is HTTP at its own endpoint, `local` and a stranger alike
    for provider, endpoint, location in (
        ("local", "http://127.0.0.1:8080/v1", "local"),
        ("together", "https://api.together.xyz/v1", "remote"),
    ):
        transport = build_transport(InferenceConfig(provider=provider, model="m", endpoint=endpoint, location=location))
        assert type(transport) is HttpChatTransport and transport.endpoint == endpoint

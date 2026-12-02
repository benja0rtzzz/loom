"""What each expression site binds (`contracts/bindings.py`): the load check and the evaluator read one
table, so a name the evaluator cannot fill is refused at load, naming it, and never raised on a cycle.
Also the other late failures this unit closes: a model-omittable output field in a rule, a template
that cannot render, a rule with nowhere to deliver, an endpoint that cannot connect, a version no
runtime reads. Everything here is load-level: `Bundle.model_validate` or one evaluator call.
"""

from __future__ import annotations

import re
import sqlite3
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path

import celpy
import pytest
from pydantic import ValidationError

from loom.config import load_bundle
from loom.contracts import ActionProposal, ApprovalMode, Bundle, NotificationRule, Principal, PrincipalKind
from loom.contracts.bundle import InferenceConfig, Locality
from loom.contracts.bindings import (
    CAPABILITY_CONDITION,
    MEASURE_ROW,
    NOTIFICATION_MESSAGE,
    NOTIFICATION_WHEN,
    OBJECTIVE_CONDITION,
)
from loom.contracts.cel import measure_refs
from loom.core import loop
from loom.errors import BundleInvalid
from loom.inference.anthropic import AnthropicChatTransport
from loom.inference.http import HttpChatTransport
from loom.inference.transport import _DEFAULT_ENDPOINTS, build_transport
from loom.safety import NO_DATA, notify, release
from loom.safety.evaluator import ObjectiveEvaluationError, evaluate_condition
from loom.safety.gate import evaluate_gate
from loom.safety.notify import evaluate_notifications
from loom.safety.pushdown import _PUSHABLE_COLUMNS
from loom.storage.rollup import compile_row_predicate, row_matches

from .support import make_bundle, park, transfer_cap, wire
from .test_examples import EXAMPLES

_BUNDLES = Path(__file__).resolve().parent / "bundles"
_NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _raw(**overrides) -> dict:
    raw: dict = {
        "name": "bindings-test",
        "schema_version": "v1",
        "goal": {"objectives": {"quiet": "m.n == 0"}},
        "measures": {"n": {"aggregation": "count", "default": 0}},
        "behavior": {"directive": "a terse test agent"},
        "inference": {"provider": "local", "model": "m", "endpoint": "http://127.0.0.1:8080/v1", "location": "local"},
    }
    raw.update(overrides)
    return raw


def _cap(condition: str | None = None, **extra) -> dict:
    return {"method": "act", "risk": "mutating", "approval": "auto", "condition": condition, **extra}


def _refused(raw: dict, *needles: str) -> str:
    with pytest.raises(ValidationError) as exc:
        Bundle.model_validate(raw)
    text = str(exc.value)
    for needle in needles:
        assert needle in text, text
    return text


def _actor(**kw) -> Principal:
    return Principal(id="u1", kind=PrincipalKind.human, **kw)


_AMOUNT = {"type": "object", "properties": {"amount": {"type": "number"}}, "required": ["amount"]}


# --- the table and the evaluators that read it ---------------------------------------------


def test_a_binding_gives_exactly_its_names():
    assert CAPABILITY_CONDITION.names == {"m", "actor", "action"}
    assert OBJECTIVE_CONDITION.names == {"m"}
    assert NOTIFICATION_WHEN.names == {"m", "out"}
    assert NOTIFICATION_MESSAGE.names == {"out"}
    assert MEASURE_ROW.names == {"type", "source", "id", "fields", "unextracted"}
    assert set(OBJECTIVE_CONDITION.activation(m={})) == {"m"}
    with pytest.raises(AssertionError, match="binds"):
        OBJECTIVE_CONDITION.activation(m={}, now=1)  # an evaluator that binds more than the table says
    with pytest.raises(AssertionError, match="binds"):
        CAPABILITY_CONDITION.activation(m={}, actor={})  # ...or fewer


@pytest.fixture
def activations(monkeypatch):
    """The names of every activation celpy is asked to evaluate, in order."""
    seen: list[set[str]] = []
    real = celpy.InterpretedRunner.evaluate

    def spy(self, context):
        seen.append(set(context))
        return real(self, context)

    monkeypatch.setattr(celpy.InterpretedRunner, "evaluate", spy)
    return seen


def test_the_gate_fills_its_table(activations):
    cap = Bundle.model_validate(_raw(capabilities=[_cap("actor.id == 'u1'")])).capabilities[0]
    evaluate_gate(cap, _actor(), {}, ActionProposal(method="act", rationale="r"))
    assert activations == [CAPABILITY_CONDITION.names]


def test_objectives_fill_their_table(activations):
    evaluate_condition("m.n == 0", {"n": 0})
    assert activations == [OBJECTIVE_CONDITION.names]


def test_rules_fill_their_table(activations):
    rules = {"r": NotificationRule(when="m.n > 0 && out.recommendation == 'a'")}
    evaluate_notifications(rules, {"recommendation": "a", "rationale": "b"}, {"n": 1})
    assert activations == [NOTIFICATION_WHEN.names]


def test_the_row_verdict_fills_its_table(activations):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT 't' AS type, 's' AS source, 'i' AS id, '{}' AS fields, '{}' AS unextracted").fetchone()
    assert row_matches(compile_row_predicate("type == 't'"), row, {}) is True
    assert activations == [MEASURE_ROW.names]


def test_a_template_fills_its_table(monkeypatch):
    given: list[set[str]] = []
    real = type(notify.NOTIFICATION_MESSAGE).values

    def spy(self, **values):
        given.append(set(values))
        return real(self, **values)

    monkeypatch.setattr(type(notify.NOTIFICATION_MESSAGE), "values", spy)
    rule = NotificationRule(when="m.n > 0", message="{out.recommendation}")
    assert notify._render_text("r", rule, {"recommendation": "a"}) == "a"
    assert given == [NOTIFICATION_MESSAGE.names]


def test_gate_binds_the_proposal_as_action():
    cap = Bundle.model_validate(_raw(capabilities=[_cap(
        "action.method == 'act' && action.params.amount <= 50 && action.rationale == 'because'",
        params_schema=_AMOUNT,
    )])).capabilities[0]
    ok = ActionProposal(method="act", params={"amount": 10}, rationale="because")
    assert evaluate_gate(cap, _actor(), {}, ok).mode is ApprovalMode.auto
    big = ActionProposal(method="act", params={"amount": 99}, rationale="because")
    assert evaluate_gate(cap, _actor(), {}, big).mode is ApprovalMode.deny


def test_fleet_condition_runs_past_95():
    # The shipped example's capability condition reads action.params, which the gate used to leave
    # unbound: it loaded, then raised the first time the measure crossed 95.
    bundle = load_bundle(_BUNDLES / "bundle.fleet.yaml")
    cap = next(c for c in bundle.capabilities if c.method == "restart_host")
    sre = _actor(authenticated=True, roles=["sre"])
    confirmed = ActionProposal(method="restart_host", params={"hostname": "h1", "confirm": True}, rationale="r")
    unconfirmed = ActionProposal(method="restart_host", params={"hostname": "h1", "confirm": False}, rationale="r")
    assert evaluate_gate(cap, sre, {"disk_pct_avg": 99}, confirmed).mode is ApprovalMode.human
    assert evaluate_gate(cap, sre, {"disk_pct_avg": 99}, unconfirmed).mode is ApprovalMode.deny
    assert evaluate_gate(cap, sre, {"disk_pct_avg": 50}, confirmed).mode is ApprovalMode.deny


async def test_a_cycle_gates_its_proposal(tmp_path):
    cap = transfer_cap(condition="action.params.amount <= 50")
    bundle = make_bundle("gate-sites", capabilities=[cap])
    _storage, registry, executor = wire(tmp_path, bundle)
    cheap = ActionProposal(method="transfer", params={"amount": 10}, rationale="r")
    dear = ActionProposal(method="transfer", params={"amount": 99}, rationale="r")
    actor = _actor()
    assert (await loop._dispatch_proposal(registry, executor, actor, {}, cheap, "c1")).outcome == "pending"
    assert (await loop._dispatch_proposal(registry, executor, actor, {}, dear, "c2")).outcome == "rejected"


async def test_a_release_gates_the_parked_action(tmp_path):
    cap = transfer_cap(condition="action.params.amount <= 50")
    bundle = make_bundle("release-sites", capabilities=[cap])
    storage, registry, executor = wire(tmp_path, bundle)
    await park(executor, "p-dear", amount=99)
    await park(executor, "p-cheap", amount=10)
    dear = await release.approve(bundle, storage, registry, executor, proposal_id="p-dear", actor=_actor())
    cheap = await release.approve(bundle, storage, registry, executor, proposal_id="p-cheap", actor=_actor())
    assert dear.outcome == "rejected"
    assert cheap.outcome == "success"


def test_objectives_evaluate_over_m_only():
    assert evaluate_condition("m.n == 0", {"n": 0}).value == "pass"
    with pytest.raises(ObjectiveEvaluationError, match="now"):
        evaluate_condition("now > timestamp('2020-01-01T00:00:00Z')", {"n": 0})


# --- a name outside its site's table is refused at load ------------------------------------


def _filter(e):
    return {"measures": {"n": {"aggregation": "count", "filter": e}}}


_OUTSIDE = [
    ("objective-now", lambda e: {"goal": {"objectives": {"quiet": e}}}, "now > timestamp('2020-01-01T00:00:00Z')", "now"),
    ("objective-state", lambda e: {"goal": {"objectives": {"quiet": e}}}, "state.x == 1", "state"),
    ("objective-actor", lambda e: {"goal": {"objectives": {"q": {"condition": e, "terminal": True}}}}, "actor.id == 'a'", "actor"),
    ("capability-state", lambda e: {"capabilities": [_cap(e)]}, "state.x == 1 && m.n == 0", "state"),
    ("capability-now", lambda e: {"capabilities": [_cap(e)]}, "now == now", "now"),
    ("capability-out", lambda e: {"capabilities": [_cap(e)]}, "out.recommendation == 'x'", "out"),
    ("notification-status", lambda e: {"notifications": {"r": {"when": e}}}, "status.x == 'a'", "status"),
    ("notification-state", lambda e: {"notifications": {"r": {"when": e}}}, "state.x == 'a' && m.n > 0", "state"),
    ("notification-actor", lambda e: {"notifications": {"r": {"when": e}}}, "actor.id == 'a'", "actor"),
    ("objective-dot-now", lambda e: {"goal": {"objectives": {"quiet": e}}}, ".now > 1", "now"),
    ("objective-dot-state", lambda e: {"goal": {"objectives": {"quiet": e}}}, ".state.x == 1", "state"),
    ("capability-dot-state", lambda e: {"capabilities": [_cap(e)]}, ".state.x == 1 && m.n == 0", "state"),
    ("notification-dot-status", lambda e: {"notifications": {"r": {"when": e}}}, ".status.x == 'a'", "status"),
    ("filter-dot-now", _filter, ".now > 1", "now"),
    ("dot-function", lambda e: {"goal": {"objectives": {"quiet": e}}}, ".frobnicate(m.n) > 1", "frobnicate()"),
    ("type-call-side", lambda e: {"goal": {"objectives": {"quiet": e}}}, "type(now) == int", "now"),
    ("type-ne-side", lambda e: {"goal": {"objectives": {"quiet": e}}}, "type(m.n) != int && type(state) != int", "state"),
    ("type-name-alone", lambda e: {"goal": {"objectives": {"quiet": e}}}, "m.n == int", "int"),
    ("filter-timestamp", _filter, "timestamp > 1", "timestamp"),
    ("filter-tags", _filter, "'a' in tags", "tags"),
    ("filter-ingested", _filter, "ingested_at == 'x'", "ingested_at"),
    ("ratio-of", lambda e: {"measures": {"n": {"aggregation": "ratio", "filter": "type == 'a'", "of": e}}}, "now > 1", "now"),
    ("unknown-function", lambda e: {"goal": {"objectives": {"quiet": e}}}, "frobnicate(m.n) > 1", "frobnicate()"),
    ("unknown-method", lambda e: {"goal": {"objectives": {"quiet": e}}}, "m.n.shout() == 1", "shout()"),
]


@pytest.mark.parametrize(
    ("build", "expr", "name"), [c[1:] for c in _OUTSIDE], ids=[c[0] for c in _OUTSIDE]
)
def test_a_name_outside_its_table_is_refused(build, expr, name):
    text = _refused(_raw(**build(expr)), "does not bind", name)
    assert expr in text


def test_refusal_names_site_and_names():
    _refused(_raw(goal={"objectives": {"quiet": "now > 1"}}), "objective condition", "binds ['m']")
    _refused(_raw(capabilities=[_cap("state.x")]), "capability condition", "['action', 'actor', 'm']")
    _refused(_raw(notifications={"r": {"when": "status.x"}}), "notification `when`", "['m', 'out']")


def test_the_names_a_site_binds_load():
    raw = _raw(
        goal={"objectives": {"quiet": "m.n == 0 && size(m.s) >= 0 && int(m.n) < 3 && type(m.n) == int"
                                      " && type(m.n) != string"}},
        measures={"n": {"aggregation": "count", "default": 0}, "s": {
            "aggregation": "latest", "field": "fields.v", "group_by": "fields.k"}},
        capabilities=[_cap(
            "has(action.params.x) && actor.roles.exists(r, r == 'a') && action.method.startsWith('a')",
            params_schema={"type": "object", "required": ["x"]},
        )],
        notifications={"r": {"when": "m.n > 0 && out.recommendation.contains('x')"}},
    )
    Bundle.model_validate(raw)


def test_a_dotted_name_is_the_plain_name():
    _refused(_raw(goal={"objectives": {"quiet": ".m.zzz > 1"}}), "undeclared measures", "zzz")
    # a loop variable named m does not shadow the absolute `.m`
    _refused(_raw(goal={"objectives": {"quiet": "[1].exists(m, .m.zzz > 0)"}}), "undeclared measures", "zzz")
    assert measure_refs(".m.n > 1") == {"n"}
    # ...so a dotted read of a measure with no data yet is no_data, never evaluated
    assert evaluate_condition(".m.n > 1", {"n": NO_DATA}).value == "no_data"
    cap = Bundle.model_validate(_raw(capabilities=[_cap(".m.n > 1")])).capabilities[0]
    proposal = ActionProposal(method="act", rationale="r")
    assert evaluate_gate(cap, _actor(), {"n": NO_DATA}, proposal).mode is ApprovalMode.human
    rules = {"r": NotificationRule(when=".m.n > 1")}
    assert evaluate_notifications(rules, {"recommendation": "a", "rationale": "b"}, {"n": NO_DATA}) == []


def test_action_params_must_be_required():
    for condition in ("action.params.x == 1", "action.params['x'] == 1", "has(action.params.x)", ".action.params.x == 1"):
        for schema in ({}, {"type": "object", "properties": {"x": {"type": "number"}}}):
            _refused(
                _raw(capabilities=[_cap(condition, params_schema=schema)]),
                "action.params.* field(s) ['x']", "required",
            )
    required = {"type": "object", "required": ["x"]}
    Bundle.model_validate(_raw(capabilities=[_cap("action.params.x == 1 && action.params['x'] > 0", params_schema=required)]))
    # what is not a named param is not one: the method, the rationale, membership, a dynamic key
    Bundle.model_validate(_raw(capabilities=[_cap(
        "action.method == 'act' && action.rationale != '' && 'x' in action.params && size(action.params) > 0"
    )]))


def test_a_macro_variable_stays_in_its_macro():
    measures = {"s": {"aggregation": "count", "group_by": "type"}}
    _refused(_raw(goal={"objectives": {"quiet": "m.s.all(k, m.s[k] > 0) && k > 1"}}, measures=measures), "['k']")
    Bundle.model_validate(_raw(goal={"objectives": {"quiet": "m.s.all(k, m.s[k] > 0)"}}, measures=measures))


def test_row_filter_binds_rollup_names():
    Bundle.model_validate(_raw(measures={"n": {
        "aggregation": "count",
        "filter": "type == 'a' && source.startsWith('feed') && id != '' && fields.k == 1 && size(unextracted) == 0",
    }}))


def test_a_bare_column_must_be_a_column():
    for key, value in (("field", "bogus"), ("group_by", "bogus"), ("group_by", ["type", "bogus"])):
        spec = {"aggregation": "sum", "field": "fields.v", key: value}
        _refused(_raw(measures={"n": spec}), "neither 'fields.<path>' nor a column")
    spec = {"aggregation": "sum", "field": "timestamp", "group_by": ["type", "fields.k"]}
    Bundle.model_validate(_raw(measures={"n": spec}))


def test_group_by_names_a_column():
    _refused(_raw(measures={"n": {"aggregation": "count", "group_by": []}}), "names no column")
    _refused(_raw(measures={"n": {"aggregation": "count", "group_by": ""}}), "neither 'fields.<path>' nor a column")


@pytest.mark.parametrize("ref", ["fields.", "fields.a..b", "fields.a.", "fields..a"])
def test_a_path_has_no_empty_segment(ref):
    for key in ("field", "group_by"):
        spec = {"aggregation": "sum", "field": "fields.v", key: ref}
        _refused(_raw(measures={"n": spec}), "empty path segment")
    Bundle.model_validate(_raw(measures={"n": {"aggregation": "sum", "field": "fields.a.b", "group_by": "fields.c"}}))


def test_group_by_one_spelling_one_grouping():
    as_string = Bundle.model_validate(_raw(measures={"n": {"aggregation": "count", "group_by": "type"}}))
    as_list = Bundle.model_validate(_raw(measures={"n": {"aggregation": "count", "group_by": ["type"]}}))
    assert as_string.measures["n"].group_refs() == as_list.measures["n"].group_refs() == ["type"]


# --- a rule on output the model may omit never raises on a cycle ---------------------------

_OUT = {"output_schema": {"fields": {
    "level": {"type": "enum", "values": ["low", "high"], "description": "d", "required": True},
    "count": {"type": "integer", "description": "d", "required": True},
    "note": {"type": "string", "description": "d"},
}}}


def test_rule_refuses_an_optional_field():
    _refused(_raw(**_OUT, notifications={"r": {"when": "out.note == 'x'"}}), "out.* field(s) ['note']", "required: true")
    _refused(_raw(**_OUT, notifications={"r": {"when": "has(out.note) && out.note == 'x'"}}), "['note']")


def test_rule_reads_what_all_carry():
    rules = {"r": {"when": "out.level == 'high' || out.recommendation == 'act'", "message": "{out.level}: {out.rationale}"}}
    bundle = Bundle.model_validate(_raw(**_OUT, notifications=rules))
    omitted = {"recommendation": "act", "rationale": "why", "level": "low"}  # `note` omitted, as allowed
    (fired,) = evaluate_notifications(bundle.notifications, omitted, {})
    assert fired.text == "low: why"


# --- a message template is checked at load -------------------------------------------------


@pytest.mark.parametrize(
    ("message", "needle"),
    [
        ("level is {out.level", "not a valid template"),
        ("level is out.level}", "not a valid template"),
        ("{m.n} left", "fills ['m.n']"),
        ("{} left", "fills ['']"),
        ("{0} left", "fills ['0']"),
        ("{out} left", "fills {out}"),
        ("{out.nope}", "fills {out.nope}"),
        ("{out.note}", "fills {out.note}"),
        ("{out.level[0]}", "fills {out.level[0]}"),
        ("{out.level:{out.note}}", "conversion or format spec"),
        ("{out.level:d}", "conversion or format spec"),
        ("{out.count:d}", "conversion or format spec"),
        ("{out.count:s}", "conversion or format spec"),
        ("{out.level!x}", "conversion or format spec"),
        ("{out.level!r}", "conversion or format spec"),
        ("{out.level:%Y}", "conversion or format spec"),
        ("{out.level:>6}", "conversion or format spec"),
        ("{status.x}", "fills ['status.x']"),
    ],
)
def test_unrenderable_template_refused(message, needle):
    _refused(_raw(**_OUT, notifications={"r": {"when": "m.n > 0", "message": message}}), needle)


def test_a_template_that_can_render_renders():
    rules = {"r": {"when": "m.n > 0", "message": "{{literal}} {out.level} {out.recommendation} {out.count}"}}
    bundle = Bundle.model_validate(_raw(**_OUT, notifications=rules))
    # `integer` accepts 3.0: a field fills as its value's own text, whatever the number's type
    out = {"recommendation": "act", "rationale": "why", "level": "low", "count": 3.0}
    (fired,) = evaluate_notifications(bundle.notifications, out, {"n": 3})
    assert fired.text == "{literal} low act 3.0"


def test_a_cycle_reads_the_templates_fields(monkeypatch):
    read: list[str] = []
    real = loop.template_fields
    monkeypatch.setattr(loop, "template_fields", lambda t: read.append(t) or real(t))
    assert loop._reads_output(NotificationRule(when="m.n > 0", message="{out.level} and {{out.x}}")) is True
    assert loop._reads_output(NotificationRule(when="m.n > 0", message="{{out.x}} only")) is False
    assert loop._reads_output(NotificationRule(when="m.n > 0")) is False
    assert read == ["{out.level} and {{out.x}}", "{{out.x}} only"]


def test_a_rule_with_no_channels_is_refused():
    text = _refused(_raw(notifications={"r": {"when": "m.n > 0", "channels": []}}), "channels")
    assert "at least 1" in text
    Bundle.model_validate(_raw(notifications={"r": {"when": "m.n > 0", "channels": ["stdout"]}}))


def test_cooldown_counts_from_last_firing():
    bundle = Bundle.model_validate(_raw(notifications={"r": {"when": "m.n > 0", "cooldown": "1h"}}))
    (fired,) = evaluate_notifications(bundle.notifications, {"recommendation": "a", "rationale": "b"}, {"n": 1})
    last = {"r": _NOW}
    # the condition may have lapsed in between: all that counts is the time since the last delivery
    assert loop._apply_cooldown([fired], bundle.notifications, last, _NOW + timedelta(minutes=30))[0] == []
    assert loop._apply_cooldown([fired], bundle.notifications, last, _NOW + timedelta(minutes=61))[0] == [fired]


# --- an endpoint that cannot connect, a version no runtime reads --------------------------


def _inference(**kw) -> dict:
    return {"inference": {"model": "m", **kw}}


@pytest.mark.parametrize("provider", ["local", "together"])
def test_an_http_provider_needs_an_endpoint(provider):
    location = "local" if provider == "local" else "remote"
    _refused(_raw(**_inference(provider=provider, location=location)), f"provider '{provider}' has no default endpoint")


def test_anthropic_default_endpoint(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    bundle = Bundle.model_validate(_raw(**_inference(provider="anthropic", location="remote")))
    transport = build_transport(bundle.inference)
    assert isinstance(transport, AnthropicChatTransport)
    assert transport.endpoint == "https://api.anthropic.com/v1"


def test_anthropic_endpoint_override_kept(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    with_endpoint = Bundle.model_validate(
        _raw(**_inference(provider="anthropic", location="remote", endpoint="https://proxy.example.com/v1/"))
    )
    assert build_transport(with_endpoint.inference).endpoint == "https://proxy.example.com/v1"


def test_anthropic_key_required(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    bundle = Bundle.model_validate(_raw(**_inference(provider="anthropic", location="remote")))
    with pytest.raises(ValueError, match="needs a key"):
        build_transport(bundle.inference)
    assert isinstance(build_transport(bundle.inference, api_key="sk-ant-explicit"), AnthropicChatTransport)


def test_prompt_cache_anthropic_only(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    cached = Bundle.model_validate(_raw(**_inference(provider="anthropic", location="remote", prompt_cache=True)))
    assert build_transport(cached.inference).prompt_cache is True
    _refused(_raw(**_inference(provider="openai", location="remote", prompt_cache=True)), "prompt_cache")
    _refused(_raw(**_inference(provider="openrouter", location="remote", prompt_cache=True)), "prompt_cache")


def test_transport_guards_unloaded_config():
    # A config built around the schema still meets the transport's own refusal.
    config = InferenceConfig.model_construct(provider="local", model="m", endpoint=None, location=Locality.local)
    with pytest.raises(ValueError, match="no default endpoint"):
        build_transport(config)


def test_pushdown_columns_are_row_names():
    assert _PUSHABLE_COLUMNS < MEASURE_ROW.names


def test_a_default_endpoint_needs_none():
    for provider in ("openai", "openrouter"):
        bundle = Bundle.model_validate(_raw(**_inference(provider=provider, location="remote")))
        assert isinstance(build_transport(bundle.inference), HttpChatTransport)


def test_default_endpoints_match():
    from loom.contracts.bundle import _DEFAULT_ENDPOINT_PROVIDERS

    assert _DEFAULT_ENDPOINT_PROVIDERS == set(_DEFAULT_ENDPOINTS)


@pytest.mark.parametrize("endpoint", ["localhost:8080", "ftp://example.com/v1", "http://", "not a url", "https:"])
def test_an_endpoint_must_be_an_http_url(endpoint):
    _refused(_raw(**_inference(provider="together", location="remote", endpoint=endpoint)), "inference.endpoint")


def test_the_example_bundles_would_build():
    seen = set()
    for path in EXAMPLES:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            bundle = load_bundle(path, allow_host=True)
        provider = bundle.inference.provider
        if provider in {"claude-cli", "codex-cli", "mlx", "host"}:
            continue  # built from `model` alone
        seen.add(provider)
        assert isinstance(build_transport(bundle.inference), HttpChatTransport), path
    assert {"local", "openai", "openrouter"} <= seen


@pytest.mark.parametrize("version", ["v0", "v-1", "V1", "v1.0", "1", "v01", "v1 ", "v2"])
def test_a_version_no_runtime_reads(version):
    _refused(_raw(schema_version=version), "not a version this runtime reads")


def test_the_loader_says_which_wrong(tmp_path):
    def attempt(version: str) -> str:
        path = tmp_path / "b.yaml"
        path.write_text(
            f"name: v\nschema_version: {version}\ngoal: {{objectives: {{q: '1 == 1'}}}}\n"
            "behavior: {directive: d}\ninference: {provider: claude-cli, model: m}\n"
        )
        with pytest.raises(BundleInvalid) as exc:
            load_bundle(path)
        return str(exc.value)

    assert "newer than runtime supports" in attempt("v2")
    assert "newer than runtime supports" in attempt("v" + "9" * 5000)  # past int()'s digit limit
    assert "unrecognized" in attempt("v" + "0" * 5000)
    for old in ("v0", "v-1", "v+1", "'1'", "1"):
        assert re.search(r"unrecognized: found .*runtime supports v1", attempt(old))

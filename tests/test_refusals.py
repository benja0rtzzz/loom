"""Load-time refusals: a Bundle field validates only if the runtime honors it
(ADR 0007 §7: refuse, not warn). Each refused spelling names the field and says
nothing reads it yet (`Bundle._refuse_unhonored`, `src/loom/contracts/bundle.py`);
the honored neighbours still load, so the refusal is exact, not a blanket ban.
Contradictions name no reader: their reason says how to fix the bundle.
"""

from __future__ import annotations

import re
from typing import Any

import pytest
from pydantic import ValidationError

from loom.contracts import Bundle, StreamSpec


def _raw(**overrides: Any) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "name": "refusal-test",
        "schema_version": "v1",
        "goal": {"objectives": {"quiet": "m.count_x == 0"}},
        "measures": {"count_x": {"aggregation": "count", "default": 0}},
        "behavior": {"directive": "a terse test agent"},
        "inference": {
            "provider": "local",
            "model": "m",
            "location": "local",
            "structured_output": "prompt_fallback",
        },
    }
    raw.update(overrides)
    return raw


_CHILD = {"bundle": "bundles/child.yaml"}


def _cap(**extra: Any) -> dict[str, Any]:
    return {"method": "x", "risk": "read_only", "approval": "auto", **extra}


def _goal(**objective: Any) -> dict[str, Any]:
    return {"goal": {"objectives": {"done": {"condition": "m.count_x == 0", **objective}}}}


def _mode(structured_output: str) -> dict[str, Any]:
    inference = {"provider": "local", "model": "m", "location": "local"}
    return {"inference": {**inference, "structured_output": structured_output}}


def _polled(interval: str, evaluate_every: str = "5m") -> dict[str, Any]:
    adapter = {"name": "feed", "transport": "native",
               "trigger": {"mode": "poll", "interval": interval},
               "normalize": {"mode": "passthrough", "type": "tick"},
               "options": {"path": "inbox"}}
    return {
        "goal": {"objectives": {"quiet": "m.count_x == 0"}, "evaluate_every": evaluate_every},
        "adapters": [adapter],
    }


_UNREAD = "no runtime reader yet"
_INTERVAL_FIX = "set interval equal to evaluate_every"
_AUTH_FIX = "declare api_token to pass the secret through"

# (case id, bundle overrides, spelling the reason must name, what it says next)
_REFUSED = [
    ("summary_buffer", {"memory": {"policy": "summary_buffer"}}, "'summary_buffer'", _UNREAD),
    (
        "entity",
        {"memory": {"policy": "entity", "entity_key": "fields.id"}},
        "'entity'",
        _UNREAD,
    ),
    ("retrieval", {"memory": {"policy": "retrieval"}}, "'retrieval'", _UNREAD),
    (
        "embed_cold",
        {"memory": {"policy": "tiered", "embed_cold": True}},
        "embed_cold",
        _UNREAD,
    ),
    ("agents_children", {"agents": {"children": {"c": _CHILD}}}, "agents", _UNREAD),
    ("agents_max_depth", {"agents": {"max_depth": 2}}, "agents", _UNREAD),
    ("agents_max_children", {"agents": {"max_children": 3}}, "agents", _UNREAD),
    ("objective_terminal", _goal(terminal=True), "'done' terminal: true", _UNREAD),
    (
        "objective_deadline",
        _goal(terminal=True, deadline="30d"),
        "'done' terminal: true + deadline",
        _UNREAD,
    ),
    ("audit_archive_after", {"audit": {"archive_after": "90d"}}, "audit.archive_after", _UNREAD),
    ("audit_erasure", {"audit": {"erasure": "surface"}}, "audit.erasure 'surface'", _UNREAD),
    ("cap_reference", {"capabilities": [_cap(reference="x.md")]}, "'x' reference", _UNREAD),
    (
        "cap_secret_ref",
        {"capabilities": [_cap(secret_ref="vault://x/t")]},
        "'x' secret_ref",
        _UNREAD,
    ),
    (
        "storage_secret_ref",
        {"storage": {"secret_ref": "vault://db/c"}},
        "storage.secret_ref",
        _UNREAD,
    ),
    (
        "storage_options_extra",
        {"storage": {"options": {"path": "a.db", "journal_mode": "wal"}}},
        "storage.options ['journal_mode']",
        _UNREAD,
    ),
    ("structured_output_grammar", _mode("grammar"), "structured_output 'grammar'", _UNREAD),
    ("structured_output_native", _mode("native"), "structured_output 'native'", _UNREAD),
    (
        "interval_shorter_than_evaluate_every",
        _polled("1m", evaluate_every="5m"),
        "'feed' trigger.interval '1m' differs from goal.evaluate_every '5m'",
        _INTERVAL_FIX,
    ),
    (
        "interval_shorter_than_default_evaluate_every",
        {"adapters": _polled("23h")["adapters"]},
        "trigger.interval '23h' differs from goal.evaluate_every '1d'",
        _INTERVAL_FIX,
    ),
    (
        "interval_longer_than_evaluate_every",
        _polled("1h", evaluate_every="5m"),
        "'feed' trigger.interval '1h' differs from goal.evaluate_every '5m'",
        _INTERVAL_FIX,
    ),
]


@pytest.mark.parametrize(
    ("overrides", "spelling", "tail"),
    [case[1:] for case in _REFUSED],
    ids=[case[0] for case in _REFUSED],
)
def test_unhonored_spelling_refused(overrides, spelling, tail):
    with pytest.raises(ValidationError) as exc:
        Bundle.model_validate(_raw(**overrides))
    msg = str(exc.value)
    assert "refused at load" in msg
    # The reason names both what is refused and what follows: nothing reads it,
    # or what to change.
    assert re.search(rf"{re.escape(spelling)}[^;]*{re.escape(tail)}", msg), msg


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"memory": {"policy": "tiered", "embed_cold": False, "hot": 5}},
        {"memory": {"policy": "rolling_window", "window": 10}},
        {"agents": {}},
        {"agents": {"max_depth": 1, "max_children": 1, "children": {}}},
        _goal(terminal=False),
        {"audit": {"archive_after": None, "erasure": "none"}},
        {"capabilities": [_cap(reference=None, secret_ref=None)]},
        {"storage": {"secret_ref": None, "options": {"path": "a.db"}}},
        _polled("5m", evaluate_every="5m"),
        _polled("300s", evaluate_every="5m"),
    ],
    ids=[
        "defaults",
        "tiered_no_embed",
        "rolling_window",
        "agents_empty",
        "agents_explicit_default",
        "objective_invariant_mapping",
        "audit_explicit_default",
        "capability_no_refs",
        "storage_options_path",
        "interval_equals_evaluate_every",
        "interval_equals_evaluate_every_other_spelling",
    ],
)
def test_honored_neighbours_still_load(overrides):
    Bundle.model_validate(_raw(**overrides))


def test_every_refusal_is_reported_at_once():
    # One load names every offender, so a stranger fixes a bundle in one pass.
    with pytest.raises(ValidationError) as exc:
        Bundle.model_validate(
            _raw(memory={"policy": "retrieval"}, agents={"max_depth": 2})
        )
    msg = str(exc.value)
    assert "memory.policy 'retrieval'" in msg and "agents section" in msg


# --- adapter contract refusals (ADR 0007 §7) -------------------------------------
# Kept apart from the Bundle-level block above: these live on `AdapterConfig`
# (`AdapterConfig._refuse_unhonored`, `src/loom/contracts/adapter.py`), so the
# reason names the adapter as well as the spelling.


def _adapter(**overrides: Any) -> dict[str, Any]:
    adapter: dict[str, Any] = {
        "name": "feed",
        "transport": "singer",
        "trigger": {"mode": "poll", "interval": "1d"},
        "normalize": {"mode": "passthrough", "type": "obs"},
        "options": {"command": ["tap-feed"]},
    }
    adapter.update(overrides)
    return adapter


def _declarative(**fields: Any) -> dict[str, Any]:
    return {"mode": "declarative", "type": "obs", "fields": fields}


_SLM = {"slm": "some-slm", "from": "$.text"}

# (case id, adapter overrides, spelling the reason must name, what it says next)
_ADAPTER_REFUSED = [
    ("transport_mcp", {"transport": "mcp"}, "transport 'mcp'", _UNREAD),
    (
        "trigger_push",
        {"trigger": {"mode": "push", "route": "/in"}},
        "trigger.mode 'push'",
        _UNREAD,
    ),
    ("trigger_stream", {"trigger": {"mode": "stream"}}, "trigger.mode 'stream'", _UNREAD),
    (
        "trigger_route_on_poll",
        {"trigger": {"mode": "poll", "interval": "5m", "route": "/in"}},
        "trigger.route",
        _UNREAD,
    ),
    (
        "trigger_options_on_poll",
        {"trigger": {"mode": "poll", "interval": "5m", "options": {"topic": "t"}}},
        "trigger.options",
        _UNREAD,
    ),
    ("durability_transient", {"ingest": {"durability": "transient"}}, "'transient'", _UNREAD),
    (
        "normalize_custom",
        {"normalize": {"mode": "custom", "handler": "p.m:f"}},
        "'custom'",
        _UNREAD,
    ),
    (
        "handler_off_custom",
        {"normalize": {"mode": "passthrough", "type": "obs", "handler": "p.m:f"}},
        "normalize.handler",
        _UNREAD,
    ),
    (
        "extract",
        {"normalize": {**_declarative(cat={"extract": "the category"}), "extractor": _SLM}},
        "normalize.extractor.slm 'some-slm'",
        _UNREAD,
    ),
    (
        "fallback_extract",
        {
            "normalize": {
                **_declarative(imp={"path": "$.imp", "fallback_extract": "important?"}),
                "extractor": _SLM,
            }
        },
        "normalize.extractor.slm 'some-slm'",
        _UNREAD,
    ),
    (
        "auth_basic",
        {"auth": {"type": "basic", "secret_ref": "vault://feed/creds"}},
        "auth.type 'basic'",
        _AUTH_FIX,
    ),
    (
        "auth_oauth2",
        {"auth": {"type": "oauth2", "secret_ref": "vault://feed/oauth"}},
        "auth.type 'oauth2'",
        _AUTH_FIX,
    ),
    (
        "extractor_alone",
        {"normalize": {**_declarative(x={"path": "$.x"}), "extractor": _SLM}},
        "normalize.extractor.slm 'some-slm'",
        _UNREAD,
    ),
    (
        "extractor_ner",
        # slm: inference alone is honored (ADR 0001 §8) -- declaring `ner` too
        # is the one remaining unbuilt half of the cascade.
        {
            "normalize": {
                **_declarative(cat={"extract": "the category"}),
                "extractor": {"slm": "inference", "from": "$.text", "ner": "model-x"},
            }
        },
        "normalize.extractor.ner",
        _UNREAD,
    ),
]


@pytest.mark.parametrize(
    ("overrides", "spelling", "tail"),
    [case[1:] for case in _ADAPTER_REFUSED],
    ids=[case[0] for case in _ADAPTER_REFUSED],
)
def test_unhonored_adapter_spelling_refused(overrides, spelling, tail):
    with pytest.raises(ValidationError) as exc:
        Bundle.model_validate(_raw(adapters=[_adapter(**overrides)]))
    msg = str(exc.value)
    assert "refused at load" in msg and "adapter 'feed'" in msg
    assert re.search(rf"{re.escape(spelling)}[^;]*{re.escape(tail)}", msg), msg


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"transport": "native", "options": {"path": "/tmp/x"}},
        {"ingest": {"durability": "durable", "on_conflict": "ignore"}},
        {"normalize": _declarative(x={"path": "$.x"}, y={"literal": 1})},
        {"normalize": {"mode": "envelope"}, "catalog": {"obs": {}}},
        {"auth": {"type": "api_token", "secret_ref": "vault://feed/token"}},
        (
            # slm: inference (ADR 0001 §8) with a checkable catalog type is the
            # one honored extractor shape.
            {
                "normalize": {
                    **_declarative(cat={"extract": "the category"}),
                    "extractor": {"slm": "inference", "from": "$.text"},
                },
                "catalog": {"obs": {"cat": "string"}},
            }
        ),
    ],
    ids=[
        "poll_singer", "poll_native", "durable_ignore", "declarative_path", "envelope", "api_token",
        "extractor_inference",
    ],
)
def test_honored_adapter_neighbours_load(overrides):
    Bundle.model_validate(_raw(adapters=[_adapter(**overrides)]))


def test_adapter_refusals_reported_at_once():
    # One load names every offender across adapters, so a bundle is fixed in one pass.
    with pytest.raises(ValidationError) as exc:
        Bundle.model_validate(
            _raw(
                adapters=[
                    _adapter(name="a", transport="mcp", ingest={"durability": "transient"}),
                    _adapter(name="b", trigger={"mode": "stream"}),
                ]
            )
        )
    msg = str(exc.value)
    assert "transport 'mcp'" in msg and "'transient'" in msg
    assert "adapter 'b'" in msg and "trigger.mode 'stream'" in msg


# --- adapter streams (ADR 0001 §7): an adapter declares one normalize/ingest recipe or
# several (named `streams`), never neither, never both. Contradictions, not
# unbuilt features: the reason says how to fix the bundle (the same pattern
# `_INERT` above exercises for the single-recipe path).


def _stream(**overrides: Any) -> dict[str, Any]:
    spec: dict[str, Any] = {"normalize": {"mode": "passthrough", "type": "obs"}}
    spec.update(overrides)
    return spec


def test_streams_and_normalize_refused():
    with pytest.raises(ValidationError) as exc:
        Bundle.model_validate(
            _raw(adapters=[_adapter(streams={"a": _stream()})])
        )
    msg = str(exc.value)
    assert "declares streams and also sets top-level" in msg and "normalize" in msg
    assert not re.search(r"#\d+", msg), msg  # a refusal never names an issue


def test_streams_and_ingest_refused():
    with pytest.raises(ValidationError) as exc:
        Bundle.model_validate(
            _raw(adapters=[_adapter(normalize=None, ingest={"durability": "durable"}, streams={"a": _stream()})])
        )
    msg = str(exc.value)
    assert "declares streams and also sets top-level" in msg and "ingest" in msg


def test_streams_and_options_stream_refused():
    with pytest.raises(ValidationError) as exc:
        Bundle.model_validate(
            _raw(
                adapters=[
                    _adapter(
                        normalize=None,
                        options={"command": ["tap-feed"], "stream": "legacy"},
                        streams={"a": _stream()},
                    )
                ]
            )
        )
    assert "declares streams and also options.stream" in str(exc.value)


def test_no_normalize_no_streams_refused():
    with pytest.raises(ValidationError) as exc:
        Bundle.model_validate(_raw(adapters=[_adapter(normalize=None)]))
    assert "declares neither normalize nor streams" in str(exc.value)


@pytest.mark.parametrize(
    "overrides",
    [
        {"name": "bad.adapter"},
        {"normalize": None, "streams": {"bad.stream": _stream()}},
    ],
    ids=["dot_in_adapter_name", "dot_in_stream_name"],
)
def test_dot_in_name_refused(overrides):
    with pytest.raises(ValidationError) as exc:
        Bundle.model_validate(_raw(adapters=[_adapter(**overrides)]))
    assert "must not contain '.'" in str(exc.value)


def test_streams_empty_like_no_streams():
    # Round-trip safety (not a special refusal): `model_dump` always carries a
    # concrete `streams` value (`{}` when unused), so an explicit empty dict must
    # load exactly like an omitted one -- never refused, or every bundle's own
    # JSON round-trip (test_examples.py) would condemn itself.
    explicit_empty = Bundle.model_validate(_raw(adapters=[_adapter(streams={})]))
    omitted = Bundle.model_validate(_raw(adapters=[_adapter()]))
    assert explicit_empty == omitted


def test_native_streams_require_stream_from():
    with pytest.raises(ValidationError) as exc:
        Bundle.model_validate(
            _raw(
                adapters=[
                    _adapter(
                        transport="native",
                        normalize=None,
                        options={"path": "inbox"},
                        streams={"a": _stream()},
                    )
                ]
            )
        )
    assert "options.stream_from" in str(exc.value)


def test_native_stream_from_no_streams():
    with pytest.raises(ValidationError) as exc:
        Bundle.model_validate(
            _raw(
                adapters=[
                    _adapter(
                        transport="native",
                        options={"path": "inbox", "stream_from": "$.kind"},
                    )
                ]
            )
        )
    assert "stream_from only applies when" in str(exc.value)


def test_native_streams_with_stream_from():
    bundle = Bundle.model_validate(
        _raw(
            adapters=[
                _adapter(
                    transport="native",
                    normalize=None,
                    options={"path": "inbox", "format": "json", "stream_from": "$.data.kind"},
                    streams={"a": _stream(), "b": _stream(normalize={"mode": "passthrough", "type": "obs2"})},
                )
            ]
        )
    )
    assert set(bundle.adapters[0].streams) == {"a", "b"}


def test_streams_json_round_trip():
    # The invariant every example bundle is already held to (test_examples.py);
    # a streams-only adapter (`normalize: null`) must not be the exception.
    bundle = Bundle.model_validate(
        _raw(
            adapters=[
                _adapter(
                    transport="native",
                    normalize=None,
                    options={"path": "inbox", "stream_from": "$.kind"},
                    streams={"a": _stream()},
                )
            ]
        )
    )
    assert Bundle.model_validate_json(bundle.model_dump_json()) == bundle


# --- streams x extraction (ADR 0001 §7, §8): every load-time check reads EACH stream's
# own recipe, not a top-level one a streams-only adapter does not have. Every case
# below puts the offender in the SECOND stream behind a clean first one, so a check
# that only looks at one recipe lets the bundle through.

_STREAM_EXTRACTING = {
    "mode": "declarative",
    "type": "obs",
    "fields": {"cat": {"extract": "the category"}},
    "extractor": {"slm": "inference", "from": "$.text"},
}


def _streamed_adapter(second: dict[str, Any], catalog: dict[str, Any] | None = None) -> dict[str, Any]:
    return _adapter(
        normalize=None,
        catalog=catalog if catalog is not None else {"obs": {"cat": "string"}},
        streams={"a": _stream(), "b": second},
    )


def test_stream_extract_fields_loads():
    bundle = Bundle.model_validate(_raw(adapters=[_streamed_adapter({"normalize": _STREAM_EXTRACTING})]))
    assert bundle.adapters[0].streams["b"].normalize.extractor is not None


@pytest.mark.parametrize(
    ("second", "catalog", "reason"),
    [
        (
            {"normalize": _STREAM_EXTRACTING},
            {},
            "adapter 'feed' stream 'b': extract provenance needs a 'string' or 'number' "
            "catalog type to be checkable -- fields ['cat'] have no catalog type declared at all",
        ),
        (
            {"normalize": _STREAM_EXTRACTING},
            {"obs": {"cat": ["string"]}},  # unhashable: a clean refusal, never a bare TypeError
            "adapter 'feed' stream 'b': extract provenance needs a 'string' or 'number' "
            "catalog type to be checkable -- fields ['cat'] declare a catalog type other than",
        ),
        (
            {"normalize": {**_declarative(x={"path": "$.x"}), "extractor": _STREAM_EXTRACTING["extractor"]}},
            None,
            "adapter 'feed' stream 'b': normalize.extractor is declared but no field uses `extract`",
        ),
        (
            {"normalize": {**_STREAM_EXTRACTING, "extractor": {"slm": "inference", "from": "$.text", "ner": "m"}}},
            None,
            "stream 'b': normalize.extractor.ner has no runtime reader yet",
        ),
        (
            {"normalize": {**_STREAM_EXTRACTING, "extractor": {"slm": "some-slm", "from": "$.text"}}},
            None,
            "stream 'b': normalize.extractor.slm 'some-slm' has no runtime reader yet",
        ),
        (
            {"normalize": {"mode": "custom", "handler": "p.m:f"}},
            None,
            "stream 'b': normalize.mode 'custom' has no runtime reader yet",
        ),
        (
            {"normalize": {"mode": "passthrough", "type": "obs"}, "ingest": {"durability": "transient"}},
            None,
            "stream 'b': ingest.durability 'transient' has no runtime reader yet",
        ),
        (
            {"normalize": {"mode": "envelope"}},
            {},
            "adapter 'feed' stream 'b': normalize mode 'envelope' requires a non-empty catalog",
        ),
        (
            {"normalize": {"type": "obs", "identity": {"strategy": "ephemeral"}}, "ingest": {"on_conflict": "ignore"}},
            None,
            "adapter 'feed' stream 'b': ingest.on_conflict 'ignore' never acts",
        ),
    ],
    ids=[
        "extract_without_catalog_type",
        "extract_with_unhashable_catalog_type",
        "extractor_without_an_extract_field",
        "extractor_ner",
        "extractor_unhonored_slm",
        "custom_mode",
        "durability_transient",
        "envelope_without_catalog",
        "ignore_under_ephemeral_identity",
    ],
)
def test_stream_recipe_refused_named(second, catalog, reason):
    with pytest.raises(ValidationError) as exc:
        Bundle.model_validate(_raw(adapters=[_streamed_adapter(second, catalog)]))
    assert reason in str(exc.value)


# --- values the runtime would silently drop or overwrite -------------------------
# Not "unbuilt yet" like the blocks above: each is a spelling no runtime path
# ever reads, so the reason names the field, why, and what to remove.


@pytest.mark.parametrize(
    ("provider", "location"),
    [("codex-cli", "remote"), ("claude-cli", "remote"), ("mlx", "local")],
)
def test_serverless_endpoint_refused(provider, location):
    inference = {"provider": provider, "model": "m", "location": location}
    Bundle.model_validate(_raw(inference=inference))  # the honored neighbour loads
    with pytest.raises(ValidationError) as exc:
        Bundle.model_validate(
            _raw(inference={**inference, "endpoint": "http://127.0.0.1:8080/v1"})
        )
    assert re.search(rf"inference.endpoint .* provider '{provider}'[^;]*remove endpoint", str(exc.value))


def test_serverless_match_dispatch():
    # Contracts sit below inference, so the set is declared in the contract;
    # this pins it to the constants `build_transport` dispatches on.
    from loom.contracts.bundle import _SERVERLESS_PROVIDERS
    from loom.inference.transport import CLAUDE_PROVIDER, CODEX_PROVIDER, MLX_PROVIDER

    assert _SERVERLESS_PROVIDERS == {CODEX_PROVIDER, CLAUDE_PROVIDER, MLX_PROVIDER}


def test_process_providers_match_dispatch():
    # The same pin as
    # test_serverless_match_dispatch above, for the
    # narrower subprocess-spawning subset (`mlx` is serverless but never
    # spawns a process).
    from loom.contracts.bundle import _PROCESS_PROVIDERS
    from loom.inference.transport import CLAUDE_PROVIDER, CODEX_PROVIDER

    assert _PROCESS_PROVIDERS == {CODEX_PROVIDER, CLAUDE_PROVIDER}


def test_host_endpoint_refused():
    # 'host' never reaches `build_transport` at all (ADR 0012 §4: the host
    # supplies its own transport directly), so this is its own check, not a
    # silent-drop case -- there's no "validates and gets silently dropped" step here.
    inference = {"provider": "host", "location": "local"}
    Bundle.model_validate(_raw(inference=inference))  # the honored neighbour loads
    with pytest.raises(ValidationError) as exc:
        Bundle.model_validate(
            _raw(inference={**inference, "endpoint": "http://127.0.0.1:8080/v1"})
        )
    assert "provider 'host'" in str(exc.value)


def test_model_required_unless_host():
    # Every provider still requires a model (regression: only 'host' relaxes
    # this, ADR 0012 §4 "the host supplies the model").
    with pytest.raises(ValidationError, match="inference.model is required unless"):
        Bundle.model_validate(_raw(inference={"provider": "local", "location": "local"}))
    Bundle.model_validate(_raw(inference={"provider": "host", "location": "local"}))


@pytest.mark.parametrize(
    ("transport", "options"),
    [
        ("native", {"path": "/tmp/x", "glob": "*.md"}),
        ("singer", {"command": ["tap-feed"], "config": "tap.json"}),
    ],
)
def test_unknown_adapter_option_is_refused(transport, options):
    with pytest.raises(ValidationError) as exc:
        Bundle.model_validate(_raw(adapters=[_adapter(transport=transport, options=options)]))
    msg = str(exc.value)
    assert "refused at load" in msg and "adapter 'feed'" in msg
    unknown = sorted(set(options) - {"path", "command"})
    assert re.search(
        rf"options {re.escape(str(unknown))} are not read by transport '{transport}'[^;]*remove them",
        msg,
    ), msg


@pytest.mark.parametrize(
    ("transport", "options"),
    [
        ("native", {"path": "/tmp/x", "pattern": "*.json", "recursive": True, "format": "json"}),
        ("singer", {"command": ["tap-feed"], "stream": "s", "state_path": "/tmp/s.json"}),
    ],
)
def test_honored_adapter_options_load(transport, options):
    Bundle.model_validate(_raw(adapters=[_adapter(transport=transport, options=options)]))


def _option_keys_read(module_path: str) -> set[str]:
    """Every string-literal key read off an ``options`` mapping in a module:
    ``….options.get("k")`` and ``….options["k"]``."""
    import ast
    from pathlib import Path

    tree = ast.parse(Path(module_path).read_text())
    keys: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and isinstance(node.func.value, ast.Attribute)
            and node.func.value.attr == "options"
            and node.args
            and isinstance(node.args[0], ast.Constant)
        ):
            keys.add(node.args[0].value)
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Attribute)
            and node.value.attr == "options"
            and isinstance(node.slice, ast.Constant)
        ):
            keys.add(node.slice.value)
    return keys


def test_honored_options_match_adapter_keys():
    # One declaration (`HONORED_OPTIONS`), checked against the reads: a key the
    # adapter reads but the contract refuses, or one the contract admits but no
    # adapter reads, fails here.
    import loom.adapters.filesystem as filesystem
    import loom.adapters.singer as singer
    from loom.contracts.adapter import HONORED_OPTIONS, Transport

    assert _option_keys_read(filesystem.__file__) == HONORED_OPTIONS[Transport.native]
    assert _option_keys_read(singer.__file__) == HONORED_OPTIONS[Transport.singer]


def test_user_set_revision_is_refused():
    loaded = Bundle.model_validate(_raw())
    with pytest.raises(ValidationError) as exc:
        Bundle.model_validate(_raw(revision="hand-set"))
    assert re.search(r"revision 'hand-set' is system-derived[^;]*remove it", str(exc.value))
    # A loaded bundle's own dump carries the derived hash, so it round-trips.
    assert Bundle.model_validate(_raw(revision=loaded.revision)) == loaded


def test_adapter_source_refused_at_load(tmp_path):
    # `source` was required but never read (`transport` picks the
    # implementation, `name` tags envelopes), so it is gone from the contract;
    # `extra="forbid"` turns a leftover spelling into a named load failure.
    import yaml

    from loom.config.loader import load_bundle
    from loom.errors import BundleInvalid

    path = tmp_path / "bundle.yaml"
    path.write_text(yaml.safe_dump(_raw(adapters=[_adapter()])))
    load_bundle(path)  # the honored neighbour loads
    path.write_text(yaml.safe_dump(_raw(adapters=[_adapter(source="tap-gmail")])))
    with pytest.raises(BundleInvalid) as exc:
        load_bundle(path)
    errors = exc.value.__cause__.errors()
    assert [(e["loc"], e["type"]) for e in errors] == [
        (("adapters", 0, "source"), "extra_forbidden")
    ]


# --- adapter declarations that validate and then do nothing or fail the build ----
# Contradictions, not unbuilt features: the reason says how to fix
# the bundle. The field-level checks live
# on `NormalizeSpec`, what a constructor refuses on
# `AdapterConfig._constructor_parity`, the cross-field no-ops on
# `AdapterConfig._refuse_inert`.

_FIELDS_FIX = "normalize.fields is only read under mode: declarative: set it, or remove fields"
_PATH_FIX = "adapter 'feed': transport 'native' requires options.path"
_COMMAND_FIX = "adapter 'feed': transport 'singer' requires options.command"
_TZ_FIX = "'source_timezone' is only valid with 'timestamp_from'"
_NATIVE = {"transport": "native", "options": {"path": "inbox"}}
_TIMED = {"type": "obs", "timestamp_from": "$.ts"}
_EPHEMERAL = {"type": "obs", "identity": {"strategy": "ephemeral"}}


def _native_format(fmt: Any) -> dict[str, Any]:
    return {"transport": "native", "options": {"path": "inbox", "format": fmt}}


def _zone(key: str) -> dict[str, Any]:
    return {"normalize": {**_TIMED, "source_timezone": key}}

# (case id, adapter overrides, the reason the refusal must carry)
_INERT = [
    (
        "fields_under_passthrough",
        {"normalize": {"mode": "passthrough", "type": "obs", "fields": {"x": {"path": "$.x"}}}},
        _FIELDS_FIX,
    ),
    (
        "fields_under_default_mode",
        {"normalize": {"type": "obs", "fields": {"x": {"literal": 1}}}},
        _FIELDS_FIX,
    ),
    ("native_without_path", {"transport": "native", "options": {}}, _PATH_FIX),
    ("native_with_empty_path", {"transport": "native", "options": {"path": ""}}, _PATH_FIX),
    ("singer_without_command", {"options": {}}, _COMMAND_FIX),
    ("singer_with_empty_command", {"options": {"command": []}}, _COMMAND_FIX),
    ("singer_with_string_command", {"options": {"command": "tap-feed"}}, _COMMAND_FIX),
    (
        "source_timezone_without_timestamp_from",
        {"normalize": {"type": "obs", "source_timezone": "America/Mexico_City"}},
        _TZ_FIX,
    ),
    (
        "source_timezone_without_timestamp_from_declarative",
        {"normalize": {**_declarative(), "source_timezone": "UTC"}},
        _TZ_FIX,
    ),
    (
        "on_conflict_ignore_under_ephemeral_identity",
        {"ingest": {"on_conflict": "ignore"}, "normalize": _EPHEMERAL},
        "adapter 'feed': ingest.on_conflict 'ignore' never acts under "
        "normalize.identity.strategy 'ephemeral'",
    ),
    (
        "literal_type_outside_its_catalog",
        {"normalize": {"type": "transaction"}, "catalog": {"txn": {"amount": "number"}}},
        "adapter 'feed': normalize.type 'transaction' is not a type its catalog declares ['txn']",
    ),
    (
        "native_api_token",
        {**_NATIVE, "auth": {"type": "api_token", "secret_ref": "vault://feed/token"}},
        "adapter 'feed': transport 'native' reads no credential, so auth.type 'api_token'",
    ),
    (
        # Routed here, not to the unbuilt-auth refusal: no auth type will ever reach a native adapter.
        "native_basic",
        {**_NATIVE, "auth": {"type": "basic", "secret_ref": "vault://feed/creds"}},
        "adapter 'feed': transport 'native' reads no credential, so auth.type 'basic'",
    ),
    (
        "native_format_unknown",
        _native_format("yaml"),
        "adapter 'feed': options.format 'yaml' is not a format transport 'native' reads",
    ),
    (
        "native_format_not_a_string",
        _native_format(["json"]),
        "adapter 'feed': options.format ['json'] is not a format transport 'native' reads",
    ),
    (
        "source_timezone_unknown",
        _zone("Not/AZone"),
        "source_timezone 'Not/AZone' is not a zone in the IANA tz database",
    ),
    (
        "source_timezone_absolute_path",
        _zone("/etc/localtime"),
        "source_timezone '/etc/localtime' is not a zone in the IANA tz database",
    ),
    (
        # The gate reads '' as no zone at all (falsy), so it never attempts
        # `ZoneInfo('')` and never fails to build -- the refusal says so now
        # instead of claiming a build failure that cannot happen for this value.
        "source_timezone_empty",
        _zone(""),
        "source_timezone '' is empty, which the gate treats as unset",
    ),
    (
        # ADR 0001 §8: an extract field the catalog never
        # declares a type for at all has nothing to check against --
        # refused at load, not merely held at runtime. The cascade itself is
        # honored (`slm: inference`) so `_refuse_unhonored` doesn't fire first.
        "extract_field_without_any_catalog_type",
        {
            "normalize": {
                **_declarative(cat={"extract": "the category"}),
                "extractor": {"slm": "inference", "from": "$.text"},
            }
        },
        "fields ['cat'] have no catalog type declared at all",
    ),
    (
        # Same check, the other half: a catalog type the check can't apply to.
        "extract_field_with_uncheckable_catalog_type",
        {
            "normalize": {
                **_declarative(cat={"extract": "the category"}),
                "extractor": {"slm": "inference", "from": "$.text"},
            },
            "catalog": {"obs": {"cat": "boolean"}},
        },
        "fields ['cat'] declare a catalog type other than 'string'/'number'",
    ),
    (
        # Same check, a catalog type value that is not even a string: a list is
        # unhashable, and the validator used to raise a bare TypeError on it
        # (not a load refusal at all) -- pinned for a list and a mapping.
        "extract_field_with_list_catalog_type",
        {
            "normalize": {
                **_declarative(cat={"extract": "the category"}),
                "extractor": {"slm": "inference", "from": "$.text"},
            },
            "catalog": {"obs": {"cat": ["string"]}},
        },
        "fields ['cat'] declare a catalog type other than 'string'/'number'",
    ),
    (
        # ... and one type entry declaring it right while another declares a mapping.
        "extract_field_with_mapping_catalog_type_under_a_second_type",
        {
            "normalize": {
                **_declarative(cat={"extract": "the category"}),
                "extractor": {"slm": "inference", "from": "$.text"},
            },
            "catalog": {"obs": {"cat": "string"}, "other": {"cat": {"kind": "string"}}},
        },
        "fields ['cat'] declare a catalog type other than 'string'/'number'",
    ),
    (
        # An extractor no field uses never runs (ADR 0001: a spec must not
        # describe work that never runs). The cascade is honored, so
        # `_refuse_unhonored` does not fire first.
        "extractor_alone_with_honored_slm",
        {
            "normalize": {
                **_declarative(x={"path": "$.x"}),
                "extractor": {"slm": "inference", "from": "$.text"},
            }
        },
        "normalize.extractor is declared but no field uses `extract` or `fallback_extract`, "
        "so it would never run: remove the extractor, or give a field an `extract` instruction",
    ),
    (
        # passthrough keeps the whole record and reads no `fields`, so no field
        # can ever use extract there: the extractor is just as idle.
        "extractor_under_passthrough",
        {
            "normalize": {
                "mode": "passthrough",
                "type": "obs",
                "extractor": {"slm": "inference", "from": "$.text"},
            }
        },
        "normalize.extractor is declared but no field uses `extract` or `fallback_extract`",
    ),
]


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [case[1:] for case in _INERT],
    ids=[case[0] for case in _INERT],
)
def test_inert_adapter_refused_with_fix(overrides, reason):
    with pytest.raises(ValidationError) as exc:
        Bundle.model_validate(_raw(adapters=[_adapter(**overrides)]))
    msg = str(exc.value)
    assert reason in msg, msg
    assert not re.search(r"#\d+", msg), msg  # a refusal never names an issue


@pytest.mark.parametrize(
    "overrides",
    [
        {"normalize": _declarative(x={"path": "$.x"})},
        {"normalize": {"type": "obs", "timestamp_from": "$.ts", "source_timezone": "UTC"}},
        {"transport": "native", "options": {"path": "inbox"}},
        {"options": {"command": ["tap-feed"]}},
        {"normalize": _EPHEMERAL},
        {"ingest": {"on_conflict": "update"}, "normalize": _EPHEMERAL},
        {"normalize": {"type": "txn"}, "catalog": {"txn": {"amount": "number"}}},
        {"normalize": {"type_from": "$.kind"}, "catalog": {"txn": {"amount": "number"}}},
        {**_NATIVE, "auth": {"type": "none"}},
        _native_format("text"),
        _native_format("json"),
        _zone("America/Mexico_City"),
    ],
    ids=[
        "fields_declarative",
        "source_timezone_with_timestamp_from",
        "native_path",
        "singer_command",
        "ephemeral_identity",
        "ephemeral_identity_update",
        "literal_type_in_its_catalog",
        "type_from_is_per_record",
        "native_auth_none",
        "native_format_text",
        "native_format_json",
        "source_timezone_iana_key",
    ],
)
def test_live_adapter_neighbours_still_load(overrides):
    Bundle.model_validate(_raw(adapters=[_adapter(**overrides)]))


@pytest.mark.parametrize(
    ("transport", "options"),
    [
        ("native", {}),
        ("native", {"path": ""}),
        ("native", {"path": None}),
        ("native", {"path": "inbox"}),
        ("singer", {}),
        ("singer", {"command": []}),
        ("singer", {"command": "tap-feed"}),
        ("singer", {"command": ["tap-feed", 1]}),
        ("singer", {"command": ["tap-feed"]}),
    ],
)
def test_required_refusal_matches_ctor(transport, options):
    # The contract mirrors what each constructor cannot run without, so a loaded
    # adapter always builds and a refused one never would have: the warn-and-skip
    # path `python -m loom.core` used to take for these is gone.
    from loom.adapters import FilesystemPollAdapter, SingerAdapter
    from loom.contracts import AdapterConfig

    build = {"native": FilesystemPollAdapter, "singer": SingerAdapter}[transport]
    valid = {"native": {"path": "inbox"}, "singer": {"command": ["tap-feed"]}}[transport]
    unchecked = AdapterConfig.model_validate(
        _adapter(transport=transport, options=valid)
    ).model_copy(update={"options": options})
    try:
        build(unchecked)
        constructs = True
    except ValueError:
        constructs = False
    try:
        AdapterConfig.model_validate(_adapter(transport=transport, options=options))
        loads = True
    except ValidationError:
        loads = False
    assert loads is constructs


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("auth", {"type": "none"}),
        ("auth", {"type": "api_token", "secret_ref": "vault://feed/token"}),
        ("options", {"path": "inbox", "format": "text"}),
        ("options", {"path": "inbox", "format": "json"}),
        ("options", {"path": "inbox", "format": "yaml"}),
        ("options", {"path": "inbox", "format": None}),
        ("options", {"path": "inbox", "format": ["json"]}),
        ("normalize", {**_TIMED, "source_timezone": "UTC"}),
        ("normalize", {**_TIMED, "source_timezone": "America/Mexico_City"}),
        ("normalize", {**_TIMED, "source_timezone": "Not/AZone"}),
        ("normalize", {**_TIMED, "source_timezone": "America"}),
        ("normalize", {**_TIMED, "source_timezone": "/etc/localtime"}),
    ],
)
def test_native_refusal_matches_ctor(field, value):
    # An auth, format, or zone the native constructor (and the gate it builds)
    # would fail on is refused at load, and one it builds with still loads.
    from loom.adapters import FilesystemPollAdapter
    from loom.contracts import AdapterConfig, AuthSpec, NormalizeSpec

    unvalidated = {
        "auth": AuthSpec.model_validate,
        "options": dict,
        "normalize": lambda v: NormalizeSpec.model_construct(**v),
    }[field](value)
    unchecked = AdapterConfig.model_validate(_adapter(**_NATIVE)).model_copy(
        update={field: unvalidated}
    )
    try:
        FilesystemPollAdapter(unchecked)
        constructs = True
    except Exception:  # ValueError, ZoneInfoNotFoundError (a KeyError), TypeError
        constructs = False
    try:
        AdapterConfig.model_validate(_adapter(**{**_NATIVE, field: value}))
        loads = True
    except ValidationError:
        loads = False
    assert loads is constructs


def test_native_formats_match_adapter():
    # One declaration (`NATIVE_FORMATS`), pinned to the constructor's own set.
    import loom.adapters.filesystem as filesystem
    from loom.contracts.adapter import NATIVE_FORMATS

    assert filesystem._FORMATS == NATIVE_FORMATS


# --- every refusal says what follows: nothing reads it yet, or what to change ----
# A refusal never names an issue: it names the field (ADR 0007 §7).


def _refusal_reasons() -> list[str]:
    """The literal text of every reason a `_refuse_unhonored` validator can
    append (f-string holes as ``{}``), walked from source so a refusal added
    without a case in the tables above is still checked."""
    import ast
    from pathlib import Path

    import loom.contracts.adapter as adapter_contract
    import loom.contracts.bundle as bundle_contract

    def literal(node: ast.expr) -> str:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        assert isinstance(node, ast.JoinedStr), ast.dump(node)
        return "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)

    reasons = []
    for module in (bundle_contract, adapter_contract):
        for fn in ast.walk(ast.parse(Path(module.__file__).read_text())):
            if isinstance(fn, ast.FunctionDef) and fn.name == "_refuse_unhonored":
                reasons += [
                    literal(call.args[0])
                    for call in ast.walk(fn)
                    if isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "append"
                    and isinstance(call.func.value, ast.Name)
                    and call.func.value.id == "refused"
                ]
    return reasons


def test_refusal_says_what_follows():
    reasons = _refusal_reasons()
    assert reasons
    for reason in reasons:
        assert not re.search(r"#\d+", reason), reason
        assert _UNREAD in reason or re.search(r"-- .*\b(remove|set|declare)\b", reason), reason
    # The source walk and the case tables agree: every tail a case asserts is
    # one a reason can say.
    tails = {case[-1] for case in _REFUSED + _ADAPTER_REFUSED}
    assert all(any(tail in reason for reason in reasons) for tail in tails), tails


def test_refusal_descriptions_no_issue():
    # Field descriptions and model docstrings render into docs/schema.md, so an
    # issue number there misleads a bundle author as much as one in a reason.
    import inspect

    from pydantic import BaseModel

    import loom.contracts.adapter as adapter_contract
    import loom.contracts.bundle as bundle_contract

    texts: list[tuple[str, str]] = []
    for module in (bundle_contract, adapter_contract):
        for name, cls in vars(module).items():
            if not inspect.isclass(cls) or cls.__module__ != module.__name__:
                continue
            texts.append((name, cls.__doc__ or ""))
            if issubclass(cls, BaseModel):
                texts += [(f"{name}.{f}", i.description or "") for f, i in cls.model_fields.items()]
    refusing = [(where, text) for where, text in texts if "refused at load" in text.lower()]
    assert refusing
    for where, text in refusing:
        assert not re.search(r"#\d+", text), (where, text)


# --- a zone is accepted only in its canonical spelling ---------------------------
# macOS's file system is case-insensitive, so `ZoneInfo("europe/paris")` resolves there
# and fails on Linux. ADR 0012 §3's "same bundle, same answer, or an honest refusal" means
# the loader refuses the wrong-case key on every OS and says what the key should be.


def _zoned(field: str, key: str) -> dict[str, Any]:
    if field == "timezone":
        return _raw(timezone=key)
    return _raw(adapters=[_adapter(**_zone(key))])


_ZONE_FIELDS = ["timezone", "source_timezone"]


@pytest.mark.parametrize("field", _ZONE_FIELDS)
@pytest.mark.parametrize(
    ("wrong", "canonical"),
    [
        ("europe/paris", "Europe/Paris"),
        ("EUROPE/PARIS", "Europe/Paris"),
        ("america/mexico_city", "America/Mexico_City"),
        ("utc", "UTC"),
    ],
)
def test_wrong_case_zone_refused(field, wrong, canonical):
    with pytest.raises(ValidationError) as exc:
        Bundle.model_validate(_zoned(field, wrong))
    msg = str(exc.value)
    assert f"{field} {wrong!r}" in msg, msg
    assert repr(canonical) in msg, msg  # the refusal says what to write instead
    Bundle.model_validate(_zoned(field, canonical))  # and that spelling loads


@pytest.mark.parametrize("field", _ZONE_FIELDS)
@pytest.mark.parametrize("key", ["posixrules", "posix/Europe/Paris", "right/Europe/Paris"])
def test_path_not_a_zone_refused(field, key):
    # `ZoneInfo` reads a key as a path: `posixrules` resolves on macOS, `posix/...` on
    # many Linux distributions, neither in the tz database's own list of zones.
    with pytest.raises(ValidationError, match="is not a zone in the IANA tz database"):
        Bundle.model_validate(_zoned(field, key))


@pytest.mark.parametrize("field", _ZONE_FIELDS)
def test_unknown_zone_no_suggestion(field):
    with pytest.raises(ValidationError) as exc:
        Bundle.model_validate(_zoned(field, "Not/AZone"))
    assert "wrong case" not in str(exc.value)

"""The adapter side of a bundle, at load: what loads is typed, compiled and named so that it
runs; what cannot run is refused with a reason that names it (ADR 0007 §7). Every
test builds a model or a bundle and runs no cycle, subprocess or network.
"""

from __future__ import annotations

import re
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from loom.adapters import FilesystemPollAdapter, GateRejection, NormalizeGate, SingerAdapter
from loom.config.loader import load_bundle
from loom.contracts import AdapterConfig, AuthSpec, Bundle, FieldSource, NormalizeSpec, TriggerSpec
from loom.contracts.adapter import CATALOG_TYPES, HONORED_OPTIONS, Transport
from loom.errors import BundleInvalid
from loom.secrets.file_backend import SecretResolutionError, _parse_ref


def _bundle(*adapters: dict[str, Any], **goal: Any) -> dict[str, Any]:
    return {
        "name": "adapter-load",
        "schema_version": "v1",
        "goal": {"objectives": {"quiet": "m.count_x == 0"}, **goal},
        "measures": {"count_x": {"aggregation": "count", "default": 0}},
        "behavior": {"directive": "a terse test agent"},
        "inference": {"provider": "local", "model": "m", "endpoint": "http://127.0.0.1:8080/v1", "location": "local",
                      "structured_output": "prompt_fallback"},
        "adapters": list(adapters),
    }


def _singer(**overrides: Any) -> dict[str, Any]:
    adapter: dict[str, Any] = {
        "name": "feed",
        "transport": "singer",
        "trigger": {"mode": "poll"},
        "normalize": {"mode": "passthrough", "type": "obs"},
        "options": {"command": ["tap-feed"]},
    }
    adapter.update(overrides)
    return adapter


def _native(options: dict[str, Any] | None = None, **overrides: Any) -> dict[str, Any]:
    return _singer(transport="native", options={"path": "inbox", **(options or {})}, **overrides)


def _push(**overrides: Any) -> dict[str, Any]:
    adapter: dict[str, Any] = {
        "name": "hook",
        "trigger": {"mode": "push"},
        "normalize": {"mode": "passthrough", "type": "note"},
    }
    adapter.update(overrides)
    return adapter


def _refused(adapter: dict[str, Any], *reasons: str) -> str:
    with pytest.raises(ValidationError) as exc:
        AdapterConfig.model_validate(adapter)
    message = str(exc.value)
    for reason in reasons:
        assert reason in message, message
    return message


# --- the cadence is goal.evaluate_every alone ----------------------------------------------


def test_interval_names_its_successor():
    for mode in ("poll", "push"):
        _refused({**_push(), "trigger": {"mode": mode, "interval": "5m"}},
                 "trigger.interval is removed", "goal.evaluate_every alone sets the cadence")
    both = str(pytest.raises(ValidationError, TriggerSpec, mode="poll", interval="5m", route="/hook").value)
    assert "trigger.interval is removed" in both and "trigger.route is removed" in both


def test_interval_in_a_file_is_refused(tmp_path):
    path = tmp_path / "bundle.yaml"
    path.write_text(yaml.safe_dump(_bundle(_native(trigger={"mode": "poll", "interval": "1d"}))))
    with pytest.raises(BundleInvalid) as exc:
        load_bundle(path)
    assert "goal.evaluate_every alone sets the cadence" in str(exc.value.__cause__)


@pytest.mark.parametrize("every", ["5m", "1h", "1d"])
def test_poll_needs_no_interval(every):
    bundle = Bundle.model_validate(_bundle(_native(), evaluate_every=every))
    assert bundle.goal.evaluate_every == every and bundle.adapters[0].trigger.mode.value == "poll"


# --- JSONPaths compile at load -------------------------------------------------------------

_BAD = "$[["

_PATH_PLACES = {
    "timestamp_from": lambda bad: _singer(normalize={"mode": "passthrough", "type": "obs", "timestamp_from": bad}),
    "type_from": lambda bad: _singer(normalize={"mode": "passthrough", "type_from": bad}),
    "identity.key": lambda bad: _singer(
        normalize={"mode": "passthrough", "type": "obs", "identity": {"strategy": "natural_key", "key": ["$.id", bad]}}
    ),
    "fields.path": lambda bad: _singer(
        normalize={"mode": "declarative", "type": "obs", "fields": {"x": {"path": bad}}}
    ),
    "fields.fallback_path": lambda bad: _singer(
        normalize={
            "mode": "declarative", "type": "obs",
            "fields": {"x": {"path": bad, "fallback_extract": "the x"}},
            "extractor": {"slm": "inference", "from": "$.text"},
        },
        catalog={"obs": {"x": "string"}},
    ),
    "extractor.from": lambda bad: _singer(
        normalize={
            "mode": "declarative", "type": "obs",
            "fields": {"x": {"extract": "the x"}},
            "extractor": {"slm": "inference", "from": bad},
        },
        catalog={"obs": {"x": "string"}},
    ),
    "options.stream_from": lambda bad: _native(
        {"stream_from": bad}, normalize=None, streams={"a": {"normalize": {"type": "obs"}}}
    ),
    "streams.timestamp_from": lambda bad: _singer(
        normalize=None, streams={"a": {"normalize": {"type": "obs", "timestamp_from": bad}}}
    ),
}


@pytest.mark.parametrize("place", _PATH_PLACES)
def test_a_jsonpath_is_compiled_at_load(place):
    _refused(_PATH_PLACES[place](_BAD), f"'{_BAD}' is not a JSONPath")
    config = AdapterConfig.model_validate(_PATH_PLACES[place]("$.ok"))
    adapter = {"singer": SingerAdapter, "native": FilesystemPollAdapter}[config.transport.value]
    adapter(config)  # what loads builds: the gate compiles the very same paths


def test_an_empty_jsonpath_is_refused():
    for place in ("timestamp_from", "type_from", "fields.path"):
        _refused(_PATH_PLACES[place](""), "is not a JSONPath")


def test_the_gate_reads_the_contracts_paths():
    from loom.adapters import gate
    from loom.contracts.adapter import compile_jsonpath

    assert gate._Path("$.a.b", context="t")._compiled is compile_jsonpath("$.a.b")
    with pytest.raises(ValueError, match="invalid JSONPath in ctx"):
        gate._Path(_BAD, context="ctx")


# --- options are typed ---------------------------------------------------------------------

_BAD_NATIVE = [
    ("path", 5), ("path", ["a"]), ("path", True), ("pattern", 5), ("pattern", ""), ("pattern", "/abs/*.md"),
    ("recursive", "no"), ("recursive", "false"), ("recursive", "yes"), ("recursive", 1), ("recursive", 0),
    ("recursive", None), ("format", "yaml"),
]


@pytest.mark.parametrize(("key", "value"), _BAD_NATIVE, ids=[f"{k}={v!r}" for k, v in _BAD_NATIVE])
def test_a_native_option_has_its_type(key, value):
    _refused(_native({key: value}))


def test_a_native_option_names_what_it_got():
    _refused(_native({"recursive": "no"}), "options.recursive", "valid boolean", "(got 'no')", "fix the value")
    _refused(_native({"path": 5}), "options.path", "valid string", "(got 5)")


def test_yaml_no_is_a_flag_only_when_bare():
    # PyYAML reads bare yes/no/on/off as booleans and a quoted one as the string; `bool("no")` is true,
    # so a quoted flag would turn recursion on.
    def options(flag: str) -> dict[str, Any]:
        return yaml.safe_load(f"path: inbox\nrecursive: {flag}")

    for flag, want in (("no", False), ("off", False), ("false", False), ("yes", True), ("on", True), ("true", True)):
        loaded = AdapterConfig.model_validate(_native(options(flag)))
        assert loaded.options["recursive"] is want
    for flag in ('"no"', '"off"', '"false"', '"yes"', "'on'"):
        _refused(_native(options(flag)), "options.recursive")


def test_native_options_that_run_load():
    loaded = AdapterConfig.model_validate(
        _native({"pattern": "*.json", "recursive": True, "format": "json", "stream_from": "$.kind"},
                normalize=None, streams={"a": {"normalize": {"type": "obs"}}})
    )
    FilesystemPollAdapter(loaded)


_BAD_SINGER = [
    ("command", ["tap", 1]), ("command", [""]), ("command", ["", "--x"]), ("command", "tap-feed"),
    ("stream", 5), ("stream", ""), ("state_path", 5), ("state_path", ""), ("state_path", ["a"]),
]


@pytest.mark.parametrize(("key", "value"), _BAD_SINGER, ids=[f"{k}={v!r}" for k, v in _BAD_SINGER])
def test_a_singer_option_has_its_type(key, value):
    _refused(_singer(options={"command": ["tap-feed"], key: value}))


def test_singer_options_that_run_load():
    loaded = AdapterConfig.model_validate(
        _singer(options={"command": ["tap-feed", "--x", ""], "stream": "s", "state_path": "~/s.json"})
    )
    SingerAdapter(loaded)


def test_options_models_declare_the_keys():
    assert HONORED_OPTIONS[Transport.native] == {"path", "pattern", "recursive", "format", "stream_from"}
    assert HONORED_OPTIONS[Transport.singer] == {"command", "stream", "state_path"}
    assert HONORED_OPTIONS[Transport.host] == frozenset()


def test_options_defaults_are_the_adapters():
    import loom.adapters.filesystem as filesystem
    from loom.contracts.adapter import NativeOptions

    defaults = NativeOptions(path="x")
    assert (defaults.pattern, defaults.format, defaults.recursive) == (
        filesystem._DEFAULT_PATTERN, filesystem._DEFAULT_FORMAT, False,
    )


# --- names, references, the catalog ---------------------------------------------------------


@pytest.mark.parametrize("name", ["/tmp/evil", "../x", "a/b", "..", ".hidden", "", "a b", "-x", "a\\b", "a\nb", "é"])
def test_an_adapter_name_is_never_a_path(name):
    _refused(_singer(name=name), "must be a plain name")
    loaded = NormalizeGate(AdapterConfig.model_validate(_singer(name="loan-records")))
    assert loaded.normalize({"a": 1}).source == "loan-records"  # a name that loads is the stored source


@pytest.mark.parametrize("name", ["feed", "loan-records", "hold_desk", "A1", "_x", "9lives"])
def test_a_plain_adapter_name_loads(name, tmp_path):
    loaded = AdapterConfig.model_validate(_singer(name=name))
    assert SingerAdapter(loaded, state_dir=tmp_path)._state_path == tmp_path / f"{name}.json"


def test_a_dotted_name_keeps_its_reason():
    _refused(_singer(name="bad.adapter"), "must not contain '.'")


@pytest.mark.parametrize("ref", ["not-a-vault-ref", "vault://x", "vault://a/b/c", "vault://../etc/passwd", "vault://a/..",
                                 "vault:/a/b", "vault://a/b\n", "vault://a b/c", "file://a/b", " vault://a/b"])
def test_a_malformed_secret_ref_is_refused(ref):
    _refused(_singer(auth={"type": "api_token", "secret_ref": ref}), "must be spelled 'vault://<namespace>/<name>'")


@pytest.mark.parametrize("ref", ["vault://gmail/oauth", "vault://a-b/c_d", "vault://N1/n2"])
def test_a_wellformed_secret_ref_resolves(ref):
    AdapterConfig.model_validate(_singer(auth={"type": "api_token", "secret_ref": ref}))
    _parse_ref(ref)  # the secret store reads every spelling the contract admits


def test_a_ref_the_store_reads_is_loaded():
    refs = ["vault://x", "vault://../e/p", "vault://a/b/c", "plain", "vault://a/b\n", "vault://a/b", "vault://a/b ",
            "vault://a_b/c-d", "vault://é/x", "vault://a.b/c", "VAULT://a/b", "vault://a/b#", "vault:///b", "vault://a/"]
    for ref in refs:
        try:
            AuthSpec(type="api_token", secret_ref=ref)
        except ValidationError:
            continue
        _parse_ref(ref)  # accepted at load, so it must resolve at fetch
    with pytest.raises(SecretResolutionError):
        _parse_ref("vault://x")


def test_secret_ref_beside_none_is_refused():
    with pytest.raises(ValidationError, match="must not set a secret_ref"):
        AuthSpec(type="none", secret_ref="vault://a/b")
    with pytest.raises(ValidationError, match="requires a secret_ref"):
        AuthSpec(type="api_token")


@pytest.mark.parametrize("kind", CATALOG_TYPES)
def test_every_catalog_type_loads(kind):
    AdapterConfig.model_validate(_singer(catalog={"obs": {"f": kind}}))


@pytest.mark.parametrize("kind", ["float", "int", "str", "bool", "banana", "String", "", 5, None, ["string"], {"t": "string"}])
def test_a_catalog_type_is_in_vocabulary(kind):
    message = _refused(_singer(catalog={"obs": {"f": kind}}), "catalog field types must be one of")
    assert "'string', 'number', 'integer', 'boolean', 'array'" in message and "obs.f" in message


def test_extract_field_type_keeps_reason():
    _refused(
        _singer(
            normalize={"mode": "declarative", "type": "obs", "fields": {"cat": {"extract": "the category"}},
                       "extractor": {"slm": "inference", "from": "$.text"}},
            catalog={"obs": {"cat": "boolean"}},
        ),
        "declare a catalog type other than 'string'/'number'",
    )


# --- values that were spelled and did nothing -------------------------------------------------


def test_literal_null_refused_zero_kept():
    with pytest.raises(ValidationError, match=r"`literal: null` sets none"):
        FieldSource(literal=None)
    spec = NormalizeSpec(mode="declarative", type="obs", fields={
        "zero": FieldSource(literal=0), "off": FieldSource(literal=False), "empty": FieldSource(literal=""),
    })
    gate = NormalizeGate(AdapterConfig.model_validate(_singer(normalize=spec.model_dump())))
    assert gate.normalize({}).fields == {"zero": 0, "off": False, "empty": ""}


def test_a_blank_type_is_refused():
    _refused(_singer(normalize={"mode": "passthrough", "type": "", "type_from": "$.kind"}),
             "normalize.type is empty, which the gate treats as unset")


def test_push_loads_without_transport():
    loaded = AdapterConfig.model_validate(_push())
    assert "transport" not in loaded.model_fields_set and "transport" not in loaded.model_dump()
    assert AdapterConfig.model_validate(loaded.model_dump()) == loaded


def test_a_mail_hosts_adapter_loads():
    # The shape the mail connector's host adapter declares (connectors/adapters): a host
    # transport, path-else-extract fields over the host's namespace, a text for the model.
    raw = {
        "name": "gmail",
        "transport": "host",
        "trigger": {"mode": "poll"},
        "normalize": {
            "mode": "declarative", "type": "email", "timestamp_from": "$.internal_date",
            "identity": {"strategy": "natural_key", "key": ["$.id"]},
            "fields": {
                "subject": {"path": "$.subject"},
                "amount": {"path": "$.host.amount", "fallback_extract": "the amount paid"},
            },
            "extractor": {"slm": "inference", "from": "$.text"},
        },
        "catalog": {"email": {"amount": "string"}},
    }
    loaded = AdapterConfig.model_validate(raw)
    NormalizeGate(loaded)
    assert loaded.transport is Transport.host and loaded.options == {}
    Bundle.model_validate(_bundle(raw, evaluate_every="5m"))


def test_the_example_bundles_load_and_build():
    from pathlib import Path

    from loom.core.__main__ import _build_adapters

    for path in sorted(Path(__file__).parent.glob("bundles/bundle.*.yaml")):
        bundle = load_bundle(path, allow_host=True)
        assert all(re.fullmatch(r"[A-Za-z0-9_-]+", a.name) for a in bundle.adapters), path.name
        assert all("interval" not in a.trigger.model_dump() for a in bundle.adapters)
        if not any(a.transport is Transport.host for a in bundle.adapters):
            for adapter in _build_adapters(bundle):
                assert adapter.config in bundle.adapters


# --- what each transport, trigger, credential and cascade does ---------------------------------


def test_transport_picks_the_adapter(tmp_path):
    from loom.core.__main__ import _build_adapters

    bundle = Bundle.model_validate(_bundle(_native(name="dir"), _singer(name="tap"), _push(name="hook")))
    built = _build_adapters(bundle)
    assert [(a.config.name, type(a)) for a in built] == [("dir", FilesystemPollAdapter), ("tap", SingerAdapter)]
    _refused(_singer(transport="mcp"), "transport 'mcp' has no runtime reader yet")
    _refused(_push(transport="native"), "transport 'native' cannot be honored")


def test_trigger_mode_picks_who_fetches():
    from loom.core.__main__ import _build_adapters

    bundle = Bundle.model_validate(_bundle(_singer(name="polled"), _push(name="pushed")))
    assert [a.config.name for a in _build_adapters(bundle)] == ["polled"]  # a push adapter is never fetched
    assert {a.name: a.trigger.mode.value for a in bundle.adapters} == {"polled": "poll", "pushed": "push"}
    _refused(_singer(trigger={"mode": "stream"}), "trigger.mode 'stream' has no runtime reader yet")
    _refused(_singer(trigger={"mode": "poll", "options": {"topic": "t"}}), "trigger.options has no runtime reader yet")
    AdapterConfig.model_validate(_singer(trigger={"mode": "poll", "options": {}}))


def test_auth_type_reaches_only_singer():
    ref = {"secret_ref": "vault://feed/token"}
    AdapterConfig.model_validate(_singer(auth={"type": "api_token", **ref}))
    for kind in ("none",):
        for adapter in (_singer(), _native(), _push()):
            AdapterConfig.model_validate({**adapter, "auth": {"type": kind}})
    for adapter in (_native(), _push(), _singer(transport="host", options={})):
        _refused({**adapter, "auth": {"type": "api_token", **ref}}, "reads no credential")
    for kind in ("basic", "oauth2"):
        _refused(_singer(auth={"type": kind, **ref}), f"auth.type '{kind}'", "not built")


def test_slm_must_be_inference():
    def cascade(**extra: Any) -> dict[str, Any]:
        return _singer(
            normalize={"mode": "declarative", "type": "obs", "fields": {"x": {"extract": "the x"}},
                       "extractor": {"slm": "inference", "from": "$.text", **extra}},
            catalog={"obs": {"x": "string"}},
        )

    AdapterConfig.model_validate(cascade())
    _refused(cascade(slm="phi-3"), "normalize.extractor.slm 'phi-3' has no runtime reader yet", "only 'inference'")
    _refused(cascade(ner="m"), "normalize.extractor.ner has no runtime reader yet")


def test_durable_keeps_no_raw_copy():
    from datetime import datetime, timezone

    ingested = datetime(2026, 1, 1, tzinfo=timezone.utc)
    built = NormalizeGate(AdapterConfig.model_validate(_singer())).normalize({"a": 1}, ingested_at=ingested)
    assert built.raw_ref is None and built.fields == {"a": 1}  # the recipe's result is all Loom keeps
    tap = NormalizeGate(AdapterConfig.model_validate(
        _singer(normalize={"mode": "envelope"}, catalog={"obs": {}})
    )).normalize(
        {"id": "i", "type": "obs", "timestamp": "2026-01-01T00:00:00Z", "raw_ref": "/tap/row-1"}, ingested_at=ingested
    )
    assert tap.raw_ref == "/tap/row-1"  # an envelope-mode tap's own pointer is kept as sent
    AdapterConfig.model_validate(_singer(ingest={"durability": "durable"}))
    _refused(_singer(ingest={"durability": "transient"}), "ingest.durability 'transient' has no runtime reader yet")


# --- an instruction, a NUL byte, a name's case ---------------------------------------------


def _extracting(**field: Any) -> dict[str, Any]:
    return _singer(
        normalize={"mode": "declarative", "type": "obs", "fields": {"x": {**field}},
                   "extractor": {"slm": "inference", "from": "$.text"}},
        catalog={"obs": {"x": "string"}},
    )


@pytest.mark.parametrize("blank", ["", " ", "\t\n ", "\u00a0"])
def test_a_blank_instruction_is_refused(blank):
    _refused(_extracting(extract=blank), "the instruction is blank")
    _refused(_extracting(path="$.x", fallback_extract=blank), "the instruction is blank")
    with pytest.raises(ValidationError, match="the instruction is blank"):
        FieldSource(extract=blank)
    AdapterConfig.model_validate(_extracting(extract="the x"))
    AdapterConfig.model_validate(_extracting(path="$.x", fallback_extract="the x"))


_NUL = "\0"


@pytest.mark.parametrize(("transport", "key", "bad", "good"), [
    ("singer", "command", ["true", _NUL], ["true", "--a"]),
    ("singer", "command", [f"tap{_NUL}"], ["tap"]),
    ("singer", "command", ["tap", f"--a{_NUL}b"], ["tap", "--ab"]),
    ("singer", "state_path", f"s{_NUL}.json", "s.json"),
    ("native", "path", f"in{_NUL}box", "inbox"),
    ("native", "pattern", f"*{_NUL}.md", "*.md"),
], ids=lambda v: repr(v)[:24])
def test_a_nul_byte_is_refused(transport, key, bad, good):
    base = {"singer": {"command": ["tap-feed"]}, "native": {"path": "inbox"}}[transport]
    _refused(_singer(transport=transport, options={**base, key: bad}), f"options.{key}", "NUL byte")
    AdapterConfig.model_validate(_singer(transport=transport, options={**base, key: good}))


def test_a_nul_command_crashes_a_launch():
    # Why the load refuses it: the launch raises `ValueError`, which `SingerAdapter.fetch` does not tolerate.
    import asyncio

    async def launch() -> None:
        await asyncio.create_subprocess_exec("true", _NUL)

    with pytest.raises(ValueError, match="null"):
        asyncio.run(launch())


def test_names_differing_by_case_are_refused():
    with pytest.raises(ValidationError, match=r"\['Feed', 'feed'\] differ only by case"):
        Bundle.model_validate(_bundle(_singer(name="feed"), _singer(name="Feed")))
    with pytest.raises(ValidationError, match="duplicate adapter name"):
        Bundle.model_validate(_bundle(_singer(name="feed"), _singer(name="feed")))
    bundle = Bundle.model_validate(_bundle(_singer(name="feed"), _singer(name="feed2"), _singer(name="Other")))
    assert [a.name for a in bundle.adapters] == ["feed", "feed2", "Other"]


# --- what a catalog does -----------------------------------------------------------------------


def test_catalog_effects():
    # The gate rejects a type outside the catalog (a record, then every mode).
    typed = AdapterConfig.model_validate(
        _singer(normalize={"mode": "passthrough", "type_from": "$.kind"}, catalog={"seen": {}})
    )
    gate = NormalizeGate(typed)
    assert gate.normalize({"kind": "seen"}).type == "seen"
    with pytest.raises(GateRejection, match="declared catalog"):
        gate.normalize({"kind": "unseen"})
    # A literal type must be one the catalog declares; an envelope source needs a catalog at all.
    _refused(_singer(normalize={"mode": "passthrough", "type": "unseen"}, catalog={"seen": {}}),
             "is not a type its catalog declares ['seen']")
    _refused(_singer(normalize={"mode": "envelope"}), "requires a non-empty catalog")
    # An extract field needs a 'string' or 'number' type declared for it.
    _refused(_extracting(extract="the x") | {"catalog": {}}, "have no catalog type declared at all")
    _refused(_extracting(extract="the x") | {"catalog": {"obs": {"x": "array"}}},
             "declare a catalog type other than 'string'/'number'")
    # Its field names are the vocabulary a measure may read.
    def spend(field: str) -> dict[str, Any]:
        raw = _bundle(_singer(catalog={"obs": {"amount": "number"}}))
        raw["measures"] = {"spend": {"aggregation": "sum", "field": field, "window": "30d"}}
        raw["goal"]["objectives"] = {"quiet": "m.spend == 0"}
        return raw

    Bundle.model_validate(spend("fields.amount"))
    with pytest.raises(ValidationError, match=r"measure 'spend' field 'fields.amout'"):
        Bundle.model_validate(spend("fields.amout"))

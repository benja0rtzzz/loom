"""Contract schema verification.

Doubles as the TODO 'verify' step: instantiate every model and validate a sample
bundle that exercises each normalize mode + the new schema fields.
"""

import pytest
from pydantic import ValidationError

from loom.contracts import (
    AdapterConfig,
    Aggregation,
    AgentsSpec,
    AuditColumn,
    AuditConfig,
    AuditPayloads,
    AuthSpec,
    AuthType,
    BehaviorSpec,
    Bundle,
    Capability,
    ChildApproval,
    ChildPersistence,
    ChildRef,
    Duration,
    Envelope,
    ErasureScope,
    ExportColumn,
    ExportFormat,
    ExportProjection,
    ExportRow,
    ExportWhere,
    ExtractorCascade,
    FieldSource,
    IdentitySpec,
    IdentityStrategy,
    IngestSpec,
    InferenceConfig,
    Limits,
    Locality,
    MeasureSpec,
    NotificationChannel,
    NotificationRule,
    NotificationTransport,
    ObservabilityConfig,
    Objective,
    OnFull,
    OnParentExit,
    OutputField,
    OutputSchema,
    PendingExtraction,
    RetentionSpec,
    RetrievalMemory,
    RollingWindowMemory,
    TieredMemory,
    NormalizeMode,
    ObjectiveSpec,
    NormalizeSpec,
    StorageBackend,
    StorageConfig,
    StructuredOutputMode,
    Transport,
    TriggerMode,
    TriggerSpec,
    UnusedMeasureWarning,
    parse_duration,
)
from loom.audit.ledger import CheckpointStage, LedgerOutcome
from loom.contracts.action import ApprovalMode, Principal, PrincipalKind, RiskTier


def _adapter(
    name: str, normalize: NormalizeSpec, *, transport: Transport = Transport.native, **kw
) -> AdapterConfig:
    # Each transport's required option, else refused at load.
    options = {"path": "inbox"} if transport is Transport.native else {"command": ["tap"]}
    return AdapterConfig(
        name=name,
        transport=transport,
        trigger=TriggerSpec(mode=TriggerMode.poll),
        normalize=normalize,
        options=options,
        **kw,
    )


def _finance_bundle(**overrides) -> Bundle:
    adapters = [
        _adapter(
            "passthrough",
            NormalizeSpec(
                mode=NormalizeMode.passthrough,
                timestamp_from="$.ts",
                type="raw",
            ),
        ),
        _adapter(
            "declarative",
            NormalizeSpec(
                mode=NormalizeMode.declarative,
                identity=IdentitySpec(
                    strategy=IdentityStrategy.natural_key, key=["$.txn_id"]
                ),
                timestamp_from="$.posted_at",
                type="transaction",
                # extract provenance is refused at load, so path-only here.
                fields={
                    "amount": FieldSource(path="$.amount"),
                    "merchant": FieldSource(path="$.merchant.name"),
                },
                tags=["finance"],
            ),
            # api_token passes the secret through to a tap; native reads none.
            transport=Transport.singer,
            auth=AuthSpec(type=AuthType.api_token, secret_ref="vault://gmail/oauth"),
        ),
        _adapter(
            "envelope",
            NormalizeSpec(mode=NormalizeMode.envelope),
            transport=Transport.singer,
            catalog={"statement_line": {"amount": "number"}},
        ),
    ]
    kwargs = dict(
        name="finance",
        schema_version="v1",
        secrets={"namespaces": ["gmail"]},
        goal=ObjectiveSpec(
            objectives={"spend_mxn": "m.spend_mxn <= 2000"},
        ),
        measures={
            "spend_mxn": MeasureSpec(
                aggregation=Aggregation.sum,
                field="fields.amount",
                filter="type == 'transaction'",
                window="30d",
            ),
        },
        behavior=BehaviorSpec(
            directive="A cautious finance assistant that watches discretionary spend (MXN).",
            principles=["Prefer flagging over acting.", "Round to whole pesos."],
            personality="terse, dry",
        ),
        adapters=adapters,
        memory=TieredMemory(),
        storage=StorageConfig(backend=StorageBackend.sqlite, location=Locality.local),
        capabilities=[
            Capability(
                method="notify",
                risk=RiskTier.read_only,
                approval=ApprovalMode.auto,
                params_schema={
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                },
            ),
            Capability(
                method="transfer",
                risk=RiskTier.dangerous,
                approval=ApprovalMode.human,
                params_schema={
                    "type": "object",
                    "properties": {"amount": {"type": "number"}},
                    "required": ["amount"],
                },
                condition="action.params.amount <= 10000",
            ),
        ],
        inference=InferenceConfig(
            provider="local",
            model="foundation-models:on-device",
            endpoint="http://127.0.0.1:8080/v1",
            location=Locality.local,
            structured_output=StructuredOutputMode.prompt_fallback,
        ),
    )
    kwargs.update(overrides)
    return Bundle(**kwargs)


# Every model is extra="forbid": a typo or a dead field is refused, never dropped.
# (id, build with one unknown key, the key the refusal names)
_UNKNOWN_KEYS = [
    ("bundle", lambda: _finance_bundle(bogus_extra_key="typo"), "bogus_extra_key"),
    # typo of 'backend'
    ("storage", lambda: StorageConfig(backand=StorageBackend.sqlite), "backand"),
    # typo of 'payloads'
    ("audit", lambda: AuditConfig(payload=AuditPayloads.lean), "payload"),
    ("objective", lambda: ObjectiveSpec(objectives={"x": "m.x <= 0"}, evluate_every="1d"),
     "evluate_every"),
    # no such field ('personality' exists)
    ("behavior", lambda: BehaviorSpec(directive="d", tone="dry"), "tone"),
    ("auth", lambda: AuthSpec(type=AuthType.none, bogus_extra_key=1), "bogus_extra_key"),
    ("normalize", lambda: NormalizeSpec(mode=NormalizeMode.passthrough, type="x", bogus_extra_key=1),
     "bogus_extra_key"),
    ("ingest", lambda: IngestSpec(bogus_extra_key=1), "bogus_extra_key"),
    ("adapter", lambda: _adapter(
        "loan-feed", NormalizeSpec(mode=NormalizeMode.envelope),
        catalog={"loan_record": {"loan_id": "string"}}, bogus_extra_key=1,
    ), "bogus_extra_key"),
    ("identity", lambda: IdentitySpec(strategy=IdentityStrategy.content, bogus_extra_key=1),
     "bogus_extra_key"),
    ("field_source", lambda: FieldSource(path="$.x", bogus_extra_key=1), "bogus_extra_key"),
    ("trigger", lambda: TriggerSpec(mode=TriggerMode.poll, bogus_extra_key=1),
     "bogus_extra_key"),
    ("capability", lambda: Capability(
        method="x", risk=RiskTier.read_only, approval=ApprovalMode.auto, bogus_extra_key=1,
    ), "bogus_extra_key"),
    # typo of 'filter'
    ("measure", lambda: MeasureSpec(aggregation=Aggregation.count, fiter="type == 'x'"), "fiter"),
    ("limits", lambda: Limits(bogus_extra_key=1), "bogus_extra_key"),
    # a deleted field must hard-reject, not vanish
    ("inference", lambda: InferenceConfig(
        provider="local", model="m", location=Locality.local, max_retries=2,
    ), "max_retries"),
    ("child_ref", lambda: ChildRef(bundle="bundles/child.yaml", bogus_extra_key=1),
     "bogus_extra_key"),
    ("agents", lambda: AgentsSpec(bogus_extra_key=1), "bogus_extra_key"),
    ("export_where", lambda: ExportWhere(bogus=True), "bogus"),
    ("export_row", lambda: _export_row(bogus=True), "bogus"),
]


@pytest.mark.parametrize(
    ("build", "key"), [c[1:] for c in _UNKNOWN_KEYS], ids=[c[0] for c in _UNKNOWN_KEYS]
)
def test_model_forbids_unknown_keys(build, key):
    with pytest.raises(ValidationError, match=key):
        build()


def test_sample_bundle_normalize_modes():
    bundle = _finance_bundle()
    # `custom` is refused at load (tests/test_refusals.py pins it).
    honored = set(NormalizeMode) - {NormalizeMode.custom}
    assert {a.normalize.mode for a in bundle.adapters} == honored
    # round-trips through JSON (open-protocol, process-isolation requirement).
    assert Bundle.model_validate_json(bundle.model_dump_json()) == bundle


def test_revision_is_derived_and_stable():
    a = _finance_bundle()
    b = _finance_bundle()
    assert a.revision and a.revision == b.revision  # content-derived, stable
    # A hand-set value is refused, not overwritten (tests/test_refusals.py).
    # editing behavior changes the content -> changes the revision.
    nudged = _finance_bundle(
        behavior=BehaviorSpec(directive="A reckless finance assistant.")
    )
    assert nudged.revision != a.revision


def test_vector_policy_needs_vec_backend(monkeypatch):
    import loom.contracts.bundle as b

    # Pretend sqlite has no vector index -> a vector-needing policy must be rejected.
    monkeypatch.setattr(b, "_VECTOR_CAPABLE", set())
    # The vector check runs in `_validate_and_derive`, ahead of `_refuse_unhonored`,
    # so it still bites while embed_cold itself is refused.
    with pytest.raises(ValidationError, match="needs semantic recall"):
        _finance_bundle(memory=TieredMemory(embed_cold=True))


def test_memory_policy_discriminated():
    # A non-search policy simply has no search knobs to set — they're unrepresentable,
    # not merely ignored. `hybrid`/`top_k` do not exist on rolling_window.
    rw = RollingWindowMemory(policy="rolling_window", window=10)
    assert not hasattr(rw, "hybrid")
    with pytest.raises(ValidationError, match="top_k"):
        RollingWindowMemory(policy="rolling_window", top_k=5)  # no such field
    # An unknown policy tag (typo) is rejected by the discriminator (tier-a typo guard).
    with pytest.raises(ValidationError, match="teired"):
        Bundle.model_validate(
            _finance_bundle().model_dump() | {"memory": {"policy": "teired"}}
        )
    # token_budget is shared (on the base), present on every variant.
    assert RetrievalMemory(policy="retrieval").token_budget == 8000


def test_sqlite_must_be_local():
    with pytest.raises(ValidationError, match="sqlite is a local backend"):
        StorageConfig(backend=StorageBackend.sqlite, location=Locality.remote)


def test_retention_defaults_and_human_size():
    r = StorageConfig().retention
    assert int(r.max_bytes) == 500_000_000  # 500MB default circuit breaker
    assert r.raw_window is None  # derive from longest measure reach (window + offset)
    assert r.on_full is OnFull.compact
    # human size strings parse (pydantic ByteSize) and an unknown knob is rejected.
    assert int(RetentionSpec(max_bytes="1GB").max_bytes) == 1_000_000_000
    with pytest.raises(ValidationError, match="max_byte"):
        RetentionSpec(max_byte="500MB")  # typo -> extra=forbid


def test_raw_window_no_undercut():
    # The default bundle's measure scans 30d; a 7d raw_window would roll up rows it needs.
    with pytest.raises(ValidationError):
        _finance_bundle(storage=StorageConfig(retention=RetentionSpec(raw_window="7d")))
    # >= the longest window is fine; unset (derive) and all-time measures never raise it.
    _finance_bundle(storage=StorageConfig(retention=RetentionSpec(raw_window="30d")))


def test_raw_window_floor_offset():
    # A 30d window shifted back 7d scans rows up to 37d old (ADR 0004 §8): a 30d
    # raw_window clears the window alone yet would roll up the shifted tail.
    shifted = {
        "spend_mxn": MeasureSpec(
            aggregation=Aggregation.sum,
            field="fields.amount",
            filter="type == 'transaction'",
            window="30d",
            offset="7d",
        ),
    }
    with pytest.raises(ValidationError, match=r"window \+ offset \(37 days"):
        _finance_bundle(
            measures=shifted,
            storage=StorageConfig(retention=RetentionSpec(raw_window="30d")),
        )
    _finance_bundle(
        measures=shifted, storage=StorageConfig(retention=RetentionSpec(raw_window="37d"))
    )


def test_audit_default_full_keep_hot():
    a = _finance_bundle().audit
    assert a.payloads is AuditPayloads.full
    assert a.archive_after is None  # keep hot indefinitely


def test_audit_lean_payloads_round_trip():
    bundle = _finance_bundle(
        # capabilities=[]: the default 'transfer' capability is approval: human,
        # which the load-time gate (test_contracts.py's own
        # test_human_approval_*) now refuses to pair with lean payloads --
        # orthogonal to what this test covers (lean round-trip).
        capabilities=[],
        audit=AuditConfig(payloads=AuditPayloads.lean),
    )
    assert bundle.audit.payloads is AuditPayloads.lean
    assert Bundle.model_validate_json(bundle.model_dump_json()) == bundle


def test_audit_archive_after_round_trip():
    # The spelling stays in AuditConfig; the Bundle refuses it at load
    # (tests/test_refusals.py) until the archival reader ships.
    a = AuditConfig(payloads=AuditPayloads.lean, archive_after="90d")
    assert a.archive_after == "90d"
    assert AuditConfig.model_validate_json(a.model_dump_json()) == a


def test_audit_custom_payloads_requires_keep():
    with pytest.raises(ValidationError, match="requires 'keep'"):
        AuditConfig(payloads=AuditPayloads.custom)


def test_audit_keep_full_rejected():
    # keep set while payloads defaults to 'full' -> either alone is a load error.
    with pytest.raises(ValidationError, match="only valid when payloads is 'custom'"):
        AuditConfig(keep=[AuditColumn.model_output])


def test_audit_keep_lean_rejected():
    with pytest.raises(ValidationError, match="only valid when payloads is 'custom'"):
        AuditConfig(payloads=AuditPayloads.lean, keep=[AuditColumn.model_output])


def test_audit_keep_min_length_one():
    with pytest.raises(ValidationError):
        AuditConfig(payloads=AuditPayloads.custom, keep=[])


def test_audit_keep_rejects_duplicates():
    with pytest.raises(ValidationError, match="duplicate 'keep' member"):
        AuditConfig(
            payloads=AuditPayloads.custom,
            keep=[AuditColumn.model_output, AuditColumn.model_output],
        )


def test_audit_keep_every_column_legal():
    # keep is pinned to AuditColumn's spelled members, not derived from AuditPayloads --
    # naming every current column is legal even though it doesn't "float" like full does.
    bundle = _finance_bundle(
        audit=AuditConfig(
            payloads=AuditPayloads.custom,
            keep=[AuditColumn.model_output, AuditColumn.context_ref],
        )
    )
    assert bundle.audit.payloads is AuditPayloads.custom
    assert set(bundle.audit.keep) == {AuditColumn.model_output, AuditColumn.context_ref}
    assert Bundle.model_validate_json(bundle.model_dump_json()) == bundle


def test_erasure_defaults_to_none():
    # Default erasure is none for all payload types.
    for payloads in [AuditPayloads.full, AuditPayloads.lean]:
        a = AuditConfig(payloads=payloads)
        assert a.erasure is ErasureScope.none
    # With custom payloads
    a = AuditConfig(payloads=AuditPayloads.custom, keep=[AuditColumn.model_output])
    assert a.erasure is ErasureScope.none


# erasure: surface is refused at Bundle load (tests/test_refusals.py); the
# payloads compatibility below is AuditConfig's own rule and still binds.


def test_erasure_surface_with_full_payloads():
    # erasure: surface with payloads: full is a legal AuditConfig.
    a = AuditConfig(payloads=AuditPayloads.full, erasure=ErasureScope.surface)
    assert a.erasure is ErasureScope.surface
    assert AuditConfig.model_validate_json(a.model_dump_json()) == a


def test_erasure_custom_payloads_keep():
    # erasure: surface with payloads: custom (and keep) is a legal AuditConfig.
    a = AuditConfig(
        payloads=AuditPayloads.custom,
        keep=[AuditColumn.model_output],
        erasure=ErasureScope.surface,
    )
    assert a.erasure is ErasureScope.surface
    assert AuditConfig.model_validate_json(a.model_dump_json()) == a


def test_erasure_lean_payloads_illegal():
    # erasure: surface + payloads: lean is a load error (lean stores no erasable content).
    with pytest.raises(ValidationError, match="requires payloads 'full' or 'custom'"):
        AuditConfig(
            payloads=AuditPayloads.lean,
            erasure=ErasureScope.surface,
        )


# --- transcripts (ADR 0013 §8): true requires payloads that keep model text ----------
# Same cross-field pattern as erasure/payloads above, AuditConfig's own rule.


def test_audit_transcripts_defaults_to_false():
    assert AuditConfig().transcripts is False


def test_transcripts_true_full():
    a = AuditConfig(payloads=AuditPayloads.full, transcripts=True)
    assert a.transcripts is True
    assert AuditConfig.model_validate_json(a.model_dump_json()) == a


def test_transcripts_custom_keeps_output():
    a = AuditConfig(
        payloads=AuditPayloads.custom,
        keep=[AuditColumn.model_output],
        transcripts=True,
    )
    assert a.transcripts is True
    assert AuditConfig.model_validate_json(a.model_dump_json()) == a


def test_transcripts_true_lean_illegal():
    # lean stores no model text at all -- nothing to pair a transcript with
    # (the issue's own Decided text: "refused at load").
    with pytest.raises(ValidationError, match="requires payloads 'full', or 'custom' with"):
        AuditConfig(payloads=AuditPayloads.lean, transcripts=True)


def test_transcripts_custom_missing_output():
    # custom without model_output in keep is just as unpaired as lean.
    with pytest.raises(ValidationError, match="requires payloads 'full', or 'custom' with"):
        AuditConfig(
            payloads=AuditPayloads.custom,
            keep=[AuditColumn.context_ref],
            transcripts=True,
        )


def test_transcripts_false_any_payloads():
    # The flag is off by default -- no payloads policy refuses transcripts: false.
    assert AuditConfig(payloads=AuditPayloads.lean, transcripts=False).transcripts is False
    assert AuditConfig(
        payloads=AuditPayloads.custom, keep=[AuditColumn.context_ref], transcripts=False
    ).transcripts is False


def test_objective_shorthand_and_value():
    # Bare-string shorthand still works and means invariant (no ceremony, no terminal/deadline).
    b = _finance_bundle()
    resolved = b.goal.resolved()
    assert resolved["spend_mxn"].condition == "m.spend_mxn <= 2000"
    assert resolved["spend_mxn"].terminal is False
    # A full Objective round-trips at the spec level; a Bundle refuses the
    # terminal lifecycle at load (tests/test_refusals.py).
    spec = ObjectiveSpec(
        objectives={
            "spend_mxn": "m.spend_mxn <= 2000",  # invariant shorthand
            "wind_down": Objective(
                condition="m.spend_mxn <= 0", terminal=True, deadline="90d"
            ),  # terminal achievement with a deadline
        }
    )
    assert ObjectiveSpec.model_validate_json(spec.model_dump_json()) == spec


def test_deadline_requires_terminal():
    Objective(condition="m.x <= 0", terminal=True, deadline="30d")  # ok
    with pytest.raises(ValidationError, match="only meaningful for a terminal"):
        Objective(condition="m.x <= 0", deadline="30d")  # deadline without terminal


def test_objective_value_measure_refs():
    # A full Objective's condition is still subject to the m.* integrity check.
    # Not terminal: the terminal refusal would raise and mask this check.
    with pytest.raises(ValidationError, match="undeclared"):
        _finance_bundle(
            goal=ObjectiveSpec(objectives={"done": Objective(condition="m.undeclared <= 0")})
        )


def test_describe_agent_value_objective():
    # BEFORE the fix: describe_agent assumed every objective value was a bare CEL string
    # and crashed (opaque lark AttributeError) on a full Objective mapping.
    from loom.config.loader import describe_agent

    data = {
        "name": "debt-payoff",
        "schema_version": "v1",
        "goal": {
            "objectives": {
                "done": {"condition": "m.x <= 0", "terminal": True, "deadline": "30d"},
                "invariant": "m.x <= 100",
            },
            "evaluate_every": "1d",
        },
        "measures": {"x": {"aggregation": "sum", "field": "fields.x", "window": "1d"}},
        "behavior": {"directive": "d"},
    }
    out = describe_agent(data)
    assert "m.x <= 0" in out and "m.x <= 100" in out


def test_behavior_directive_is_capped():
    with pytest.raises(ValidationError, match="at most 300"):
        BehaviorSpec(directive="x" * 301)


def test_auth_needs_secret_ref():
    with pytest.raises(ValidationError):
        AuthSpec(type=AuthType.api_token)
    assert AuthSpec(type=AuthType.none).secret_ref is None
    # Reverse direction: a secret_ref with no auth method is a dangling/pointless credential.
    with pytest.raises(ValidationError, match="must not set a secret_ref"):
        AuthSpec(type=AuthType.none, secret_ref="vault://unused")


@pytest.mark.parametrize(
    "spec, match",
    [
        ({"mode": NormalizeMode.custom}, "requires a handler"),  # no handler
        # passthrough/declarative must resolve exactly one type source:
        ({"mode": NormalizeMode.declarative}, "exactly one of 'type'"),  # neither
        (
            {"mode": NormalizeMode.declarative, "type": "x", "type_from": "$.t"},
            "exactly one of 'type'",  # both
        ),
        (
            {
                "mode": NormalizeMode.declarative,
                "type": "x",
                "fields": {"cat": FieldSource(extract="the category")},
            },
            "require an extractor",  # extract provenance without a cascade
        ),
        (
            {
                "mode": NormalizeMode.declarative,
                "type": "x",
                "fields": {
                    "important": FieldSource(
                        path="$.labels.important", fallback_extract="is this important?"
                    )
                },
            },
            "require an extractor",  # fallback_extract without a cascade
        ),
        # `envelope` mode builds nothing, so every build-side field is inert; a spec
        # that sets one is describing work that will never run (ADR 0001).
        (
            {"mode": NormalizeMode.envelope, "type": "x"},
            "builds nothing",
        ),
        (
            {"mode": NormalizeMode.envelope, "handler": "pkg.mod:fn"},
            "builds nothing",
        ),
        (
            {
                "mode": NormalizeMode.envelope,
                "fields": {"a": FieldSource(path="$.a")},
            },
            "builds nothing",
        ),
        (
            {"mode": NormalizeMode.envelope, "timestamp_from": "$.ts"},
            "builds nothing",
        ),
    ],
)
def test_normalize_mode_requirements(spec, match):
    with pytest.raises(ValidationError, match=match):
        NormalizeSpec(**spec)


def test_envelope_mode_bare_valid():
    # The tap supplies the keystone per-envelope, so the type source the other modes
    # require is precisely what must NOT be declared here.
    spec = NormalizeSpec(mode=NormalizeMode.envelope)
    assert spec.type is None and spec.type_from is None


def test_envelope_mode_requires_a_catalog():
    # The declared vocabulary is the only guard against an envelope-native source
    # putting an undeclared `type` into the log (ADR 0001).
    with pytest.raises(ValidationError, match="requires a non-empty catalog"):
        _adapter("loan-feed", NormalizeSpec(mode=NormalizeMode.envelope))

    ok = _adapter(
        "loan-feed",
        NormalizeSpec(mode=NormalizeMode.envelope),
        catalog={"loan_record": {"loan_id": "string"}},
    )
    assert ok.normalize.mode is NormalizeMode.envelope


def test_spec_fallback_extract_cascade():
    # path + fallback_extract *with* an extractor cascade is the valid path-else-extract shape.
    spec = NormalizeSpec(
        mode=NormalizeMode.declarative,
        type="x",
        fields={
            "important": FieldSource(
                path="$.labels.important", fallback_extract="is this important?"
            )
        },
        extractor=ExtractorCascade(slm="qwen-0.5b", from_="$.body_text"),
    )
    assert spec.fields["important"].fallback_extract == "is this important?"


def test_extractor_cascade_unknown_keys():
    with pytest.raises(ValidationError, match="bogus_extra_key"):
        ExtractorCascade(slm="qwen-0.5b", from_="$.body_text", bogus_extra_key=1)


def test_extractor_cascade_requires_from():
    # ADR 0001 §8: `from` is required whenever `extractor` is set.
    with pytest.raises(ValidationError, match="from"):
        ExtractorCascade(slm="inference")


def test_extractor_cascade_from_alias():
    # Bundles spell it `from:`; `from` is a reserved word so Python code uses
    # `from_` -- `populate_by_name=True` makes both spellings construct it.
    cascade = ExtractorCascade.model_validate({"slm": "inference", "from": "$.body_text"})
    assert cascade.from_ == "$.body_text"


@pytest.mark.parametrize(
    "kw, match",
    [
        ({"strategy": IdentityStrategy.natural_key}, "requires a non-empty key"),
        ({"strategy": IdentityStrategy.content, "key": ["$.id"]}, "only valid for"),
    ],
)
def test_identity_strategy_validation(kw, match):
    with pytest.raises(ValidationError, match=match):
        IdentitySpec(**kw)


@pytest.mark.parametrize(
    "kw",
    [
        {},  # none set
        {"path": "$.x", "literal": 1},  # two set
        {"path": "$.x", "extract": "a", "literal": 1},  # three set
    ],
)
def test_field_source_one_provenance(kw):
    with pytest.raises(ValidationError, match="exactly one of literal"):
        FieldSource(**kw)


def test_fallback_extract_modifies_path():
    # path + fallback_extract (path-else-extract) is the one valid combination
    # beyond a bare single primary.
    fs = FieldSource(path="$.labels.important", fallback_extract="is this important?")
    assert fs.path == "$.labels.important"
    assert fs.fallback_extract == "is this important?"


@pytest.mark.parametrize(
    "kw, match",
    [
        # no primary at all -> caught by the exactly-one-primary check first.
        ({"fallback_extract": "is this important?"}, "exactly one of literal"),
        # a primary is set, but it's literal/extract, not path -> fallback-specific message.
        (
            {"literal": 1, "fallback_extract": "is this important?"},
            "fallback_extract only modifies 'path'",
        ),
        (
            {"extract": "a", "fallback_extract": "is this important?"},
            "fallback_extract only modifies 'path'",
        ),
    ],
)
def test_fallback_extract_needs_path(kw, match):
    with pytest.raises(ValidationError, match=match):
        FieldSource(**kw)


@pytest.mark.parametrize("mode", [TriggerMode.poll, TriggerMode.push])
def test_trigger_interval_is_removed(mode):
    TriggerSpec(mode=mode)  # neither mode needs a cadence of its own
    with pytest.raises(ValidationError, match="goal.evaluate_every alone sets the cadence"):
        TriggerSpec(mode=mode, interval="5m")


def test_envelope_timestamps_tz_aware():
    from datetime import datetime, timezone

    naive = datetime(2026, 7, 1, 12, 0, 0)
    with pytest.raises(ValidationError, match="timezone-aware"):
        Envelope(id="a", source="s", type="t", timestamp=naive, ingested_at=naive)
    # aware input is accepted and normalized to UTC.
    aware = datetime(2026, 7, 1, 12, 0, 0, tzinfo=timezone.utc)
    env = Envelope(id="a", source="s", type="t", timestamp=aware, ingested_at=aware)
    assert env.timestamp.tzinfo == timezone.utc and env.timestamp_imputed is False


def test_envelope_pending_not_serialized():
    # The gate/`_consume` handshake is a typed field, which must
    # never leak out as if the envelope were finished -- this is the test that
    # fails if `exclude=True` is dropped from the field.
    from datetime import datetime, timezone

    ts = datetime(2026, 7, 1, 12, 0, 0, tzinfo=timezone.utc)
    env = Envelope(
        id="a", source="s", type="t", timestamp=ts, ingested_at=ts,
        pending_extraction=PendingExtraction(fields=["amount"], text="Paid $45."),
    )
    assert env.pending_extraction is not None
    assert env.pending_extraction.fields == ["amount"]
    assert "pending_extraction" not in env.model_dump()
    assert "pending_extraction" not in env.model_dump_json()


# --- Entry 3: measures -------------------------------------------------------


def test_ratio_measure_objective_ref():
    # A second measure (ratio) plus an objective that reads it must validate.
    bundle = _finance_bundle(
        goal=ObjectiveSpec(
            objectives={
                "spend_mxn": "m.spend_mxn <= 2000",
                "build_success_rate": "m.build_success_rate > 0.9",
            },
        ),
        measures={
            "spend_mxn": MeasureSpec(
                aggregation=Aggregation.sum,
                field="fields.amount",
                window="30d",
            ),
            "build_success_rate": MeasureSpec(
                aggregation=Aggregation.ratio,
                filter="type == 'build' && fields.status == 'success'",
                of="type == 'build'",
                window="24h",
            ),
        },
    )
    assert set(bundle.measures) == {"spend_mxn", "build_success_rate"}
    # `default` unset -> no_data semantics is the absence of a default.
    assert bundle.measures["build_success_rate"].default is None
    assert Bundle.model_validate_json(bundle.model_dump_json()) == bundle


def test_unreferenced_measure_warns():
    # A declared-but-unused measure is advisory (warning), not a rejection.
    with pytest.warns(UnusedMeasureWarning, match="never referenced"):
        _finance_bundle(
            measures={
                "spend_mxn": MeasureSpec(  # referenced by the objective
                    aggregation=Aggregation.sum,
                    field="fields.amount",
                    window="30d",
                ),
                "avg_txn_mxn": MeasureSpec(  # declared, no objective/condition reads it
                    aggregation=Aggregation.avg,
                    field="fields.amount",
                    window="30d",
                ),
            },
        )


def test_dangling_measure_ref_rejected():
    # Objective reads m.spend_mxn but no such measure is declared.
    with pytest.raises(ValidationError, match="undeclared measures"):
        _finance_bundle(measures={})


# --- catalog values are the field vocabulary ---------------------------


def _cataloged(name: str, type_: str, fields: dict) -> AdapterConfig:
    return _adapter(
        name,
        NormalizeSpec(mode=NormalizeMode.passthrough, type=type_),
        catalog={type_: fields},
    )


_LEDGER = _cataloged("ledger", "transaction", {"amount": "number", "merchant": "string"})


def _spend_on(field: str, *adapters: AdapterConfig) -> Bundle:
    return _finance_bundle(
        adapters=list(adapters),
        measures={
            "spend_mxn": MeasureSpec(aggregation=Aggregation.sum, field=field, window="30d")
        },
    )


def test_measure_field_undeclared_refused():
    with pytest.raises(ValidationError) as exc:
        _spend_on("fields.amout", _LEDGER)
    msg = str(exc.value)
    # The refusal names the measure, the field, and the declared set.
    assert "declared in any adapter catalog" in msg
    assert "measure 'spend_mxn' field 'fields.amout'" in msg
    assert "(declared: ['amount', 'merchant'])" in msg


def test_measure_field_declared_loads():
    assert _spend_on("fields.amount", _LEDGER).measures["spend_mxn"].field == "fields.amount"


def test_nested_measure_field_top_name():
    assert _spend_on("fields.amount.value", _LEDGER)
    with pytest.raises(ValidationError, match=r"field 'fields\.amout\.value' \('amout'\)"):
        _spend_on("fields.amout.value", _LEDGER)


def test_measure_field_union_adapters():
    bank = _cataloged("bank", "statement_line", {"balance": "number"})
    assert _spend_on("fields.balance", _LEDGER, bank)
    assert _spend_on("fields.merchant", _LEDGER, bank)
    with pytest.raises(ValidationError, match=r"'amount', 'balance', 'merchant'"):
        _spend_on("fields.balanse", _LEDGER, bank)


def test_catalogless_adapter_unchecked():
    # The field could come from the adapter that declares no vocabulary.
    open_ = _adapter("open", NormalizeSpec(mode=NormalizeMode.passthrough, type="raw"))
    assert _spend_on("fields.amout", _LEDGER, open_)


def test_no_adapters_fields_unchecked():
    # No catalog is declared, so there is no vocabulary to check against.
    assert _spend_on("fields.amout")


def test_column_fields_not_catalog_checked():
    bundle = _finance_bundle(
        adapters=[_LEDGER],
        measures={
            "spend_mxn": MeasureSpec(aggregation=Aggregation.max, field="timestamp")
        },
    )
    assert bundle.measures["spend_mxn"].field == "timestamp"


def test_empty_field_map_keeps_check():
    # An entry with no fields declares an empty vocabulary; it
    # is not a catalog-less adapter, so a `fields.*` measure is refused, not waved on.
    empty = _cataloged("ledger", "transaction", {})
    refusal = r"field 'fields\.amount' \('amount'\) \(declared: \[\]\)"
    with pytest.raises(ValidationError, match=refusal):
        _spend_on("fields.amount", empty)


def _spend_grouped_by(group_by: str | list[str], *adapters: AdapterConfig) -> Bundle:
    return _finance_bundle(
        adapters=list(adapters),
        measures={
            "spend_mxn": MeasureSpec(
                aggregation=Aggregation.sum, field="fields.amount", group_by=group_by, window="30d"
            )
        },
    )


def test_group_by_undeclared_refused():
    # The same holds for group_by: a typo would bucket every row under a null key.
    with pytest.raises(ValidationError) as exc:
        _spend_grouped_by("fields.merchnt", _LEDGER)
    assert "measure 'spend_mxn' group_by 'fields.merchnt' ('merchnt')" in str(exc.value)
    with pytest.raises(ValidationError, match=r"group_by 'fields\.merchnt'"):
        _spend_grouped_by(["source", "fields.merchnt"], _LEDGER)


def test_group_by_declared_or_column_loads():
    assert _spend_grouped_by("fields.merchant", _LEDGER)
    assert _spend_grouped_by(["source", "fields.merchant.name"], _LEDGER)
    assert _spend_grouped_by("source", _LEDGER)  # a column, not a catalog field


@pytest.mark.parametrize("entry", ["string", ["amount"], None, 1])
def test_catalog_values_must_be_field_maps(entry):
    # A non-mapping entry declares no field names, so it is unspellable.
    with pytest.raises(ValidationError) as exc:
        _cataloged("ledger", "transaction", entry)
    assert [(e["loc"], e["type"]) for e in exc.value.errors()] == [
        (("catalog", "transaction"), "dict_type")
    ]


def test_measure_refs_excludes_loop_var():
    # A CEL macro rebinds its first arg as a loop var over the receiver -- when that var
    # is named `m` (the measures root), an inner `m.<x>` is the loop item, not a measure.
    from loom.contracts.cel import measure_refs

    assert measure_refs("[1, 2].exists(m, m.status == 'active')") == set()
    assert measure_refs("[1, 2].map(m, m.status)") == set()
    assert measure_refs("[1, 2].filter(m, m.status == 'x')") == set()
    assert measure_refs("[1, 2].all(m, m.status == 'x')") == set()
    assert measure_refs("[1, 2].exists_one(m, m.status == 'x')") == set()
    # A loop var with a different name doesn't shadow anything -- `m.spend_mxn` outside
    # the macro still resolves.
    assert measure_refs("[1, 2].exists(x, m.spend_mxn > 0 && x > 0)") == {"spend_mxn"}
    # Grouped-measure quantifier shape (group_by lands later, but the parser must already
    # support the CEL): `m.x` resolves, the inner `m.x[k]` index is a compound receiver
    # (already unresolvable), and the macro var `k` is excluded regardless.
    assert measure_refs("m.x.all(k, m.x[k] <= 0.9)") == {"x"}


def test_macro_loop_var_not_dangling():
    # BEFORE the fix: `.exists(m, m.status==...)` misread the loop var's `m.status` as a
    # measure ref -> a valid bundle was wrongly REJECTED ("undeclared measures: ['status']").
    bundle = _finance_bundle(
        goal=ObjectiveSpec(
            objectives={
                "spend_mxn": "m.spend_mxn <= 2000 && "
                "[{'status': 'active'}].exists(m, m.status == 'active')",
            },
        ),
    )
    assert bundle.goal.objectives  # validated without raising


def test_dangerous_cap_never_auto():
    # The tier bounds the approval: a dangerous action must never auto-execute.
    with pytest.raises(ValidationError, match="may not be 'auto'"):
        Capability(method="transfer", risk=RiskTier.dangerous, approval=ApprovalMode.auto)
    # human / deny are allowed for dangerous; auto is fine for a lower tier.
    assert Capability(method="transfer", risk=RiskTier.dangerous, approval=ApprovalMode.human)
    assert Capability(method="read", risk=RiskTier.read_only, approval=ApprovalMode.auto)


def test_capability_condition_measure_ref():
    with pytest.raises(ValidationError, match="undeclared measures"):
        _finance_bundle(
            capabilities=[
                Capability(
                    method="transfer",
                    risk=RiskTier.dangerous,
                    approval=ApprovalMode.human,
                    condition="m.spend_mxn < 500 && action.params.amount <= 10000",
                ),
            ],
            measures={},  # m.spend_mxn referenced by both objective and condition
        )


def test_capability_own_secret_ref():
    # A handler may need its own outbound credential, independent of any adapter auth.
    cap = Capability(
        method="notify_slack",
        risk=RiskTier.read_only,
        approval=ApprovalMode.auto,
        secret_ref="vault://slack/webhook-token",
    )
    assert cap.secret_ref == "vault://slack/webhook-token"
    # Unset by default -- no cred needed is the common case.
    assert Capability(method="x", risk=RiskTier.read_only, approval=ApprovalMode.auto).secret_ref is None


def test_capability_ref_is_pointer():
    # `reference` is a pointer (path/URL) to deep usage docs, loaded on demand -- not the
    # docs themselves. Schema-only here: it just needs to round-trip and default to unset.
    cap = Capability(
        method="transfer",
        risk=RiskTier.read_only,
        approval=ApprovalMode.auto,
        reference="docs/capabilities/transfer.md",
    )
    assert cap.reference == "docs/capabilities/transfer.md"
    # Unset by default -- most capabilities need no deep-docs pointer.
    assert Capability(method="x", risk=RiskTier.read_only, approval=ApprovalMode.auto).reference is None


def test_capability_actor_ref_resolves():
    # actor.* is the reserved capability-condition namespace (Principal's own fields);
    # a typo'd/unknown field is caught at load, same discipline as m.*/out.*.
    with pytest.raises(ValidationError, match=r"actor\.\* field"):
        _finance_bundle(
            capabilities=[
                Capability(
                    method="transfer",
                    risk=RiskTier.dangerous,
                    approval=ApprovalMode.human,
                    condition="m.spend_mxn < 500 && actor.not_a_field == true",
                ),
            ],
        )
    # A condition gated on real Principal fields resolves.
    bundle = _finance_bundle(
        capabilities=[
            Capability(
                method="transfer",
                risk=RiskTier.dangerous,
                approval=ApprovalMode.human,
                condition="m.spend_mxn < 500 && actor.authenticated && "
                "actor.roles.exists(r, r == 'treasurer')",
            ),
        ],
    )
    assert Bundle.model_validate_json(bundle.model_dump_json()) == bundle


def test_principal_shape():
    p = Principal(id="u1", kind=PrincipalKind.human, roles=["treasurer"], authenticated=True)
    assert p.kind is PrincipalKind.human
    # Defaults: no roles, not authenticated.
    assert Principal(id="svc", kind=PrincipalKind.service).roles == []
    assert Principal(id="svc", kind=PrincipalKind.service).authenticated is False


@pytest.mark.parametrize(
    "kw, match",
    [
        ({"aggregation": Aggregation.avg}, "requires 'field'"),  # no field
        ({"aggregation": Aggregation.latest}, "requires 'field'"),  # order-dependent, still needs field
        ({"aggregation": Aggregation.earliest}, "requires 'field'"),  # ditto
        ({"aggregation": Aggregation.ratio}, "requires 'filter'"),  # ratio needs numerator
        (
            {"aggregation": Aggregation.sum, "field": "fields.amount", "of": "type == 'x'"},
            "only valid for aggregation 'ratio'",  # `of` outside ratio
        ),
        (
            {"aggregation": Aggregation.count, "filter": "m.other > 0"},
            "must not reference m",  # no measure composition in a row filter
        ),
        (
            {"aggregation": Aggregation.count, "field": "fields.amount"},
            "not valid for aggregation",  # `field` has nothing to aggregate on count/ratio
        ),
        (
            {"aggregation": Aggregation.ratio, "filter": "type == 'x'", "field": "fields.amount"},
            "not valid for aggregation",
        ),
    ],
)
def test_measure_spec_validation(kw, match):
    with pytest.raises(ValidationError, match=match):
        MeasureSpec(window="1d", **kw)


def test_measure_window_optional_is_all_time():
    # Omitting `window` is valid and means an all-time aggregate (no time bound).
    m = MeasureSpec(
        aggregation=Aggregation.count,
        filter="type == 'build' && fields.status == 'success'",
    )
    assert m.window is None


def test_measure_offset_requires_window():
    # Shifting an all-time (unbounded) aggregate back by an offset is meaningless.
    with pytest.raises(ValidationError, match="requires 'window'"):
        MeasureSpec(aggregation=Aggregation.count, filter="type == 'x'", offset="7d")
    # With a window, offset is a valid trend shape (compare current vs a prior period).
    m = MeasureSpec(aggregation=Aggregation.count, filter="type == 'x'", window="7d", offset="7d")
    assert m.offset == "7d"


def test_group_by_binds_map_max_groups():
    # A grouped measure + an objective quantifying over it (CEL `.all`) must validate --
    # m.<name> binds to a MAP {group_key -> scalar}.
    bundle = _finance_bundle(
        goal=ObjectiveSpec(
            objectives={
                "spend_mxn": "m.spend_mxn <= 2000",
                "all_categories_ok": "m.spend_by_category.all(k, m.spend_by_category[k] <= 500)",
            },
        ),
        measures={
            "spend_mxn": MeasureSpec(
                aggregation=Aggregation.sum, field="fields.amount", window="30d"
            ),
            "spend_by_category": MeasureSpec(
                aggregation=Aggregation.sum,
                field="fields.amount",
                group_by="fields.category",
                window="30d",
                max_groups=50,
            ),
        },
    )
    assert bundle.measures["spend_by_category"].group_by == "fields.category"
    assert Bundle.model_validate_json(bundle.model_dump_json()) == bundle
    # max_groups set without group_by is nonsensical (nothing to cap).
    with pytest.raises(ValidationError, match="only valid with 'group_by'"):
        MeasureSpec(aggregation=Aggregation.count, filter="type == 'x'", max_groups=10)


def test_latest_group_by_binds_state():
    # `latest` + group_by is the "current state per entity" shape: m.<name> binds a MAP
    # {group_key -> value of `field` in that group's most-recent row by envelope ts}.
    bundle = _finance_bundle(
        goal=ObjectiveSpec(
            objectives={
                "spend_mxn": "m.spend_mxn <= 2000",
                "all_accounts_reconciled": (
                    "m.latest_balance_by_account.all(k, m.latest_balance_by_account[k] >= 0)"
                ),
            },
        ),
        measures={
            "spend_mxn": MeasureSpec(
                aggregation=Aggregation.sum, field="fields.amount", window="30d"
            ),
            "latest_balance_by_account": MeasureSpec(
                aggregation=Aggregation.latest,
                field="fields.balance",
                group_by="fields.account_id",
            ),
        },
    )
    assert bundle.measures["latest_balance_by_account"].aggregation is Aggregation.latest
    assert bundle.measures["latest_balance_by_account"].group_by == "fields.account_id"
    assert Bundle.model_validate_json(bundle.model_dump_json()) == bundle


def test_measure_earliest_validates():
    # `earliest` is the order-dependent twin of `latest` (min envelope ts instead of max);
    # a bare scalar (no group_by) must validate the same as any other field-bearing measure.
    m = MeasureSpec(aggregation=Aggregation.earliest, field="fields.status", window="7d")
    assert m.aggregation is Aggregation.earliest
    assert m.field == "fields.status"


def test_measure_name_must_be_identifier():
    with pytest.raises(ValidationError, match="valid identifier"):
        _finance_bundle(
            measures={
                "spend mxn": MeasureSpec(  # space -> not m.<name> accessible
                    aggregation=Aggregation.sum,
                    field="fields.amount",
                    window="30d",
                ),
            },
        )


@pytest.mark.parametrize(
    "text, seconds",
    [
        ("24h", 86400),
        ("1d", 86400),
        ("1h30m", 5400),
        ("2d12h", 216000),
        ("45s", 45),
        ("3mo", 3 * 30 * 86400),  # nominal month = 30d
        ("1y", 365 * 86400),  # nominal year = 365d
        ("1y6mo", (365 + 6 * 30) * 86400),
        ("5m", 300),  # 'm' is still minutes, not month
    ],
)
def test_duration_parses(text, seconds):
    assert parse_duration(text).total_seconds() == seconds


def test_bad_duration_rejected_on_load():
    with pytest.raises(ValidationError, match="evaluate_every"):
        _finance_bundle(goal=ObjectiveSpec(objectives={"x": "m.spend_mxn <= 1"}, evaluate_every="soon"))
    # a spelled-out unit is not the shorthand — rejected, not silently truncated to 'mo'.
    with pytest.raises(ValueError):
        parse_duration("3month")


def test_output_schema_builtins_default():
    # A zero-config bundle still gets recommendation/rationale; no declared fields required.
    b = _finance_bundle()
    assert b.output_schema.fields == {}
    assert b.output_schema.max_retries == 2


def test_output_schema_declares_typed_fields():
    s = OutputSchema(
        fields={
            "severity": OutputField(type="enum", values=["low", "high"], description="x"),
            "flaky": OutputField(type="array", item_type="string", description="y"),
        }
    )
    assert set(s.fields) == {"severity", "flaky"}


def test_output_field_no_shadow_builtin():
    with pytest.raises(ValidationError, match="reserved built-ins"):
        OutputSchema(fields={"recommendation": OutputField(type="string", description="x")})


def test_output_field_name_identifier():
    # Names become out.<name> projection selectors, so they must parse as bare idents.
    with pytest.raises(ValidationError, match="bare identifiers"):
        OutputSchema(fields={"flaky tests": OutputField(type="array", item_type="string", description="x")})


def test_limits_rejects_removed_max_cost():
    b = _finance_bundle()
    assert b.limits.window == "1d"  # renamed from cost; default rolling window
    # max_cost was removed from v1 (no price table Loom is willing to maintain;
    # cost enforcement waits on a provider-reported statistic like OpenRouter's
    # usage.cost) -- extra="forbid" must reject it as an unknown key, not accept it.
    with pytest.raises(ValidationError, match="max_cost"):
        Limits(max_cost=5.0)
    with pytest.raises(ValidationError, match="greater than 0"):
        Limits(max_tokens=0)  # a zero cap is nonsensical
    with pytest.raises(ValidationError, match="greater than 0"):
        Limits(max_calls=0)


def test_inference_locality_enforced():
    # A known-remote provider must not claim location=local.
    with pytest.raises(ValidationError, match="not a known-local provider"):
        InferenceConfig(provider="anthropic", model="claude-x", location=Locality.local)
    # provider 'local' must not claim location=remote.
    with pytest.raises(ValidationError, match="cannot be paired"):
        InferenceConfig(provider="local", model="foo", location=Locality.remote)
    # Consistent pairings are fine.
    assert InferenceConfig(provider="openai", model="gpt-x", location=Locality.remote)
    assert InferenceConfig(provider="local", model="foo", location=Locality.local, endpoint="http://127.0.0.1:8080/v1")
    assert InferenceConfig(provider="mlx", model="foo", location=Locality.local)
    # An unknown provider may declare remote; the transport resolves it.
    assert InferenceConfig(
        provider="together", model="x", location=Locality.remote, endpoint="https://api.together.xyz/v1"
    )


def test_inference_mlx_refuses_remote():
    # mlx runs in-process; it is never remote.
    with pytest.raises(ValidationError, match="provider 'mlx' cannot be paired"):
        InferenceConfig(provider="mlx", model="m", location=Locality.remote)


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://localhost:8080/v1",
        "http://LOCALHOST/v1",
        "http://127.0.0.1:8080/v1",
        "http://127.3.2.1/v1",
        "http://[::1]:8080/v1",
    ],
)
def test_inference_local_admits_loopback(endpoint):
    assert InferenceConfig(provider="local", model="m", location=Locality.local, endpoint=endpoint)


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://192.168.1.20:8080/v1",  # LAN is another machine
        "http://10.0.0.5/v1",
        "https://api.example.com/v1",
        "http://localhost.example.com/v1",
        "http://128.0.0.1/v1",
        "http://[::2]/v1",
        "localhost:8080",  # no scheme: no parseable host, fail closed
        "not a url",
    ],
)
def test_local_refuses_non_loopback(endpoint):
    # `local` is a data-egress guarantee; only a loopback host keeps it.
    with pytest.raises(ValidationError, match="is not a loopback host"):
        InferenceConfig(provider="local", model="m", location=Locality.local, endpoint=endpoint)


@pytest.mark.parametrize("provider", ["claude-cli", "codex-cli", "together"])
def test_inference_local_unknown_provider(provider):
    # The CLI transports send prompts to remote services, and an unknown provider
    # must not pass as local either (an allowlist, not a remote denylist).
    with pytest.raises(ValidationError, match=f"provider '{provider}' is not a known-local"):
        InferenceConfig(provider=provider, model="m", location=Locality.local)


def test_observability_stats_off_by_default():
    assert _finance_bundle().observability.stats is False


def test_notification_when_ref_resolves():
    # A rule's CEL trigger is compiled like any objective: a dangling m.* rejects the bundle.
    with pytest.raises(ValidationError, match="undeclared measures"):
        _finance_bundle(
            notifications={"oops": NotificationRule(when="m.not_a_measure > 1")}
        )


def test_notif_only_measure_not_unused():
    # The default bundle's sole measure is spend_mxn; reference it ONLY from a notification
    # (drop the objective ref) and it must still count as used — no UnusedMeasureWarning.
    import warnings as _w

    with _w.catch_warnings():
        _w.simplefilter("error")  # any warning -> failure
        _finance_bundle(
            goal=ObjectiveSpec(objectives={"noop": "1 == 1"}),
            notifications={"overspend": NotificationRule(when="m.spend_mxn > 2000")},
        )


def test_notification_rule_unknown_keys():
    with pytest.raises(ValidationError, match="chanel"):
        NotificationRule(when="m.spend_mxn > 1", chanel="typo")  # no 'channel' field exists


# --- notification channels (ADR 0010) -----------------------------------------


def test_stdout_channel_forbids_target():
    with pytest.raises(ValidationError, match="'stdout' channel must not set 'target'"):
        NotificationChannel(transport=NotificationTransport.stdout, target="https://x.example")


def test_stdout_channel_forbids_secret():
    with pytest.raises(ValidationError, match="'stdout' channel must not set 'secret_ref'"):
        NotificationChannel(transport=NotificationTransport.stdout, secret_ref="vault://x/y")


def test_webhook_channel_requires_target():
    with pytest.raises(ValidationError, match="'webhook' channel requires 'target'"):
        NotificationChannel(transport=NotificationTransport.webhook)


def test_webhook_target_and_secret_valid():
    channel = NotificationChannel(
        transport=NotificationTransport.webhook,
        target="https://hooks.example/x",
        secret_ref="vault://webhook/token",
    )
    assert channel.target == "https://hooks.example/x"
    assert channel.secret_ref == "vault://webhook/token"


def test_webhook_url_port_path_query():
    # Positive control: a normal, fully-decorated https URL still loads.
    channel = NotificationChannel(
        transport=NotificationTransport.webhook,
        target="https://hooks.example:8443/x/y?token=abc",
    )
    assert channel.target == "https://hooks.example:8443/x/y?token=abc"


def test_webhook_rejects_nul_target():
    # Bug (governor-probed, schema-gate ruling 2026-08-12): a target with a NUL byte
    # in the host parses fine at load (plain str) but raises httpx.InvalidURL --
    # not an httpx.HTTPError subclass -- at delivery time (deliver.py's client.post),
    # escaping the narrow catch there. Fix is at load: httpx.URL is the same parser
    # delivery uses, so reject here instead.
    with pytest.raises(ValidationError, match="not a valid URL"):
        NotificationChannel(transport=NotificationTransport.webhook, target="https://\x00.com/")


def test_webhook_rejects_overlong_target():
    # Same bug class as the NUL-byte case: httpx.InvalidURL("URL too long") at
    # delivery time for a target over httpx's length cap. Rejected at load instead.
    with pytest.raises(ValidationError, match="not a valid URL"):
        NotificationChannel(
            transport=NotificationTransport.webhook, target="https://" + "a" * 70_000 + ".com/"
        )


def test_webhook_rejects_scheme_typo():
    # httpx.URL parses "htp://..." without raising (scheme is just a string to it) --
    # the scheme allowlist is an explicit check here, not something the parser gives
    # us for free.
    with pytest.raises(ValidationError, match="must be an http\\(s\\) URL"):
        NotificationChannel(transport=NotificationTransport.webhook, target="htp://x.example/hook")


def test_webhook_rejects_scheme_only():
    # "https:" parses to scheme='https', host='' without raising -- caught by the
    # explicit non-empty-host check, not by httpx.URL itself.
    with pytest.raises(ValidationError, match="must be an http\\(s\\) URL"):
        NotificationChannel(transport=NotificationTransport.webhook, target="https:")


@pytest.mark.parametrize(
    "kw, match",
    [
        (dict(type="enum", description="x"), "needs 'values'"),
        (dict(type="string", values=["a"], description="x"), "only valid for an 'enum'"),
        (dict(type="array", description="x"), "needs 'item_type'"),
        (dict(type="string", item_type="string", description="x"), "only valid for an 'array'"),
        (dict(type="array", item_type="array", description="x"), "'array' of 'array'"),
        (dict(type="array", item_type="enum", description="x"), "'array' of 'enum'"),
    ],
)
def test_output_field_type_shape_is_enforced(kw, match):
    with pytest.raises(ValidationError, match=match):
        OutputField(**kw)


def test_notification_out_ref_resolves():
    with pytest.raises(ValidationError, match=r"out\.\* field"):
        _finance_bundle(
            notifications={
                "oops": NotificationRule(when="m.spend_mxn > 0 && out.not_a_field == 'x'")
            },
        )
    # The built-in recommendation/rationale and a declared output field both resolve.
    _finance_bundle(
        output_schema=OutputSchema(
            fields={"severity": OutputField(type="string", description="x", required=True)}
        ),
        notifications={
            "ok": NotificationRule(
                when="m.spend_mxn > 0 && out.severity == 'x' && out.recommendation != ''"
            ),
        },
    )


def test_notification_default_stdout():
    # DoD: "Every example bundle in the tree loads unchanged" rests on this default --
    # six of seven tests/bundles/*.yaml declare notifications with no channels field.
    bundle = _finance_bundle(notifications={"ok": NotificationRule(when="m.spend_mxn > 0")})
    assert set(bundle.notification_channels) == {"stdout"}
    assert bundle.notification_channels["stdout"].transport == NotificationTransport.stdout


def test_notification_unknown_channel():
    with pytest.raises(ValidationError, match=r"overspend.*typo_channel"):
        _finance_bundle(
            notifications={
                "overspend": NotificationRule(when="m.spend_mxn > 0", channels=["typo_channel"])
            },
        )


def test_notification_no_channels_default():
    # A bundle that overrides notification_channels without a 'stdout' entry, and leaves
    # a rule's channels unset, must fail load too -- the implicit default is still a
    # named label that must exist (ADR 0010 §5: "a rule can never fire into the void").
    with pytest.raises(ValidationError, match=r"overspend.*stdout"):
        _finance_bundle(
            notification_channels={
                "ops": NotificationChannel(
                    transport=NotificationTransport.webhook, target="https://hooks.example/ops"
                )
            },
            notifications={"overspend": NotificationRule(when="m.spend_mxn > 0")},
        )


def test_notification_one_of_two_channels():
    bundle = _finance_bundle(
        notification_channels={
            "ops": NotificationChannel(
                transport=NotificationTransport.webhook, target="https://hooks.example/ops"
            ),
            "console": NotificationChannel(transport=NotificationTransport.stdout),
        },
        notifications={
            "overspend": NotificationRule(when="m.spend_mxn > 0", channels=["ops"]),
        },
    )
    assert bundle.notifications["overspend"].channels == ["ops"]


def test_duplicate_adapter_name_rejected():
    adapter = _adapter(
        "dup",
        NormalizeSpec(mode=NormalizeMode.passthrough, timestamp_from="$.ts", type="raw"),
    )
    with pytest.raises(ValidationError, match="duplicate adapter name"):
        _finance_bundle(adapters=[adapter, adapter])


def test_duplicate_cap_method_rejected():
    cap = Capability(method="notify", risk=RiskTier.read_only, approval=ApprovalMode.auto)
    with pytest.raises(ValidationError, match="duplicate capability method"):
        _finance_bundle(capabilities=[cap, cap])


def test_capability_invalid_json_schema():
    with pytest.raises(ValidationError, match="invalid JSON Schema"):
        Capability(
            method="x",
            risk=RiskTier.read_only,
            approval=ApprovalMode.auto,
            params_schema={"type": "not-a-real-type"},
        )
    with pytest.raises(ValidationError, match="invalid JSON Schema"):
        Capability(
            method="x",
            risk=RiskTier.read_only,
            approval=ApprovalMode.auto,
            returns={"type": "banana"},
        )
    # A well-formed schema for both params and returns is accepted.
    assert Capability(
        method="x",
        risk=RiskTier.read_only,
        approval=ApprovalMode.auto,
        params_schema={"type": "object", "properties": {"a": {"type": "string"}}},
        returns={"type": "object", "properties": {"ok": {"type": "boolean"}}},
    )


def test_zero_duration_is_rejected():
    with pytest.raises(ValueError):
        parse_duration("0s")
    with pytest.raises(ValueError):
        parse_duration("0d0h")
    with pytest.raises(ValidationError):
        _finance_bundle(limits=Limits(window="0s"))


# --- agents: entry -----------------------------------------------------------


def test_child_ref_defaults():
    child = ChildRef(bundle="bundles/child.yaml")
    assert child.kind == "bundle"
    assert child.deny == []
    assert child.approval == {}
    assert child.revision is None
    assert child.extra_condition is None
    assert child.instructions == []
    assert child.ttl is None
    assert child.on_parent_exit is OnParentExit.reap
    assert child.persistence is ChildPersistence.ephemeral


def test_child_ref_full_shape_round_trips():
    child = ChildRef(
        bundle="bundles/child-ops.yaml",
        revision="abc123deadbeef01",
        deny=["restart_host"],
        approval={"page_oncall": ChildApproval.parent},
        extra_condition="m.spend_mxn < 500",
        instructions=["Only page for this host fleet."],
        ttl="2h",
        on_parent_exit=OnParentExit.detach,
        persistence=ChildPersistence.persistent,
    )
    assert ChildRef.model_validate_json(child.model_dump_json()) == child


def test_child_ref_extra_condition_cel():
    with pytest.raises(ValidationError, match="invalid CEL"):
        ChildRef(bundle="bundles/child.yaml", extra_condition="m.spend_mxn <")


def test_child_approval_cannot_express_auto():
    # `auto` is unrepresentable by ChildApproval's own type -- the worst-case
    # widening of a parent-imposed override -- so this is a plain
    # enum-membership ValidationError, not a semantic check.
    with pytest.raises(ValidationError):
        ChildRef(bundle="bundles/child.yaml", approval={"page_oncall": "auto"})


def test_agents_spec_defaults():
    spec = AgentsSpec()
    assert spec.max_depth == 1
    assert spec.max_children == 1
    assert spec.children == {}


def test_agents_spec_alias_identifier():
    with pytest.raises(ValidationError, match="bare identifiers"):
        AgentsSpec(children={"not-an-identifier": ChildRef(bundle="bundles/child.yaml")})
    # A bare identifier alias is fine.
    assert AgentsSpec(children={"ops_child": ChildRef(bundle="bundles/child.yaml")})


def test_agents_spec_depth_children_min():
    with pytest.raises(ValidationError):
        AgentsSpec(max_depth=0)
    with pytest.raises(ValidationError):
        AgentsSpec(max_children=0)


def test_agents_default_no_children():
    bundle = _finance_bundle()
    assert bundle.agents == AgentsSpec()


def test_agents_entry_round_trips():
    # Bundle-level: a non-default agents section is refused at load
    # (tests/test_refusals.py); the shape itself still round-trips.
    spec = AgentsSpec(
        max_depth=2,
        max_children=3,
        children={
            "ops_child": ChildRef(
                bundle="bundles/child-ops.yaml",
                deny=["restart_host"],
                approval={"page_oncall": ChildApproval.parent},
                instructions=["Only page for this host fleet."],
                ttl="2h",
            ),
        },
    )
    assert AgentsSpec.model_validate_json(spec.model_dump_json()) == spec


def test_approval_mode_gains_parent_ordered():
    # Declaration order = rank: auto < parent < human < deny.
    assert list(ApprovalMode) == [
        ApprovalMode.auto,
        ApprovalMode.parent,
        ApprovalMode.human,
        ApprovalMode.deny,
    ]


def test_dangerous_cap_never_parent():
    # This tightens the dangerous floor: `parent` (a supervising agent's
    # own sign-off) is still insufficient -- only human|deny satisfy it.
    with pytest.raises(ValidationError, match="may not be 'auto'- or 'parent'-approved"):
        Capability(method="transfer", risk=RiskTier.dangerous, approval=ApprovalMode.parent)
    assert Capability(method="transfer", risk=RiskTier.dangerous, approval=ApprovalMode.deny)


def test_principal_kind_gains_agent():
    p = Principal(id="child-1", kind=PrincipalKind.agent, authenticated=True)
    assert p.kind is PrincipalKind.agent
    # actor.kind resolves through the existing Principal-field typo-guard with no
    # extra wiring (_ACTOR_FIELDS is read off Principal itself).
    bundle = _finance_bundle(
        capabilities=[
            Capability(
                method="notify",
                risk=RiskTier.read_only,
                approval=ApprovalMode.auto,
                condition="actor.kind == 'agent'",
            ),
        ],
    )
    assert Bundle.model_validate_json(bundle.model_dump_json()) == bundle


def _export_row(**kw) -> ExportRow:
    kw.setdefault("prompt", ExportColumn.context_ref)
    kw.setdefault("completion", ExportColumn.model_output)
    return ExportRow(**kw)


def test_export_no_filter_default_fmt():
    bundle = _finance_bundle(export={"sft": ExportProjection(row=_export_row())})
    proj = bundle.export["sft"]
    assert proj.where.checkpoint_stage is None
    assert proj.where.outcome is None
    assert proj.format is ExportFormat.prompt_completion
    assert proj.row.meta == []
    assert Bundle.model_validate_json(bundle.model_dump_json()) == bundle


def test_export_where_filters_round_trip():
    bundle = _finance_bundle(
        export={
            "sft": ExportProjection(
                where=ExportWhere(
                    checkpoint_stage=[CheckpointStage.executed],
                    outcome=[LedgerOutcome.success],
                ),
                row=_export_row(meta=[ExportColumn.timestamp, ExportColumn.proposal_id]),
            ),
        }
    )
    proj = bundle.export["sft"]
    assert proj.where.checkpoint_stage == [CheckpointStage.executed]
    assert proj.where.outcome == [LedgerOutcome.success]
    assert Bundle.model_validate_json(bundle.model_dump_json()) == bundle


def test_export_dict_collision_safe():
    bundle = _finance_bundle(
        export={
            "a": ExportProjection(row=_export_row()),
            "b": ExportProjection(row=_export_row(prompt=ExportColumn.timestamp, completion=ExportColumn.outcome)),
        },
    )
    assert set(bundle.export) == {"a", "b"}


def test_export_where_empty_rejected():
    # min_length=1: an empty filter list is unspellable (ambiguous between
    # match-all and match-none) -- omit the field (None) for "no filter" instead.
    with pytest.raises(ValidationError):
        ExportWhere(checkpoint_stage=[])
    with pytest.raises(ValidationError):
        ExportWhere(outcome=[])


def test_export_where_rejects_duplicates():
    with pytest.raises(ValidationError, match="duplicate 'checkpoint_stage' member"):
        ExportWhere(checkpoint_stage=[CheckpointStage.executed, CheckpointStage.executed])
    with pytest.raises(ValidationError, match="duplicate 'outcome' member"):
        ExportWhere(outcome=[LedgerOutcome.success, LedgerOutcome.success])


def test_export_row_rejects_dup_meta():
    with pytest.raises(ValidationError, match="duplicate 'meta' member"):
        _export_row(meta=[ExportColumn.timestamp, ExportColumn.timestamp])


def test_export_format_typo_is_unspellable():
    with pytest.raises(ValidationError):
        ExportProjection(row=_export_row(), format="jsonl")


def test_export_column_typo_is_unspellable():
    with pytest.raises(ValidationError):
        _export_row(prompt="input_text")


def test_export_projection_unknown_keys():
    with pytest.raises(ValidationError, match="bogus"):
        ExportProjection(row=_export_row(), bogus=True)


def test_export_full_allows_payload_cols():
    # default audit.payloads is 'full' -- both payload columns are legal row refs.
    bundle = _finance_bundle(export={"sft": ExportProjection(row=_export_row())})
    assert bundle.audit.payloads is AuditPayloads.full
    assert Bundle.model_validate_json(bundle.model_dump_json()) == bundle


def test_export_lean_forbids_payload_ref():
    with pytest.raises(ValidationError, match="export projection 'sft'.*payload column.*'lean'"):
        _finance_bundle(
            audit=AuditConfig(payloads=AuditPayloads.lean),
            export={"sft": ExportProjection(row=_export_row())},
        )


def test_export_lean_allows_other_cols():
    bundle = _finance_bundle(
        # capabilities=[]: see test_audit_lean_payloads_and_archive_after_round_trip's
        # comment -- the default 'transfer' capability is approval: human, orthogonal
        # to what this test covers (export column availability).
        capabilities=[],
        audit=AuditConfig(payloads=AuditPayloads.lean),
        export={
            "sft": ExportProjection(
                row=ExportRow(
                    prompt=ExportColumn.checkpoint_stage,
                    completion=ExportColumn.outcome,
                    meta=[ExportColumn.timestamp, ExportColumn.gen_ai_request_model],
                ),
            ),
        },
    )
    assert bundle.audit.payloads is AuditPayloads.lean
    assert Bundle.model_validate_json(bundle.model_dump_json()) == bundle


def test_export_payload_check_meta_field():
    # a payload reference hiding in `meta` (not just prompt/completion) is still caught.
    with pytest.raises(ValidationError, match="payload column"):
        _finance_bundle(
            audit=AuditConfig(payloads=AuditPayloads.lean),
            export={
                "sft": ExportProjection(
                    row=ExportRow(
                        prompt=ExportColumn.checkpoint_stage,
                        completion=ExportColumn.outcome,
                        meta=[ExportColumn.model_output],
                    ),
                ),
            },
        )


def test_export_custom_forbids_non_kept():
    with pytest.raises(ValidationError, match="not in audit.keep"):
        _finance_bundle(
            audit=AuditConfig(payloads=AuditPayloads.custom, keep=[AuditColumn.context_ref]),
            export={"sft": ExportProjection(row=_export_row())},  # references model_output too
        )


def test_export_custom_allows_kept():
    # the keep-all case: every current payload column named in keep, both referenceable.
    bundle = _finance_bundle(
        audit=AuditConfig(
            payloads=AuditPayloads.custom,
            keep=[AuditColumn.model_output, AuditColumn.context_ref],
        ),
        export={"sft": ExportProjection(row=_export_row())},
    )
    assert bundle.audit.payloads is AuditPayloads.custom
    assert Bundle.model_validate_json(bundle.model_dump_json()) == bundle


# --- schema gate (ADR 0003 §7): approval: human/parent needs a payload policy that ------
# --- keeps model_output, or the resulting proposal could never be released ---------


def test_human_approval_full_legal():
    # _finance_bundle()'s default 'transfer' capability is approval: human; the
    # default audit.payloads is 'full' -- legal, the common case.
    bundle = _finance_bundle()
    assert bundle.audit.payloads is AuditPayloads.full
    assert any(c.method == "transfer" and c.approval is ApprovalMode.human for c in bundle.capabilities)


def test_human_approval_lean_illegal():
    with pytest.raises(
        ValidationError, match=r"capabilities \['transfer'\].*lean.*discards model_output"
    ):
        _finance_bundle(audit=AuditConfig(payloads=AuditPayloads.lean))


def test_human_approval_custom_missing():
    with pytest.raises(ValidationError, match=r"capabilities \['transfer'\].*discards model_output"):
        _finance_bundle(
            audit=AuditConfig(payloads=AuditPayloads.custom, keep=[AuditColumn.context_ref])
        )


def test_human_approval_custom_keeps():
    bundle = _finance_bundle(
        audit=AuditConfig(payloads=AuditPayloads.custom, keep=[AuditColumn.model_output])
    )
    assert bundle.audit.payloads is AuditPayloads.custom


def test_parent_approval_lean_illegal():
    # `parent` takes the same never-auto-executes pending path as `human` today
    # (its own sign-off routing is unbuilt, ADR 0003) -- just as unreleasable.
    with pytest.raises(ValidationError, match=r"capabilities \['escalate'\].*discards model_output"):
        _finance_bundle(
            capabilities=[
                Capability(method="escalate", risk=RiskTier.mutating, approval=ApprovalMode.parent)
            ],
            audit=AuditConfig(payloads=AuditPayloads.lean),
        )


def test_lean_without_approver_legal():
    # No human/parent-gated capability at all -- nothing could ever be
    # unreleasable, so lean payloads are unconstrained.
    bundle = _finance_bundle(
        capabilities=[
            Capability(method="notify", risk=RiskTier.read_only, approval=ApprovalMode.auto)
        ],
        audit=AuditConfig(payloads=AuditPayloads.lean),
    )
    assert bundle.audit.payloads is AuditPayloads.lean

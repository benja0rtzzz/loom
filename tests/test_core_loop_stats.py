"""Observability stats wiring in `run_cycle` (ADR 0006).

Off-path tests poison `sys.modules["sentence_transformers"]` so touching it
raises, rather than merely asserting a fake wasn't called — a fake not being
called doesn't prove the *real* code path is clean; the poison does.

A real sentence-transformers load busts the suite's 60s budget by an order of
magnitude (measured) — every stats-on test here injects a fake `Embedder`
(`loom.inference.embeddings.Embedder`, the same ABC-seam idiom
`tests/test_core_loop.py`'s `_ScriptedTransport` uses for `ChatTransport`).
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone

import pytest

from loom.audit import CheckpointStage
from loom.contracts import (
    ApprovalMode,
    Bundle,
    Capability,
    ObjectiveSpec,
    ObservabilityConfig,
    Principal,
    PrincipalKind,
    RiskTier,
)
from loom.core.loop import run_cycle
from loom.inference import ChatTransport, Completion
from loom.inference.embeddings import Embedder, EmbeddingsUnavailable
from loom.storage import ObjectiveStatus, StatsFidelity

from .support import make_bundle, wire
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_NOW = datetime(2026, 8, 2, 12, 0, 0, tzinfo=timezone.utc)
_ACTOR = Principal(id="scheduler", kind=PrincipalKind.schedule, roles=[], authenticated=True)

# `proposals` deliberately names an unregistered method: this test suite only
# needs *an* audit row carrying `context_ref` to compare against the stats
# row's — it isn't exercising the gate/execute pipeline itself (that's
# `test_core_loop.py`'s job).
_EMISSION = {
    "proposals": [{"method": "unregistered_thing", "params": {}, "rationale": "r"}],
    "output": {"recommendation": "flag", "rationale": "off target this cycle"},
}


class _ScriptedTransport(ChatTransport):
    """Replays one canned reply — mirrors `test_core_loop.py`'s own fake."""

    def __init__(self, reply: str) -> None:
        self.reply = reply

    async def complete(self, messages, *, temperature=None, max_tokens=None) -> Completion:
        return Completion(text=self.reply)


class _FakeEmbedder(Embedder):
    """Deterministic, zero-cost stand-in for `LocalEmbedder` — no torch, no
    model load. Records every text it was asked to embed."""

    def __init__(self, dim: int = 3) -> None:
        self.model_name = "fake-embedder"
        self.calls: list[str] = []
        self._dim = dim

    def embed_one(self, text: str) -> list[float]:
        self.calls.append(text)
        return [float((hash((text, i)) % 1000) / 1000) for i in range(self._dim)]


def _bundle(**overrides) -> Bundle:
    # "never" always fails, so every cycle is off-target
    return make_bundle(
        "stats-loop-test", objectives={"never": "1 == 2"}, directive="a terse test agent", **overrides
    )


# --- stats: true -------------------------------------------------------------------


async def test_stats_on_writes_linked_row(tmp_path):
    bundle = _bundle(observability=ObservabilityConfig(stats=True))
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _ScriptedTransport(json.dumps(_EMISSION))
    fake = _FakeEmbedder()

    result = await run_cycle(
        bundle, storage, registry, executor,
        actor=_ACTOR, transport=transport, embedder=fake, now=_NOW,
    )

    assert result.reasoned is True
    assert result.emission is not None

    rows = storage.query_stats()
    assert len(rows) == 1
    row = rows[0]
    assert row.fidelity is StatsFidelity.proxy
    assert row.goal_present is True
    assert row.objective_status is ObjectiveStatus.failed
    assert row.model == "fake-embedder"
    assert row.context_ref is not None

    # "linked to its cycle context": the same context_ref threaded through
    # this cycle's proposal-dispatch audit trail, not a second, unrelated ref.
    # The model call's own `inferred` row carries no context_ref (ADR 0013 §5).
    audit_rows = [r for r in storage.query_audit() if r.checkpoint_stage is not CheckpointStage.inferred]
    assert audit_rows, "expected at least one audit row from the dispatched proposal"
    assert {r.context_ref for r in audit_rows} == {row.context_ref}

    # exactly one embed call, over the cycle's validated output text
    assert fake.calls == ["rationale: off target this cycle\nrecommendation: flag"]


async def test_stats_on_no_emission_nothing(tmp_path):
    """Proxy fidelity embeds the cycle's *validated* output text — a cycle that
    never reaches a valid emission (parked errored) has no text to embed, so it
    must not write a row even with `stats` on."""
    bundle = _bundle(observability=ObservabilityConfig(stats=True))
    storage, registry, executor = wire(tmp_path, bundle)
    invalid = json.dumps({"proposals": [], "output": {}})  # missing required recommendation/rationale
    transport = _ScriptedTransport(invalid)
    fake = _FakeEmbedder()

    # prompt_fallback retries max_retries(2) times with the same invalid reply;
    # _ScriptedTransport.complete ignores its own state and always returns the
    # same canned text, so a single reply string covers every retry.
    result = await run_cycle(
        bundle, storage, registry, executor,
        actor=_ACTOR, transport=transport, embedder=fake, now=_NOW,
    )

    assert result.emission is None
    assert result.emission_errors
    assert storage.query_stats() == []
    assert fake.calls == []


async def test_stats_on_target_cycle_nothing(tmp_path):
    """An on-target cycle never reasons at all (DESIGN.md §5) — no emission,
    no text, so `stats: true` still writes zero rows and never touches the
    embedder, even though the toggle is on."""
    bundle = _bundle(
        goal=ObjectiveSpec(objectives={"trivial": "1 == 1"}),  # always passes -> on-target
        observability=ObservabilityConfig(stats=True),
    )
    storage, registry, executor = wire(tmp_path, bundle)
    fake = _FakeEmbedder()

    result = await run_cycle(
        bundle, storage, registry, executor, actor=_ACTOR, embedder=fake, now=_NOW,
    )

    assert result.reasoned is False
    assert storage.query_stats() == []
    assert fake.calls == []


# --- stats: false (default) — the zero-cost-off half of the DoD --------------------


async def test_stats_off_writes_nothing(tmp_path):
    bundle = _bundle()  # observability defaults to stats=False
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _ScriptedTransport(json.dumps(_EMISSION))
    fake = _FakeEmbedder()

    result = await run_cycle(
        bundle, storage, registry, executor,
        actor=_ACTOR, transport=transport, embedder=fake, now=_NOW,
    )

    assert result.reasoned is True
    assert result.emission is not None
    assert storage.query_stats() == []
    assert fake.calls == []  # the injected fake was never even reached


async def test_stats_off_no_real_embedder(tmp_path, monkeypatch):
    """Breaks-when-broken for "no embedder import" (the DoD's own wording):
    poison `sentence_transformers` in `sys.modules` so any attribute access on
    it raises, then run a reasoned cycle with no `embedder` argument at all
    (forcing the default-construction path, `LocalEmbedder()`, to be live) and
    `stats` off. If `run_cycle` ever imported/loaded the model on the off path,
    `LocalEmbedder._load()`'s `from sentence_transformers import
    SentenceTransformer` would touch the poisoned module and this test would
    raise instead of passing.
    """

    class _Poison:
        def __getattr__(self, name):  # pragma: no cover - only hit if the guard breaks
            raise AssertionError(
                f"sentence_transformers.{name} touched while observability.stats is False"
            )

    monkeypatch.setitem(sys.modules, "sentence_transformers", _Poison())

    bundle = _bundle()  # stats=False by default
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _ScriptedTransport(json.dumps(_EMISSION))

    result = await run_cycle(
        bundle, storage, registry, executor,
        actor=_ACTOR, transport=transport, now=_NOW,  # no embedder injected
    )

    assert result.reasoned is True
    assert storage.query_stats() == []


async def test_stats_on_no_embedder_real_seam(tmp_path, monkeypatch):
    """The mirror probe: with `stats` on and no `embedder` injected, `run_cycle`
    really does fall through to constructing `LocalEmbedder()` — proving the
    previous test's silence is the gate working, not the code path being dead.
    Poisons `sentence_transformers` the same way and asserts the poison *does*
    fire (via `EmbeddingsUnavailable`/`AssertionError` surfacing from
    `_load()`), rather than silently writing nothing.
    """

    class _Poison:
        def __getattr__(self, name):
            raise AssertionError(f"sentence_transformers.{name} touched")

    monkeypatch.setitem(sys.modules, "sentence_transformers", _Poison())

    bundle = _bundle(observability=ObservabilityConfig(stats=True))
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _ScriptedTransport(json.dumps(_EMISSION))

    with pytest.raises(AssertionError, match="sentence_transformers"):
        await run_cycle(
            bundle, storage, registry, executor,
            actor=_ACTOR, transport=transport, now=_NOW,  # no embedder injected
        )


# --- refused before the model is called; a stats failure parks nothing away ---


class _CountingTransport(_ScriptedTransport):
    def __init__(self, reply: str) -> None:
        super().__init__(reply)
        self.calls = 0

    async def complete(self, messages, *, temperature=None, max_tokens=None) -> Completion:
        self.calls += 1
        return await super().complete(messages, temperature=temperature, max_tokens=max_tokens)


class _RaisingEmbedder(Embedder):
    """The sampling itself fails -- a model that will not load, a full disk."""

    def embed_one(self, text: str):
        raise RuntimeError("the embedding model failed to load")


# A real gate decision: `human` approval parks the proposal (`pending_release`).
# The handler is the reference bundle's own `append_note` -- never reached, since
# a parked proposal does not execute.
_NOTE_FOR_REVIEW = Capability(
    method="append_note",
    risk=RiskTier.mutating,
    approval=ApprovalMode.human,
    params_schema={
        "type": "object",
        "properties": {"patron_id": {"type": "string"}, "note": {"type": "string"}},
        "required": ["patron_id", "note"],
    },
    handler="loom_example.actions:append_note",
    workspace=True,
)
_PARKABLE_EMISSION = {
    "proposals": [
        {
            "method": "append_note",
            "params": {"patron_id": "patron-1", "note": "overdue loan"},
            "rationale": "r",
        }
    ],
    "output": {"recommendation": "flag", "rationale": "off target this cycle"},
}


@pytest.mark.parametrize(
    "goal",
    [
        {"never": "1 == 2"},  # off-target: the cycle would reason
        {"trivial": "1 == 1"},  # on-target: it never would -- refused on the declaration
    ],
    ids=["off-target", "on-target"],
)
async def test_stats_refused_without_embedder(
    tmp_path, monkeypatch, goal
):
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)  # the extra is not installed
    bundle = _bundle(goal=ObjectiveSpec(objectives=goal), observability=ObservabilityConfig(stats=True))
    storage, registry, executor = wire(tmp_path, bundle)
    transport = _CountingTransport(json.dumps(_EMISSION))

    with pytest.raises(EmbeddingsUnavailable) as refused:
        await run_cycle(
            bundle, storage, registry, executor, actor=_ACTOR, transport=transport, now=_NOW,
        )

    assert "loom[embeddings]" in str(refused.value)
    assert "embedder=" in str(refused.value)
    assert transport.calls == 0  # no model call was spent
    assert storage.query_audit() == []  # not even an `inferred` row
    assert storage.query_stats() == []


@pytest.mark.parametrize("extra_installed", [True, False], ids=["extra-present", "extra-missing"])
async def test_stats_rows_same_with_embedder(
    tmp_path, monkeypatch, extra_installed
):
    """An embedder the host passed is the whole answer: the refusal never fires,
    and the one stats row is what it has always been -- the vector the embedder
    returned, the cycle's context_ref, the bundle's own status."""
    if not extra_installed:
        monkeypatch.setitem(sys.modules, "sentence_transformers", None)
    bundle = _bundle(observability=ObservabilityConfig(stats=True))
    storage, registry, executor = wire(tmp_path, bundle)
    fake = _FakeEmbedder()

    await run_cycle(
        bundle, storage, registry, executor,
        actor=_ACTOR, transport=_ScriptedTransport(json.dumps(_EMISSION)), embedder=fake, now=_NOW,
    )

    (row,) = storage.query_stats()
    (text,) = fake.calls
    assert row.vector == pytest.approx(fake.embed_one(text))
    assert row.fidelity is StatsFidelity.proxy
    assert row.goal_present is True
    assert row.objective_status is ObjectiveStatus.failed
    assert row.model == "fake-embedder"
    assert row.timestamp == _NOW
    dispatched = {r.context_ref for r in storage.query_audit() if r.checkpoint_stage is not CheckpointStage.inferred}
    assert dispatched == {row.context_ref}


async def test_stats_failure_keeps_proposals(tmp_path):
    bundle = _bundle(
        capabilities=[_NOTE_FOR_REVIEW], observability=ObservabilityConfig(stats=True)
    )
    storage, registry, executor = wire(tmp_path, bundle)

    with pytest.raises(RuntimeError, match="failed to load"):  # still fails loudly
        await run_cycle(
            bundle, storage, registry, executor,
            actor=_ACTOR, transport=_ScriptedTransport(json.dumps(_PARKABLE_EMISSION)),
            embedder=_RaisingEmbedder(), now=_NOW,
        )

    assert len(storage.pending_release()) == 1  # the proposal the model made is parked at the gate
    assert storage.query_stats() == []

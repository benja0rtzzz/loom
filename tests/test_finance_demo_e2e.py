"""Full-loop e2e: files land -> adapter normalizes -> measures aggregate ->
the objective flips -> real inference proposes -> the human gate holds the
proposal unexecuted -> the read surface reports it.

Real local inference (`provider: mlx`, pinned `~/models/Qwen3-4B-4bit`) --
no fakes on the inference seam. Marked `real_inference`:
deselected by default, skips VISIBLY when `loom[mlx]`/weights are absent
(mirrors `tests/test_inference_mlx.py`).
Drives `tests/bundles/bundle.finance.yaml` unmodified through two
`run_cycle` turns; only `options.path`
is overridden, to a throwaway inbox. `now=` is pinned explicitly --
wall-clock `now_utc()` ages the fixtures' 2026-08-13 timestamps out of the
24h measure window. Assertions are STRUCTURAL only,
never prose content -- real-model output is nondeterministic.
"""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from loom.adapters import FilesystemPollAdapter
from loom.api import create_app
from loom.audit import CheckpointStage, LedgerOutcome
from loom.config import load_bundle
from loom.contracts.action import Principal, PrincipalKind
from loom.core.loop import run_cycle
from loom.inference import MlxChatTransport
from loom.inference.embeddings import Embedder
from loom.safety.executor import Executor
from loom.safety.registry import Registry
from loom.storage import ObjectiveStatus, SqliteStorageBackend, workspace_dir

from .support import mlx_lm_importable
from .test_core_loop import _ScriptedTransport
from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_BUNDLE_PATH = _REPO_ROOT / "tests" / "bundles" / "bundle.finance.yaml"
_FIXTURES = _REPO_ROOT / "tests" / "bundles" / "fixtures" / "finance-inbox"

# batch-1's last transaction is 18:45, batch-2's first is 19:00 -- 18:50 sees
# all of batch-1 and none of batch-2 in the measure's 24h backward window.
_NOW_BATCH_1 = datetime(2026, 8, 13, 18, 50, 0, tzinfo=timezone.utc)
# batch-2's last transaction is 19:30; 20:00 keeps every one of the 12
# fixtures (earliest 08:00) inside the 24h window.
_NOW_BATCH_2 = datetime(2026, 8, 13, 20, 0, 0, tzinfo=timezone.utc)

_REAL_INFERENCE_MODEL = "~/models/Qwen3-4B-4bit"
_ALERT_FILENAME = "demo-budget-alert"


class _FakeEmbedder(Embedder):
    """Zero-cost stand-in for `LocalEmbedder` -- the demo bundle declares
    `observability.stats: true`, which would otherwise load
    sentence-transformers for real (mirrors `tests/test_core_loop_stats.py`'s
    own convention: a real embeddings load busts the suite budget, and this
    unit is not proving ADR 0006's stats path, just that the cycle doesn't
    crash reaching it)."""

    def __init__(self) -> None:
        self.model_name = "fake-embedder"

    def embed_one(self, text: str) -> list[float]:
        return [0.0, 0.0, 0.0]


@pytest.mark.real_inference
@pytest.mark.skipif(
    not mlx_lm_importable(),
    reason=(
        "real-inference tier: requires loom[mlx] extra (Apple Silicon only). "
        "Unset/not-importable means skip, never a failure."
    ),
)
async def test_finance_demo_full_loop(tmp_path):
    """The DoD's ordered chain, end to end, against real machinery with zero
    mocked seams on the inference path: batch-1 ingest (10 envelopes) ->
    measure $733.52 -> objective holds, quiet cycle -> batch-2 drop ->
    cumulative $1109.02 -> objective flips -> real inference emits a
    validated emission -> a `write_budget_alert` proposal parks `pending` at
    the human gate, nothing executes, the capability's workspace holds no
    alert -> the API read surface reports the unmet objective and the one
    waiting proposal. The proposal's params are `message` alone: the model is
    never asked for a path (ADR 0008 §1)."""
    model_path = Path.home() / "models" / "Qwen3-4B-4bit"
    if not model_path.exists():
        pytest.skip(f"pinned model not found at {model_path}")

    # A throwaway store folder per test, so the post-condition below can't be a false
    # pass off a stray file from another run.

    inbox = tmp_path / "inbox"
    inbox.mkdir()

    bundle = load_bundle(str(_BUNDLE_PATH))
    # Only options.path is overridden, to a throwaway per-test inbox --
    # everything else is the bundle's own declared adapter config.
    adapter_cfg = bundle.adapters[0].model_copy(
        update={"options": {**bundle.adapters[0].options, "path": str(inbox)}}
    )
    bundle = bundle.model_copy(update={"adapters": [adapter_cfg]})

    storage = SqliteStorageBackend(bundle, base_dir=tmp_path / "db", shared_across_threads=True)
    workspace = tmp_path / "db" / "workspaces" / bundle.name / "write_budget_alert"
    try:
        registry = Registry(bundle)
        executor = Executor(
            registry, storage, workspace_for=partial(workspace_dir, bundle, base_dir=tmp_path / "db")
        )
        actor = Principal(id="demo-scheduler", kind=PrincipalKind.schedule)

        # --- batch 1: 10 transactions, $733.52, objective holds, quiet cycle ---
        for f in sorted((_FIXTURES / "batch-1").glob("*.json")):
            shutil.copy(f, inbox / f.name)
        adapter1 = FilesystemPollAdapter(adapter_cfg)
        r1 = await run_cycle(
            bundle, storage, registry, executor,
            actor=actor, adapters=[adapter1], now=_NOW_BATCH_1,
        )
        assert r1.consumed == 10
        assert r1.measures["total_spending"] == pytest.approx(733.52)
        assert r1.objective_status["stay_under_budget"] is ObjectiveStatus.passed
        assert r1.reasoned is False  # on-target: no reasoning, no emission
        assert r1.emission is None
        assert r1.executions == []

        # --- batch 2: 2 more transactions, cumulative $1109.02, threshold crossed ---
        for f in sorted((_FIXTURES / "batch-2").glob("*.json")):
            shutil.copy(f, inbox / f.name)
        adapter2 = FilesystemPollAdapter(adapter_cfg)
        transport = MlxChatTransport(model=_REAL_INFERENCE_MODEL)
        r2 = await run_cycle(
            bundle, storage, registry, executor,
            actor=actor, adapters=[adapter2], transport=transport,
            embedder=_FakeEmbedder(), now=_NOW_BATCH_2,
        )
        # `consumed` is every envelope FETCHED this poll, not just new ones --
        # FilesystemPollAdapter re-globs the whole inbox each cycle (both
        # batches are on disk by now); identity-keyed dedup at the storage
        # layer (natural_key on $.data.id) is what keeps the measure correct
        # below, not a smaller fetch count.
        assert r2.consumed == 12
        assert r2.measures["total_spending"] == pytest.approx(1109.02)
        assert r2.objective_status["stay_under_budget"] is ObjectiveStatus.failed
        assert r2.reasoned is True
        assert r2.emission_errors == []  # emission validated within budget

        # --- structure only, never prose content -- real-model output is nondeterministic ---
        assert r2.emission is not None
        recommendation = r2.emission.output["recommendation"]
        rationale = r2.emission.output["rationale"]
        assert isinstance(recommendation, str) and recommendation
        assert isinstance(rationale, str) and rationale
        assert r2.emission.output["budget_status"] == "exceeded"

        assert len(r2.emission.proposals) == 1
        proposal = r2.emission.proposals[0]
        assert proposal.method == "write_budget_alert"
        assert set(proposal.params) == {"message"}  # the model fills only the message
        assert isinstance(proposal.params["message"], str) and proposal.params["message"]

        # --- the gate hold: parked pending, nothing executed, no alert written ---
        assert len(r2.executions) == 1
        execution = r2.executions[0]
        assert execution.checkpoint_stage is CheckpointStage.validated
        assert execution.outcome is LedgerOutcome.pending
        assert execution.result is None
        assert not workspace.exists(), "gate held -- write_alert must never actually run"

        # --- the read surface: same sqlite file, in-process ---
        app = create_app(bundle, storage)
        with TestClient(app, base_url="http://127.0.0.1") as client:
            status_resp = client.get("/status")
            assert status_resp.status_code == 200
            objectives = {o["objective"]: o["status"] for o in status_resp.json()["objectives"]}
            assert objectives["stay_under_budget"] == "fail"

            proposals_resp = client.get("/proposals")
            assert proposals_resp.status_code == 200
            pending = proposals_resp.json()
            assert len(pending) == 1
            assert pending[0]["method"] == "write_budget_alert"
            assert set(pending[0]["params"]) == {"message"}
    finally:
        storage.close()
        assert not workspace.exists(), "post-condition: still no alert written anywhere"


_SCRIPTED_EMISSION = {
    "proposals": [
        {
            "method": "write_budget_alert",
            "params": {"message": "Spending is at $1109.02, over the $1000 budget."},
            "rationale": "total_spending crossed the threshold",
        }
    ],
    "output": {
        "recommendation": "alert",
        "rationale": "spending is over budget",
        "budget_status": "exceeded",
        "recommended_action": "write an alert",
    },
}


async def test_finance_alert_gate_then_land(
    tmp_path, monkeypatch
):
    """The same loop with a scripted model (no weights needed): the model is shown
    and answers with `message` alone, the gate parks the proposal, and a human's
    approval through the API writes the alert inside the folder Loom supplies --
    `<store folder>/workspaces/<bundle name>/write_budget_alert/`, the one the cycle's own
    executor would have used (ADR 0008 §1)."""
    monkeypatch.chdir(tmp_path)  # the store's default folder, and so the workspace, is cwd-relative
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    for batch in ("batch-1", "batch-2"):
        for f in sorted((_FIXTURES / batch).glob("*.json")):
            shutil.copy(f, inbox / f.name)
    bundle = load_bundle(str(_BUNDLE_PATH))
    adapter_cfg = bundle.adapters[0].model_copy(
        update={"options": {**bundle.adapters[0].options, "path": str(inbox)}}
    )
    bundle = bundle.model_copy(update={"adapters": [adapter_cfg]})
    storage = SqliteStorageBackend(bundle, shared_across_threads=True)
    workspace = storage.path.parent / "workspaces" / bundle.name / "write_budget_alert"
    try:
        registry = Registry(bundle)
        executor = Executor(
            registry, storage, audit=bundle.audit, workspace_for=partial(workspace_dir, bundle)
        )
        transport = _ScriptedTransport([json.dumps(_SCRIPTED_EMISSION)])

        result = await run_cycle(
            bundle, storage, registry, executor,
            actor=Principal(id="demo-scheduler", kind=PrincipalKind.schedule),
            adapters=[FilesystemPollAdapter(adapter_cfg)], transport=transport,
            embedder=_FakeEmbedder(), now=_NOW_BATCH_2,
        )

        assert result.emission_errors == []
        (execution,) = result.executions
        assert execution.outcome is LedgerOutcome.pending
        assert not workspace.exists(), "held at the gate: nothing ran, nothing was made"
        shown = json.dumps([m.model_dump(mode="json") for call in transport.calls for m in call])
        assert "write_budget_alert" in shown  # offered ...
        assert "alert_file" not in shown and "workspace" not in shown.lower()  # ... as `message` only

        with TestClient(create_app(bundle, storage), base_url="http://127.0.0.1") as client:
            (waiting,) = client.get("/proposals").json()
            assert set(waiting["params"]) == {"message"}
            approved = client.post(
                f"/proposals/{waiting['proposal_id']}/approve",
                json={"actor": {"id": "operator-1", "kind": "human", "authenticated": True}},
            )
        assert approved.status_code == 200 and approved.json()["outcome"] == "success", approved.text
        assert (workspace / _ALERT_FILENAME).read_text() == _SCRIPTED_EMISSION["proposals"][0]["params"]["message"]
        assert [p.name for p in workspace.iterdir()] == [_ALERT_FILENAME]
    finally:
        storage.close()

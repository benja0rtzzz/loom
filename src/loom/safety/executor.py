"""Executor — DESIGN.md §6 stage 4: run only validated + approved actions.

Given an `ActionProposal` + `proposal_id` + a `GateDecision` already computed
by `gate.py` (stage 3), re-validates via `Registry.validate()`, writes each
`checkpoint_stage` transition to the audit ledger (ADR 0013 §1; see
`audit/ledger.py`), and on `auto` invokes the registered handler, validating
its result against `Capability.returns` when declared. Never re-runs registry
or gate logic itself — it only consumes their verdicts.

`_write` honors the bundle's `AuditConfig.payloads` at write time (never
read time — a stored-then-filtered blob would still hit disk, which is what
a `lean` author declined): only `model_output`/`context_ref` are gated;
the checkpoint trail, `outcome`, `gen_ai.*`/token columns, and `cycle_id`
(passed explicitly by every caller, never ambient: ADR 0013 §6) are written
under every policy (ADR 0013 §7 non-knob rule).
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import jsonschema

from ..audit.ledger import AuditEntry, CheckpointStage, LedgerOutcome
from ..contracts.action import ActionProposal, ApprovalMode
from ..contracts.bundle import AuditColumn, AuditConfig, AuditPayloads
from ..storage.backend import StorageBackend
from .gate import GateDecision
from .registry import CapabilityRegistrationError, Registry


@dataclass(frozen=True)
class ExecutionResult:
    """Return shape of `Executor.run()`: terminal `checkpoint_stage`/`outcome`,
    the handler's result (on success), or validation errors. Not a
    `contracts/` type — the ledger rows `run()` writes are the durable record;
    this is just the synchronous handle back to the same-cycle caller."""

    proposal_id: str
    checkpoint_stage: CheckpointStage
    outcome: LedgerOutcome | None
    result: Any | None = None
    errors: list[str] = field(default_factory=list)


class Executor:
    """DESIGN.md §6 stage 4. Built once per `Registry` + `StorageBackend`
    (both already built once per bundle, upstream); `run()` is called per
    proposal. Never re-runs registry or gate logic itself — it consumes their
    verdicts (module docstring)."""

    def __init__(
        self,
        registry: Registry,
        storage: StorageBackend,
        *,
        audit: AuditConfig | None = None,
        workspace_for: Callable[[str], Path] | None = None,
    ) -> None:
        """`workspace_for` maps a method to its workspace folder: production passes
        `partial(loom.storage.workspace_dir, bundle)`, the same resolver in every process
        (it only resolves; `_invoke` creates the folder). A registry with a
        `workspace: true` capability and no `workspace_for` is refused here, at
        build, never at the first call (ADR 0008 §1)."""
        self._registry = registry
        self._storage = storage
        self._audit = audit if audit is not None else AuditConfig()
        if registry.workspace_methods and workspace_for is None:
            raise CapabilityRegistrationError(
                f"capabilities {sorted(registry.workspace_methods)} declare `workspace: true` "
                "but this Executor was built without `workspace_for`, so no folder could be "
                "given to their handlers"
            )
        self._workspace_for = workspace_for
        # Computed once: which payload columns this policy keeps. `full` reads
        # off every current `AuditColumn` member rather than naming the pair,
        # so it floats with the vocabulary the way `AuditConfig.payloads`'
        # docstring says `full` (and not `keep`) is meant to.
        if self._audit.payloads is AuditPayloads.full:
            self._keep_payload_columns = frozenset(AuditColumn)
        elif self._audit.payloads is AuditPayloads.lean:
            self._keep_payload_columns = frozenset()
        else:
            # AuditConfig's own validator guarantees `keep` is non-None here.
            self._keep_payload_columns = frozenset(self._audit.keep or ())

    async def run(
        self,
        proposal: ActionProposal,
        proposal_id: str,
        decision: GateDecision,
        *,
        context_ref: str | None = None,
        cycle_id: str | None = None,
    ) -> ExecutionResult:
        """Run one proposal through validate -> approve -> execute, given the
        `GateDecision` already computed for it (stage 3 — see module
        docstring for why this module doesn't compute that itself). Writes
        every stage transition to the ledger as it goes; returns once the
        proposal reaches a terminal state (`executed`/`failed`) or parks
        (`human`). `cycle_id` is the proposing cycle's own id,
        passed straight through to every row this call writes, ungated."""
        self._write(
            proposal_id,
            CheckpointStage.proposed,
            context_ref=context_ref,
            cycle_id=cycle_id,
            model_output=proposal.model_dump(mode="json"),
        )

        validation = self._registry.validate(proposal)
        if not validation.ok:
            self._write(
                proposal_id,
                CheckpointStage.failed,
                context_ref=context_ref,
                cycle_id=cycle_id,
                validation_result=validation.model_dump(mode="json"),
                outcome=LedgerOutcome.invalid,
            )
            return ExecutionResult(
                proposal_id, CheckpointStage.failed, LedgerOutcome.invalid, errors=validation.errors
            )

        self._write(
            proposal_id,
            CheckpointStage.validated,
            context_ref=context_ref,
            cycle_id=cycle_id,
            validation_result=validation.model_dump(mode="json"),
        )

        if decision.mode is ApprovalMode.deny:
            self._write(
                proposal_id,
                CheckpointStage.failed,
                context_ref=context_ref,
                cycle_id=cycle_id,
                outcome=LedgerOutcome.rejected,
                validation_result={"gate_reason": decision.reason} if decision.reason else None,
            )
            return ExecutionResult(
                proposal_id,
                CheckpointStage.failed,
                LedgerOutcome.rejected,
                errors=[decision.reason] if decision.reason else [],
            )

        if decision.mode is not ApprovalMode.auto:
            # Fail-closed by construction: `auto`
            # is the only mode that proceeds past this point. `human` pends here
            # today; `parent` (engine-side routing — lineage, escalation — stays
            # unbuilt) and any future non-auto ApprovalMode value take the same
            # pending path rather than falling through to execute, so widening
            # the enum can never silently widen what auto-executes.
            self._write(
                proposal_id,
                CheckpointStage.validated,
                context_ref=context_ref,
                cycle_id=cycle_id,
                outcome=LedgerOutcome.pending,
                validation_result={"gate_reason": decision.reason} if decision.reason else None,
            )
            return ExecutionResult(proposal_id, CheckpointStage.validated, LedgerOutcome.pending)

        # ApprovalMode.auto from here — the only mode explicitly allowed through.
        return await self._invoke(proposal, proposal_id, context_ref, cycle_id)

    async def _invoke(
        self,
        proposal: ActionProposal,
        proposal_id: str,
        context_ref: str | None,
        cycle_id: str | None = None,
        *,
        approved_validation_result: dict[str, Any] | None = None,
    ) -> ExecutionResult:
        """Write `approved`, run the bound handler, validate its result against
        `Capability.returns` when declared, write the terminal row. Split out of
        `run()`'s own `auto` tail so `safety.release`'s approval path — which
        re-validates/re-gates a *pending* proposal itself (ADR 0003 §7)
        rather than reaching here via a fresh `run()` call — invokes the exact
        same handler-call/returns-check/ledger-write sequence instead of a
        second copy of it. `approved_validation_result` is release's own hook to
        attach its `released_by` actor onto the `approved` row; `run()`'s own
        `auto` path passes none (byte-identical to the pre-split behavior).
        `cycle_id` is the *proposing* cycle's id — `release.
        approve` reads it back off the parked proposal's own ledger row and
        threads it here, so a release that happens long after (and in a
        different process from) that cycle still tags its rows correctly."""
        self._write(
            proposal_id,
            CheckpointStage.approved,
            context_ref=context_ref,
            cycle_id=cycle_id,
            validation_result=approved_validation_result,
        )

        capability = self._registry.capability(proposal.method)
        handler = self._registry.handler(proposal.method)
        assert capability is not None and handler is not None, (
            "Registry.validate() returned ok=True but capability/handler is "
            "missing — registry invariant violated"
        )

        try:
            # Loom's own keyword, after the model's params (the registry refused any
            # `workspace` among them); creating the folder is inside the try so a
            # folder that cannot be made lands as a `handler_error` row like any
            # other failure to run the handler.
            extra: dict[str, Any] = {}
            if capability.workspace:
                assert self._workspace_for is not None  # `__init__` refused otherwise
                workspace = self._workspace_for(proposal.method)
                workspace.mkdir(parents=True, exist_ok=True)
                extra["workspace"] = workspace
            if inspect.iscoroutinefunction(handler):
                result = await handler(**proposal.params, **extra)
            else:
                result = handler(**proposal.params, **extra)
        except Exception as e:  # noqa: BLE001 — handler code is a boundary; contain, don't trust.
            message = f"{type(e).__name__}: {e}"
            self._write(
                proposal_id,
                CheckpointStage.failed,
                context_ref=context_ref,
                cycle_id=cycle_id,
                outcome=LedgerOutcome.handler_error,
                validation_result={"error": message},
            )
            return ExecutionResult(
                proposal_id, CheckpointStage.failed, LedgerOutcome.handler_error, errors=[message]
            )

        if capability.returns is not None:
            errors = _validate_returns(capability.returns, result)
            if errors:
                self._write(
                    proposal_id,
                    CheckpointStage.failed,
                    context_ref=context_ref,
                    cycle_id=cycle_id,
                    outcome=LedgerOutcome.invalid_result,
                    validation_result={"errors": errors},
                )
                return ExecutionResult(
                    proposal_id, CheckpointStage.failed, LedgerOutcome.invalid_result, errors=errors
                )

        self._write(
            proposal_id,
            CheckpointStage.executed,
            context_ref=context_ref,
            cycle_id=cycle_id,
            outcome=LedgerOutcome.success,
            validation_result={"result": result} if result is not None else None,
        )
        return ExecutionResult(
            proposal_id, CheckpointStage.executed, LedgerOutcome.success, result=result
        )

    def _write(
        self,
        proposal_id: str,
        stage: CheckpointStage,
        *,
        context_ref: str | None = None,
        cycle_id: str | None = None,
        model_output: dict[str, Any] | None = None,
        validation_result: dict[str, Any] | None = None,
        outcome: LedgerOutcome | None = None,
    ) -> None:
        # `AuditConfig.payloads` gates only these two columns (its own
        # docstring) — enforced here, at write time, so a `lean`/`custom`
        # policy that drops a column never puts the bytes on disk at all.
        # Every other field (checkpoint_stage, outcome, gen_ai.*/token_usage,
        # cycle_id) is not gated by this policy at all — `cycle_id` isn't
        # even a member of `AuditColumn`, so no policy branch can touch it,
        # structurally, not just by convention (ADR 0013 §6).
        if AuditColumn.context_ref not in self._keep_payload_columns:
            context_ref = None
        if AuditColumn.model_output not in self._keep_payload_columns:
            model_output = None
        self._storage.write_audit(
            AuditEntry(
                proposal_id=proposal_id,
                checkpoint_stage=stage,
                context_ref=context_ref,
                cycle_id=cycle_id,
                model_output=model_output,
                validation_result=validation_result,
                outcome=outcome,
            )
        )


def _validate_returns(returns_schema: dict[str, Any], result: Any) -> list[str]:
    """`result` against `Capability.returns` — same `Draft202012Validator` +
    error-formatting convention `registry.py::Registry.validate` already uses
    for `params`, mirrored (not imported) since the field path prefix differs
    (`result` vs `params`)."""
    validator = jsonschema.Draft202012Validator(returns_schema)
    return [
        f"result{'.' + '.'.join(str(p) for p in e.path) if e.path else ''}: {e.message}"
        for e in sorted(validator.iter_errors(result), key=lambda e: list(e.path))
    ]

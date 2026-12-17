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

import asyncio
import inspect
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import jsonschema

from ..audit.ledger import AuditEntry, CheckpointStage, LedgerOutcome
from ..contracts.action import ActionProposal, ApprovalMode
from ..contracts.bundle import AuditColumn, AuditConfig, AuditPayloads
from ..delegated.context import Delegation
from ..secrets import SecretBackend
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


class HandlerTimeout(Exception):
    """A handler did not return within its bound; the ledger records it as a `handler_error` whose error
    names the bound. A `TimeoutError` a handler raises itself is not this: its scope has not expired, so it
    is recorded as a handler's own error (`_invoke`)."""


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
        handler_timeout: float | None = None,
        secrets: SecretBackend | None = None,
        delegation_for: Callable[[str], Delegation] | None = None,
    ) -> None:
        """`secrets` resolves a `secret_ref` capability's material on every call (ADR 0008);
        a registry with one and no `secrets` is refused here, at build, as `workspace_for` is.

        `delegation_for` maps a method to the context its delegating capability's handler is handed
        (`delegated/context.py`). Without it a delegating capability's proposal fails as a `handler_error`
        naming Loom's API, not at build: a plain cycle has no API to call back to.

        `workspace_for` maps a method to its workspace folder: production passes
        `partial(loom.storage.workspace_dir, bundle)`, the same resolver in every process
        (it only resolves; `_invoke` creates the folder). A registry with a
        `workspace: true` capability and no `workspace_for` is refused here, at
        build, never at the first call (ADR 0008 §1).

        `handler_timeout` is the bound for a call that names none (`run`'s own `handler_timeout`): `None`,
        the default, leaves a handler unbounded, as a dev-loop cycle's coding handler must run for minutes.
        A bounded handler past its bound is recorded `handler_error` with the bound in its error, as a raised
        handler is. A sync handler runs in a thread so the bound can fire; past the bound that thread is left to
        finish on its own, its result discarded."""
        if handler_timeout is not None and handler_timeout <= 0:
            raise ValueError(f"handler_timeout must be positive, got {handler_timeout!r}")
        self._registry = registry
        self._storage = storage
        self._handler_timeout = handler_timeout
        self._audit = audit if audit is not None else AuditConfig()
        if registry.workspace_methods and workspace_for is None:
            raise CapabilityRegistrationError(
                f"capabilities {sorted(registry.workspace_methods)} declare `workspace: true` "
                "but this Executor was built without `workspace_for`, so no folder could be "
                "given to their handlers"
            )
        self._workspace_for = workspace_for
        if registry.secret_methods and secrets is None:
            raise CapabilityRegistrationError(
                f"capabilities {sorted(registry.secret_methods)} declare `secret_ref` "
                "but this Executor was built without `secrets`, so none could be resolved"
            )
        self._secrets = secrets
        self._delegation_for = delegation_for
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
        handler_timeout: float | None = None,
        escalation: dict[str, Any] | None = None,
    ) -> ExecutionResult:
        """Run one proposal through validate -> approve -> execute, given the
        `GateDecision` already computed for it (stage 3 — see module
        docstring for why this module doesn't compute that itself). Writes
        every stage transition to the ledger as it goes; returns once the
        proposal reaches a terminal state (`executed`/`failed`) or parks
        (`human`). `cycle_id` is the proposing cycle's own id,
        passed straight through to every row this call writes, ungated.
        `handler_timeout` bounds this call's handler alone; a turn passes its own bound here
        (`core.chat`), and `None` falls back to the executor's. `escalation` is the origin of a
        delegated verdict (`delegated.escalation`), kept on the parked row so its release can refuse
        the run that parked it (ADR 0016)."""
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
            parked: dict[str, Any] = {"gate_reason": decision.reason} if decision.reason else {}
            if escalation is not None:
                parked["escalation"] = escalation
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
                validation_result=parked or None,
            )
            return ExecutionResult(proposal_id, CheckpointStage.validated, LedgerOutcome.pending)

        # ApprovalMode.auto from here — the only mode explicitly allowed through.
        return await self._invoke(
            proposal, proposal_id, context_ref, cycle_id, handler_timeout=handler_timeout
        )

    async def _invoke(
        self,
        proposal: ActionProposal,
        proposal_id: str,
        context_ref: str | None,
        cycle_id: str | None = None,
        *,
        approved_validation_result: dict[str, Any] | None = None,
        handler_timeout: float | None = None,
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

        secret: str | None = None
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
            if capability.tools is not None:
                # A delegating capability runs in a runtime that calls back to this API: without one it cannot run.
                if self._delegation_for is None:
                    raise RuntimeError(
                        f"delegated capability {proposal.method!r} needs Loom's API to run "
                        "(serve the bundle with `python -m loom.api`); this process has none"
                    )
                extra["delegation"] = self._delegation_for(proposal.method)
                if "proposal_id" in inspect.signature(handler).parameters:  # a delegating handler that closes its run's proposal
                    extra["proposal_id"] = proposal_id
            if capability.secret_ref is not None:
                assert self._secrets is not None  # `__init__` refused otherwise
                # Per call: a revoked secret fails this call, the handler never reached.
                secret = self._secrets.resolve(capability.secret_ref)
                extra["secret"] = secret
            if inspect.iscoroutinefunction(handler):
                call = handler(**proposal.params, **extra)
            else:
                call = asyncio.to_thread(handler, **proposal.params, **extra)
            bound = handler_timeout if handler_timeout is not None else self._handler_timeout
            scope = asyncio.timeout(bound)
            try:
                async with scope:
                    result = await call
            except TimeoutError as exc:
                if not scope.expired():
                    raise  # the handler's own TimeoutError: a handler error, not this bound
                raise HandlerTimeout(
                    f"handler {proposal.method!r} did not return within {bound:g} s"
                ) from exc
        except Exception as e:  # noqa: BLE001 — handler code is a boundary; contain, don't trust.
            message = f"{type(e).__name__}: {e}"
            if secret:  # a handler's own words may echo its credential; the ledger never keeps it
                message = _scrub_text(message, secret)
            self._terminal(proposal_id, context_ref=context_ref, cycle_id=cycle_id, error=message)
            return ExecutionResult(
                proposal_id, CheckpointStage.failed, LedgerOutcome.handler_error, errors=[message]
            )

        if capability.returns is not None:
            errors = _validate_returns(capability.returns, result)
            if secret:
                errors = [_scrub_text(e, secret) for e in errors]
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

        if secret:  # a result may carry the credential back; neither the ledger nor the caller keeps it
            result = _scrubbed(result, secret)

        self._terminal(proposal_id, context_ref=context_ref, cycle_id=cycle_id, result=result)
        return ExecutionResult(
            proposal_id, CheckpointStage.executed, LedgerOutcome.success, result=result
        )

    def _terminal(
        self, proposal_id: str, *, context_ref: str | None, cycle_id: str | None,
        result: Any = None, error: str | None = None,
    ) -> None:
        """The terminal row of one call: `executed` with the handler's result, or `failed` as `handler_error` with its
        error. `_invoke` writes it, and `close_adopted` writes the same row for a run an earlier Loom left (ADR 0016)."""
        if error is None:
            self._write(
                proposal_id, CheckpointStage.executed, context_ref=context_ref, cycle_id=cycle_id,
                outcome=LedgerOutcome.success, validation_result={"result": result} if result is not None else None,
            )
        else:
            self._write(
                proposal_id, CheckpointStage.failed, context_ref=context_ref, cycle_id=cycle_id,
                outcome=LedgerOutcome.handler_error, validation_result={"error": error},
            )

    def close_adopted(
        self, proposal_id: str, method: str, *, result: Any = None, error: str | None = None
    ) -> bool:
        """Write the terminal row of a delegated proposal whose run an earlier Loom left going (ADR 0016 rule 5), but
        only when the proposal has none yet. The result is checked against `method`'s `returns` as `_invoke` checks it;
        `method` comes from the lease, since a lean audit policy drops the proposal's own record of it. Returns whether
        a row was written."""
        if any(
            row.checkpoint_stage in (CheckpointStage.executed, CheckpointStage.failed)
            for row in self._storage.query_audit(proposal_id=proposal_id)
        ):
            return False
        capability = self._registry.capability(method)
        if error is None and capability is not None and capability.returns is not None:
            errors = _validate_returns(capability.returns, result)
            if errors:
                self._write(
                    proposal_id,
                    CheckpointStage.failed,
                    outcome=LedgerOutcome.invalid_result,
                    validation_result={"errors": errors},
                )
                return True
        self._terminal(proposal_id, context_ref=None, cycle_id=None, result=result, error=error)
        return True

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


def _scrub_text(text: str, secret: str) -> str:
    """`text` without `secret` in its raw, repr-escaped or JSON-escaped spelling."""
    spellings = {secret, repr(secret)[1:-1], json.dumps(secret)[1:-1]}
    for spelling in sorted(spellings, key=len, reverse=True):
        text = text.replace(spelling, "[secret]")
    return text


def _scrubbed(value: Any, secret: str) -> Any:
    """`value` with `secret` replaced by `[secret]` in every string, key and nested container."""
    if isinstance(value, str):
        return _scrub_text(value, secret)
    if isinstance(value, dict):
        return {_scrubbed(k, secret): _scrubbed(v, secret) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrubbed(v, secret) for v in value]
    if isinstance(value, tuple):
        return tuple(_scrubbed(v, secret) for v in value)
    return value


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

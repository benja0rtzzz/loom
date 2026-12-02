"""Who holds a chat conversation: the model, a person it asked for, or an operator who took it over.

The states are the store's (`StorageBackend.conversation_state`): `agent` (the model answers), `waiting`
(the model asked for a person and is silent) and `operator` (a person holds it). Every move is the store's
compare-and-set, so of two callers expecting one state exactly one wins and the other is told it lost
(`WrongState`); nothing here reads then writes. The model is silent outside `agent` (`core.chat.take_turn`),
yet the customer's turns are still recorded.

`request_human` is Loom's own action, not a bundle's: it is offered to the model only on a chat bundle with
`handoff.operators`, and a bundle declaring a capability of that name is refused at load.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from ..contracts.action import ActionProposal, ApprovalMode, Principal, PrincipalKind
from ..contracts.bundle import Bundle, BundleKind, Capability, RiskTier
from ..audit.ledger import CheckpointStage, LedgerOutcome
from ..errors import LoomError
from ..safety.executor import Executor
from ..storage.backend import StorageBackend

REQUEST_HUMAN = "request_human"


class NotAnOperator(LoomError):
    """The caller is not a person holding one of `handoff.operators`' roles, or not the operator holding this conversation."""


class WrongState(LoomError):
    """The conversation is not in the state the move needs, or another caller moved it first."""


def request_human_capability() -> Capability:
    """The built-in the model is offered. It has no handler: `core.chat` runs it, never the executor."""
    return Capability(
        method=REQUEST_HUMAN, risk=RiskTier.read_only, approval=ApprovalMode.auto,
        params_schema={
            "type": "object",
            "description": (
                "Ask a person on the team to take over this conversation. Use it when the customer asks for a "
                "person, or when you cannot help them yourself. You stay silent afterwards until a person hands "
                "the conversation back."
            ),
            "properties": {"reason": {"type": "string", "description": "Why a person is needed, one sentence."}},
            "required": ["reason"],
            "additionalProperties": False,
        },
    )


def offers_request_human(bundle: Bundle) -> bool:
    return bundle.kind is BundleKind.chat and bool(bundle.handoff.operators)


def with_request_human(bundle: Bundle) -> Bundle:
    """The bundle as the model sees it: `request_human` among its capabilities when it is offered."""
    if not offers_request_human(bundle):
        return bundle
    return bundle.model_copy(update={"capabilities": [*bundle.capabilities, request_human_capability()]})


def require_operator(bundle: Bundle, actor: Principal) -> None:
    """A person (a `human` token) holding a role of `handoff.operators`, else `NotAnOperator`."""
    if actor.kind is not PrincipalKind.human or not set(actor.roles) & set(bundle.handoff.operators):
        raise NotAnOperator(f"{actor.id!r} is not a person holding one of the roles {bundle.handoff.operators}")


def _open_state(storage: StorageBackend, conversation_id: str) -> Any:
    state = storage.conversation_state(conversation_id)
    if state is None or state.closed_at is not None or state.deleted_at is not None:
        raise WrongState(f"conversation {conversation_id} is closed")
    return state


def take_over(bundle: Bundle, storage: StorageBackend, conversation_id: str, actor: Principal) -> None:
    """`agent` or `waiting` to `operator`, held by `actor`."""
    require_operator(bundle, actor)
    state = _open_state(storage, conversation_id)
    if state.state == "operator" or not storage.set_conversation_state(
        conversation_id, expect=state.state, state="operator", operator=actor.id,
    ):
        raise WrongState(f"conversation {conversation_id} is already held by an operator or changed hands")


def _require_holder(bundle: Bundle, storage: StorageBackend, conversation_id: str, actor: Principal) -> None:
    require_operator(bundle, actor)
    state = _open_state(storage, conversation_id)
    if state.state != "operator":
        raise WrongState(f"conversation {conversation_id} is not held by an operator")
    if state.operator != actor.id:
        raise NotAnOperator(f"conversation {conversation_id} is held by another operator")


def hand_back(bundle: Bundle, storage: StorageBackend, conversation_id: str, actor: Principal) -> None:
    """`operator` to `agent`, only by the operator holding it."""
    _require_holder(bundle, storage, conversation_id, actor)
    if not storage.set_conversation_state(
        conversation_id, expect="operator", state="agent", operator=None, expect_operator=actor.id,
    ):
        raise WrongState(f"conversation {conversation_id} changed hands")


def operator_turn(
    bundle: Bundle, storage: StorageBackend, conversation_id: str, actor: Principal, text: str, now: datetime,
) -> int:
    """The holding operator's words, recorded as a turn of role `operator`; returns its seq."""
    _require_holder(bundle, storage, conversation_id, actor)
    return storage.append_turn(
        conversation_id, turn_id=f"turn-{uuid.uuid4().hex}", role="operator", text=text, ts=now,
    )


def mark_waiting(
    storage: StorageBackend, executor: Executor, conversation_id: str, proposal: ActionProposal, context_ref: str,
) -> dict[str, Any]:
    """Run a proposed `request_human`: `agent` to `waiting`, in the ledger like any proposal (the executor's own
    writer, so `audit.payloads` applies; it has no handler, so the executor never runs it). Returns the turn's
    action dict, `rejected` when a person already holds the conversation."""
    proposal_id = f"prop-{uuid.uuid4().hex}"
    moved = storage.set_conversation_state(conversation_id, expect="agent", state="waiting", operator=None)
    outcome = LedgerOutcome.success if moved else LedgerOutcome.rejected
    errors = [] if moved else ["the conversation is no longer the model's: a person already holds it"]
    executor._write(
        proposal_id, CheckpointStage.proposed, context_ref=context_ref, cycle_id=context_ref,
        model_output=proposal.model_dump(mode="json"),
    )
    executor._write(
        proposal_id, CheckpointStage.executed if moved else CheckpointStage.failed,
        context_ref=context_ref, cycle_id=context_ref, outcome=outcome,
        validation_result=None if moved else {"errors": errors},
    )
    return {
        "method": REQUEST_HUMAN, "params": proposal.params, "proposal_id": proposal_id,
        "outcome": outcome.value, "result": {"state": "waiting"} if moved else None, "errors": errors,
    }

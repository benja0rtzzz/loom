"""``POST /conversations``, ``POST/GET /conversations/{id}/turns``: the customer's side of a conversation
(`core.chat`) over HTTP. A turn is `Commands.take_turn`, so the HTTP and an in-process host run one function
(ADR 0012 §1); the reply is the turn's validated `reply`, read there and never recomputed here.

A conversation is opened by ``POST /conversations`` and holds no turn until its first, which on a `goal` bundle
runs the one cycle and on a `chat` bundle none. A closed conversation's turn is a 409 naming ``ConversationClosed``;
opening first sweeps the idle ones (`core.chat.sweep_conversations`). An id never opened is a 404. Two turns at
once on one conversation are a 409 naming ``TurnRunning``. A turn whose model failed is a non-2xx
``{"detail": {"error": <kind>, "turn": ...}}``, its status naming the kind (504 timeout, 502 model failed or malformed).

On a chat bundle ``POST /conversations/{id}/takeover``, ``handback`` and ``operator-turns`` are a person's side
(`core.handoff`): 403 for a caller who is no human holding a `handoff.operators` role (or not the holder), 409 for a
wrong state or a lost race. While a person holds it, a customer's turn is recorded with a null `reply`.
The actor is the caller its bearer token names (`api/tokens.py`).
A chat bundle with `idle_close` or `delete_after` is also swept on a timer in the app's lifespan (`sweep_forever`).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..contracts.action import Principal
from ..contracts.bundle import Bundle, BundleKind
from ..core.chat import (
    ChoiceNotOffered, ConversationClosed, ConversationNotTheirs, CustomerLimitTripped, TurnLocks, TurnRunning,
    TurnResult, SweepResult, customer_identity, sweep_conversations,
)
from ..core import handoff
from ..core.history import turn_choices
from ..core.commands import Commands, CommandsUnavailable, ErrorKind, LazyCommands
from ..storage.backend import CycleLockUnavailable, StorageBackend, StorageFull, TokenCounts
from ..util.time import now_utc
from .lazy_storage import PendingStorage
from .zone import refuse_host_timezone

__all__ = [
    "build_router", "MAX_PAGE", "MAX_TEXT_LENGTH", "OpenRequest", "OperatorTurnRequest", "SWEEP_EVERY", "TurnRequest",
    "sweep_once", "sweep_forever", "sweeps",
]

# A customer message's cap, and a page of read-back turns: bounded, so no read is a dump of a conversation.
MAX_TEXT_LENGTH = 20_000
MAX_PAGE = 200
# How often the app's timer sweeps a chat bundle's idle conversations (`sweep_forever`).
SWEEP_EVERY = 60.0
_log = logging.getLogger(__name__)
_FAILURE_STATUS = {
    ErrorKind.timeout: 504,  # the model, or the process behind it, ran out of time
    ErrorKind.model_failed: 502,  # the model or its transport failed to answer
    ErrorKind.malformed_answer: 502,  # the model answered, but not validly, on every attempt
}


def sweeps(bundle: Bundle) -> bool:
    """Whether this bundle's conversations have a lifetime for the timer to enforce."""
    lifetime = bundle.conversations
    return bundle.kind is BundleKind.chat and (lifetime.idle_close is not None or lifetime.delete_after is not None)


def sweep_once(bundle: Bundle, storage: StorageBackend, locks: TurnLocks, now: datetime | None = None) -> SweepResult:
    """One lifecycle sweep (`core.chat.sweep_conversations`) at `now`: what the timer runs, so a conversation
    idle past `delete_after` is deleted though no customer opens another."""
    return sweep_conversations(
        storage, bundle.conversations, now=now if now is not None else now_utc(), locks=locks,
    )


async def sweep_forever(
    bundle: Bundle, storage: StorageBackend, locks: TurnLocks, every: float = SWEEP_EVERY,
) -> None:
    """Sweep every `every` seconds, on the event loop (the one thread that touches the store), until cancelled.
    A sweep that fails is logged and tried again at the next tick: the timer never ends the app."""
    while True:
        await asyncio.sleep(every)
        try:
            if not (isinstance(storage, PendingStorage) and storage.unusable_reason() is not None):
                sweep_once(bundle, storage, locks)
        except Exception:
            _log.exception("the conversation sweep failed; trying again in %s seconds", every)


def _checked_customer(value: str | None) -> str | None:
    return None if value is None else customer_identity(value)


class OpenRequest(BaseModel):
    """Who opens a conversation on a `kind: chat` bundle: a declared channel and the customer on it."""

    model_config = ConfigDict(extra="forbid")

    channel: str
    customer: str

    _customer = field_validator("customer")(_checked_customer)


class OperatorTurnRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=MAX_TEXT_LENGTH)


class TurnRequest(BaseModel):
    """A customer's turn: a `text` they typed, or a `choice` (the bare id of an option offered earlier in the
    conversation), exactly one. Neither or both is a 422 (`core.chat.take_turn` refuses the same)."""

    model_config = ConfigDict(extra="forbid")

    text: str | None = Field(default=None, min_length=1, max_length=MAX_TEXT_LENGTH)
    choice: str | None = Field(default=None, min_length=1)
    refresh: bool = False
    channel: str | None = None
    customer: str | None = None

    _customer = field_validator("customer")(_checked_customer)

    @model_validator(mode="after")
    def _exactly_one(self) -> TurnRequest:
        if (self.text is None) == (self.choice is None):
            raise ValueError("a turn takes exactly one of `text` or `choice`")
        return self


def _require_store(storage: StorageBackend) -> None:
    if isinstance(storage, PendingStorage) and (why := storage.unusable_reason()) is not None:
        raise HTTPException(
            status_code=503, detail=f"{why}; run `python -m loom.core <bundle>` once, then resend"
        )


def _require_conversation(storage: StorageBackend, conversation_id: str) -> None:
    if not storage.conversation_exists(conversation_id):
        raise HTTPException(status_code=404, detail=f"no conversation {conversation_id!r}")


def _turn_wire(conversation_id: str, result: TurnResult, total: TokenCounts) -> dict[str, Any]:
    """The turn as the API names it: its seq, the reply, each action of every round (with its 1-based `round`)
    and its recorded outcome, the options it offered (`choices`, `{id, label}`), and the closed error kind of a failed turn (`None` when it answered) and its `cause` (`core.chat.TurnResult`). `usage` is the turn's
    tokens, `conversation_usage` the conversation's running total; a count no model call reported is `None`."""
    return {
        "conversation_id": conversation_id,
        "turn_id": result.turn_id,
        "seq": result.seq,
        "reply": result.reply,
        "error": result.error.value if result.error is not None else None,
        "cause": result.cause,
        "cycle_ran": result.cycle_ran,
        "left_out": result.left_out,
        "actions": result.actions,
        "choices": result.choices,
        "state": result.state,
        "usage": asdict(result.usage),
        "conversation_usage": asdict(total),
    }


def build_router(
    bundle: Bundle, storage: StorageBackend, commands: Commands | LazyCommands, locks: TurnLocks,
    caller: Callable[..., Principal],
) -> APIRouter:
    router = APIRouter()

    chat = bundle.kind is BundleKind.chat
    channels = [c.name for c in bundle.channels]

    def _require_channel(channel: str | None) -> None:
        if channel not in channels:
            raise HTTPException(status_code=422, detail=f"channel {channel!r} is not declared (declared: {channels})")

    # Every route below is `async def`, so the store is touched only on the event loop, one request at a time
    # between awaits: a lookup and the insert after it are atomic with no lock of ours.
    @router.post("/conversations")
    async def open_conversation(
        body: OpenRequest | None = None, actor: Principal = Depends(caller)
    ) -> dict[str, Any]:
        if not chat:
            _require_store(storage)
            conversation_id = f"conv-{uuid.uuid4().hex}"
            storage.open_conversation(conversation_id, opened_at=now_utc(), opened_by=actor.id)
            return {"id": conversation_id}
        if body is None:
            raise HTTPException(status_code=422, detail="a conversation is opened with its `channel` and `customer`")
        _require_channel(body.channel)
        _require_store(storage)
        # The sweep runs here too, before the lookup, so a customer's idle conversation is closed (or deleted) first
        # and never resumed, whatever the timer's cadence. Nothing runs when both durations are unset.
        sweep_once(bundle, storage, locks)
        resumed = storage.find_open_conversation(body.channel, body.customer)
        if resumed is not None:
            return {"id": resumed, "resumed": True}
        conversation_id = f"conv-{uuid.uuid4().hex}"
        storage.open_conversation(
            conversation_id, opened_at=now_utc(), opened_by=actor.id, channel=body.channel, customer=body.customer,
        )
        return {"id": conversation_id, "resumed": False}

    @router.post("/conversations/{conversation_id}/turns")
    async def take_turn(
        conversation_id: str, body: TurnRequest, actor: Principal = Depends(caller)
    ) -> dict[str, Any]:
        # A `timezone: host` bundle's zone is the host's to supply, and this API is never given it.
        refuse_host_timezone(bundle, "POST /conversations/{id}/turns")
        if chat:
            _require_channel(body.channel)
            if body.customer is None:
                raise HTTPException(status_code=422, detail="a turn names its `customer`")
        if chat and body.refresh:
            raise HTTPException(
                status_code=422, detail="a chat bundle's turn runs no cycle, so `refresh` is refused"
            )
        _require_store(storage)
        _require_conversation(storage, conversation_id)
        try:
            result = await commands.take_turn(
                conversation_id, body.text, choice=body.choice, actor=actor, locks=locks, refresh=body.refresh,
                channel=body.channel, customer=body.customer,
            )
        except TurnRunning as exc:
            raise HTTPException(status_code=409, detail=f"TurnRunning: {exc}") from exc
        except ConversationClosed as exc:
            raise HTTPException(status_code=409, detail=f"ConversationClosed: {exc}") from exc
        except ChoiceNotOffered as exc:  # a body value the conversation never offered: refused as `channel` is
            raise HTTPException(status_code=422, detail=f"ChoiceNotOffered: {exc}") from exc
        except ConversationNotTheirs as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except CustomerLimitTripped as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        except (CommandsUnavailable, CycleLockUnavailable) as exc:
            raise HTTPException(status_code=503, detail=f"cannot take a turn here: {exc}") from exc
        except StorageFull as exc:
            raise HTTPException(status_code=507, detail=str(exc)) from exc
        except ValueError as exc:  # the bundle's own wiring refuses a turn (`core.chat.take_turn`)
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        wire = _turn_wire(conversation_id, result, storage.conversation_tokens(conversation_id))
        if result.error is None:
            return wire
        raise HTTPException(
            status_code=_FAILURE_STATUS[result.error],
            detail={"error": result.error.value, "cause": result.cause, "turn": wire},
        )

    def _handoff(conversation_id: str, move: Callable[[], Any]) -> Any:
        _require_store(storage)
        try:
            _require_conversation(storage, conversation_id)
            return move()
        except handoff.NotAnOperator as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except handoff.WrongState as exc:
            raise HTTPException(status_code=409, detail=f"WrongState: {exc}") from exc

    if chat:
        @router.post("/conversations/{conversation_id}/takeover")
        async def takeover(conversation_id: str, actor: Principal = Depends(caller)) -> dict[str, Any]:
            _handoff(conversation_id, lambda: handoff.take_over(bundle, storage, conversation_id, actor))
            return {"conversation_id": conversation_id, "state": "operator", "operator": actor.id}

        @router.post("/conversations/{conversation_id}/handback")
        async def handback(conversation_id: str, actor: Principal = Depends(caller)) -> dict[str, Any]:
            _handoff(conversation_id, lambda: handoff.hand_back(bundle, storage, conversation_id, actor))
            return {"conversation_id": conversation_id, "state": "agent"}

        @router.post("/conversations/{conversation_id}/operator-turns")
        async def operator_turn(
            conversation_id: str, body: OperatorTurnRequest, actor: Principal = Depends(caller)
        ) -> dict[str, Any]:
            seq = _handoff(
                conversation_id,
                lambda: handoff.operator_turn(bundle, storage, conversation_id, actor, body.text, now_utc()),
            )
            return {"conversation_id": conversation_id, "seq": seq}

    @router.get("/conversations/{conversation_id}/turns")
    async def read_turns(
        conversation_id: str,
        after: int = Query(default=0, ge=0),
        limit: int = Query(default=50, ge=1, le=MAX_PAGE),
    ) -> dict[str, Any]:
        """A page of the conversation's turns, oldest first. Each turn carries `choices` (the options an agent turn
        offered, `{id, label}`) and `choice` (the option a customer turn picked, `{id, label}`, else null)."""
        _require_store(storage)
        _require_conversation(storage, conversation_id)
        # One row past the page says whether another follows, so `next_after` is set only when it does.
        turns = storage.read_turns(conversation_id, after_seq=after, limit=limit + 1)
        page = turns[:limit]
        more = len(turns) > limit
        return {
            "conversation_id": conversation_id,
            "turns": [{**t.model_dump(mode="json"), "choices": turn_choices(t)} for t in page],
            "next_after": page[-1].seq if more else None,
            # The whole conversation's, whatever page is read.
            "conversation_usage": asdict(storage.conversation_tokens(conversation_id)),
        }

    return router

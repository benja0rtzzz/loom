"""A conversation's turns: one customer message answered by the agent (DESIGN.md §5-§7, §12).

`take_turn` is the one way a message gets an answer. A conversation's first turn runs one cycle for fresh
information (`core.loop.run_cycle`); later turns run none unless the caller asks for `refresh`, and a cycle already
running on the store serves them. A turn never holds the store's cycle lock, so turns on different conversations
run at once, and two turns on one conversation are refused with `TurnRunning`, never queued or merged.

The prompt is a cycle's (`core.loop._build_messages`), then this conversation's own earlier turns (the oldest
beyond `memory.token_budget` left out, one marker line saying how many), then the new customer message. The
answer is the turn's contract, `reply` plus `proposals`, validated by `inference.structured.request_emission`.
Proposals run through a cycle's gate and executor in up to `TURN_MAX_ROUNDS` rounds: each round's recorded
outcomes go back to the model, which proposes again or replies. Under `inference.session: keep` each
conversation resumes its own session (`core.loop.request_kept`).
"""

from __future__ import annotations

import copy
import functools
import json
import unicodedata
import uuid
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

import httpx

from ..contracts.action import ActionProposal, Principal
from ..contracts.adapter import Adapter
from ..contracts.bundle import Bundle, BundleKind, CapabilityAfter, ChoiceOption, Conversations, SessionMode
from ..contracts.duration import parse_duration
from ..errors import LoomError
from ..audit.ledger import LedgerOutcome
from ..inference.embeddings import Embedder
from ..inference.structured import (
    CycleEmission, EmissionInvalid, format_instruction, parse_emission, request_emission,
)
from ..inference.schema import REPLY_FIELD
from ..inference.transport import ChatTransport
from ..inference.types import Message, Role, SessionRef, TransportError
from ..memory.policies.context import _estimate_tokens
from ..safety.evaluator import evaluate_objectives
from ..safety.executor import Executor
from ..safety.measures import MeasureValue
from ..safety.registry import Registry
from ..secrets import SecretBackend
from ..storage.backend import CycleRunning, SessionOwner, StorageBackend, TokenCounts, turn_cycle_id
from ..storage.records import TurnRecord
from ..tools.claude_cli import ClaudeCliTimeout
from ..tools.codex_cli import CodexCliTimeout
from ..util.time import now_utc
from .commands import ErrorKind
from .loop import (
    _build_messages, _check_turn_emission, _dispatch_proposal, _LedgeredTransport, _LimitsTripped,
    _validate_session_wiring, failure_text, request_kept, run_cycle,
)
from .children import Supervisor
from .handoff import REQUEST_HUMAN, mark_waiting, with_request_human


# A turn's own bound on each handler call: a turn answers a customer, so a handler past this is a failed
# action, not a wait. A cycle's handlers have no bound (`Executor`).
TURN_HANDLER_TIMEOUT = 30.0

# A turn's action rounds: list, act on what it read, a retry or second step, then the cap; each round is a
# model call, so the bound is also the turn's cost.
TURN_MAX_ROUNDS = 4

# The failures a turn answers with, from the cycle it opens with or its own model call.
_MODEL_FAILURES = (EmissionInvalid, _LimitsTripped, TransportError, httpx.TimeoutException, TimeoutError)


class TurnRunning(LoomError):
    """A turn is already running on this conversation. The second is refused, never queued or merged."""

    def __init__(self, conversation_id: str) -> None:
        super().__init__(f"a turn is already running on conversation {conversation_id}; resend once it has ended")
        self.conversation_id = conversation_id


class CustomerLimitTripped(LoomError):
    """A customer is over `limits.per_customer`: this turn is refused before any model call, for them alone."""

    def __init__(self, customer: str, max_turns: int, window: str) -> None:
        super().__init__(
            f"limits.per_customer: {customer!r} has taken {max_turns} turns in the last {window}; "
            "resend once older turns leave the window"
        )
        self.customer = customer


class ConversationClosed(LoomError):
    """A turn names a conversation that is closed (idle past `conversations.idle_close`, or its text deleted):
    refused, nothing recorded, and the app opens a new one."""

    def __init__(self, conversation_id: str) -> None:
        super().__init__(f"conversation {conversation_id} is closed; open a new one")
        self.conversation_id = conversation_id


class ChoiceNotOffered(LoomError):
    """A turn picks an option this conversation never offered: the bundle declares no `choices`, or no earlier
    agent turn offered the id. Refused, nothing recorded, no model call."""

    def __init__(self, conversation_id: str, choice: str) -> None:
        super().__init__(f"choice {choice!r} was never offered in conversation {conversation_id}")
        self.conversation_id = conversation_id
        self.choice = choice


class ConversationNotTheirs(LoomError):
    """A turn names a customer or channel the conversation is not open for: refused, nothing recorded."""

    def __init__(self, conversation_id: str) -> None:
        super().__init__(f"conversation {conversation_id} is not this customer's open conversation on this channel")
        self.conversation_id = conversation_id


def customer_identity(identity: str) -> str:
    """A customer's identity as Loom accepts it: 1-120 characters, none a control or format character, no
    space at either end. Returns it in Unicode NFC, so one customer's two spellings are one customer
    (the conversation lookup and the per-customer limit compare the stored text). Raises `ValueError` otherwise."""
    identity = unicodedata.normalize("NFC", identity)
    if not 1 <= len(identity) <= 120:
        raise ValueError("a customer identity is 1 to 120 characters")
    if any(unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") for c in identity):
        raise ValueError("a customer identity holds no control characters")
    if identity != identity.strip():
        raise ValueError("a customer identity has no space at either end")
    return identity


def _hidden_customer(bundle: Bundle, *, parse: bool = False) -> Bundle:
    """The bundle as the model sees it: each capability's `customer` property gone from its `params_schema`,
    properties and `required` both, so the model is never asked for it. The registry keeps the real schema,
    which the gate and executor validate the filled proposal against. A bundle naming none is returned as is.
    With `parse` the property stays and only `required` drops it: the schema a model's answer is parsed against,
    so a proposal that names the customer reaches the gate's audited refusal instead of failing the whole answer."""
    if not any(c.customer is not None for c in bundle.capabilities):
        return bundle
    shown = []
    for cap in bundle.capabilities:
        if cap.customer is None:
            shown.append(cap)
            continue
        schema = copy.deepcopy(cap.params_schema)
        if not parse:
            schema.get("properties", {}).pop(cap.customer, None)
        if "required" in schema:
            schema["required"] = [name for name in schema["required"] if name != cap.customer]
        shown.append(cap.model_copy(update={"params_schema": schema}))
    return bundle.model_copy(update={"capabilities": shown})


@dataclass(frozen=True)
class SweepResult:
    """How many conversations one `sweep_conversations` closed and how many it deleted the text of."""

    closed: int = 0
    deleted: int = 0


def _last_activity(storage: StorageBackend, conversation_id: str) -> datetime | None:
    """When the conversation's newest turn was written; `None` for one with no turn yet."""
    turns = storage.read_turns(conversation_id)
    return turns[-1].ts if turns else None


def sweep_conversations(
    storage: StorageBackend, conversations: Conversations, *, now: datetime, locks: TurnLocks, batch: int = 100,
) -> SweepResult:
    """Close the open conversations idle past `conversations.idle_close` and delete the text of those idle past
    `delete_after` (a delete closes first; the audit rows stay), each step `batch` at a time, until none are
    left. A close skips a conversation a person holds or was asked for (`waiting`, `operator`): it is not idle, its customer
    waits on them; a delete does not. Each one is judged and ended under its own turn lock, so a turn running on it keeps it (skipped, not
    queued) and a turn that ended since it was listed leaves it alone. A duration left unset does nothing.
    Time is `now`, given, never read here."""
    closed = deleted = 0

    def step(
        cutoff: datetime, act: Callable[[str], None], listing: Callable[..., list[str]], *, agent_only: bool = False,
    ) -> int:
        done = 0
        skipped: set[str] = set()
        while True:
            ids = [i for i in listing(cutoff, limit=batch + len(skipped)) if i not in skipped]
            if not ids:
                return done
            for conversation_id in ids[:batch]:
                try:
                    with locks.hold(conversation_id):
                        last = _last_activity(storage, conversation_id)
                        held = storage.conversation_state(conversation_id) if agent_only else None
                        if (last is not None and last >= cutoff) or (held is not None and held.state != "agent"):
                            skipped.add(conversation_id)
                            continue
                        act(conversation_id)
                        done += 1
                except TurnRunning:
                    skipped.add(conversation_id)

    def delete(conversation_id: str) -> None:
        storage.close_conversation(conversation_id, now)  # the first close stands
        storage.delete_conversation_text(conversation_id, now)

    if conversations.delete_after is not None:
        cutoff = now - parse_duration(conversations.delete_after)
        deleted = step(cutoff, delete, storage.idle_conversations) + step(cutoff, delete, storage.closed_conversations)
    if conversations.idle_close is not None:
        closed = step(
            now - parse_duration(conversations.idle_close), lambda i: storage.close_conversation(i, now),
            storage.idle_conversations,
            agent_only=True,
        )
    return SweepResult(closed=closed, deleted=deleted)


class TurnLocks:
    """The per-conversation turn locks of one process. The caller keeps one and passes it to every
    `take_turn`; it lives as long as its owner, never as module state, and a turn holds its lock only
    for its own call."""

    def __init__(self) -> None:
        self._held: set[str] = set()

    @contextmanager
    def hold(self, conversation_id: str) -> Iterator[None]:
        if conversation_id in self._held:
            raise TurnRunning(conversation_id)
        self._held.add(conversation_id)
        try:
            yield
        finally:
            self._held.discard(conversation_id)


@dataclass(frozen=True)
class TurnResult:
    """How one turn ended. `reply` is the customer's answer, `None` when the turn failed (then `error`
    is set, with the closed kind of `core.commands.ErrorKind`). `cycle_ran` says whether this turn ran the
    conversation's cycle; `left_out` counts earlier turns the context budget kept out of the prompt;
    `seq` is the agent turn's position in the conversation (a failed turn too), `actions` are the turn's proposals
    of every round in the order the model gave them, each with its `round` (1-based; a pick's capability is round 0,
    before any model round), `method`, `params`,
    `proposal_id` (its ledger correlator), `outcome` (the ledger's own name: `success`, `pending`,
    `rejected`, `invalid`, `handler_error`, `invalid_result`), `result` and `errors`, taken from what the
    executor returned. A failed turn keeps the actions that ran before the failure. `cause` is the failure
    as `core.loop.failure_text` states it (a failed turn only), so a broken model and a bad reply tell apart;
    it is stored with the turn's `error` and says when no ledger row was written. `usage` is the tokens the
    turn's model calls reported, its opening cycle's included (`StorageBackend.turn_tokens`)."""

    conversation_id: str
    turn_id: str
    seq: int
    reply: str | None
    error: ErrorKind | None
    cycle_ran: bool
    left_out: int
    actions: list[dict[str, Any]]
    cause: str | None = None
    state: str = "agent"  # who holds the conversation after the turn; outside `agent` the model said nothing
    usage: TokenCounts = TokenCounts()
    # The options the turn offered, each `{id, label}` in the model's order (`_offered`); `[]` on a failed turn,
    # a turn a person holds, and a turn that offered none.
    choices: list[dict[str, Any]] = field(default_factory=list)


def _reply_of(output: dict[str, Any]) -> str | None:
    """The reply a customer reads: the turn emission's validated `reply`, read in this one place."""
    reply = output.get(REPLY_FIELD)
    return reply if isinstance(reply, str) else None


def _offered(output: dict[str, Any], bundle: Bundle) -> dict[str, Any]:
    """The validated output as the turn stores it: a bundle that declares `choices` turns the model's option ids
    into `{id, label}` pairs, labels read from the bundle now, in the model's order. The only place ids become
    labels; the stored turn keeps them, so a later label edit does not rewrite history. No block, no change."""
    if bundle.choices is None:
        return output
    labels = {option.id: option.label for option in bundle.choices.options}
    return {**output, "choices": [{"id": i, "label": labels[i]} for i in output.get("choices", [])]}


def _resolve_pick(
    bundle: Bundle, turns: Sequence[TurnRecord], conversation_id: str, choice: str,
) -> tuple[dict[str, str], datetime]:
    """The `{id, label}` a pick stores, and when the offer it resolved to was made: the label of the newest earlier
    offer of `choice` in this conversation, the label as that turn stored it, the turn's `ts` (an option's
    `expires_after` counts from it). Raises `ChoiceNotOffered` when the bundle declares no `choices` or no agent
    turn offered the id, so nothing is recorded and no model call is made."""
    if bundle.choices is not None:
        for turn in reversed(turns):
            if turn.role != "agent" or turn.output is None:
                continue
            for offer in reversed(turn.output.get("choices", [])):
                if offer["id"] == choice:
                    return {"id": choice, "label": offer["label"]}, turn.ts
    raise ChoiceNotOffered(conversation_id, choice)


def _pick_option(bundle: Bundle, pick: dict[str, str] | None) -> ChoiceOption | None:
    """The declared option a pick names, or `None`: no pick, or an option the bundle no longer declares (it records the id only)."""
    if pick is None or bundle.choices is None:
        return None
    return next((o for o in bundle.choices.options if o.id == pick["id"]), None)


def _customer_words(text: str, choice: dict[str, str] | None, *, expired: bool = False) -> str:
    """What the model reads for a customer turn: its text, or for a pick the line saying which option was picked,
    and that it expired when it did (nothing ran)."""
    if choice is None:
        return text
    if expired:
        return f"(The customer picked the option {choice['id']}: {choice['label']}, but it expired: nothing ran)"
    return f"(The customer picked the option {choice['id']}: {choice['label']})"


def _turn_message(turn: TurnRecord) -> Message | None:
    """One earlier turn as a model message; an agent turn that gave no reply says nothing to the model. An agent
    turn that offered options says so after its reply, and a customer's pick says which option it was. A release
    event (`api.lifecycle`) is a person's act on a held action, not the customer's words: it replays as a user
    message saying so. A system message would not survive a resumed session (`inference.codex` keeps none)."""
    if turn.role == "agent":
        if turn.error is not None:
            return None
        if not turn.text and turn.actions:  # a turn that ended on its action: say what ran, not an empty answer
            ran = "; ".join(
                f"{a['method']} {json.dumps(a['params'], sort_keys=True)}: {_outcome_line(a)}" for a in turn.actions
            )
            return Message(role=Role.assistant, content=f"(No reply. This turn's action ran: {ran})")
        offered = (turn.output or {}).get("choices", [])
        if not offered:
            return Message(role=Role.assistant, content=turn.text)
        options = "; ".join(f"{o['id']}: {o['label']}" for o in offered)
        return Message(role=Role.assistant, content=f"{turn.text}\n(Options offered: {options})")
    if turn.role == "operator":  # a person's words the customer has read: labelled, so the model never takes them as its own
        return Message(
            role=Role.user,
            content=f"(Not a customer message. A person on the team wrote this to the customer: {turn.text})",
        )
    if turn.role == "event":
        return Message(
            role=Role.user,
            content=f"(Not a customer message. A release event on this conversation: {turn.text})",
        )
    expired = bool(turn.choice and turn.choice.get("expired"))
    return Message(role=Role.user, content=_customer_words(turn.text, turn.choice, expired=expired))


def _unseen_turns(turns: Sequence[TurnRecord], replied_at: datetime) -> list[Message]:
    """What a resumed session has not seen: the turns after its last reply, oldest first, each as a
    model message (`_turn_message`). Its own agent answers are already in the session and say nothing."""
    unseen = [t for t in turns if t.ts > replied_at]
    return [m for m in (_turn_message(t) for t in unseen) if m is not None]


def _earlier_messages(turns: Sequence[TurnRecord], token_budget: int) -> tuple[list[Message], int]:
    """This conversation's earlier turns, oldest first, keeping the newest that fit `token_budget` by the
    memory assembler's own estimate. Every older whole turn is left out; the count is returned, and a
    marker line says it when any were."""
    said = [m for m in (_turn_message(t) for t in turns) if m is not None]
    kept: list[Message] = []
    used = 0
    for message in reversed(said):
        cost = _estimate_tokens(message.content)
        if used + cost > token_budget:
            break
        kept.append(message)
        used += cost
    left_out = len(said) - len(kept)
    kept.reverse()
    if left_out:
        kept.insert(0, Message(
            role=Role.user,
            content=f"({left_out} earlier turn(s) of this conversation are left out: token_budget)",
        ))
    return kept, left_out


def _is_timeout(exc: TransportError) -> bool:
    """A transport failure whose cause is a timeout: the process or request behind the call ran out of time.
    An HTTP transport wraps its httpx timeout in `TransportError` (`inference.http`), so that cause counts too."""
    return isinstance(
        exc.__cause__, (TimeoutError, httpx.TimeoutException, ClaudeCliTimeout, CodexCliTimeout)
    )


def _failure_of(exc: Exception) -> tuple[ErrorKind, str]:
    """A model failure as a turn's closed kind and its cause. The cause says where the call ended, so a reader
    can tell a call with a ledger row from one that never reached the ledger."""
    if isinstance(exc, EmissionInvalid):  # each attempt is ledgered: its rows name the reasons
        return ErrorKind.malformed_answer, failure_text(exc)
    if isinstance(exc, _LimitsTripped):  # the breaker stopped the call before it was made
        return ErrorKind.model_failed, f"{failure_text(exc)}; no model call was made, so no ledger row"
    if isinstance(exc, TransportError):  # ledgered by `_LedgeredTransport`, its row names the same cause
        return (ErrorKind.timeout if _is_timeout(exc) else ErrorKind.model_failed), failure_text(exc)
    return ErrorKind.timeout, f"{failure_text(exc)}; raised before a ledger row was written"


def _error_turn(
    storage: StorageBackend, conversation_id: str, turn_id: str, now: datetime,
    kind: ErrorKind, cause: str, actions: list[dict[str, Any]],
) -> int:
    """The agent turn of a failed turn: no reply, the closed kind and the cause, and the actions that ran."""
    return storage.append_turn(
        conversation_id, turn_id=turn_id, role="agent", text="", ts=now,
        error=f"{kind.value}: {cause}", actions=actions or None,
    )


def _held_by_person(storage: StorageBackend, conversation_id: str) -> bool:
    state = storage.conversation_state(conversation_id)
    return state is not None and state.state == "operator"


def _taken_over_turn(
    storage: StorageBackend, conversation_id: str, turn_id: str, now: datetime,
    actions: list[dict[str, Any]], cycle_ran: bool, left_out: int,
) -> TurnResult | None:
    """The turn that ends because a person holds the conversation, or `None` when none does: no reply, the
    actions that ran before, and the kind `ErrorKind.taken_over` on the stored turn. The result's `error` stays
    `None`: a person's act is not a failure of the turn, so it answers 200 with a null reply."""
    held = storage.conversation_state(conversation_id)
    if held is None or held.state != "operator":
        return None
    cause = f"operator {held.operator} took the conversation over while the model was answering"
    seq = storage.append_turn(
        conversation_id, turn_id=turn_id, role="agent", text="", ts=now,
        error=f"{ErrorKind.taken_over.value}: {cause}", actions=actions or None,
    )
    return TurnResult(
        conversation_id, turn_id, seq, None, None, cycle_ran, left_out, actions, cause, state="operator",
    )


async def _run_proposals(
    registry: Registry,
    executor: Executor,
    actor: Principal,
    measures: Mapping[str, MeasureValue],
    proposals: Sequence[ActionProposal],
    turn_id: str,
    handler_timeout: float,
    customer: str | None,
) -> list[dict[str, Any]]:
    """Each proposal through the gate and the executor, in the order given, as a cycle runs its own, each
    handler bounded by `handler_timeout`. The outcome is the executor's own return, never the model's text."""
    actions: list[dict[str, Any]] = []
    for proposal in proposals:
        run = await _dispatch_proposal(
            registry, executor, actor, measures, proposal, turn_id, handler_timeout=handler_timeout,
            customer=customer,
        )
        assert run.outcome is not None, "Executor.run returned without an outcome"
        actions.append({
            "method": proposal.method, "params": proposal.params, "proposal_id": run.proposal_id,
            "outcome": run.outcome.value, "result": run.result, "errors": run.errors,
        })
    return actions


def _outcome_line(action: dict[str, Any]) -> str:
    """One action's recorded outcome, stated plainly for the reply round."""
    outcome = action["outcome"]
    if outcome == LedgerOutcome.success.value:
        return f"ran; its result: {json.dumps(action['result'], sort_keys=True)}"
    if outcome == LedgerOutcome.pending.value:
        return "held: it waits for a person to release it"
    errors = "; ".join(action["errors"]) or "no reason given"
    if outcome == LedgerOutcome.rejected.value:
        return f"failed, refused by the gate: {errors}"
    return f"failed ({outcome}): {errors}"


def _outcomes_message(actions: Sequence[dict[str, Any]], *, final: bool) -> str:
    """The recorded outcomes a round replies from. A pick's action (round 0) ran because the customer picked it, not
    because the model proposed it, so it is stated apart from the model's own actions."""
    lines = [
        f"The customer's pick ran this action (you did not propose it): {a['method']} "
        f"{json.dumps(a['params'], sort_keys=True)}: {_outcome_line(a)}"
        for a in actions if a.get("round") == 0
    ]
    proposed = [a for a in actions if a.get("round") != 0]
    if proposed:
        lines.append("The actions you proposed this turn have run. Their recorded outcomes:")
        lines += [f"- {a['method']} {json.dumps(a['params'], sort_keys=True)}: {_outcome_line(a)}" for a in proposed]
    lines.append(
        "Reply to the customer from these outcomes only: say a failed action failed and why, and that a "
        'held action waits for a person. Propose no actions: use "proposals": [].' if final else
        "If the customer's request needs more actions, propose them. Otherwise reply from these outcomes only: "
        'say a failed action failed and why, and that a held action waits for a person; use "proposals": [].'
    )
    return "\n".join(lines)


def _check_reply(text: str, bundle: Bundle, *, final: bool) -> CycleEmission:
    """A round's answer: validated like any emission, and in the final round refused if it proposes anything,
    since the turn's rounds are spent. Raises `ValueError`, which the round re-asks on."""
    emission = parse_emission(
        text, bundle.output_schema, bundle.capabilities, turn=True, choices=bundle.choices,
    )
    if final and emission.proposals:
        raise ValueError(
            "a proposal in the reply is refused: this turn's action rounds are spent; "
            'reply with "proposals": []'
        )
    return emission


async def _round_after(
    transport: ChatTransport,
    storage: StorageBackend,
    bundle: Bundle,
    now: datetime,
    turn_id: str,
    messages: Sequence[Message],
    ran: Sequence[dict[str, Any]],
    actions: Sequence[dict[str, Any]],
    *,
    final: bool,
    checked: Bundle,
    session: SessionRef | None = None,
    owner: SessionOwner | None = None,
) -> tuple[CycleEmission, str | None]:
    """Ask again with the recorded outcomes: the model proposes more or replies; in the `final` round it may
    only reply, an answer that proposes being re-asked up to `output_schema.max_retries` times, then
    `EmissionInvalid`. Its calls are ledgered under the turn like the first round's. In the turn's kept
    session (`session`, the one the last call ended in) only this round's outcomes (`ran`) are sent, the
    session holding the rest; without one, or when a retry falls back to the whole prompt, every round's
    (`actions`) go with it. Returns the emission and
    the session its last call ended in. `bundle` is what the model is shown, `checked` what its answers are
    validated against. A model call it raises is left to the caller, which keeps the actions."""
    schema = bundle.output_schema
    system = Message(
        role=Role.system,
        content=format_instruction(schema, bundle.capabilities, turn=True, choices=bundle.choices),
    )
    every = Message(role=Role.user, content=_outcomes_message(actions, final=final))
    whole = [system, *messages, every]
    conversation = whole if session is None else [
        system, Message(role=Role.user, content=_outcomes_message(ran, final=final)),
    ]
    ledger = _LedgeredTransport(
        transport, storage, bundle, now, turn_id, validate=lambda text: _check_reply(text, checked, final=final), owner=owner,
    )
    errors: list[str] = []
    for _attempt in range(1 + schema.max_retries):
        if session is None:
            completion = await ledger.complete(conversation)
        else:
            completion = await ledger.complete(conversation, session=session)
        try:
            return _check_reply(completion.text, checked, final=final), completion.session
        except ValueError as exc:
            errors = [str(exc)]
            correction = Message(
                role=Role.user,
                content=(
                    "That response failed validation:\n"
                    f"{exc}\n"
                    "Reply again with a single corrected JSON object only."
                ),
            )
            if session is not None and completion.session is not None:
                # The session holds the exchange so far, as `structured.request_emission` does.
                session = SessionRef(id=completion.session)
                conversation = [system, correction]
            else:
                base = whole if session is not None else conversation
                session = None
                conversation = [*base, Message(role=Role.assistant, content=completion.text), correction]
    raise EmissionInvalid(errors, attempts=1 + schema.max_retries)


async def _run_pick(
    registry: Registry,
    executor: Executor,
    storage: StorageBackend,
    actor: Principal,
    measures: Mapping[str, MeasureValue],
    option: ChoiceOption,
    conversation_id: str,
    turn_id: str,
    handler_timeout: float,
    customer: str | None,
) -> tuple[dict[str, Any], bool]:
    """A pick's option's capability, run before any model call: `request_human` through `mark_waiting` (its reason is
    the option's label), any other through the same gate and executor a proposal takes. Recorded as round 0, since
    no model round precedes it. Returns the action and whether the turn ends on it: `request_human` always does
    (`handoff`), a capability with `after: final` when it succeeded. Anything else hands the outcome to the model."""
    if option.capability == REQUEST_HUMAN:
        proposal = ActionProposal(method=REQUEST_HUMAN, params={"reason": option.label}, rationale=option.label)
        action = mark_waiting(storage, executor, conversation_id, proposal, turn_id)
        ends = True
    else:
        proposal = ActionProposal(method=option.capability, params=dict(option.params), rationale=option.label)
        (action,) = await _run_proposals(
            registry, executor, actor, measures, [proposal], turn_id, handler_timeout, customer,
        )
        cap = registry.capability(option.capability)
        ends = cap is not None and cap.after is CapabilityAfter.final and action["outcome"] == LedgerOutcome.success.value
    action["round"] = 0
    return action, ends


def _settled_turn(
    storage: StorageBackend, conversation_id: str, turn_id: str, now: datetime,
    cycle_ran: bool, left_out: int, actions: list[dict[str, Any]],
) -> TurnResult:
    """The turn that ends on a handover or a pick's action, with no model call after it: no reply, no offered
    choices, the agent turn stored with its actions and empty text (`_turn_message` replays what ran)."""
    seq = storage.append_turn(conversation_id, turn_id=turn_id, role="agent", text="", ts=now, actions=actions)
    after = storage.conversation_state(conversation_id)
    return TurnResult(
        conversation_id, turn_id, seq, None, None, cycle_ran, left_out, actions,
        state=after.state if after is not None else "agent",
    )


def _with_usage(turn: Callable[..., Awaitable[TurnResult]]) -> Callable[..., Awaitable[TurnResult]]:
    """Every way a turn ends reports its tokens, read from the ledger after its last call."""
    @functools.wraps(turn)
    async def counted(bundle: Bundle, storage: StorageBackend, *args: Any, **kwargs: Any) -> TurnResult:
        result = await turn(bundle, storage, *args, **kwargs)
        return replace(result, usage=storage.turn_tokens(result.turn_id))

    return counted


@_with_usage
async def take_turn(
    bundle: Bundle,
    storage: StorageBackend,
    registry: Registry,
    executor: Executor,
    *,
    conversation_id: str,
    text: str | None = None,
    choice: str | None = None,
    actor: Principal,
    transport: ChatTransport,
    locks: TurnLocks,
    channel: str | None = None,
    customer: str | None = None,
    refresh: bool = False,
    now: datetime | None = None,
    timezone: str | None = None,
    supervisor: Supervisor | None = None,
    adapters: Sequence[Adapter] = (),
    secrets: SecretBackend | None = None,
    embedder: Embedder | None = None,
    http_client: httpx.AsyncClient | None = None,
    handler_timeout: float = TURN_HANDLER_TIMEOUT,
) -> TurnResult:
    """Answer one customer message in `conversation_id`. A `goal` bundle's conversation not yet open runs one cycle and is
    opened; one with no turn yet runs one too, and `refresh=True` runs one more. A `chat` bundle's turn runs none
    and refuses `refresh`; `ConversationClosed` refuses a turn on a closed conversation, or one idle past `idle_close`
    (which it closes). Up to
    `TURN_MAX_ROUNDS` action rounds run; a held action or the cap ends them with a reply-only round. Raises
    `TurnRunning` when a turn is already running on it, and `ValueError` for a transport that keeps no session under a bundle
    that declares one, and for a `kind: chat` bundle's turn without a valid `channel` it declares and `customer`
    (a `goal` bundle's turn takes neither). `CustomerLimitTripped` refuses a customer over `limits.per_customer`
    before any model call. Model failures come back in `TurnResult`, the opening cycle's too. Each action's handler
    is bounded by `handler_timeout`. A turn takes exactly one of `text` or `choice` (an option id), else `ValueError`;
    a pick names an id an earlier agent turn of this conversation offered, else `ChoiceNotOffered` before anything
    is recorded. The pick is stored with its label as the customer's text. A pick whose option names a capability
    runs it before any model call, unless it expired (then nothing runs): a `request_human` or a `after: final`
    capability that succeeds ends the turn with no reply; any other outcome goes to the model. A model's answer that
    proposes `request_human` ends the turn the same way: its other proposals do not run and no reply is sent."""
    if (text is None) == (choice is None):
        raise ValueError("a turn takes exactly one of `text` or `choice`")
    _validate_session_wiring(bundle, transport)
    chat = bundle.kind is BundleKind.chat
    if chat:
        if channel not in {c.name for c in bundle.channels}:
            raise ValueError(f"a turn names a channel this bundle declares (declared: {[c.name for c in bundle.channels]})")
        if customer is None:
            raise ValueError("a turn on a chat bundle names its customer")
        customer = customer_identity(customer)
        if refresh:
            raise ValueError("a chat bundle's turn runs no cycle, so `refresh` is refused")
    elif channel is not None or customer is not None:
        raise ValueError("a goal bundle has no channels or customers: a turn names neither")
    keeps = bundle.inference.session is SessionMode.keep
    now = now if now is not None else now_utc()
    turn_id = f"turn-{uuid.uuid4().hex}"
    with locks.hold(conversation_id):
        opening = not storage.conversation_exists(conversation_id)
        turns = storage.read_turns(conversation_id)
        if chat and not opening:
            state = storage.conversation_state(conversation_id)
            if state is not None and (state.closed_at is not None or state.deleted_at is not None):
                raise ConversationClosed(conversation_id)
            if storage.find_open_conversation(channel, customer) != conversation_id:
                raise ConversationNotTheirs(conversation_id)
            idle = bundle.conversations.idle_close
            if (  # a conversation a person holds or was asked for is not idle: its customer is waiting on them
                idle is not None and turns and state is not None and state.state == "agent"
                and turns[-1].ts < now - parse_duration(idle)
            ):
                storage.close_conversation(conversation_id, now)  # same lock as the turn: never both answered and closed
                raise ConversationClosed(conversation_id)
        # A pick resolves only once the conversation is known to be this customer's and open: a stranger or a closed
        # conversation gets the same answer whether or not the id was offered. Expired is stored with the pick, so a
        # later turn replays it as expired (`_turn_message`).
        pick, offered_at = _resolve_pick(bundle, turns, conversation_id, choice) if choice is not None else (None, None)
        option = _pick_option(bundle, pick)
        expired = (
            option is not None and option.capability is not None and option.expires_after is not None
            and now - offered_at > parse_duration(option.expires_after)
        )
        if pick is not None:
            text = pick["label"]
        picked = {"choice": {**pick, "expired": True} if expired else pick} if pick is not None else {}  # passed only for a pick
        limit = bundle.limits.per_customer
        if chat and limit is not None and storage.count_customer_turns(
            channel, customer, now - parse_duration(limit.window),
        ) >= limit.max_turns:
            raise CustomerLimitTripped(customer, limit.max_turns, limit.window)
        if opening:
            storage.open_conversation(
                conversation_id, opened_at=now, opened_by=actor.id, channel=channel, customer=customer,
            )
        held = storage.conversation_state(conversation_id) if chat else None
        if held is not None and held.state != "agent":  # a person holds it or was asked for: recorded, never answered
            seq = storage.append_turn(conversation_id, turn_id=turn_id, role="customer", text=text, ts=now, **picked)
            return TurnResult(conversation_id, turn_id, seq, None, None, False, 0, [], state=held.state)
        cycle_ran = False
        if not chat and (opening or refresh or not turns):  # a chat turn never runs a cycle
            try:
                await run_cycle(
                    bundle, storage, registry, executor, actor=actor, transport=transport,
                    now=now, timezone=timezone, supervisor=supervisor, adapters=adapters, secrets=secrets,
                    embedder=embedder, http_client=http_client, cycle_id=turn_cycle_id(turn_id),
                )
                cycle_ran = True
            except CycleRunning:
                pass  # a cycle is running on the store: its fresh information serves this turn
            except _MODEL_FAILURES as exc:  # the opening cycle's model failed: the turn fails, with its cause
                kind, cause = _failure_of(exc)
                storage.append_turn(conversation_id, turn_id=turn_id, role="customer", text=text, ts=now, **picked)
                seq = _error_turn(storage, conversation_id, turn_id, now, kind, cause, [])
                return TurnResult(conversation_id, turn_id, seq, None, kind, False, 0, [], cause)

        shown = with_request_human(_hidden_customer(bundle))  # what the model reads; the gate and executor keep the real schema
        checked = with_request_human(_hidden_customer(bundle, parse=True))  # what its answer is parsed against
        measures = storage.compute_measures(bundle.measures, now=now)
        objective_status = evaluate_objectives(bundle.goal, measures) if bundle.goal is not None else {}
        earlier, left_out = _earlier_messages(turns, bundle.memory.token_budget)
        owner = SessionOwner(conversation_id, bundle.revision) if keeps else None
        kept = storage.conversation_session(conversation_id) if keeps else None
        storage.append_turn(conversation_id, turn_id=turn_id, role="customer", text=text, ts=now, **picked)

        actions: list[dict[str, Any]] = []
        words = _customer_words(text, pick, expired=expired)  # what the model reads for this turn's customer words
        held_pick: dict[str, Any] | None = None  # a pick whose action is held: the answer that follows is reply-only
        if option is not None and option.capability is not None and not expired:  # runs before any model call
            run, ends = await _run_pick(
                registry, executor, storage, actor, measures, option, conversation_id, turn_id,
                handler_timeout, customer,
            )
            actions.append(run)
            if chat and (taken := _taken_over_turn(storage, conversation_id, turn_id, now, actions, cycle_ran, left_out)):
                return taken  # a person took the conversation over while the action ran: no model call follows
            if ends:  # a final capability succeeded, or a person was asked for: no model call follows
                return _settled_turn(storage, conversation_id, turn_id, now, cycle_ran, left_out, actions)
            words += (
                f"\nThe option's action {run['method']} {json.dumps(run['params'], sort_keys=True)}: "
                f"{_outcome_line(run)}"
            )
            if run["outcome"] == LedgerOutcome.pending.value:
                held_pick = run
                words += '\nIts action waits for a person: propose no actions, use "proposals": [].'
        messages = [
            *_build_messages(shown, measures, objective_status, storage),
            *earlier,
            Message(role=Role.user, content=words),
        ]
        emission: CycleEmission | None = None
        handed_over = False  # the model asked for a person: its answer's reply is not sent
        try:
            if keeps:
                first = await request_kept(
                    shown, storage, transport, now, turn_id, kept=kept, messages=messages,
                    resume=lambda since: [
                        *_unseen_turns(turns, since.replied_at),
                        Message(role=Role.user, content=words),
                    ],
                    owner=owner, turn=True, checked=checked,
                )
            else:
                first = await request_emission(
                    _LedgeredTransport(
                        transport, storage, shown, now, turn_id,
                        validate=lambda text: _check_turn_emission(text, checked),
                    ),
                    messages, shown.output_schema,
                    capabilities=shown.capabilities, mode=bundle.inference.structured_output, turn=True,
                    checked=checked.capabilities, choices=shown.choices,
                )
            emission, last = first.emission, first.completions[-1].session
            if held_pick is not None and emission.proposals:  # a held action ends the rounds: its answer is reply-only
                emission, last = await _round_after(
                    transport, storage, shown, now, turn_id, messages, [held_pick], [held_pick], final=True,
                    checked=checked, session=SessionRef(id=last) if keeps and last is not None else None, owner=owner,
                )
            for round_no in range(1, TURN_MAX_ROUNDS + 1):
                if chat and _held_by_person(storage, conversation_id):
                    break  # a person took over since the model began: nothing more runs for it
                human = [p for p in emission.proposals if p.method == REQUEST_HUMAN]
                if human:  # a person is asked for: nothing else in this answer runs, and no reply is sent
                    handover = mark_waiting(storage, executor, conversation_id, human[0], turn_id)
                    actions.append({**handover, "round": round_no})
                    handed_over = True
                    break
                if not emission.proposals:
                    break  # its reply is the turn's: nothing ran after it was written
                ran = await _run_proposals(
                    registry, executor, actor, measures, emission.proposals, turn_id, handler_timeout, customer,
                )
                for action in ran:
                    action["round"] = round_no
                actions += ran
                held = any(a["outcome"] == LedgerOutcome.pending.value for a in ran)
                session = SessionRef(id=last) if keeps and last is not None else None
                emission, last = await _round_after(
                    transport, storage, shown, now, turn_id, messages, ran, actions,
                    final=held or round_no == TURN_MAX_ROUNDS, checked=checked, session=session, owner=owner,
                )
        except _MODEL_FAILURES as exc:
            kind, cause = _failure_of(exc)
            if chat and (taken := _taken_over_turn(storage, conversation_id, turn_id, now, actions, cycle_ran, left_out)):
                return taken  # the failure came after a person took over: theirs to see, not an error of the turn
        else:
            if chat and (taken := _taken_over_turn(storage, conversation_id, turn_id, now, actions, cycle_ran, left_out)):
                return taken  # taken over mid-call: the reply is never sent
            if handed_over:
                return _settled_turn(storage, conversation_id, turn_id, now, cycle_ran, left_out, actions)
            output = _offered(emission.output, bundle)
            reply = _reply_of(output)
            seq = storage.append_turn(
                conversation_id, turn_id=turn_id, role="agent",
                text=reply if reply is not None else json.dumps(output, sort_keys=True),
                ts=now, output=output, actions=actions,
            )
            after = storage.conversation_state(conversation_id) if chat else None
            return TurnResult(
                conversation_id, turn_id, seq, reply, None, cycle_ran, left_out, actions,
                state=after.state if after is not None else "agent", choices=output.get("choices", []),
            )

        seq = _error_turn(storage, conversation_id, turn_id, now, kind, cause, actions)
        return TurnResult(conversation_id, turn_id, seq, None, kind, cycle_ran, left_out, actions, cause)

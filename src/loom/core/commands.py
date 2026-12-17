"""The command entry point: what an app calls to make Loom act now.

`Commands.run_now` is DESIGN.md §5's on-demand overlay ("a consumer invokes 'run
now'"): one `run_cycle` turn through the scheduler's own validate -> approve ->
execute path, with no timer and no loop. It lives below `loom.api` so a host with
no FastAPI (ADR 0012 §1) calls it directly and `POST /cycles` is a thin caller of
it: both transports run this one function. A command carries a caller-chosen key,
kept in the store (`cycle_commands`) for 30 days: a resend within them returns the
first command's result and starts no second cycle, across a restart too; after
them the key is deleted and a resend runs a new cycle. A command that arrives while
a cycle runs on the store, in any process, is refused naming it (`CycleRunning`),
never queued, and spends no key. It holds the store's cycle lock while it claims
its key and runs the cycle. `Commands.add_observations` is the other command and
holds no cycle lock: it is not a cycle (`core.intake`).
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import TYPE_CHECKING, Any

import httpx

from ..adapters.gate import NormalizeGate
from ..audit.ledger import CheckpointStage, LedgerOutcome
from ..contracts.action import Principal
from ..contracts.adapter import Adapter, TriggerMode
from ..contracts.bundle import Bundle
from ..contracts.envelope import SetAsideReason
from ..errors import BundleInvalid, LoomError
from ..inference.embeddings import Embedder, EmbeddingsUnavailable
from ..inference.structured import EmissionInvalid, UnsupportedStructuredOutputMode
from ..inference.transport import ChatTransport
from ..inference.types import InferenceError, TransportError
from ..safety.evaluator import ObjectiveEvaluationError
from ..safety.executor import Executor
from ..safety.measures import MeasureComputationError
from ..safety.notify import NotificationEvaluationError
from ..safety.registry import CapabilityRegistrationError, Registry
from ..secrets import SecretBackend, SecretResolutionError
from ..storage.backend import CycleRunning, ObservationQueryError, StorageBackend, StorageFull
from ..storage.records import CycleCommandRecord
from ..storage.rollup import RollupStateCorruption
from ..tools.claude_cli import ClaudeCliTimeout
from ..tools.codex_cli import CodexCliTimeout
from ..util.time import now_utc
from .children import Supervisor
from .history import ProposalSummary, proposal_summaries
from .intake import ObservationsResult, add_observations
from .loop import CycleResult, new_cycle_id, run_cycle

if TYPE_CHECKING:  # `core.chat` imports this module (`ErrorKind`), so its names load at call time
    from .chat import TurnLocks, TurnResult

__all__ = [
    "KEY_KEPT", "MAX_KEY_LENGTH", "Commands", "CommandsUnavailable", "CycleCommandResult", "CycleOutcome",
    "CycleRunning", "ErrorKind", "LazyCommands", "ModelUsage", "error_kind_of",
]

MAX_KEY_LENGTH = 200
# A command key is deleted this long after its claim, and a resend after that runs a new cycle (ADR 0005 §2).
KEY_KEPT = timedelta(days=30)


class CycleOutcome(str, Enum):
    """How a command's cycle went, named by what the cycle recorded."""

    quiet = "quiet"  # nothing was off target, so the model was not asked
    reasoned = "reasoned"  # off target, and the model's valid reply stands; its proposals are listed
    limits_tripped = "limits_tripped"  # the limits breaker stopped a model call (a limit_trips row says which cap)
    failed = "failed"  # the cycle raised, or the model never gave a valid reply: `error_kind` says why
    unrecorded = "unrecorded"  # finished by a Loom older than store version 12, which kept no summary


class ErrorKind(str, Enum):
    """Why a failed command failed, decided from the exception's type alone: a message can carry
    a purchase's or a sender's details, so none is ever read."""

    timeout = "timeout"  # a model call, or the process or request behind it, ran out of time
    model_failed = "model_failed"  # the model or its transport failed to answer
    malformed_answer = "malformed_answer"  # the model's reply failed validation on every attempt
    store = "store"  # the store refused or lost a read or write
    configuration = "configuration"  # the bundle or the wiring handed to `run_now` is wrong
    interrupted = "interrupted"  # the process running the cycle ended before the cycle did
    cancelled = "cancelled"  # the caller cancelled the command mid-cycle
    taken_over = "taken_over"  # a chat turn ended because a person took the conversation over; no exception names it
    other = "other"  # anything else, an adapter's own failure included


@dataclass(frozen=True)
class ModelUsage:
    """What a cycle's model calls cost, from its `inferred` ledger rows: every attempt counts,
    a retry, an extraction and a failed call too. A token total is `None` when no call reported one."""

    calls: int
    input_tokens: int | None
    output_tokens: int | None
    seconds: float


@dataclass(frozen=True)
class CycleCommandResult:
    """How one run-now command ended, whole: the cycle it ran (`GET /cycles/{id}` and
    `core.history` read it in full), its closed `outcome`, the `proposals` it made and how many
    are `pending` a person, the observation rows it wrote per source, the fields it set aside
    per closed `SetAsideReason`, and its model `usage`. When it failed, `error` is the text,
    `error_kind` the closed kind and `error_type` the exception's class name; `exception` is the
    exception itself, on the call that ran the cycle and nowhere else. Built from the stored
    command row, so the first call and every resend of its key return the same thing (the
    exception aside): a cycle summary read live would not, since a later cycle that re-ingests
    a record takes its `cycle_id` from this one."""

    key: str
    cycle_id: str
    outcome: CycleOutcome
    error: str | None
    error_kind: ErrorKind | None
    error_type: str | None
    proposals: list[ProposalSummary]
    pending: int
    observations: dict[str, int]
    set_aside: dict[SetAsideReason, int]
    usage: ModelUsage
    exception: BaseException | None = field(default=None, compare=False, repr=False)

    def to_wire(self) -> dict[str, Any]:
        """The JSON `POST /cycles` returns: this result as plain values, without the exception."""
        return {
            "key": self.key,
            "cycle_id": self.cycle_id,
            "outcome": self.outcome.value,
            "error": self.error,
            "error_kind": self.error_kind.value if self.error_kind is not None else None,
            "error_type": self.error_type,
            "proposals": [asdict(p) for p in self.proposals],
            "pending": self.pending,
            "observations": dict(self.observations),
            "set_aside": {reason.value: count for reason, count in self.set_aside.items()},
            "usage": asdict(self.usage),
        }


_NO_USAGE = ModelUsage(calls=0, input_tokens=None, output_tokens=None, seconds=0.0)
_TIMEOUTS = (TimeoutError, httpx.TimeoutException, ClaudeCliTimeout, CodexCliTimeout)
_CONFIGURATION = (
    BundleInvalid, EmbeddingsUnavailable, UnsupportedStructuredOutputMode, SecretResolutionError,
    CapabilityRegistrationError, MeasureComputationError, ObjectiveEvaluationError, NotificationEvaluationError,
)
_STORE = (sqlite3.Error, StorageFull, RollupStateCorruption, ObservationQueryError)


def error_kind_of(exc: BaseException) -> ErrorKind:
    """The closed kind of `exc`, by its type and the types it was raised from, never its message.
    A bare `ValueError` is the cycle's own wiring check (`run_cycle` refuses a mismatched host,
    transport or timezone with one); an adapter's own `ValueError` reads the same, as configuration."""
    cause: BaseException | None = exc
    while cause is not None:  # a transport wraps a timeout it cannot raise itself
        if isinstance(cause, _TIMEOUTS):
            return ErrorKind.timeout
        cause = cause.__cause__
    if isinstance(exc, asyncio.CancelledError):
        return ErrorKind.cancelled
    if isinstance(exc, EmissionInvalid):
        return ErrorKind.malformed_answer
    if isinstance(exc, _CONFIGURATION) or type(exc) is ValueError:
        return ErrorKind.configuration
    if isinstance(exc, (TransportError, InferenceError)):
        return ErrorKind.model_failed
    if isinstance(exc, _STORE):
        return ErrorKind.store
    return ErrorKind.other


class Commands:
    """One host's commands over one store, built once with the `run_cycle` wiring (the
    transport and adapters are the host's own, long-lived). It keeps no state between
    calls: what is running, and what each key did, are read from the store."""

    def __init__(
        self,
        bundle: Bundle,
        storage: StorageBackend,
        registry: Registry,
        executor: Executor,
        *,
        transport: ChatTransport | None = None,
        adapters: Sequence[Adapter] = (),
        embedder: Embedder | None = None,
        secrets: SecretBackend | None = None,
        http_client: httpx.AsyncClient | None = None,
        supervisor: Supervisor | None = None,
    ) -> None:
        self._bundle = bundle
        self._storage = storage
        self._registry = registry
        self._executor = executor
        self._wiring = {
            "transport": transport, "adapters": adapters, "embedder": embedder,
            "secrets": secrets, "http_client": http_client, "supervisor": supervisor,
        }
        # A push adapter is never fetched, so it is not among `adapters`: its gate is built here.
        self._gates = {
            a.name: NormalizeGate(a) for a in bundle.adapters if a.trigger.mode is TriggerMode.push
        }

    @property
    def registry(self) -> Registry:
        """The registry this host's cycles dispatch through (the supervised one for a parent)."""
        return self._registry

    @property
    def executor(self) -> Executor:
        """The executor those cycles run actions with, which a release over the API must use too."""
        return self._executor

    async def run_now(
        self, key: str, *, actor: Principal, timezone: str | None = None, now: datetime | None = None
    ) -> CycleCommandResult:
        """Run one cycle under `key`, or return the result of the command that already
        holds it. Raises `CycleRunning` for a new key while any cycle runs on the store.
        Once a key is claimed, whatever the cycle does is the command's result: a failure
        is reported in `error`, and a resend of that key reports it again, so a caller
        wanting another cycle names a new key (or waits out the 30 days the store keeps one).
        `actor`, `timezone` and `now` pass to `run_cycle` on every call, as it takes them
        (ADR 0012 §4: a host's zone moves with the person); `now` is also the clock the key is
        claimed and expired on, and a naive one is refused before anything is deleted or spent."""
        if not key or len(key) > MAX_KEY_LENGTH:
            raise ValueError(f"a command key is 1 to {MAX_KEY_LENGTH} characters, got {len(key)}")
        if now is not None and now.utcoffset() is None:
            raise ValueError("`now` must be timezone-aware: a naive instant cannot age a command key or time a cycle")
        clock = now if now is not None else now_utc()
        horizon = clock - KEY_KEPT
        prior = self._storage.get_cycle_command(key)
        if prior is not None and prior.started_at >= horizon and prior.finished_at is not None:
            return self._result(prior)  # a resend starts nothing, so a running cycle does not refuse it
        cycle_id = new_cycle_id()
        with self._storage.hold_cycle(cycle_id):  # refused here, before a key is spent, if any cycle runs
            self._storage.prune_cycle_commands(horizon)  # an expired key is gone, so this one is free
            # Decided from a read taken under the lock, never from `prior`: another process may
            # have claimed or finished the key since. A finished row is its result; an unfinished
            # one with the lock free is a cycle whose process is gone.
            command = self._storage.get_cycle_command(key)
            if command is not None:
                return self._result(command)
            self._storage.claim_cycle_command(key, cycle_id, started_at=clock)
            started = time.monotonic()
            cycle: CycleResult | None = None
            failure: BaseException | None = None
            try:
                cycle = await run_cycle(  # re-enters the hold above, which is its own cycle's
                    self._bundle, self._storage, self._registry, self._executor,
                    actor=actor, timezone=timezone, now=now, cycle_id=cycle_id, **self._wiring,
                )
            except Exception as exc:
                failure = exc
            except BaseException as exc:  # a cancelled cycle ends its command too, then keeps cancelling
                failure = exc
                raise
            finally:
                if cycle is not None and cycle.emission_errors:
                    # The model never gave a valid reply: DESIGN.md §5 parks that cycle `errored`.
                    attempts = 1 + self._bundle.output_schema.max_retries
                    failure = EmissionInvalid(cycle.emission_errors, attempts=attempts)
                elapsed = timedelta(seconds=time.monotonic() - started)
                self._finish(key, cycle_id, cycle, failure, finished_at=clock + elapsed)
        ended = self._storage.get_cycle_command(key)
        assert ended is not None  # claimed above, one row for good
        return self._result(ended, failure)

    async def take_turn(
        self, conversation_id: str, text: str | None = None, *, actor: Principal, locks: TurnLocks,
        refresh: bool = False, channel: str | None = None, customer: str | None = None, choice: str | None = None,
    ) -> TurnResult:
        """Answer one customer message in `conversation_id` (`core.chat.take_turn`) with this host's own
        model transport, registry and executor: the turn's actions run through the same gate a cycle's do.
        `locks` is the caller's own (one per host), so two turns on one conversation are refused there.
        A `kind: chat` bundle's turn names its `channel` and `customer`."""
        from .chat import take_turn  # deferred: `core.chat` imports `ErrorKind` from this module

        transport = self._wiring["transport"]
        if transport is None:
            raise CommandsUnavailable("no model transport is wired: a conversation turn needs one")
        return await take_turn(
            self._bundle, self._storage, self._registry, self._executor,
            conversation_id=conversation_id, text=text, choice=choice, actor=actor, transport=transport, locks=locks,
            refresh=refresh, channel=channel, customer=customer, supervisor=self._wiring["supervisor"],
            adapters=self._wiring["adapters"], secrets=self._wiring["secrets"],
            embedder=self._wiring["embedder"], http_client=self._wiring["http_client"],
        )

    async def add_observations(self, adapter: str, records: Sequence[Any]) -> ObservationsResult:
        """Store `records`, the source's raw records, for the `trigger: push` adapter
        `adapter`, and name each one's outcome (`core.intake`). Not a cycle: it takes no
        cycle lock, so it lands while a cycle runs, and it evaluates and proposes nothing."""
        return await add_observations(
            self._bundle, self._storage, self._gates, adapter, records,
            transport=self._wiring["transport"], adapters=self._wiring["adapters"],
        )

    def _finish(
        self, key: str, cycle_id: str, cycle: CycleResult | None, failure: BaseException | None, *,
        finished_at: datetime,
    ) -> None:
        """End the claimed `key`, with what the cycle did read back from the store by its id: a cycle
        that raised midway still leaves its observations, its model calls and its parked proposals."""
        entries = self._storage.query_audit(cycle_id=cycle_id)
        proposals = proposal_summaries(entries)
        calls = [e for e in entries if e.checkpoint_stage is CheckpointStage.inferred]
        tally = self._storage.tally_cycle_observations(cycle_id)
        reported_in = [e.gen_ai_usage_input_tokens for e in calls if e.gen_ai_usage_input_tokens is not None]
        reported_out = [e.gen_ai_usage_output_tokens for e in calls if e.gen_ai_usage_output_tokens is not None]
        if failure is not None:
            outcome = CycleOutcome.failed
        elif cycle is not None and cycle.emission is not None:
            outcome = CycleOutcome.reasoned
        elif cycle is not None and cycle.limits.tripped:
            outcome = CycleOutcome.limits_tripped
        else:
            outcome = CycleOutcome.quiet
        summary = {
            "outcome": outcome.value,
            "proposals": [asdict(p) for p in proposals],
            "pending": sum(p.outcome == LedgerOutcome.pending.value for p in proposals),
            "observations": tally.by_source,
            "set_aside": tally.set_aside,
            "usage": asdict(ModelUsage(
                calls=len(calls),
                input_tokens=sum(reported_in) if reported_in else None,
                output_tokens=sum(reported_out) if reported_out else None,
                seconds=sum(e.gen_ai_client_operation_duration or 0.0 for e in calls),
            )),
        }
        self._storage.finish_cycle_command(
            key, finished_at=finished_at,
            error=f"{type(failure).__name__}: {failure}" if failure is not None else None,
            error_kind=error_kind_of(failure).value if failure is not None else None,
            error_type=type(failure).__name__ if failure is not None else None,
            summary=summary,
        )

    def _result(self, command: CycleCommandRecord, exception: BaseException | None = None) -> CycleCommandResult:
        if command.finished_at is None:  # claimed and never finished, with nothing running: its process ended
            return CycleCommandResult(
                key=command.key, cycle_id=command.cycle_id, outcome=CycleOutcome.failed,
                error="interrupted: the process running this cycle ended before the cycle did",
                error_kind=ErrorKind.interrupted, error_type=None, proposals=[], pending=0,
                observations={}, set_aside={}, usage=_NO_USAGE,
            )
        kind = ErrorKind(command.error_kind) if command.error_kind is not None else None
        if command.summary is None:  # finished by a Loom that kept only the error text
            return CycleCommandResult(
                key=command.key, cycle_id=command.cycle_id,
                outcome=CycleOutcome.failed if command.error is not None else CycleOutcome.unrecorded,
                error=command.error, error_kind=ErrorKind.other if command.error is not None else None,
                error_type=None, proposals=[], pending=0, observations={}, set_aside={}, usage=_NO_USAGE,
            )
        summary = command.summary
        return CycleCommandResult(
            key=command.key, cycle_id=command.cycle_id, outcome=CycleOutcome(summary["outcome"]),
            error=command.error, error_kind=kind, error_type=command.error_type,
            proposals=[ProposalSummary(**p) for p in summary["proposals"]], pending=summary["pending"],
            observations=dict(summary["observations"]),
            set_aside={SetAsideReason(reason): count for reason, count in summary["set_aside"].items()},
            usage=ModelUsage(**summary["usage"]), exception=exception,
        )


class CommandsUnavailable(LoomError):
    """A command arrived but the wiring a cycle needs cannot be built (an adapter the
    bundle declares that this process cannot construct, say). `str()` is the reason."""


class LazyCommands:
    """`Commands` whose construction waits for the first command and is kept after it, so
    a host that serves reads before it can build the wiring starts anyway (`python -m
    loom.api` starts as it always did). A build that fails refuses that command with
    `CommandsUnavailable` and is tried again by the next, never cached."""

    def __init__(self, build: Callable[[], Commands]) -> None:
        self._build = build
        self._commands: Commands | None = None

    def _built(self) -> Commands:
        if self._commands is None:
            try:
                self._commands = self._build()
            except Exception as exc:
                raise CommandsUnavailable(f"{type(exc).__name__}: {exc}") from exc
        return self._commands

    @property
    def registry(self) -> Registry:
        return self._built().registry

    @property
    def executor(self) -> Executor:
        return self._built().executor

    async def run_now(
        self, key: str, *, actor: Principal, timezone: str | None = None, now: datetime | None = None
    ) -> CycleCommandResult:
        return await self._built().run_now(key, actor=actor, timezone=timezone, now=now)

    async def add_observations(self, adapter: str, records: Sequence[Any]) -> ObservationsResult:
        return await self._built().add_observations(adapter, records)

    async def take_turn(
        self, conversation_id: str, text: str | None = None, *, actor: Principal, locks: TurnLocks,
        refresh: bool = False, channel: str | None = None, customer: str | None = None, choice: str | None = None,
    ) -> TurnResult:
        return await self._built().take_turn(
            conversation_id, text, actor=actor, locks=locks, refresh=refresh, channel=channel, customer=customer,
            choice=choice,
        )

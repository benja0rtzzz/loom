"""The command entry point: what an app calls to make Loom act now.

`Commands.run_now` is DESIGN.md §5's on-demand overlay ("a consumer invokes 'run
now'"): one `run_cycle` turn through the scheduler's own validate -> approve ->
execute path, with no timer and no loop. It lives below `loom.api` so a host with
no FastAPI (ADR 0012 §1) calls it directly and `POST /cycles` is a thin caller of
it: both transports run this one function. A command carries a caller-chosen key,
kept in the store (`cycle_commands`): a resend returns the first command's result
and starts no second cycle, across a restart too. A command that arrives while a
cycle runs on the store, in any process, is refused naming it (`CycleRunning`),
never queued, and spends no key. It holds the store's cycle lock while it claims
its key and runs the cycle. `Commands.add_observations` is the other command and
holds no cycle lock: it is not a cycle (`core.intake`).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

import httpx

from ..adapters.gate import NormalizeGate
from ..contracts.action import Principal
from ..contracts.adapter import Adapter, TriggerMode
from ..contracts.bundle import Bundle
from ..inference.embeddings import Embedder
from ..inference.transport import ChatTransport
from ..safety.executor import Executor
from ..safety.registry import Registry
from ..errors import LoomError
from ..secrets import SecretBackend
from ..storage.backend import CycleRunning, StorageBackend
from ..storage.records import CycleCommandRecord
from ..util.time import now_utc
from .children import Supervisor
from .intake import ObservationsResult, add_observations
from .loop import new_cycle_id, run_cycle

__all__ = ["MAX_KEY_LENGTH", "Commands", "CommandsUnavailable", "CycleCommandResult", "CycleRunning", "LazyCommands"]

MAX_KEY_LENGTH = 200


@dataclass(frozen=True)
class CycleCommandResult:
    """How one run-now command ended: the cycle it ran, which `GET /cycles/{id}`
    and `core.history` read in full, and `error` when that cycle raised (the text
    its record carries) or its process ended before it did. Built from the
    stored command row alone, so the first call and every resend of its key
    return the same thing; a cycle summary read live would not, since a later
    cycle that re-ingests a record takes its `cycle_id` (and the cycle's count of
    new records) from this one."""

    key: str
    cycle_id: str
    error: str | None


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
        self, key: str, *, actor: Principal, timezone: str | None = None
    ) -> CycleCommandResult:
        """Run one cycle under `key`, or return the result of the command that already
        holds it. Raises `CycleRunning` for a new key while any cycle runs on the store.
        Once a key is claimed, whatever the cycle does is the command's result: a failure
        is reported in `error`, and a resend of that key reports it again, so a caller
        wanting another cycle names a new key. `actor` and `timezone` pass to `run_cycle`
        on every call, as it takes them (ADR 0012 §4: a host's zone moves with the person)."""
        if not key or len(key) > MAX_KEY_LENGTH:
            raise ValueError(f"a command key is 1 to {MAX_KEY_LENGTH} characters, got {len(key)}")
        prior = self._storage.get_cycle_command(key)
        if prior is not None and prior.finished_at is not None:
            return self._result(prior)  # a resend starts nothing, so a running cycle does not refuse it
        cycle_id = new_cycle_id()
        with self._storage.hold_cycle(cycle_id):  # refused here, before a key is spent, if any cycle runs
            # Decided from a read taken under the lock, never from `prior`: another process may
            # have claimed or finished the key since. A finished row is its result; an unfinished
            # one with the lock free is a cycle whose process is gone.
            command = self._storage.get_cycle_command(key)
            if command is not None:
                return self._result(command)
            self._storage.claim_cycle_command(key, cycle_id, started_at=now_utc())
            error: str | None = None
            try:
                await run_cycle(  # re-enters the hold above, which is its own cycle's
                    self._bundle, self._storage, self._registry, self._executor,
                    actor=actor, timezone=timezone, cycle_id=cycle_id, **self._wiring,
                )
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
            except BaseException as exc:  # a cancelled cycle ends its command too, then keeps cancelling
                error = f"{type(exc).__name__}: {exc}"
                raise
            finally:
                self._storage.finish_cycle_command(key, finished_at=now_utc(), error=error)
        ended = self._storage.get_cycle_command(key)
        assert ended is not None  # claimed above, one row for good
        return self._result(ended)

    async def add_observations(self, adapter: str, records: Sequence[Any]) -> ObservationsResult:
        """Store `records`, the source's raw records, for the `trigger: push` adapter
        `adapter`, and name each one's outcome (`core.intake`). Not a cycle: it takes no
        cycle lock, so it lands while a cycle runs, and it evaluates and proposes nothing."""
        return await add_observations(
            self._bundle, self._storage, self._gates, adapter, records,
            transport=self._wiring["transport"], adapters=self._wiring["adapters"],
        )

    def _result(self, command: CycleCommandRecord) -> CycleCommandResult:
        error = command.error
        if command.finished_at is None:  # claimed and never finished, with nothing running: its process ended
            error = "interrupted: the process running this cycle ended before the cycle did"
        return CycleCommandResult(key=command.key, cycle_id=command.cycle_id, error=error)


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
        self, key: str, *, actor: Principal, timezone: str | None = None
    ) -> CycleCommandResult:
        return await self._built().run_now(key, actor=actor, timezone=timezone)

    async def add_observations(self, adapter: str, records: Sequence[Any]) -> ObservationsResult:
        return await self._built().add_observations(adapter, records)

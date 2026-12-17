"""`python -m loom.core <bundle.yaml|.json> [--now <ISO-8601>]` — turn the
heartbeat once.

The on-demand overlay DESIGN.md §5 names ("a consumer invokes 'run now'"), not
a scheduler: one bundle, one `run_cycle` turn, then exit (1 if a cycle already runs
on the store, naming it). `transport: native` (`FilesystemPollAdapter`) and
`transport: singer` (`SingerAdapter`) are the constructable ones; `mcp`, stream and
custom normalize are refused at load, and so is an adapter missing an option its
constructor requires — every adapter a loaded bundle declares is built, except a
`trigger: push` one, never fetched (`Commands.add_observations` takes its records).

`--now` threads straight to `run_cycle`'s existing `now=`: a
deterministic-replay override, byte-identical to wall-clock when absent.
Requires an explicit UTC offset — `run_cycle`'s window math is tz-aware, so a
naive value would silently compare against aware timestamps.
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path

from ..adapters import FilesystemPollAdapter, SingerAdapter
from ..config import load_bundle
from ..contracts.action import Principal, PrincipalKind
from ..contracts.adapter import Adapter, AdapterConfig, Transport, TriggerMode
from ..inference.transport import ChatTransport, build_transport
from ..inference.types import TransportError
from ..safety.executor import Executor
from ..safety.registry import Registry
from ..secrets import FileSecretBackend, SecretBackend, SecretResolutionError
from ..storage import CycleRunning, SqliteStorageBackend, StorageBackend, workspace_dir
from ..tools.children import Parent
from .children import ParentedRegistry, SupervisedRegistry, Supervision, Supervisor
from .commands import Commands
from .loop import CycleResult, run_cycle


def _build_adapter(cfg: AdapterConfig, bundle) -> Adapter:
    if cfg.transport is Transport.native:
        return FilesystemPollAdapter(cfg)
    if cfg.transport is Transport.singer:
        return SingerAdapter(cfg, state_dir=Path(".loom") / "singer-state" / bundle.name)
    # `mcp` is refused at load; a `host` bundle is refused by
    # `load_bundle` before reaching here (ADR 0012) -- this CLI has no host
    # to supply the running adapter, so there's nothing to construct for it.
    raise ValueError(
        f"adapter '{cfg.name}': transport {cfg.transport.value!r} has no "
        "CLI-constructible adapter"
    )


def _build_adapters(bundle) -> list[Adapter]:
    # A push adapter is never fetched: its records are handed in (`Commands.add_observations`).
    return [_build_adapter(cfg, bundle) for cfg in bundle.adapters if cfg.trigger.mode is not TriggerMode.push]


@dataclass(frozen=True)
class Wiring:
    """What a cycle runs with besides its model, as this CLI builds it. The API server
    builds its `Commands` through `build_commands`, so the two construct it one way."""

    registry: Registry
    executor: Executor
    adapters: list[Adapter]
    secrets: SecretBackend
    supervisor: Supervisor | None = None


def build_wiring(
    bundle, storage: StorageBackend, *, supervision: Supervision | None = None, parent: Parent | None = None,
    workspace: Path | None = None, delegation_for=None,
) -> Wiring:
    """A bundle that declares `agents.children` needs `supervision` (where its children's bundles
    sit, and the rest of `Supervision`): its supervisor dry-spawns them here, so a parent whose
    children could not spawn is refused (`ChildBundleInvalid`) before its first cycle. A child has
    the `parent` it reports to, which its handlers are passed (`ParentedRegistry`). `workspace` is the one folder
    every `workspace: true` capability is handed (omitted, each gets its own); `delegation_for` is what a delegating
    capability runs with (`api.app.delegation_for_api`), and without it such a proposal fails as a `handler_error`."""
    supervisor = None
    if bundle.agents.children:
        if supervision is None:
            raise ValueError(
                f"bundle {bundle.name!r} declares agents.children but no `supervision` was given: "
                "its children's bundles resolve beside its own file"
            )
        supervisor = Supervisor(bundle, storage, supervision)
    if supervisor is not None:
        registry: Registry = SupervisedRegistry(bundle, supervisor, parent)
    else:
        registry = Registry(bundle) if parent is None else ParentedRegistry(bundle, parent)
    secrets = FileSecretBackend()  # the one store adapter auth, model and handler keys resolve through (ADR 0008 §2)
    return Wiring(
        registry=registry,
        executor=Executor(
            registry, storage, audit=bundle.audit, secrets=secrets,
            workspace_for=(lambda _method: workspace) if workspace is not None else partial(workspace_dir, bundle),
            delegation_for=delegation_for,
        ),
        adapters=_build_adapters(bundle),
        secrets=secrets,
        supervisor=supervisor,
    )


def _model_transport(bundle, who: str) -> ChatTransport | None:
    """The bundle's model transport, or `None` with a warning when it names none this
    process can build: a cycle then fails only if it must reason."""
    try:
        return build_transport(bundle.inference, secrets=FileSecretBackend())
    except (ValueError, SecretResolutionError) as exc:
        print(f"{who}: no transport available ({exc}); reasoning will fail if needed", file=sys.stderr)
        return None


def build_commands(
    bundle, storage: StorageBackend, *, supervision: Supervision | None = None, parent: Parent | None = None,
    workspace: Path | None = None, delegation_for=None,
) -> Commands:
    """`Commands` over `storage`, wired as this CLI wires a cycle, for the API server.
    The model is not probed here: the server starts without one, as it starts without a
    store, and a cycle that needs a missing model reports it."""
    wiring = build_wiring(
        bundle, storage, supervision=supervision, parent=parent, workspace=workspace, delegation_for=delegation_for,
    )
    return Commands(
        bundle, storage, wiring.registry, wiring.executor,
        transport=_model_transport(bundle, "loom api"), adapters=wiring.adapters, secrets=wiring.secrets,
        supervisor=wiring.supervisor,
    )


def _report(bundle_path: str, result: CycleResult) -> None:
    """Every delivery outcome is printed, failures with their error: delivery
    tolerates failure at the boundary, so this line is its only loud surface."""
    print(f"loom run {bundle_path}: 1 cycle turned")
    print(f"  consumed: {result.consumed} envelope(s)")
    for skip in result.skips:
        which = f"undeclared stream '{skip.adapter}.{skip.stream}'" if skip.stream else (
            f"adapter '{skip.adapter}' naming no stream"
        )
        print(f"  skipped: {skip.count} record(s) of {which} (first record id {skip.first_record_id})")
    for label, status in result.objective_status.items():
        print(f"  objective {label}: {status.value}")
    if not result.objective_status:  # a goal has at least one objective, so none means no goal
        print("  no objectives: this agent has no goal, so the model is never asked")
    if result.served:
        print("  served: nothing is active, so this agent reasons no more")
    for instance in result.reaped:
        print(f"  reaped child {instance}")
    print(f"  reasoned: {result.reasoned}")
    if result.emission is not None:
        print(f"  recommendation: {result.emission.output.get('recommendation')!r}")
        for execution in result.executions:
            print(f"  proposal -> {execution.checkpoint_stage.value} ({execution.outcome})")
    if result.emission_errors:
        print(f"  emission parked errored: {result.emission_errors}")
    for note in result.notifications:
        print(f"  notification[{note.severity.value}] {note.rule}: {note.text}")
    for d in result.deliveries:
        outcome = "ok" if d.ok else f"FAILED: {d.error}"
        print(f"  delivery {d.rule} -> {d.channel} ({d.transport.value}): {outcome}")
    if result.limits.tripped:
        print(f"  limits: tripped — {result.limits.reason}")


async def _run(bundle_path: str, *, now: datetime | None = None) -> int:
    bundle = load_bundle(bundle_path)
    # `load_bundle` has already proved any children spawnable, before the store is touched.
    # The API keeps its callers' tokens in `FileSecretBackend()` (relative to the working directory), so the children's tokens go there too.
    supervision = (
        Supervision(base_dir=Path(bundle_path).resolve().parent, secrets=FileSecretBackend()) if bundle.agents.children else None
    )
    storage = SqliteStorageBackend(bundle)
    wiring = build_wiring(bundle, storage, supervision=supervision)

    transport = _model_transport(bundle, "loom run")
    if transport is not None:
        try:
            await transport.probe()
        except TransportError as exc:
            print(f"loom run: transport probe failed: {exc}", file=sys.stderr)
            return 1

    # ADR 0003 §3: a heartbeat's actor is `system`.
    actor = Principal(id=f"cli-{uuid.uuid4().hex[:8]}", kind=PrincipalKind.system)
    try:
        result = await run_cycle(
            bundle, storage, wiring.registry, wiring.executor,
            actor=actor, transport=transport, adapters=wiring.adapters, now=now,
            secrets=wiring.secrets, supervisor=wiring.supervisor,
        )
    except CycleRunning as exc:  # another cycle holds the store, so this scheduled tick yields
        print(f"loom run {bundle_path}: refused: {exc}", file=sys.stderr)
        return 1
    _report(bundle_path, result)
    return 0


_USAGE = "usage: python -m loom.core <bundle.yaml|.json> [--now <ISO-8601 timestamp with UTC offset>]"


def _parse_now(raw: str) -> datetime:
    """Parse `--now`'s value; raises `ValueError` (caller turns it into the
    exit-2 usage error) on anything `fromisoformat` rejects or on a
    timezone-naive result — see the module docstring for why naive is
    refused rather than silently accepted."""
    value = datetime.fromisoformat(raw)
    if value.tzinfo is None:
        raise ValueError(
            f"--now value {raw!r} is timezone-naive; an explicit UTC offset is "
            "required, e.g. 2026-08-13T20:00:00+00:00"
        )
    return value


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    bundle_path: str | None = None
    now: datetime | None = None
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--now":
            if i + 1 >= len(argv):
                print(f"{_USAGE}\nerror: --now requires a value", file=sys.stderr)
                return 2
            try:
                now = _parse_now(argv[i + 1])
            except ValueError as exc:
                print(f"{_USAGE}\nerror: {exc}", file=sys.stderr)
                return 2
            i += 2
        elif arg.startswith("--"):
            print(f"{_USAGE}\nerror: unrecognized flag {arg!r}", file=sys.stderr)
            return 2
        elif bundle_path is None:
            bundle_path = arg
            i += 1
        else:
            print(_USAGE, file=sys.stderr)
            return 2
    if bundle_path is None:
        print(_USAGE, file=sys.stderr)
        return 2
    return asyncio.run(_run(bundle_path, now=now))


if __name__ == "__main__":
    sys.exit(main())

"""What a delegating capability's handler is handed: the context of one Loom API (ADR 0016).

A capability whose `tools` are declared is delegating: the executor passes its handler `delegation=`,
a :class:`Delegation` built for the method being run (`safety/executor.py`). It carries what a run needs
from the Loom process that serves it: the bundle, the lease store its run is leased from, the API's own
base URL (the one the runtime calls back), the push adapter its observations go to, the folder its run
dirs live in, the token functions (`api/tokens.py`) that mint and revoke the run's bearer token, and the secret
store the bundle's model key resolves through (`inference.secret_ref`). No module state: the executor builds one per call and the handler reads it.
"""

from __future__ import annotations

import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..contracts.adapter import IdentityStrategy, TriggerMode
from ..contracts.bundle import Bundle
from ..secrets import SecretBackend
from .leases import LeaseStore

__all__ = ["Delegation", "delegation_factory", "push_adapter_for", "run_dir_for", "run_root_for"]

#: The natural key a delegated run's observations dedupe on: a run's record carries `key`, a resend is stored once.
OBSERVATION_KEY = ["$.key"]


def run_root_for(store_path: Path, bundle_name: str) -> Path:
    """The folder a bundle's delegated runs keep their dirs in: `runs/<bundle>` beside its store (ADR 0016)."""
    return Path(store_path).parent / "runs" / bundle_name


def run_dir_for(run_root: Path, lease_id: str) -> Path:
    """The folder one run was given, named for its lease: `run_root / lease_id`. The run and `GET /delegated/leases`
    both name it through here, so a client reads the path from the lease and never from Loom's layout."""
    return run_root / lease_id


@dataclass(frozen=True)
class Delegation:
    """One delegating call's context. `method` is the capability being run, `push_adapter` the bundle's push
    adapter named by :func:`push_adapter_for`, `run_root` the folder a run's dir (:func:`run_dir_for`) sits in,
    `mint_token(caller_id)` returns a bearer token naming that caller, and `revoke_token(caller_id)` takes it back,
    `secrets` resolves the bundle's `inference.secret_ref` into the model key a run is handed, and `ingest(adapter,
    records)` hands records to the same ingest `POST /observations` runs, so a run's own record is stored like any
    observation (ADR 0016 rule 5). `stopping` is set while Loom shuts down: a run then ends unrecorded, for the next start to resume."""

    method: str
    bundle: Bundle
    leases: LeaseStore
    loom_url: str
    push_adapter: str
    run_root: Path
    mint_token: Callable[[str], str]
    revoke_token: Callable[[str], object]
    secrets: SecretBackend
    ingest: Callable[[str, list[dict[str, Any]]], Awaitable[Any]]
    stopping: threading.Event = field(default_factory=threading.Event)
    #: The folder of the bundle's own file: a declared child resolves beside it, so its rules are compiled into the policy.
    base_dir: Path | None = None


def delegation_factory(
    bundle: Bundle,
    *,
    leases: LeaseStore,
    loom_url: str,
    run_root: Path,
    mint_token: Callable[[str], str],
    revoke_token: Callable[[str], object],
    secrets: SecretBackend,
    ingest: Callable[[str, list[dict[str, Any]]], Awaitable[Any]],
    stopping: threading.Event | None = None,
    base_dir: Path | None = None,
) -> Callable[[str], Delegation] | None:
    """`Executor(delegation_for=...)` for one served bundle: a :class:`Delegation` per method, or None when the
    bundle has no push adapter a delegated run could ship to (then it has no delegating capability either: the
    registry refuses one)."""
    if all(cap.tools is None for cap in bundle.capabilities):  # nothing delegates: no context to hand
        return None
    push = push_adapter_for(bundle)
    if push is None:
        return None
    flag = stopping if stopping is not None else threading.Event()
    return lambda method: Delegation(
        method=method,
        bundle=bundle,
        leases=leases,
        loom_url=loom_url,
        push_adapter=push,
        run_root=run_root,
        mint_token=mint_token,
        revoke_token=revoke_token,
        secrets=secrets,
        ingest=ingest,
        stopping=flag,
        base_dir=base_dir,
    )


def push_adapter_for(bundle: Bundle) -> str | None:
    """The name of the bundle's first push adapter whose natural key is `$.key` (ADR 0001), or None when it has none.
    A delegated run's observations are handed to it; the key is what makes a resend land once."""
    for adapter in bundle.adapters:
        if adapter.normalize is None:  # an adapter with no normalize block keys nothing
            continue
        identity = adapter.normalize.identity
        if (
            adapter.trigger.mode is TriggerMode.push
            and identity.strategy is IdentityStrategy.natural_key
            and identity.key == OBSERVATION_KEY
        ):
            return adapter.name
    return None

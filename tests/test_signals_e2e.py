"""Signals end-to-end: file -> ``FilesystemPollAdapter`` -> ``NormalizeGate``
-> ``SqliteStorageBackend`` -> ``loom.signals``, composed for the first time.
Every earlier signals-adjacent test fakes at least one of these seams (one
fakes the adapter, another fakes the gate's declarative fields, another is
staged but does not exist at this unit's base); this file fakes none of them.

Loop-drive choice: the adapter -> gate -> storage ->
projection path directly, no ``core.loop.run_cycle``. ``run_cycle`` is being
edited by a sibling, unlanded unit right now, and proving this composition
*is* the point -- a loop cycle on top would add an unrelated moving
part, not more evidence.

Read-only against ``src/loom/**`` throughout: every helper
here only constructs config/data and calls production code, never edits it.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from loom.adapters import FilesystemPollAdapter
from loom.contracts import (
    AdapterConfig,
    Bundle,
    FieldSource,
    IdentitySpec,
    IdentityStrategy,
    NormalizeMode,
    NormalizeSpec,
    OnConflict,
    TriggerMode,
    TriggerSpec,
)
from loom.contracts.envelope import Envelope
from loom.signals import Signal, SignalKind, fold_acks, from_envelope
from loom.storage import SqliteStorageBackend

from .support import make_bundle
from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

# --- shared fixtures ---------------------------------------------------------------

_SIGNAL_FIELDS = {
    "from": FieldSource(path="$.data.from"),
    "to": FieldSource(path="$.data.to"),
    "correlation_id": FieldSource(path="$.data.correlation_id"),
    "body": FieldSource(path="$.data.body"),
}


def _signal_normalize() -> NormalizeSpec:
    """The one declarative spec every test in this file ingests through --
    never ``envelope`` mode. ADR 0001 grants ``envelope`` mode to a source
    whose own process already builds Envelopes (deterministic tap code); a
    signal file is authored by an LLM agent, so the gate must derive the
    keystone itself."""
    return NormalizeSpec(
        mode=NormalizeMode.declarative,
        type_from="$.data.kind",
        timestamp_from="$.data.timestamp",
        identity=IdentitySpec(
            strategy=IdentityStrategy.natural_key,
            key=[
                "$.data.from",
                "$.data.to",
                "$.data.correlation_id",
                "$.data.kind",
                "$.data.timestamp",
            ],
        ),
        fields=_SIGNAL_FIELDS,
    )


def _adapter_config(signals_dir: Path, **overrides) -> AdapterConfig:
    kwargs = dict(
        name="signals-in",
        trigger=TriggerSpec(mode=TriggerMode.poll),
        normalize=_signal_normalize(),
        options={"path": str(signals_dir), "pattern": "*.json", "format": "json"},
        catalog={k.value: {"from": "string", "to": "string"} for k in SignalKind},
    )
    kwargs.update(overrides)
    return AdapterConfig(**kwargs)


def _bundle(adapters: list[AdapterConfig]) -> Bundle:
    return make_bundle("signals-e2e-test", adapters=adapters)


def _write_signal(
    path: Path,
    *,
    kind: SignalKind,
    from_: str,
    to: str,
    correlation_id: str,
    timestamp: str,
    body: dict | None = None,
) -> None:
    """One JSON signal file, as an agent would author it -- no ``id``, no
    ``ingested_at``: those are engine-derived, never in the agent's file."""
    payload = {
        "kind": kind.value,
        "from": from_,
        "to": to,
        "correlation_id": correlation_id,
        "timestamp": timestamp,
        "body": body or {},
    }
    path.write_text(json.dumps(payload), encoding="utf-8")


async def _fetch_and_persist(
    adapter: FilesystemPollAdapter,
    backend: SqliteStorageBackend,
    *,
    on_conflict: OnConflict = OnConflict.update,
) -> list[Envelope]:
    envelopes = [env async for env in adapter.fetch()]
    for env in envelopes:
        backend.write_envelope(env, on_conflict=on_conflict)
    return envelopes


# --- the composed path, one signal ---------------------------------------------------


async def test_json_signal_file_round_trip(tmp_path):
    """The DoD's core claim: an agent writes a JSON signal file into a watched
    directory -> ``FilesystemPollAdapter`` (``options.format=json``) ingests
    it -> ``NormalizeGate`` derives the keystone declaratively (never
    ``envelope`` mode) -> it lands in the ``observations`` table -> it reads
    back through ``loom.signals`` as an equal ``Signal``."""
    signals_dir = tmp_path / "signals"
    signals_dir.mkdir()
    db_dir = tmp_path / "db"

    _write_signal(
        signals_dir / "ask-1.json",
        kind=SignalKind.ask,
        from_="agent-a",
        to="agent-b",
        correlation_id="corr-1",
        timestamp="2026-08-01T12:00:00Z",
        body={"question": "ready to ship?"},
    )

    config = _adapter_config(signals_dir)
    bundle = _bundle([config])
    backend = SqliteStorageBackend(bundle, base_dir=db_dir)
    try:
        adapter = FilesystemPollAdapter(config)
        envelopes = await _fetch_and_persist(adapter, backend)
        assert len(envelopes) == 1
        written = envelopes[0]

        landed = backend.get_envelope(written.source, written.id)
        assert landed is not None
        assert landed.type == SignalKind.ask.value

        signal = from_envelope(landed)
        assert signal == Signal(
            kind=SignalKind.ask,
            from_="agent-a",
            to="agent-b",
            correlation_id="corr-1",
            body={"question": "ready to ship?"},
            timestamp=datetime(2026, 8, 1, 12, 0, 0, tzinfo=timezone.utc),
        )
    finally:
        backend.close()


# --- fold_acks over a real two-party exchange -----------------------------------------


async def test_ask_ack_pair_folds_acked(tmp_path):
    """A realistic two-party exchange as a fixture: agent-a's
    ``signal.ask`` and agent-b's later ``signal.ack`` share one
    ``correlation_id``; a second, unrelated ``signal.ask`` gets no reply. The
    ack addresses the reply the *other* way round (``from=agent-b,
    to=agent-a``) -- ``fold_acks`` keys only on ``correlation_id`` and
    ``type``, never on ``from``/``to``, so the addressing convention does not
    matter to the fold at this layer (confirmed by reading ``fold_acks``
    itself, not asserted from memory)."""
    signals_dir = tmp_path / "signals"
    signals_dir.mkdir()
    db_dir = tmp_path / "db"

    _write_signal(
        signals_dir / "ask.json",
        kind=SignalKind.ask,
        from_="agent-a",
        to="agent-b",
        correlation_id="corr-answered",
        timestamp="2026-08-01T10:00:00Z",
        body={"question": "ready?"},
    )
    _write_signal(
        signals_dir / "ack.json",
        kind=SignalKind.ack,
        from_="agent-b",
        to="agent-a",
        correlation_id="corr-answered",
        timestamp="2026-08-01T10:05:00Z",
    )
    _write_signal(
        signals_dir / "unanswered.json",
        kind=SignalKind.ask,
        from_="agent-a",
        to="agent-b",
        correlation_id="corr-pending",
        timestamp="2026-08-01T10:10:00Z",
        body={"question": "still there?"},
    )

    config = _adapter_config(signals_dir)
    bundle = _bundle([config])
    backend = SqliteStorageBackend(bundle, base_dir=db_dir)
    try:
        adapter = FilesystemPollAdapter(config)
        envelopes = await _fetch_and_persist(adapter, backend)
        assert len(envelopes) == 3  # a poll-based adapter test: assert on what DID land

        landed = [backend.get_envelope(e.source, e.id) for e in envelopes]
        fold = fold_acks(landed)

        acked_correlations = {e.fields["correlation_id"] for e in fold.acked}
        unacked_correlations = {e.fields["correlation_id"] for e in fold.unacked}
        assert acked_correlations == {"corr-answered"}
        assert unacked_correlations == {"corr-pending"}

        # The read-back projection round-trips through Signal too, not just the fold.
        acked_signal = from_envelope(fold.acked[0])
        assert acked_signal.kind is SignalKind.ask
        assert acked_signal.correlation_id == "corr-answered"
    finally:
        backend.close()


# --- ordering rides ingested_at, never the sender's own clock -----------------------


async def test_order_ingested_at_not_declared(
    tmp_path, monkeypatch
):
    """Decided, citing ADR 0001: order on the engine-stamped
    ``ingested_at``, never the sender's own declared ``timestamp`` --
    ``Envelope.ingested_at`` is engine-owned and never adapter-supplied. The
    fixture deliberately reverses the two clocks: the signal that truly
    arrives first (earlier ``ingested_at``) declares the LATER sender
    timestamp, and vice versa -- exactly the shape of the pilot-2 hand-stamped
    coordination log that ran backwards across sessions. The poll is
    driven directly by monkeypatching ``now_utc`` at the gate -- no wall-clock
    sleep."""
    signals_dir = tmp_path / "signals"
    signals_dir.mkdir()
    db_dir = tmp_path / "db"

    config = _adapter_config(signals_dir)
    bundle = _bundle([config])
    backend = SqliteStorageBackend(bundle, base_dir=db_dir)
    try:
        adapter = FilesystemPollAdapter(config)

        # Arrives first in engine time, but claims the LATER sender timestamp.
        _write_signal(
            signals_dir / "first-arrival.json",
            kind=SignalKind.ask,
            from_="agent-a",
            to="agent-b",
            correlation_id="corr-order-1",
            timestamp="2026-08-01T12:00:00Z",
        )
        t1 = datetime(2026, 8, 1, 9, 0, 0, tzinfo=timezone.utc)
        monkeypatch.setattr("loom.adapters.gate.now_utc", lambda: t1)
        first_batch = await _fetch_and_persist(adapter, backend, on_conflict=OnConflict.ignore)
        assert len(first_batch) == 1
        source = first_batch[0].source
        first_id = first_batch[0].id

        # Arrives second in engine time, but claims the EARLIER sender timestamp.
        _write_signal(
            signals_dir / "second-arrival.json",
            kind=SignalKind.ask,
            from_="agent-a",
            to="agent-b",
            correlation_id="corr-order-2",
            timestamp="2026-08-01T08:00:00Z",
        )
        t2 = datetime(2026, 8, 1, 9, 5, 0, tzinfo=timezone.utc)
        monkeypatch.setattr("loom.adapters.gate.now_utc", lambda: t2)
        # `first-arrival.json` is still on disk, so this poll re-globs it too;
        # on_conflict=ignore is what keeps its already-written row's
        # ingested_at at t1 instead of being stomped to t2 -- the same
        # re-poll dedup FilesystemPollAdapter's own docstring names.
        second_batch = await _fetch_and_persist(adapter, backend, on_conflict=OnConflict.ignore)
        assert len(second_batch) == 2
        second_only = next(e for e in second_batch if e.fields["correlation_id"] == "corr-order-2")

        first_landed = backend.get_envelope(source, first_id)
        second_landed = backend.get_envelope(source, second_only.id)
        assert first_landed is not None and second_landed is not None
        assert first_landed.ingested_at == t1  # on_conflict=ignore preserved the original stamp
        assert second_landed.ingested_at == t2

        by_ingested_at = sorted([second_landed, first_landed], key=lambda e: e.ingested_at)
        assert by_ingested_at == [first_landed, second_landed]  # true engine arrival order

        by_sender_timestamp = sorted([second_landed, first_landed], key=lambda e: e.timestamp)
        assert by_sender_timestamp == [second_landed, first_landed]  # reversed: exactly why this is a rule
    finally:
        backend.close()

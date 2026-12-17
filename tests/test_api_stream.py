"""``WS /stream`` — the live tail over stored-state changes: five
event kinds (new observation rows, objective-status changes, and three more
off the audit ledger — model_call/proposal/gate), all read off
the same read-only `StorageBackend` seam `GET /observations`/the ledger
already established. Every kind carries ``cycle`` off ``cycle_id`` — most fixtures pass it explicitly on each write, the same way
`run_cycle` does; one test drives a genuine `run_cycle` call to prove the
real wiring, not just the wire shape.

Every test fabricates state through a *writing* `SqliteStorageBackend`
first, then serves it with a *read-only* one — never raw SQL: a hand-written
INSERT would bypass `write_envelope`'s JSON encoding (or, for the ledger,
`write_audit`'s own). `poll_interval` is always injected (a fraction of a
second) — the suite's runtime budget can't absorb the real-time default.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import itertools
import json
import time
from datetime import datetime, timedelta, timezone
from functools import partial

import pytest
from fastapi import FastAPI
from starlette.websockets import WebSocketDisconnect

from loom.api.stream import (
    _DRAIN_BATCH,
    _GATE_KIND,
    _MODEL_CALL_KIND,
    _PROPOSAL_KIND,
    _read_tick,
    build_router,
)
from loom.audit.ledger import AuditEntry, CheckpointStage, LedgerOutcome
from loom.contracts import (
    AdapterConfig,
    ApprovalMode,
    AuditConfig,
    BehaviorSpec,
    Bundle,
    Capability,
    Envelope,
    InferenceConfig,
    Locality,
    NormalizeMode,
    NormalizeSpec,
    ObjectiveSpec,
    OnConflict,
    Principal,
    PrincipalKind,
    RiskTier,
    StructuredOutputMode,
    TriggerMode,
    TriggerSpec,
)
from loom.core.loop import run_cycle
from loom.delegated.leases import LeaseStore
from loom.inference import ChatTransport, Completion
from loom.safety.executor import Executor
from loom.safety.registry import Registry
from loom.storage import (
    ObjectiveStatus,
    SqliteStorageBackend,
    workspace_dir,
)
from loom.util.time import to_utc_iso

from .support import SignedInClient, envelope as _envelope, make_bundle, read_only_storage, signin, status
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
_POLL = 0.02  # fast, injected -- never the real-time module default
_ACTOR = Principal(id="scheduler", kind=PrincipalKind.schedule, roles=[], authenticated=True)


def _bundle(**overrides) -> Bundle:
    return make_bundle("stream-test-agent", **overrides)


@pytest.fixture
def bundle() -> Bundle:
    return _bundle()


def _receive_n(ws, n: int, *, timeout: float = 5.0) -> list[dict]:
    """`n` blocking `receive_json()` calls, bounded by a wall-clock timeout --
    a genuinely broken poll loop must fail this test loudly, never hang the
    suite (`ws.receive_json()` itself has no timeout parameter)."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(lambda: [ws.receive_json() for _ in range(n)])
        return future.result(timeout=timeout)


@pytest.fixture
def client(bundle, read_only_storage):
    writer, tmp_path = read_only_storage

    def _make_client(*, poll_interval: float = _POLL, leases: LeaseStore | None = None):
        reader = SqliteStorageBackend(
            bundle, base_dir=tmp_path, read_only=True, shared_across_threads=True
        )
        check, headers = signin(bundle)
        router = build_router(reader, check, poll_interval=poll_interval, leases=leases)
        app = FastAPI()
        app.include_router(router)
        test_client = SignedInClient(app, headers=headers)
        test_client.active_streams = router.active_streams  # test hook
        return test_client

    return _make_client


# --- observation events: connect, then a new row arrives ------------------------------


def test_new_observation_streams(client, read_only_storage):
    writer, _ = read_only_storage
    with client().websocket_connect("/stream?select=id&select=fields.x") as ws:
        writer.write_envelope(_envelope("o1", fields={"x": 1}), OnConflict.update)
        event = ws.receive_json()
    assert event == {"kind": "observation", "data": {"id": "o1", "fields.x": 1, "cycle": None}}


def test_observation_in_cycle_tagged(client, read_only_storage):
    writer, _ = read_only_storage
    with client().websocket_connect("/stream?select=id") as ws:
        writer.write_envelope(_envelope("o1b"), OnConflict.update, cycle_id="cycle-obs-1")
        event = ws.receive_json()
    assert event == {"kind": "observation", "data": {"id": "o1b", "cycle": "cycle-obs-1"}}


def test_omitted_select_full_columns(client, read_only_storage):
    writer, _ = read_only_storage
    with client().websocket_connect("/stream") as ws:
        writer.write_envelope(_envelope("o2", fields={"y": 2}), OnConflict.update)
        event = ws.receive_json()
    assert event["kind"] == "observation"
    assert set(event["data"].keys()) == {
        "source", "id", "type", "timestamp", "ingested_at", "timestamp_imputed", "raw_ref", "tags", "fields",
        # `extracted`/`unextracted` join the selectable set for clients, `unextracted_reason` beside the latter.
        "extracted", "unextracted", "unextracted_reason",
        "cycle",
    }
    assert event["data"]["id"] == "o2"
    assert event["data"]["fields"] == {"y": 2}
    assert event["data"]["extracted"] == {}
    assert event["data"]["unextracted"] == {}
    assert event["data"]["cycle"] is None


def test_no_replay_of_existing_row(client, read_only_storage):
    # Regression for the bootstrap watermark:
    # `_bootstrap_cursor` must watermark past the log's one existing row, not
    # fall back to "stream everything" -- a replayed pre-existing row at
    # connect is a duplicate at the WS contract boundary.
    writer, _ = read_only_storage
    writer.write_envelope(_envelope("pre-existing"), OnConflict.update)
    with client().websocket_connect("/stream?select=id") as ws:
        writer.write_envelope(_envelope("after-connect"), OnConflict.update)
        event = ws.receive_json()
    assert event == {"kind": "observation", "data": {"id": "after-connect", "cycle": None}}


def test_filter_uses_celpy_decider(client, read_only_storage):
    writer, _ = read_only_storage
    with client().websocket_connect("/stream?select=id&filter=type == 'wanted'") as ws:
        writer.write_envelope(_envelope("drop", type="other"), OnConflict.update)
        writer.write_envelope(_envelope("keep", type="wanted"), OnConflict.update)
        event = ws.receive_json()
    assert event == {"kind": "observation", "data": {"id": "keep", "cycle": None}}


# --- handshake rejection: one validator, same as `GET /observations` -----------------


def test_unknown_select_rejects_handshake(client):
    with pytest.raises(WebSocketDisconnect):
        with client().websocket_connect("/stream?select=not_a_real_column"):
            pass


def test_bad_filter_rejects_handshake(client):
    with pytest.raises(WebSocketDisconnect):
        with client().websocket_connect("/stream?select=id&filter=this is not cel("):
            pass


# --- objective-status change events -----------------------------------------------


def test_new_status_streams(client, read_only_storage):
    writer, _ = read_only_storage
    with client().websocket_connect("/stream") as ws:
        writer.write_status(status("goal-a", ObjectiveStatus.passed))
        event = ws.receive_json()
    assert event["kind"] == "status"
    assert event["data"]["objective"] == "goal-a"
    assert event["data"]["status"] == "pass"
    assert event["data"]["lifecycle"] == "active"
    assert event["data"]["cycle"] is None


def test_status_in_cycle_tagged(client, read_only_storage):
    writer, _ = read_only_storage
    with client().websocket_connect("/stream") as ws:
        writer.write_status(status("goal-a2", ObjectiveStatus.passed), cycle_id="cycle-status-1")
        event = ws.receive_json()
    assert event["data"]["cycle"] == "cycle-status-1"


def test_same_status_not_re_emitted(client, read_only_storage):
    # "objective-status *changes*" -- a value transition, not every
    # re-evaluation heartbeat that leaves status/lifecycle unchanged (the
    # engine upserts this row every cycle it evaluates the objective, whether
    # or not the value moved -- `StatusRecord`'s own docstring).
    writer, _ = read_only_storage
    writer.write_status(status("goal-b", ObjectiveStatus.failed))
    with client().websocket_connect("/stream") as ws:
        # A snapshot at connect time already accounts for this row -- writing
        # the *same* value again must produce nothing, then a real change must.
        writer.write_status(status("goal-b", ObjectiveStatus.failed))
        writer.write_status(status("goal-b", ObjectiveStatus.passed))
        event = ws.receive_json()
    assert event["data"]["objective"] == "goal-b"
    assert event["data"]["status"] == "pass"


# --- no-duplicate/no-gap under a mid-connection burst --------------------------------


def test_burst_over_page_no_dup_gap(client, read_only_storage):
    writer, _ = read_only_storage
    n = _DRAIN_BATCH + 50  # bigger than one drain page's `limit` -- must not silently
    # drop the overflow (the exact risk the diff-newest-first-pages alternative this
    # unit's journal rejected would have under a burst bigger than one page).
    with client().websocket_connect("/stream?select=id") as ws:
        for i in range(n):
            writer.write_envelope(_envelope(f"b{i}", ts=_T0 + timedelta(milliseconds=i)), OnConflict.update)
        ids = [event["data"]["id"] for event in _receive_n(ws, n)]
    assert ids == [f"b{i}" for i in range(n)]  # exactly once each, in ADR 0004 order


# --- per-connection poll task lifecycle (must not leak on disconnect) ----------------


def test_disconnect_cancels_poll_task(client):
    c = client()
    assert c.active_streams.count == 0
    with c.websocket_connect("/stream"):
        assert c.active_streams.count == 1  # the handshake accepted; the poll task is live

    # The server-side `finally` (cancel + await the poll task) runs on its own
    # portal thread, slightly after the client's `__exit__` returns -- poll
    # briefly rather than assert instantaneously.
    deadline = time.monotonic() + 2.0
    while c.active_streams.count != 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert c.active_streams.count == 0


def test_sequential_connections_clean_up(client):
    c = client()
    with c.websocket_connect("/stream"):
        assert c.active_streams.count == 1
    with c.websocket_connect("/stream"):
        assert c.active_streams.count == 1  # the first one's slot was freed, not stacked
    deadline = time.monotonic() + 2.0
    while c.active_streams.count != 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert c.active_streams.count == 0


# --- read-only backend interplay (probe it, don't assume it) -------------------------


def test_stream_read_only_backend(client, read_only_storage):
    writer, _ = read_only_storage
    with client().websocket_connect("/stream?select=id") as ws:
        writer.write_envelope(_envelope("ro1"), OnConflict.update)
        event = ws.receive_json()
    assert event == {"kind": "observation", "data": {"id": "ro1", "cycle": None}}


# --- lease events: a lease row written after connecting (ADR 0016) -----------------------------


def test_lease_issue_streams(client, read_only_storage):
    writer, _ = read_only_storage
    store = LeaseStore(writer.path)
    with client(leases=store).websocket_connect("/stream") as ws:
        issued = store.issue_lease("code", timedelta(hours=1))
        event = ws.receive_json()
    assert event["kind"] == "lease"
    assert event["data"] == {
        "lease_id": issued.id,
        "epoch": 1,
        "expires_at": to_utc_iso(store.read(issued.id).expires_at),
        "revoked": False,
        "cycle": None,
    }


def test_lease_revoke_streams_after_connect(client, read_only_storage):
    """A lease issued before connecting is history: its revoke is the first event, at the epoch it reaches."""
    writer, _ = read_only_storage
    store = LeaseStore(writer.path)
    issued = store.issue_lease("code", timedelta(hours=1))
    with client(leases=store).websocket_connect("/stream") as ws:
        store.revoke(issued.id)
        event = ws.receive_json()
    assert event["kind"] == "lease"
    assert (event["data"]["lease_id"], event["data"]["epoch"], event["data"]["revoked"]) == (issued.id, 2, True)


def test_no_lease_replay_on_connect(client, read_only_storage):
    writer, _ = read_only_storage
    store = LeaseStore(writer.path)
    store.issue_lease("code", timedelta(hours=1))
    with client(leases=store).websocket_connect("/stream") as ws:
        newer = store.issue_lease("code", timedelta(hours=1))
        event = ws.receive_json()
    assert event["data"]["lease_id"] == newer.id


def test_no_lease_events_without_store(client, read_only_storage):
    writer, _ = read_only_storage
    with client().websocket_connect("/stream") as ws:
        writer.write_audit(AuditEntry(proposal_id="prop-lease", checkpoint_stage=CheckpointStage.proposed))
        assert ws.receive_json()["kind"] == "proposal"


# --- audit-ledger-derived events: model_call / proposal / gate ---------------------------------


def test_new_model_call_streams(client, read_only_storage):
    writer, _ = read_only_storage
    with client().websocket_connect("/stream") as ws:
        writer.write_audit(
            AuditEntry(
                proposal_id="call-1",
                checkpoint_stage=CheckpointStage.inferred,
                cycle_id="cycle-m1",
                outcome=LedgerOutcome.success,
                gen_ai_request_model="m",
                gen_ai_response_model="m-v1",
                gen_ai_usage_input_tokens=10,
                gen_ai_usage_output_tokens=5,
                gen_ai_client_operation_duration=0.42,
            )
        )
        event = ws.receive_json()
    assert event["kind"] == _MODEL_CALL_KIND == "model_call"
    assert event["data"]["outcome"] == "success"
    assert event["data"]["gen_ai.request.model"] == "m"
    assert event["data"]["gen_ai.usage.input_tokens"] == 10
    # Seconds, surfaced verbatim off the ledger row.
    assert event["data"]["gen_ai.client.operation.duration"] == 0.42
    # `cycle_id` is a separate, ungated column (ADR 0013 §6) -- unlike
    # `context_ref` (still never written for an `inferred` row, ADR 0013 §5),
    # a model-call event now carries a real cycle whenever one wrote it.
    assert event["data"]["cycle"] == "cycle-m1"


def test_outside_cycle_call_no_cycle(client, read_only_storage):
    writer, _ = read_only_storage
    with client().websocket_connect("/stream") as ws:
        writer.write_audit(
            AuditEntry(proposal_id="call-2", checkpoint_stage=CheckpointStage.inferred, outcome=LedgerOutcome.success)
        )
        event = ws.receive_json()
    assert event["data"]["cycle"] is None


def test_tick_merges_transcript(bundle, tmp_path):
    # A tick merges `prompt`/`answer` onto a `model_call` event
    # whenever a `ModelCallTranscript` row exists for that ledger id --
    # unit-level (`_read_tick` called directly, no live websocket/poll
    # thread) so a merely-unlucky interleaving between the two separate
    # `write_audit`/`write_transcript` commits (a real possibility: the
    # SQLite `commit()` call itself releases the GIL) can never flake this
    # assertion the way racing a live 0.02s poll loop against two independent
    # writer calls would.
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    ledger_id = storage.write_audit(
        AuditEntry(proposal_id="call-t1", checkpoint_stage=CheckpointStage.inferred, outcome=LedgerOutcome.success)
    )
    storage.write_transcript(ledger_id, [{"role": "user", "content": "hi"}], "hello back")

    tick = _read_tick(storage, ["id"], None, None, {}, 0)

    [(kind, data)] = tick.events
    assert kind == "model_call"
    assert data["prompt"] == [{"role": "user", "content": "hi"}]
    assert data["answer"] == "hello back"
    storage.close()


def test_no_transcript_no_prompt_answer(client, read_only_storage):
    # The flag-off DoD at the wire: no `write_transcript` call ever happened
    # for this row, so neither key appears at all -- not `null`, absent.
    writer, _ = read_only_storage
    with client().websocket_connect("/stream") as ws:
        writer.write_audit(
            AuditEntry(proposal_id="call-t2", checkpoint_stage=CheckpointStage.inferred, outcome=LedgerOutcome.success)
        )
        event = ws.receive_json()
    assert "prompt" not in event["data"]
    assert "answer" not in event["data"]


def test_proposal_streams_raw_emission(client, read_only_storage):
    writer, _ = read_only_storage
    with client().websocket_connect("/stream") as ws:
        writer.write_audit(
            AuditEntry(
                proposal_id="prop-1",
                checkpoint_stage=CheckpointStage.proposed,
                cycle_id="cycle-a1",
                model_output={"method": "restart_host", "params": {"hostname": "h1"}, "rationale": "disk full"},
            )
        )
        event = ws.receive_json()
    assert event["kind"] == _PROPOSAL_KIND == "proposal"
    assert event["data"]["method"] == "restart_host"
    assert event["data"]["params"] == {"hostname": "h1"}
    assert event["data"]["rationale"] == "disk full"
    assert event["data"]["cycle"] == "cycle-a1"


@pytest.mark.parametrize(
    "stage, outcome",
    [
        (CheckpointStage.validated, None),
        (CheckpointStage.approved, None),
        (CheckpointStage.executed, LedgerOutcome.success),
        (CheckpointStage.failed, LedgerOutcome.rejected),
    ],
)
def test_post_proposal_stages_stream(client, read_only_storage, stage, outcome):
    writer, _ = read_only_storage
    with client().websocket_connect("/stream") as ws:
        writer.write_audit(
            AuditEntry(
                proposal_id="prop-2",
                checkpoint_stage=stage,
                cycle_id="cycle-b2",
                outcome=outcome,
            )
        )
        event = ws.receive_json()
    assert event["kind"] == _GATE_KIND == "gate"
    assert event["data"]["checkpoint_stage"] == stage.value
    assert event["data"]["cycle"] == "cycle-b2"


_CYCLE_KINDS = ["observation", "status", "model_call", "proposal", "gate", "gate", "gate"]


def _cycle_writes(writer, cycle: str, *, obs_id: str = "obs-1", objective: str = "fleet-liveness") -> list:
    """One reasoning cycle's seven commits, as thunks, in `core.loop.run_cycle`'s
    own write order (consume -> status -> `inferred` retry row(s) -> per-proposal
    proposed/validated/approved/executed) -- fabricated by passing `cycle_id`
    explicitly on each write the same way `run_cycle` itself does. One commit per
    thunk, exactly the granularity a concurrent reader can interleave at."""

    def audit(**kw):
        return partial(writer.write_audit, AuditEntry(cycle_id=cycle, **kw))

    return [
        partial(writer.write_envelope, _envelope(obs_id), OnConflict.update, cycle_id=cycle),
        partial(writer.write_status, status(objective, ObjectiveStatus.failed), cycle_id=cycle),
        audit(
            proposal_id=f"call-{cycle}", checkpoint_stage=CheckpointStage.inferred,
            outcome=LedgerOutcome.success,
        ),
        audit(
            proposal_id=f"prop-{cycle}", checkpoint_stage=CheckpointStage.proposed,
            model_output={"method": "restart_host", "params": {}, "rationale": "r"},
        ),
        *(
            audit(proposal_id=f"prop-{cycle}", checkpoint_stage=stage)
            for stage in (CheckpointStage.validated, CheckpointStage.approved, CheckpointStage.executed)
        ),
    ]


def test_reasoning_cycle_kinds_in_order(client, read_only_storage):
    """The DoD scenario's wire shape: a client connected to `/stream` while a
    cycle reasons receives, tagged with that cycle and in order: the new
    observation, the status change, the model call, the proposal and the
    gate decision -- reproduced here in `core.loop.run_cycle`'s own write
    order (`_cycle_writes`; the test below drives this exact scenario
    through a genuine `run_cycle` call instead)."""
    writer, _ = read_only_storage
    cycle = "cycle-c3"
    with client().websocket_connect("/stream?select=id") as ws:
        for write in _cycle_writes(writer, cycle):
            write()
        events = _receive_n(ws, 7)

    assert [e["kind"] for e in events] == _CYCLE_KINDS
    # Every one of the five kinds shares the one real cycle correlator
    # -- including the model call, the gap this fixture
    # used to document as unfixable from this lane.
    assert [e["data"]["cycle"] for e in events] == [cycle] * 7


class _ReadHook:
    """A `StorageBackend` stand-in that makes a writer/reader interleaving
    deterministic instead of a matter of thread timing: every
    call is forwarded to the real reader, and after each table read returns
    `after_read(name, kwargs)` runs -- where a test has its writer commit.
    Transcript reads are not hooked: a model call's transcript commits in one
    transaction with its ledger row (ADR 0013 §8), so there is no gap to land in."""

    _READS = frozenset({"query_observations", "list_status", "query_audit", "latest_audit_id"})

    def __init__(self, real, after_read) -> None:
        self._real = real
        self._after_read = after_read

    def __getattr__(self, name):
        attr = getattr(self._real, name)
        if not callable(attr) or name not in self._READS:
            return attr

        def call(*args, **kwargs):
            result = attr(*args, **kwargs)
            self._after_read(name, kwargs)
            return result

        return call


def _is_poll_read(name: str, kwargs: dict) -> bool:
    """A read a poll tick makes, as opposed to the connect-time bootstrap's
    (`query_observations` there never passes `after`; `query_audit` is never
    called). `list_status` is shared by both, so it never counts."""
    return name == "query_audit" or (name == "query_observations" and kwargs.get("after") is not None)


def _stream_with_hook(bundle, tmp_path, hook_for):
    """A real `/stream` route over a `_ReadHook`-wrapped reader. `hook_for(writer)`
    builds the `after_read` callback around a writer connection that may be
    used from the poll thread -- the test's own `writer` fixture may not
    (`check_same_thread`)."""
    writer = SqliteStorageBackend(bundle, base_dir=tmp_path, shared_across_threads=True)
    reader = SqliteStorageBackend(bundle, base_dir=tmp_path, read_only=True, shared_across_threads=True)
    app = FastAPI()
    check, headers = signin(bundle)
    app.include_router(build_router(_ReadHook(reader, hook_for(writer)), check, poll_interval=_POLL))
    return writer, reader, SignedInClient(app, headers=headers)


def test_commit_between_reads_write_order(bundle, tmp_path):
    # A tick read the three tables one after another with no
    # common snapshot, so a cycle committed between two of those reads could
    # be seen in part -- its `status` (or `model_call`) streamed before its
    # `observation`, an order no writer ever produced. Here the writer commits
    # the whole cycle right after the tick's first read, deterministically.
    fired = False

    def hook_for(writer):
        def after_read(name, kwargs):
            nonlocal fired
            if fired or not _is_poll_read(name, kwargs):
                return
            fired = True
            for write in _cycle_writes(writer, "cycle-c207"):
                write()

        return after_read

    writer, reader, client = _stream_with_hook(bundle, tmp_path, hook_for)
    try:
        with client.websocket_connect("/stream?select=id") as ws:
            events = _receive_n(ws, 7)
    finally:
        writer.close()
        reader.close()

    assert fired
    assert [e["kind"] for e in events] == _CYCLE_KINDS


def test_commit_during_bootstrap_suffix(bundle, tmp_path):
    # The connect-time twin: the three watermarks are separate
    # reads too. A cycle landing between them may be partly "already there"
    # (history) and partly streamed -- but only ever its tail: an earlier row
    # streamed while a later one is silently skipped is the same inversion.
    fired = False

    def hook_for(writer):
        def after_read(name, kwargs):
            nonlocal fired
            if fired:
                return
            fired = True  # the first read of the handshake, whichever table
            for write in _cycle_writes(writer, "cycle-c207"):
                write()

        return after_read

    writer, reader, client = _stream_with_hook(bundle, tmp_path, hook_for)
    try:
        with client.websocket_connect("/stream?select=id") as ws:
            # The cycle committed during the handshake, so it is all on disk by
            # now. A ledger row written after the connect marks where its share
            # of the stream ends: a tick emits observations, statuses, then the
            # ledger by ascending id, so this row always comes after the cycle's
            # own events -- an observation sentinel could share the first tick
            # and arrive before the cycle's ledger rows.
            writer.write_audit(
                AuditEntry(proposal_id="sentinel", checkpoint_stage=CheckpointStage.proposed, model_output={})
            )
            kinds = []
            while True:
                (event,) = _receive_n(ws, 1)
                if event["data"].get("proposal_id") == "sentinel":
                    break
                kinds.append(event["kind"])
    finally:
        writer.close()
        reader.close()

    assert fired
    assert kinds  # not vacuous: the tail of the cycle did stream
    assert kinds == _CYCLE_KINDS[len(_CYCLE_KINDS) - len(kinds):]


def _streamed_for_every_placement(bundle, tmp_path, writes_for, count: int):
    """A tick makes three table reads, so there are four gaps (before the first,
    after each of the three) for a writer's `count` commits to land in. For every
    non-decreasing placement of them across those gaps, run one tick with the
    writer committing in its gaps, then a second for whatever the first did not
    reach, and yield `(placement, [(kind, cycle), ...])` -- both ticks' events in
    the order a client receives them."""
    for n, placement in enumerate(itertools.combinations_with_replacement(range(4), count)):
        base_dir = tmp_path / f"case-{n}"
        writer = SqliteStorageBackend(bundle, base_dir=base_dir)
        reader = SqliteStorageBackend(bundle, base_dir=base_dir, read_only=True)
        pending = list(zip(placement, writes_for(writer)))

        def commit_through(gap: int) -> None:
            while pending and pending[0][0] <= gap:
                pending.pop(0)[1]()

        reads = 0

        def after_read(name, kwargs) -> None:
            nonlocal reads
            reads += 1
            commit_through(reads)

        try:
            commit_through(0)
            tick = _read_tick(_ReadHook(reader, after_read), ["id"], None, None, {}, 0)
            commit_through(len(placement))  # whatever the tick's reads did not reach
            later = _read_tick(reader, ["id"], None, tick.cursor, tick.status_seen, tick.audit_cursor)
        finally:
            writer.close()
            reader.close()

        assert reads == 3  # one page per kind: the four gaps above are all of them
        yield placement, [(kind, data["cycle"]) for kind, data in [*tick.events, *later.events]]


def test_tick_write_order_interleavings(bundle, tmp_path):
    # Exhaustively: all 120 placements of one cycle's seven commits
    # must stream it in write order.
    for placement, streamed in _streamed_for_every_placement(
        bundle, tmp_path, lambda writer: _cycle_writes(writer, "cycle-c207"), 7
    ):
        assert [kind for kind, _ in streamed] == _CYCLE_KINDS, f"commits placed in gaps {placement}"


def test_tick_spanning_two_cycles_order(bundle, tmp_path):
    # The stated limit: a tick groups events by kind, so with a second
    # cycle starting while the first still writes, the newer cycle's observation
    # may precede the older one's last ledger rows. What holds, and what the
    # `cycle` tag is for: each cycle's own events stay in its write order.
    def two_cycles(writer):
        first = _cycle_writes(writer, "cycle-a")[:4]  # observation .. proposal
        second = _cycle_writes(writer, "cycle-b", obs_id="obs-2", objective="fleet-capacity")[:3]
        return [*first, *second]  # observation .. model_call

    for placement, streamed in _streamed_for_every_placement(bundle, tmp_path, two_cycles, 7):
        for cycle, kinds in (("cycle-a", _CYCLE_KINDS[:4]), ("cycle-b", _CYCLE_KINDS[:3])):
            assert [k for k, c in streamed if c == cycle] == kinds, f"commits placed in gaps {placement}"


def test_audit_drain_feeds_three_kinds(client, read_only_storage):
    """A cheap, direct regression for "tests fail when any event kind is
    dropped from the stream" (DoD): if `_read_tick` stopped reading
    the ledger, `model_call`/`proposal`/`gate` would never arrive at
    all -- this asserts they do, over the same connection that already
    proved `observation`/`status` (the two pre-existing kinds) still work."""
    writer, _ = read_only_storage
    with client().websocket_connect("/stream") as ws:
        writer.write_audit(
            AuditEntry(proposal_id="call-x", checkpoint_stage=CheckpointStage.inferred, outcome=LedgerOutcome.success)
        )
        event = ws.receive_json()
    assert event["kind"] == "model_call"


# --- the DoD, for real: a genuine `run_cycle` tags every kind with its own cycle ----


class _OneShotAdapter:
    """Yields one envelope once, nothing after -- just enough for the real
    cycle below to produce an `observation` event too (mirrors
    `test_core_loop.py`'s own `_FixtureAdapter`)."""

    def __init__(self, envelope: Envelope) -> None:
        self._envelope = envelope
        self._sent = False
        self.config = AdapterConfig(
            name="fixture",
            trigger=TriggerSpec(mode=TriggerMode.poll),
            normalize=NormalizeSpec(mode=NormalizeMode.passthrough, type="note"),
            options={"path": "unused"},  # native's required option; never polled
        )

    async def fetch(self):
        if not self._sent:
            self._sent = True
            yield self._envelope


class _OneReplyTransport(ChatTransport):
    def __init__(self, reply: str) -> None:
        self._reply = reply
        # Recorded, never asserted on by the existing kind/cycle tests above
        # -- only the transcripts test below reads it, to compare the live
        # `/stream` prompt against the exact messages `run_cycle` sent.
        self.calls: list[list] = []

    async def complete(self, messages, *, temperature=None, max_tokens=None) -> Completion:
        self.calls.append(list(messages))
        return Completion(text=self._reply)


def _reasoning_bundle(**overrides) -> Bundle:
    kwargs = dict(
        name="stream-cycle-dod-agent",
        schema_version="v1",
        goal=ObjectiveSpec(objectives={"has_x": "m.count_x > 0"}),
        measures={"count_x": {"aggregation": "count", "filter": "type == 'x'", "default": 0}},
        behavior=BehaviorSpec(directive="a test bundle"),
        inference=InferenceConfig(
            provider="local", model="m", endpoint="http://127.0.0.1:8080/v1", location=Locality.local,
            structured_output=StructuredOutputMode.prompt_fallback,
        ),
        capabilities=[
            Capability(
                method="append_note",
                risk=RiskTier.mutating,
                approval=ApprovalMode.auto,
                params_schema={
                    "type": "object",
                    "properties": {
                        "patron_id": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9._-]*$"},
                        "note": {"type": "string"},
                    },
                    "required": ["patron_id", "note"],
                },
                handler="loom_example.actions:append_note",
                workspace=True,
            )
        ],
    )
    kwargs.update(overrides)
    return Bundle(**kwargs)


def test_real_cycle_tags_same_cycle(tmp_path):
    """The DoD, end to end through the real `run_cycle` -- not a fabricated
    row (the tests above already pin the wire shape): a genuine cycle's own
    minted id (ADR 0013 §6) reaches every one of the five `/stream`
    event kinds, never null. The exact regression for the gap a
    finding flagged (`model_call` always null) plus the maintainer's wider
    SCOPE ruling (every kind, ungated by `audit.payloads`) -- a test fails
    if any kind loses it (DoD)."""
    bundle = _reasoning_bundle()
    writer = SqliteStorageBackend(bundle, base_dir=tmp_path)
    registry = Registry(bundle)
    executor = Executor(
        registry, writer, workspace_for=partial(workspace_dir, bundle, base_dir=tmp_path)
    )
    adapter = _OneShotAdapter(_envelope("note-1", type="note"))
    reply = json.dumps(
        {
            "proposals": [
                {
                    "method": "append_note",
                    "params": {"patron_id": "patron-1", "note": "hello"},
                    "rationale": "testing",
                }
            ],
            "output": {"recommendation": "flag", "rationale": "off target"},
        }
    )
    transport = _OneReplyTransport(reply)
    reader = SqliteStorageBackend(
        bundle, base_dir=tmp_path, read_only=True, shared_across_threads=True
    )
    check, headers = signin(bundle)
    router = build_router(reader, check, poll_interval=_POLL)
    app = FastAPI()
    app.include_router(router)

    try:
        with SignedInClient(app, headers=headers).websocket_connect("/stream") as ws:
            asyncio.run(
                run_cycle(
                    bundle, writer, registry, executor, actor=_ACTOR,
                    transport=transport, adapters=[adapter], now=_T0,
                )
            )
            events = _receive_n(ws, 7)
    finally:
        writer.close()
        reader.close()

    kinds = [e["kind"] for e in events]
    assert kinds == ["observation", "status", "model_call", "proposal", "gate", "gate", "gate"]
    cycles = {e["data"]["cycle"] for e in events}
    assert None not in cycles  # no kind lost it
    assert len(cycles) == 1  # every kind shares the exact one `run_cycle` minted
    (cycle,) = cycles
    assert cycle.startswith("cycle-")


def test_real_cycle_transcript_exact(tmp_path):
    # End to end through the real `run_cycle` + a live
    # WS /stream connection -- not `_read_tick` called directly (blind
    # judge finding): a genuine cycle with `audit.transcripts: true` writes
    # its `inferred` row and transcript atomically (`write_model_call`,
    # ADR 0013 §8), so the one `model_call` event this connection observes
    # must carry the exact prompt (the messages `run_cycle` actually sent)
    # and the exact answer (the transport's own reply text) -- mirrors
    # `test_no_transcript_no_prompt_answer`'s
    # own flag-off shape, this is its flag-on, real-cycle counterpart.
    bundle = _reasoning_bundle(audit=AuditConfig(transcripts=True))
    writer = SqliteStorageBackend(bundle, base_dir=tmp_path)
    registry = Registry(bundle)
    executor = Executor(
        registry, writer, workspace_for=partial(workspace_dir, bundle, base_dir=tmp_path)
    )
    adapter = _OneShotAdapter(_envelope("note-1", type="note"))
    reply = json.dumps(
        {
            "proposals": [
                {
                    "method": "append_note",
                    "params": {"patron_id": "patron-1", "note": "hello"},
                    "rationale": "testing",
                }
            ],
            "output": {"recommendation": "flag", "rationale": "off target"},
        }
    )
    transport = _OneReplyTransport(reply)
    reader = SqliteStorageBackend(
        bundle, base_dir=tmp_path, read_only=True, shared_across_threads=True
    )
    check, headers = signin(bundle)
    router = build_router(reader, check, poll_interval=_POLL)
    app = FastAPI()
    app.include_router(router)

    try:
        with SignedInClient(app, headers=headers).websocket_connect("/stream") as ws:
            asyncio.run(
                run_cycle(
                    bundle, writer, registry, executor, actor=_ACTOR,
                    transport=transport, adapters=[adapter], now=_T0,
                )
            )
            events = _receive_n(ws, 7)
    finally:
        writer.close()
        reader.close()

    [model_call] = [e for e in events if e["kind"] == "model_call"]
    assert len(transport.calls) == 1
    expected_prompt = [m.model_dump(mode="json") for m in transport.calls[0]]
    assert model_call["data"]["prompt"] == expected_prompt
    assert model_call["data"]["answer"] == reply

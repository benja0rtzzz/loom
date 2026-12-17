"""The delegated wire (ADR 0016): a `parent` or `human` verdict parks a proposal of the lease's
capability, released through the existing `/proposals` path; the lease store issues, reads and revokes
rows; each refusal is its status code.

`test_escalation_parks_a_release` is the goal's proof line: the escalation shows in `GET /proposals`, and
approving it there flips the escalation's status to `approved`.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta

import pytest

from loom.api.tokens import issue, namespace_for
from loom.contracts import ApprovalMode, Capability, RiskTier
from loom.contracts.action import PrincipalKind
from loom.contracts.bundle import Bundle
from loom.delegated.escalation import _stricter, proposal_id_for, run_caller_id
from loom.delegated.leases import LeaseStore, UnknownLease
from loom.storage import SqliteStorageBackend
from loom.util.time import now_utc

from .support import SignedInClient, make_bundle, signed_app, storage  # noqa: F401  (storage is a fixture)

METHOD = "delegated"
ESCALATION = "/delegated/escalations"
STREAM = "ws://127.0.0.1/stream"  # the client's own host: the app refuses another Host

# Every handler call the release tests make, in order: `spy_handler` is the capability's handler, so a
# release that runs it leaves a row here. Cleared before each test.
CALLS: list[dict] = []


def spy_handler(**kwargs):
    CALLS.append(kwargs)
    return {"ran": True}


@pytest.fixture(autouse=True)
def _no_calls():
    CALLS.clear()
    yield


def _delegated(**fields) -> Capability:
    """The bundle's delegating capability, shaped as a real one (`loom.delegated.run:code`): its params are
    the task, and it declares `tools`, so a lease may bind it. An escalation's params are the verdict's own
    shape and are never checked against this schema (ADR 0016 rule 4; `escalation.park_escalation`)."""
    return Capability(**{
        "method": METHOD,
        "risk": RiskTier.mutating,
        "approval": ApprovalMode.human,
        "params_schema": {
            "type": "object",
            "properties": {"task": {"type": "string"}},
            "required": ["task"],
            "additionalProperties": False,
        },
        "tools": {},
        "handler": "tests.test_delegated_release:spy_handler",
        **fields,
    })


# A delegating capability needs a push adapter to carry its runtime's observations (registry, ADR 0016 rule 5).
_PUSH = {
    "name": "observations",
    "trigger": {"mode": "push"},
    "normalize": {"mode": "passthrough", "type_from": "$.kind", "identity": {"strategy": "natural_key", "key": ["$.key"]}},
}


def _bundle(cap: Capability | None = None) -> Bundle:
    return make_bundle("delegated-release-test", capabilities=[cap or _delegated()], adapters=[_PUSH])


@pytest.fixture
def bundle() -> Bundle:
    return _bundle()


def _lease(storage, capability: str = METHOD, *, ttl: timedelta = timedelta(hours=1), now=None) -> str:
    return LeaseStore(storage.path).issue_lease(capability, ttl, now=now).id


def _body(lease_id: str, **overrides) -> dict:
    body = {
        "lease_id": lease_id,
        "tool": "bash",
        "input": {"command": "git push origin main"},
        "agent": {"name": "coder", "depth": 1},
        "verdict": "human",
        "reason": "the push needs a person",
        "key": "esc-1",
    }
    body.update(overrides)
    return body


def _client(bundle: Bundle, storage) -> SignedInClient:
    return SignedInClient(signed_app(bundle, storage), base_url="http://127.0.0.1")


def _as(client: SignedInClient, bundle: Bundle, caller: str, kind: PrincipalKind = PrincipalKind.service) -> dict:
    """Headers sending a token issued to `caller` as `kind`, in the app's own secret store."""
    token = issue(client.app.state.test_secrets, namespace_for(bundle.name), caller, kind=kind)
    return {"Authorization": f"Bearer {token}"}


def _status_lease(view: dict) -> tuple[str, str]:
    """A released escalation also names who released it and when; these tests read only its status."""
    return view["status"], view["lease"]


@pytest.fixture
def client(bundle, storage):
    with _client(bundle, storage) as c:
        yield c


# --- the goal's proof line ---------------------------------------------------------------------


def test_escalation_parks_a_release(client, storage, bundle):
    lease = _lease(storage)

    resp = client.post(ESCALATION, json=_body(lease))
    assert resp.status_code == 202
    proposal_id = resp.json()["proposal_id"]
    assert proposal_id == proposal_id_for(lease, "esc-1")

    pending = client.get("/proposals").json()
    assert [p["proposal_id"] for p in pending] == [proposal_id]
    assert pending[0]["method"] == METHOD
    assert pending[0]["params"] == {
        "tool": "bash",
        "input": {"command": "git push origin main"},
        "agent": {"name": "coder", "depth": 1},
        "reason": "the push needs a person",
    }
    assert pending[0]["lease_id"] == lease
    assert client.get(f"{ESCALATION}/{proposal_id}").json() == {"status": "pending", "lease": "live"}

    released = client.post(f"/proposals/{proposal_id}/approve", headers=_as(client, bundle, "maintainer", PrincipalKind.human))
    assert released.status_code == 200
    assert released.json()["checkpoint_stage"] == "executed"
    released_view = client.get(f"{ESCALATION}/{proposal_id}").json()
    assert released_view["status"] == "approved"
    assert released_view["released_by"]["id"] == "maintainer"
    assert released_view["released_at"]
    assert client.get("/proposals").json() == []


def test_rejected_escalation_reads_rejected(client, storage, bundle):
    proposal_id = client.post(ESCALATION, json=_body(_lease(storage))).json()["proposal_id"]

    rejected = client.post(f"/proposals/{proposal_id}/reject", headers=_as(client, bundle, "maintainer", PrincipalKind.human))
    assert rejected.status_code == 200

    assert _status_lease(client.get(f"{ESCALATION}/{proposal_id}").json()) == ("rejected", "live")


def test_approve_escalation_skips_handler(client, storage, bundle):
    """Regression: approving a parked escalation ran the capability's handler with the verdict's fields (for
    `code`, a whole new coding run). A release only records: the waiting runtime runs the tool itself (ADR 0016)."""
    proposal_id = client.post(ESCALATION, json=_body(_lease(storage))).json()["proposal_id"]

    released = client.post(f"/proposals/{proposal_id}/approve", headers=_as(client, bundle, "maintainer", PrincipalKind.human))

    assert released.status_code == 200
    assert CALLS == []
    assert _status_lease(client.get(f"{ESCALATION}/{proposal_id}").json()) == ("approved", "live")
    executed = [r for r in storage.query_audit(proposal_id=proposal_id) if r.checkpoint_stage.value == "executed"]
    assert executed[-1].validation_result["released_by"]["id"] == "maintainer"


def test_resend_with_the_same_key_parks_once(client, storage):
    lease = _lease(storage)
    first = client.post(ESCALATION, json=_body(lease)).json()["proposal_id"]

    second = client.post(ESCALATION, json=_body(lease, reason="a different reason")).json()["proposal_id"]

    assert second == first
    assert len(client.get("/proposals").json()) == 1
    proposed = [r for r in storage.query_audit(proposal_id=first) if r.checkpoint_stage.value == "proposed"]
    assert len(proposed) == 1


@pytest.mark.parametrize(
    "other",
    [
        {"tool": "write_file"},
        {"input": {"command": "git status"}},
        {"agent": {"name": "reviewer", "depth": 1}},
    ],
    ids=["tool", "input", "agent"],
)
def test_key_reused_for_another_call_is_409(client, storage, other):
    """Regression: a resend under one key returned the first call's proposal for a different call, so the run
    took a release that was never asked for. A resend must match the tool, input and agent it parked, else nothing parks."""
    lease = _lease(storage)
    first = client.post(ESCALATION, json=_body(lease)).json()["proposal_id"]

    refused = client.post(ESCALATION, json=_body(lease, **other))

    assert refused.status_code == 409
    assert [p["proposal_id"] for p in client.get("/proposals").json()] == [first]


# --- the verdict never loosens the capability's own floor --------------------------------------


def test_verdict_parks_an_auto_capability(storage):
    bundle = _bundle(_delegated(approval=ApprovalMode.auto, risk=RiskTier.read_only))
    with _client(bundle, storage) as client:
        lease = _lease(storage)
        proposal_id = client.post(ESCALATION, json=_body(lease, verdict="parent")).json()["proposal_id"]

        assert client.get(f"{ESCALATION}/{proposal_id}").json() == {"status": "pending", "lease": "live"}
        assert [p["proposal_id"] for p in client.get("/proposals").json()] == [proposal_id]


def test_deny_capability_reads_rejected(storage):
    bundle = _bundle(_delegated(approval=ApprovalMode.deny))
    with _client(bundle, storage) as client:
        proposal_id = client.post(ESCALATION, json=_body(_lease(storage))).json()["proposal_id"]

        assert _status_lease(client.get(f"{ESCALATION}/{proposal_id}").json()) == ("rejected", "live")
        assert client.get("/proposals").json() == []


@pytest.mark.parametrize(
    ("approval", "verdict", "expected"),
    [
        (ApprovalMode.auto, "parent", ApprovalMode.parent),
        (ApprovalMode.auto, "human", ApprovalMode.human),
        (ApprovalMode.parent, "human", ApprovalMode.human),
        (ApprovalMode.human, "parent", ApprovalMode.human),
        (ApprovalMode.human, "human", ApprovalMode.human),
        (ApprovalMode.parent, "parent", ApprovalMode.parent),
        (ApprovalMode.human, "deny", ApprovalMode.deny),
    ],
)
def test_parked_mode_is_the_stricter_rank(approval, verdict, expected):
    assert _stricter(approval, ApprovalMode(verdict)) is expected


# --- the lease store ----------------------------------------------------------------------------


def test_issue_lease_starts_at_epoch_one(storage):
    issued = LeaseStore(storage.path).issue_lease(METHOD, timedelta(hours=2))

    assert issued.epoch == 1
    assert issued.expires_at - now_utc() > timedelta(hours=1, minutes=59)


def test_revoke_bumps_epoch_and_marks(storage):
    store = LeaseStore(storage.path)
    issued = store.issue_lease(METHOD, timedelta(hours=1))

    store.revoke(issued.id)

    lease = store.read(issued.id)
    assert lease is not None
    assert (lease.epoch, lease.revoked, lease.capability) == (2, True, METHOD)


def test_unknown_revoke_writes_nothing(storage):
    store = LeaseStore(storage.path)
    kept = store.issue_lease(METHOD, timedelta(hours=1))

    with pytest.raises(UnknownLease):
        store.revoke("no-such-lease")

    lease = store.read(kept.id)
    assert (lease.epoch, lease.revoked) == (1, False)


def test_a_lease_needs_a_positive_ttl(storage):
    with pytest.raises(ValueError):
        LeaseStore(storage.path).issue_lease(METHOD, timedelta(0))


def test_lease_row_is_one_table_in_the_store(storage):
    LeaseStore(storage.path).issue_lease(METHOD, timedelta(hours=1))

    with closing(sqlite3.connect(str(storage.path))) as conn:
        (count,) = conn.execute("SELECT COUNT(*) FROM delegated_leases").fetchone()
    assert count == 1


# --- GET /delegated/leases/{lease_id} -----------------------------------------------------------


def test_get_lease_reports_epoch_and_revoke(client, storage):
    store = LeaseStore(storage.path)
    issued = store.issue_lease(METHOD, timedelta(hours=1))

    body = client.get(f"/delegated/leases/{issued.id}").json()
    assert body["epoch"] == 1
    assert body["revoked"] is False
    assert datetime.fromisoformat(body["expires_at"].replace("Z", "+00:00")) == issued.expires_at

    store.revoke(issued.id)
    assert client.get(f"/delegated/leases/{issued.id}").json()["revoked"] is True
    assert client.get(f"/delegated/leases/{issued.id}").json()["epoch"] == 2


def test_get_unknown_lease_is_404(client):
    assert client.get("/delegated/leases/no-such-lease").status_code == 404


def test_get_lease_names_its_run_dir(client, storage, bundle):
    """`run_dir` is the folder Loom gave the run: `runs/<bundle>/<lease>` beside the store, as `delegated.run` names it."""
    issued = LeaseStore(storage.path).issue_lease(METHOD, timedelta(hours=1))

    body = client.get(f"/delegated/leases/{issued.id}").json()

    assert body["run_dir"] == str(Path(storage.path).parent / "runs" / bundle.name / issued.id)


def test_human_token_reads_lease_run_dir(client, storage, bundle):
    """A human's token reads the lease and its run folder, as a run's own token does: the route takes any signed-in caller."""
    issued = LeaseStore(storage.path).issue_lease(METHOD, timedelta(hours=1))

    resp = client.get(f"/delegated/leases/{issued.id}", headers=_as(client, bundle, "maintainer", PrincipalKind.human))

    assert resp.status_code == 200
    assert resp.json()["run_dir"] == str(Path(storage.path).parent / "runs" / bundle.name / issued.id)


def test_run_dir_absolute_default_store(bundle, tmp_path, monkeypatch):
    """The default store is a relative path, and the run folder a client reads must not depend on where it reads from."""
    monkeypatch.chdir(tmp_path)
    storage = SqliteStorageBackend(bundle, shared_across_threads=True)
    try:
        with _client(bundle, storage) as client:
            issued = LeaseStore(storage.path).issue_lease(METHOD, timedelta(hours=1))
            body = client.get(f"/delegated/leases/{issued.id}").json()
    finally:
        storage.close()
    assert Path(storage.path).is_absolute() is False
    assert body["run_dir"] == str(Path.cwd() / Path(storage.path).parent / "runs" / bundle.name / issued.id)


# --- POST /delegated/escalations: the refusals --------------------------------------------------


def test_unknown_lease_is_404(client):
    assert client.post(ESCALATION, json=_body("no-such-lease")).status_code == 404


def test_revoked_lease_is_409(client, storage):
    store = LeaseStore(storage.path)
    issued = store.issue_lease(METHOD, timedelta(hours=1))
    store.revoke(issued.id)

    resp = client.post(ESCALATION, json=_body(issued.id))

    assert resp.status_code == 409
    assert client.get("/proposals").json() == []


def test_expired_lease_is_409(client, storage):
    lease = _lease(storage, ttl=timedelta(minutes=5), now=now_utc() - timedelta(hours=1))

    resp = client.post(ESCALATION, json=_body(lease))

    assert resp.status_code == 409
    assert client.get("/proposals").json() == []


def test_lease_on_lost_capability_is_409(client, storage):
    lease = _lease(storage, capability="gone")

    assert client.post(ESCALATION, json=_body(lease)).status_code == 409


@pytest.mark.parametrize(
    "change",
    [
        {"key": None},  # a required string left null
        {"verdict": "auto"},  # a verdict the wire does not carry
        {"agent": {"name": "coder", "depth": -1}},  # a depth below zero
        {"unexpected": True},  # a field the wire does not name
        {"input": "not-an-object"},
    ],
)
def test_malformed_body_is_422(client, storage, change):
    assert client.post(ESCALATION, json=_body(_lease(storage)) | change).status_code == 422


def test_body_missing_a_field_is_422(client, storage):
    body = _body(_lease(storage))
    del body["reason"]

    assert client.post(ESCALATION, json=body).status_code == 422


def test_verdict_fields_not_task_schema(client, storage):
    """The task schema (`{task}`) is the capability's, not the escalation's: a verdict's own fields are checked
    by the wire body alone, so a tool name the task schema never names still parks (ADR 0016 rule 4)."""
    lease = _lease(storage)

    resp = client.post(ESCALATION, json=_body(lease, tool="rm"))

    assert resp.status_code == 202
    assert client.get(f"{ESCALATION}/{resp.json()['proposal_id']}").json() == {"status": "pending", "lease": "live"}


def test_escalation_parks_on_task_schema(client, storage):
    """Regression: a capability whose params are the task (`{task: string}`) parked nothing before the fix,
    because the verdict's params were validated against that schema and refused as a 422."""
    lease = _lease(storage)

    resp = client.post(ESCALATION, json=_body(lease))

    assert resp.status_code == 202
    assert [p["proposal_id"] for p in client.get("/proposals").json()] == [resp.json()["proposal_id"]]


def test_plain_capability_lease_is_409(storage):
    """A lease that binds a capability with no `tools` names no delegated runtime: nothing is parked for it."""
    plain = Capability(
        method="note",
        risk=RiskTier.read_only,
        approval=ApprovalMode.human,
        params_schema={"type": "object", "properties": {"task": {"type": "string"}}, "required": ["task"]},
        handler="tests.test_delegated_release:spy_handler",
    )
    bundle = make_bundle("delegated-plain-test", capabilities=[_delegated(), plain], adapters=[_PUSH])
    with _client(bundle, storage) as client:
        resp = client.post(ESCALATION, json=_body(_lease(storage, capability="note")))

        assert resp.status_code == 409
        assert client.get("/proposals").json() == []


# --- GET /delegated/escalations/{proposal_id} ---------------------------------------------------


def test_unknown_escalation_is_404(client):
    assert client.get(f"{ESCALATION}/no-such-proposal").status_code == 404


# --- a run never releases its own escalation; a human one needs a person (ADR 0016) -------------


def test_run_token_cannot_release_its_own(client, storage, bundle):
    lease = _lease(storage)
    run = _as(client, bundle, run_caller_id(lease))
    proposal_id = client.post(ESCALATION, json=_body(lease, verdict="parent"), headers=run).json()["proposal_id"]

    refused = client.post(f"/proposals/{proposal_id}/approve", headers=run)

    assert refused.status_code == 403
    assert client.get(f"{ESCALATION}/{proposal_id}").json() == {"status": "pending", "lease": "live"}


def test_run_token_cannot_reject_its_own(client, storage, bundle):
    lease = _lease(storage)
    run = _as(client, bundle, run_caller_id(lease))
    proposal_id = client.post(ESCALATION, json=_body(lease, verdict="parent"), headers=run).json()["proposal_id"]

    refused = client.post(f"/proposals/{proposal_id}/reject", headers=run)

    assert refused.status_code == 403
    assert client.get(f"{ESCALATION}/{proposal_id}").json() == {"status": "pending", "lease": "live"}


def test_run_token_releases_no_others(client, storage, bundle):
    """Regression: a run's token released any escalation, another run's included (only its own were guarded)."""
    other = _lease(storage)
    other_run = _as(client, bundle, run_caller_id(other))
    proposal_id = client.post(ESCALATION, json=_body(other, verdict="parent"), headers=other_run).json()["proposal_id"]
    mine = _as(client, bundle, run_caller_id(_lease(storage)))

    refused = client.post(f"/proposals/{proposal_id}/approve", headers=mine)

    assert refused.status_code == 403
    assert _status_lease(client.get(f"{ESCALATION}/{proposal_id}").json()) == ("pending", "live")


def test_run_token_parks_only_its_own_lease(client, storage, bundle):
    """Regression: a run's token could park an escalation under any lease, another run's included."""
    mine, other = _lease(storage), _lease(storage)
    run = _as(client, bundle, run_caller_id(mine))

    refused = client.post(ESCALATION, json=_body(other), headers=run)
    assert refused.status_code == 403
    assert client.get("/proposals").json() == []

    parked = client.post(ESCALATION, json=_body(mine), headers=run)
    assert parked.status_code == 202


def test_run_token_reads_only_its_own_lease(client, storage, bundle):
    mine, other = _lease(storage), _lease(storage)
    run = _as(client, bundle, run_caller_id(mine))

    assert client.get(f"/delegated/leases/{other}", headers=run).status_code == 403
    assert client.get(f"/delegated/leases/{mine}", headers=run).status_code == 200


def test_run_token_reads_own_escalation(client, storage, bundle):
    other = _lease(storage)
    other_run = _as(client, bundle, run_caller_id(other))
    proposal_id = client.post(ESCALATION, json=_body(other, verdict="parent"), headers=other_run).json()["proposal_id"]
    run = _as(client, bundle, run_caller_id(_lease(storage)))

    assert client.get(f"{ESCALATION}/{proposal_id}", headers=run).status_code == 403
    assert client.get(f"{ESCALATION}/{proposal_id}", headers=other_run).status_code == 200


def test_run_token_opens_no_other_route(client, storage, bundle):
    run = _as(client, bundle, run_caller_id(_lease(storage)))

    assert client.get("/proposals", headers=run).status_code == 403
    assert client.get("/status", headers=run).status_code == 403


def test_service_token_cannot_release_human(client, storage):
    proposal_id = client.post(ESCALATION, json=_body(_lease(storage))).json()["proposal_id"]

    refused = client.post(f"/proposals/{proposal_id}/approve")

    assert refused.status_code == 403
    assert client.get(f"{ESCALATION}/{proposal_id}").json() == {"status": "pending", "lease": "live"}


def test_human_token_releases_human(client, storage, bundle):
    proposal_id = client.post(ESCALATION, json=_body(_lease(storage))).json()["proposal_id"]

    released = client.post(f"/proposals/{proposal_id}/approve", headers=_as(client, bundle, "maintainer", PrincipalKind.human))

    assert released.status_code == 200
    assert _status_lease(client.get(f"{ESCALATION}/{proposal_id}").json()) == ("approved", "live")


# --- GET /delegated/escalations/{proposal_id}: answers at once (ADR 0016) ------------------------


def test_escalation_reads_revoked_lease(client, storage):
    lease = _lease(storage)
    proposal_id = client.post(ESCALATION, json=_body(lease)).json()["proposal_id"]
    LeaseStore(storage.path).revoke(lease)

    started = time.monotonic()
    resp = client.get(f"{ESCALATION}/{proposal_id}")

    assert resp.json() == {"status": "pending", "lease": "revoked"}
    assert time.monotonic() - started < 1


def test_expired_lease_reads_expired(client, storage):
    proposal_id = client.post(ESCALATION, json=_body(_lease(storage, ttl=timedelta(seconds=1)))).json()["proposal_id"]
    time.sleep(1.1)

    assert client.get(f"{ESCALATION}/{proposal_id}").json() == {"status": "pending", "lease": "expired"}


# --- a release reaches the run over WS /stream (ADR 0016) ---------------------------------------


def _receive_until(ws, wanted, *, timeout: float = 10.0) -> dict:
    """The first stream event `wanted` accepts; bounded, so a missing event fails the test instead of hanging it."""

    def pump() -> dict:
        while True:
            event = ws.receive_json()
            if wanted(event):
                return event

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(pump).result(timeout=timeout)


def test_approve_streams_gate_approved(client, storage, bundle):
    proposal_id = client.post(ESCALATION, json=_body(_lease(storage))).json()["proposal_id"]

    with client.websocket_connect(STREAM) as ws:
        released = client.post(
            f"/proposals/{proposal_id}/approve", headers=_as(client, bundle, "maintainer", PrincipalKind.human)
        )
        assert released.status_code == 200
        event = _receive_until(
            ws,
            lambda e: e["kind"] == "gate"
            and e["data"]["proposal_id"] == proposal_id
            and e["data"]["checkpoint_stage"] == "approved",
        )

    assert event["data"]["proposal_id"] == proposal_id
    assert event["data"]["checkpoint_stage"] == "approved"


def test_reject_streams_gate_failed(client, storage, bundle):
    proposal_id = client.post(ESCALATION, json=_body(_lease(storage))).json()["proposal_id"]

    with client.websocket_connect(STREAM) as ws:
        rejected = client.post(
            f"/proposals/{proposal_id}/reject", headers=_as(client, bundle, "maintainer", PrincipalKind.human)
        )
        assert rejected.status_code == 200
        event = _receive_until(
            ws,
            lambda e: e["kind"] == "gate"
            and e["data"]["proposal_id"] == proposal_id
            and e["data"]["checkpoint_stage"] == "failed",
        )

    assert event["data"]["outcome"] == "rejected"


# --- a store written before change_seq (ADR 0016) ----------------------------------------------


def test_store_before_change_seq_is_migrated(bundle, tmp_path):
    """A store at version 17 has `delegated_leases` without `change_seq`: opening it adds the column, its old
    rows read 0 (never tailed), and the first write after the migration is the first change `WS /stream` sees."""
    old = SqliteStorageBackend(bundle, base_dir=tmp_path)
    path = old.path
    old.close()
    before = LeaseStore(path).issue_lease(METHOD, timedelta(hours=1))
    with closing(sqlite3.connect(str(path))) as conn:
        conn.execute("ALTER TABLE delegated_leases DROP COLUMN change_seq")
        conn.execute("PRAGMA user_version = 17")
        conn.commit()

    reopened = SqliteStorageBackend(bundle, base_dir=tmp_path)
    store = LeaseStore(reopened.path)
    with closing(sqlite3.connect(str(path))) as conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(delegated_leases)")]
    assert "change_seq" in columns
    assert store.latest_change() == 0
    assert store.changes_after(0, limit=10) == []

    store.revoke(before.id)
    assert store.latest_change() == 1
    [(seq, lease)] = store.changes_after(0, limit=10)
    assert (seq, lease.id, lease.revoked) == (1, before.id, True)
    reopened.close()

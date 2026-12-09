"""The delegated wire (ADR 0016, goal #17): a `parent` or `human` verdict parks a proposal of the lease's
capability, released through the existing `/proposals` path; the lease store issues, reads and revokes
rows; each refusal is its status code.

`test_escalation_parks_a_release` is the goal's proof line: the escalation shows in `GET /proposals`, and
approving it there flips the escalation's status to `approved`.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

import pytest

from loom.contracts import ApprovalMode, Capability, RiskTier
from loom.contracts.bundle import Bundle
from loom.delegated.escalation import _stricter, proposal_id_for
from loom.delegated.leases import LeaseStore, UnknownLease
from loom.util.time import now_utc

from .support import SignedInClient, make_bundle, signed_app, storage  # noqa: F401  (storage is a fixture)

METHOD = "delegated"
ESCALATION = "/delegated/escalations"


def _delegated(**fields) -> Capability:
    """The bundle's delegated capability: `echo_handler` for the release, and params that carry the verdict's
    own shape (`tool` one of two names, `input`, `agent`, `reason`)."""
    return Capability(**{
        "method": METHOD,
        "risk": RiskTier.mutating,
        "approval": ApprovalMode.human,
        "params_schema": {
            "type": "object",
            "properties": {
                "tool": {"enum": ["bash", "git"]},
                "input": {"type": "object"},
                "agent": {"type": "object"},
                "reason": {"type": "string"},
            },
            "required": ["tool", "input", "agent", "reason"],
            "additionalProperties": False,
        },
        "handler": "tests.support:echo_handler",
        **fields,
    })


def _bundle(cap: Capability | None = None) -> Bundle:
    return make_bundle("delegated-release-test", capabilities=[cap or _delegated()])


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


@pytest.fixture
def client(bundle, storage):
    with _client(bundle, storage) as c:
        yield c


# --- the goal's proof line ---------------------------------------------------------------------


def test_escalation_parks_a_release(client, storage):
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
    assert client.get(f"{ESCALATION}/{proposal_id}").json() == {"status": "pending"}

    released = client.post(f"/proposals/{proposal_id}/approve")
    assert released.status_code == 200
    assert released.json()["checkpoint_stage"] == "executed"
    assert client.get(f"{ESCALATION}/{proposal_id}").json() == {"status": "approved"}
    assert client.get("/proposals").json() == []


def test_rejected_escalation_reads_rejected(client, storage):
    proposal_id = client.post(ESCALATION, json=_body(_lease(storage))).json()["proposal_id"]

    assert client.post(f"/proposals/{proposal_id}/reject").status_code == 200

    assert client.get(f"{ESCALATION}/{proposal_id}").json() == {"status": "rejected"}


def test_resend_with_the_same_key_parks_once(client, storage):
    lease = _lease(storage)
    first = client.post(ESCALATION, json=_body(lease)).json()["proposal_id"]

    second = client.post(ESCALATION, json=_body(lease, reason="a different reason")).json()["proposal_id"]

    assert second == first
    assert len(client.get("/proposals").json()) == 1
    proposed = [r for r in storage.query_audit(proposal_id=first) if r.checkpoint_stage.value == "proposed"]
    assert len(proposed) == 1


# --- the verdict never loosens the capability's own floor --------------------------------------


def test_verdict_parks_an_auto_capability(storage):
    bundle = _bundle(_delegated(approval=ApprovalMode.auto, risk=RiskTier.read_only))
    with _client(bundle, storage) as client:
        lease = _lease(storage)
        proposal_id = client.post(ESCALATION, json=_body(lease, verdict="parent")).json()["proposal_id"]

        assert client.get(f"{ESCALATION}/{proposal_id}").json() == {"status": "pending"}
        assert [p["proposal_id"] for p in client.get("/proposals").json()] == [proposal_id]


def test_deny_capability_reads_rejected(storage):
    bundle = _bundle(_delegated(approval=ApprovalMode.deny))
    with _client(bundle, storage) as client:
        proposal_id = client.post(ESCALATION, json=_body(_lease(storage))).json()["proposal_id"]

        assert client.get(f"{ESCALATION}/{proposal_id}").json() == {"status": "rejected"}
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


def test_bad_params_are_422_no_write(client, storage):
    lease = _lease(storage)

    resp = client.post(ESCALATION, json=_body(lease, tool="rm"))

    assert resp.status_code == 422
    assert storage.query_audit(proposal_id=proposal_id_for(lease, "esc-1")) == []


# --- GET /delegated/escalations/{proposal_id} ---------------------------------------------------


def test_unknown_escalation_is_404(client):
    assert client.get(f"{ESCALATION}/no-such-proposal").status_code == 404

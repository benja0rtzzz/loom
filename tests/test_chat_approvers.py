"""Only an `approvers` role releases a held action (`safety.release.require_approver`, `api/lifecycle.py`): a
caller outside the capability's roles is a 403 on approve and on reject and nothing is released, a caller
inside is released as before, and a capability naming no approvers keeps the rule that any signed-in caller may.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from loom.api.tokens import issue, namespace_for
from loom.contracts import BehaviorSpec, Capability
from loom.contracts.action import Principal, PrincipalKind
from loom.core.chat import TurnLocks, take_turn

from .support import SignedInClient, make_bundle, signed_app, wire
from .test_chat_release import _Queue, _emission, _proposal
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
_CUSTOMER = Principal(id="customer-1", kind=PrincipalKind.human, roles=[], authenticated=True)
_PARAMS = {"type": "object", "properties": {"amount": {"type": "number"}}, "required": ["amount"]}
_CALLS: list[str] = []


def pay_handler(**kwargs):
    _CALLS.append("pay")
    return {"paid": kwargs["amount"]}


_OPEN: list = []


@pytest.fixture(autouse=True)
def _close_stores():
    yield
    while _OPEN:
        _OPEN.pop().close()


def _held(tmp_path, approvers: list[str]):
    """A chat turn that holds a `pay`; returns the app's pieces and the held proposal's id."""
    _CALLS.clear()
    bundle = make_bundle(
        "chat-approvers", objectives={"noop": "1 == 1"}, behavior=BehaviorSpec(directive="a terse test agent"),
        capabilities=[Capability(
            method="pay", risk="mutating", approval="human", params_schema=_PARAMS,
            handler="tests.test_chat_approvers:pay_handler", approvers=approvers,
        )],
    )
    storage, registry, executor = wire(tmp_path, bundle, shared=True)
    _OPEN.append(storage)
    result = asyncio.run(take_turn(
        bundle, storage, registry, executor, conversation_id="conv-a", text="pay", actor=_CUSTOMER,
        transport=_Queue(_emission("working", [_proposal("pay")]), _emission("waits")), locks=TurnLocks(), now=_NOW,
    ))
    app = signed_app(bundle, storage)
    client = SignedInClient(app, base_url="http://127.0.0.1")

    def as_(name: str, *roles: str) -> dict[str, str]:
        token = issue(app.state.test_secrets, namespace_for(bundle.name), name, kind=PrincipalKind.human, roles=roles)
        return {"Authorization": f"Bearer {token}"}

    return client, as_, storage, result.actions[0]["proposal_id"]


@pytest.mark.parametrize("verb", ["approve", "reject"])
def test_outsider_cannot_release(tmp_path, verb):
    client, as_, storage, pid = _held(tmp_path, ["finance"])

    refused = client.post(f"/proposals/{pid}/{verb}", headers=as_("clerk", "support"))
    anonymous_roles = client.post(f"/proposals/{pid}/{verb}", headers=as_("plain"))

    assert refused.status_code == 403 and anonymous_roles.status_code == 403
    assert _CALLS == [] and storage.pending_release() == [pid]
    assert [t.role for t in storage.read_turns("conv-a")] == ["customer", "agent"]  # no release event


@pytest.mark.parametrize("verb", ["approve", "reject"])
def test_approver_releases(tmp_path, verb):
    client, as_, storage, pid = _held(tmp_path, ["finance"])

    released = client.post(f"/proposals/{pid}/{verb}", headers=as_("lead", "support", "finance"))

    assert released.status_code == 200 and storage.pending_release() == []
    assert _CALLS == (["pay"] if verb == "approve" else [])


def test_no_approvers_keeps_the_old_rule(tmp_path):
    client, as_, storage, pid = _held(tmp_path, [])

    released = client.post(f"/proposals/{pid}/approve", headers=as_("anyone"))

    assert released.status_code == 200 and _CALLS == ["pay"]

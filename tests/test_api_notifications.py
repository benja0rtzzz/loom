"""``GET /notifications`` — the cursor read over the ``notifications`` queue (ADR 0010 §1).

Rows are written straight to the store, as a cycle writes them, so each test names the
firings it needs. The app is the one ``create_app`` builds, signed in, so every route's
token guard is the one a real app runs under.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from loom.api.observations import MAX_LIMIT
from loom.contracts import Severity
from loom.contracts.runtime import Notification
from loom.storage import SqliteStorageBackend

from .support import SignedInClient, make_bundle, signed_app, storage  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

TS = datetime(2026, 8, 6, 12, 0, 0, tzinfo=timezone.utc)


def _client(app) -> SignedInClient:
    return SignedInClient(app, base_url="http://127.0.0.1")


def _note(rule: str, *, severity: Severity = Severity.warning) -> Notification:
    return Notification(rule=rule, severity=severity, text=f"{rule} fired", ts=TS)


@pytest.fixture
def bundle():
    return make_bundle("notify-app")


def test_empty_store_lists_nothing(bundle, storage):
    client = _client(signed_app(bundle, storage))
    assert client.get("/notifications").json() == []


def test_after_past_last_id_is_empty(bundle, storage):
    storage.write_notification(_note("flagged"))
    client = _client(signed_app(bundle, storage))
    assert client.get("/notifications", params={"after": 999}).json() == []


@pytest.mark.parametrize("params", [{"after": -1}, {"limit": 0}, {"limit": MAX_LIMIT + 1}])
def test_bad_cursor_or_limit_is_422(bundle, storage, params):
    client = _client(signed_app(bundle, storage))
    assert client.get("/notifications", params=params).status_code == 422


def test_view_carries_the_fired_fields(bundle, storage):
    storage.write_notification(_note("flagged", severity=Severity.critical), cycle_id="cyc-1")
    client = _client(signed_app(bundle, storage))
    [row] = client.get("/notifications").json()
    assert row == {
        "id": 1,
        "rule": "flagged",
        "severity": "critical",
        "text": "flagged fired",
        "ts": "2026-08-06T12:00:00Z",
        "cycle_id": "cyc-1",
        "suppressed": False,
    }


def test_two_rules_one_cycle_id_order(bundle, storage):
    storage.write_notification(_note("a"), cycle_id="cyc-1")
    storage.write_notification(_note("b"), cycle_id="cyc-1")
    client = _client(signed_app(bundle, storage))
    rows = client.get("/notifications").json()
    assert [(r["rule"], r["cycle_id"]) for r in rows] == [("a", "cyc-1"), ("b", "cyc-1")]
    assert [r["id"] for r in rows] == sorted(r["id"] for r in rows)


def test_polling_with_last_id_sees_each_once(bundle, storage):
    client = _client(signed_app(bundle, storage))
    storage.write_notification(_note("a"))
    first = client.get("/notifications", params={"after": 0}).json()
    cursor = first[-1]["id"]
    storage.write_notification(_note("b"))
    storage.write_notification(_note("c"))
    second = client.get("/notifications", params={"after": cursor}).json()
    assert [r["rule"] for r in second] == ["b", "c"]
    assert client.get("/notifications", params={"after": second[-1]["id"]}).json() == []


def test_poll_across_restart_once(bundle, tmp_path):
    first_store = SqliteStorageBackend(bundle, base_dir=tmp_path, shared_across_threads=True)
    first_store.write_notification(_note("a"))
    seen = _client(signed_app(bundle, first_store)).get("/notifications").json()
    cursor = seen[-1]["id"]
    first_store.close()

    reopened = SqliteStorageBackend(bundle, base_dir=tmp_path, shared_across_threads=True)
    try:
        reopened.write_notification(_note("b"))
        client = _client(signed_app(bundle, reopened))
        after = client.get("/notifications", params={"after": cursor}).json()
        assert [r["rule"] for r in after] == ["b"]
    finally:
        reopened.close()


def test_suppressed_row_comes_back_flagged(bundle, storage):
    storage.write_notification(_note("a"), cycle_id="cyc-1")
    storage.write_notification(_note("a"), cycle_id="cyc-2", suppressed=True)
    client = _client(signed_app(bundle, storage))
    rows = client.get("/notifications").json()
    assert [r["suppressed"] for r in rows] == [False, True]


def test_refuses_without_a_token(bundle, storage):
    client = TestClient(signed_app(bundle, storage), base_url="http://127.0.0.1")
    assert client.get("/notifications").status_code == 401


def test_limit_bounds_the_page(bundle, storage):
    ids = [storage.write_notification(_note(rule), cycle_id="cyc-1") for rule in ("a", "b", "c")]
    client = _client(signed_app(bundle, storage))
    rows = client.get("/notifications", params={"limit": 2}).json()
    assert [r["id"] for r in rows] == ids[:2]

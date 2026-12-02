"""``GET /definition`` — the bundle's redacted shape. Mounts
only `definition.build_router` (mirrors `test_api_stream.py`'s own
convention of testing one route module in isolation) rather than the full
`create_app`, since building a real `Registry` for `bundle.fleet.yaml`
would need its declared capability handlers importable (`loom_fleet.*`),
which is not this test's concern."""

from __future__ import annotations

import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

from loom.api.definition import build_router
from loom.config.loader import load_bundle

from .parse_cache import parsed_once  # noqa: F401  (a fixture)

from .support import SignedInClient

FLEET_BUNDLE = "tests/bundles/bundle.fleet.yaml"


def _client() -> TestClient:
    bundle = load_bundle(FLEET_BUNDLE)
    app = FastAPI()
    app.include_router(build_router(bundle))
    return SignedInClient(app)


def test_definition_returns_all_parts():
    bundle = load_bundle(FLEET_BUNDLE)
    body = _client().get("/definition").json()

    assert set(body["objectives"]) == set(bundle.goal.resolved())
    assert set(body["measures"]) == set(bundle.measures)
    assert [s["name"] for s in body["sources"]] == [a.name for a in bundle.adapters]
    assert [c["method"] for c in body["capabilities"]] == [c.method for c in bundle.capabilities]
    assert body["inference"] == {"provider": "local", "model": "foundation-models:on-device"}


def test_definition_no_secret_ref_leak():
    # `bundle.fleet.yaml`'s `liveness-poll` adapter is the one live secret_ref in
    # the fixture ("vault://fleet/liveness-token") -- the DoD's own "a test fails
    # if a secret ref appears in it".
    bundle = load_bundle(FLEET_BUNDLE)
    assert bundle.adapters[1].auth.secret_ref == "vault://fleet/liveness-token"  # fixture still has it

    raw = _client().get("/definition").content.decode()
    assert "vault://" not in raw
    assert "secret_ref" not in raw


def test_definition_auth_type_no_pointer():
    body = _client().get("/definition").json()
    by_name = {s["name"]: s for s in body["sources"]}
    assert by_name["liveness-poll"]["auth_type"] == "api_token"
    assert "secret_ref" not in by_name["liveness-poll"]


def test_definition_capability_risk():
    body = _client().get("/definition").json()
    by_method = {c["method"]: c for c in body["capabilities"]}
    assert by_method["restart_host"]["risk"] == "dangerous"
    assert by_method["restart_host"]["approval"] == "human"
    # `handler`/`secret_ref`/`reference` never appear -- not declared fields on the view.
    assert set(by_method["restart_host"]) == {
        "method", "risk", "approval", "params_schema", "returns", "condition", "workspace",
    }
    assert by_method["restart_host"]["workspace"] is False  # a flag only; never a folder (ADR 0008 §1)


def test_definition_is_stable_json_shape():
    # A defensive `extra="forbid"` regression: the view schema is a closed,
    # explicit set -- an accidental new passthrough field would break this.
    body = _client().get("/definition").json()
    assert set(body) == {
        "name", "revision", "objectives", "measures", "timezone", "sources", "capabilities",
        "inference",
    }
    json.dumps(body)  # round-trips as plain JSON, no exotic types leaking through

"""The plugin's tool table (`clients/claude-code/mcp/loom_mcp.py`) against Loom's own API, in process: every
route `create_app` serves has a tool or is named here with its reason, every tool has a route, and each
tool's arguments are the route's parameters, required where the route requires them. A route added to the
API, a write above all, fails here until it is given a tool or named as excluded.
"""

from __future__ import annotations

import runpy

import pytest
from fastapi.routing import APIRoute
from starlette.routing import WebSocketRoute
from starlette.staticfiles import StaticFiles

from loom.api import create_app
from loom.api.lazy_storage import PendingStorage
from loom.contracts import Bundle
from loom.core import LazyCommands

from .claude_code_support import PLUGIN, bundle_dict
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

from .support import signed_app

TOOLS = runpy.run_path(str(PLUGIN / "mcp" / "loom_mcp.py"))["TOOLS"]
RELEASE = "a headless worker session must never release its parent's human-gated proposals"
DELEGATED = "the wire of a delegated runtime's own plugin (ADR 0016), never a worker's tool"
EXCLUDED = {  # route: why it has no tool
    ("POST", "/proposals/{proposal_id}/approve"): RELEASE,
    ("POST", "/proposals/{proposal_id}/reject"): RELEASE,
    ("WS", "/stream"): "a stream is no call with an answer",
    ("POST", "/delegated/escalations"): DELEGATED,
    ("GET", "/delegated/escalations/{proposal_id}"): DELEGATED,
    ("GET", "/delegated/leases/{lease_id}"): DELEGATED,
}
DOCS = {"/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"}


def make_app(tmp_path):
    bundle = Bundle.model_validate(bundle_dict(tmp_path))
    return signed_app(bundle, PendingStorage(bundle, base_dir=tmp_path), commands=LazyCommands(lambda: None))


def walk(routes, prefix=""):
    """(prefix, route) for each route, through the routers FastAPI keeps whole as one route when they are included."""
    for route in routes:
        inner = getattr(route, "original_router", None)
        if inner is not None:
            yield from walk(inner.routes, prefix + route.include_context.prefix)
        else:
            yield prefix, route


def served(app):
    routes = set()
    for prefix, route in walk(app.routes):
        if isinstance(route, APIRoute):
            routes |= {(method, prefix + route.path) for method in route.methods}
        elif isinstance(route, WebSocketRoute):
            routes.add(("WS", prefix + route.path))
        else:
            assert getattr(route, "path", None) in DOCS, f"a route of a kind this test does not read: {route!r}"
    return routes


def unaccounted(app):
    """(the routes with neither a tool nor a reason, the tools with no route)."""
    tooled = {(method, path) for method, path, *_ in TOOLS.values()}
    return served(app) - set(EXCLUDED) - tooled, tooled - served(app)


def test_every_route_has_a_tool_or_a_reason(tmp_path):
    app = make_app(tmp_path)

    assert unaccounted(app) == (set(), set())
    assert set(EXCLUDED) <= served(app)  # a reason for a route that is gone is stale
    openapi = {(method.upper(), path) for path, item in app.openapi()["paths"].items() for method in item}
    assert {r for r in served(app) if r[0] != "WS"} == openapi  # the walk above missed no route the public listing has
    assert ("POST", "/proposals/{proposal_id}/approve") in served(app)


def test_a_new_write_route_is_seen(tmp_path):
    # Without this the test above could pass for a reader that sees no route.
    app = make_app(tmp_path)
    app.add_api_route("/proposals/{proposal_id}/override", lambda proposal_id: None, methods=["POST"])

    assert unaccounted(app) == ({("POST", "/proposals/{proposal_id}/override")}, set())


def test_a_route_of_an_unknown_kind_is_seen(tmp_path):
    app = make_app(tmp_path)
    app.mount("/viewer", StaticFiles(directory=PLUGIN))  # what `--viewer` adds

    with pytest.raises(AssertionError, match="a route of a kind this test does not read"):
        served(app)


def test_tool_arguments_match_the_routes(tmp_path):
    spec = make_app(tmp_path).openapi()

    for name, (method, path, _, properties, required) in TOOLS.items():
        operation = spec["paths"][path][method.lower()]
        declared = {p["name"]: p["required"] for p in operation.get("parameters", [])}  # query and path parameters
        if "requestBody" in operation:  # a POST's JSON body
            schema = operation["requestBody"]["content"]["application/json"]["schema"]
            optional = "$ref" not in schema  # `POST /conversations`: a body only a chat agent needs
            ref = (schema.get("$ref") or next(s["$ref"] for s in schema["anyOf"] if "$ref" in s)).rsplit("/", 1)[1]
            body = spec["components"]["schemas"][ref]
            declared.update({key: not optional and key in body.get("required", []) for key in body["properties"]})
        assert declared == {key: key in required for key in properties}, name

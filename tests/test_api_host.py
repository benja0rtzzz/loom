"""Agent API Host-header allow-list (ADR 0008): a DNS-rebound page reaches a
loopback-bound server under a foreign Host, so every route must refuse any
Host that is not loopback or the explicitly bound `--host`."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from starlette.testclient import WebSocketDenialResponse

from loom.api import create_app
from loom.api.__main__ import main as api_main
from loom.api.lazy_storage import PendingStorage
from loom.storage import SqliteStorageBackend

from .test_api import _bundle

from .support import storage, signed_app, SignedInClient, issue_on_disk
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_VIEWER_DIR = Path(__file__).resolve().parents[1] / "clients" / "viewer"


@pytest.fixture
def bundle():
    return _bundle()


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "x", path)


# OpenAPI (public) enumerates every HTTP route, including included routers;
# it omits WebSockets, so `/stream` is named here and proven live below.
_WS_ROUTES = ["/stream"]


def test_foreign_host_refused_all_routes(bundle, storage):
    app = signed_app(bundle, storage)
    http = [(m.upper(), _concrete(p)) for p, ops in app.openapi()["paths"].items() for m in ops]
    assert ("POST", "/proposals/x/approve") in http  # the approve path is covered
    client = SignedInClient(app, base_url="http://evil.example:8000")
    for method, path in http:
        resp = client.request(method, path)
        assert resp.status_code == 400, (method, path, resp.status_code)
        assert resp.text == "Invalid host header"
    for path in _WS_ROUTES:
        with pytest.raises(WebSocketDenialResponse) as denied:
            # websocket_connect ignores base_url (joins onto ws://testserver),
            # so the foreign host is spelled into an absolute URL.
            with client.websocket_connect(f"ws://evil.example:8000{path}"):
                pass
        assert denied.value.status_code == 400


def test_ws_routes_accept_loopback(bundle, storage):
    client = SignedInClient(signed_app(bundle, storage), base_url="http://127.0.0.1:8000")
    for path in _WS_ROUTES:
        with client.websocket_connect(f"ws://127.0.0.1:8000{path}"):
            pass  # accepted: the denial above is the Host check, not a missing route


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.1:8000", "localhost", "localhost:8000"])
def test_loopback_hosts_pass(bundle, storage, host):
    client = SignedInClient(signed_app(bundle, storage), base_url=f"http://{host}")
    assert client.get("/health").status_code == 200


def _serve_via_main(monkeypatch, bundle, tmp_path, argv):
    """Run `python -m loom.api` up to `uvicorn.run`, returning the app it built."""
    SqliteStorageBackend(bundle, base_dir=tmp_path).close()  # the loop "has run"
    served = {}
    monkeypatch.setattr("loom.api.__main__.load_bundle", lambda path: bundle)
    # `main()` builds exactly one `PendingStorage(bundle)` -- redirected to `tmp_path` the same way the old direct
    # `SqliteStorageBackend` construction was, so these tests never touch
    # the real default `.loom/data`.
    monkeypatch.setattr(
        "loom.api.__main__.PendingStorage",
        lambda b: PendingStorage(b, base_dir=tmp_path),
    )
    monkeypatch.setattr("loom.api.__main__.uvicorn.run", lambda app, host, port: served.update(app=app))
    monkeypatch.chdir(tmp_path)
    headers = issue_on_disk(bundle, tmp_path)
    assert api_main(["ignored-bundle-path", *argv]) == 0
    served["app"].state.test_headers = headers
    return served["app"]


def test_main_admits_non_loopback_host(bundle, tmp_path, monkeypatch):
    app = _serve_via_main(monkeypatch, bundle, tmp_path, ["--host", "192.168.1.20"])
    assert SignedInClient(app, base_url="http://192.168.1.20:8000").get("/health").status_code == 200
    assert SignedInClient(app, base_url="http://127.0.0.1:8000").get("/health").status_code == 200
    assert SignedInClient(app, base_url="http://evil.example:8000").get("/health").status_code == 400


def test_main_default_refuses_foreign(bundle, tmp_path, monkeypatch):
    app = _serve_via_main(monkeypatch, bundle, tmp_path, [])
    assert SignedInClient(app, base_url="http://evil.example:8000").get("/health").status_code == 400


def test_main_refuses_ipv6_host(monkeypatch):
    run_calls = []
    monkeypatch.setattr("loom.api.__main__.uvicorn.run", lambda *a, **k: run_calls.append(1))
    with pytest.raises(SystemExit):
        api_main(["ignored-bundle-path", "--host", "::1"])
    assert run_calls == []


def test_main_allow_host_lan_client(bundle, tmp_path, monkeypatch):
    """`--host 0.0.0.0` alone admits only the literal Host `0.0.0.0`; the
    LAN address a client actually dials is admitted only when named."""
    argv = ["--host", "0.0.0.0", "--allow-host", "192.168.1.20", "--allow-host", "loom.lan"]
    app = _serve_via_main(monkeypatch, bundle, tmp_path, argv)
    for host in ("192.168.1.20:8000", "loom.lan", "127.0.0.1:8000"):
        assert SignedInClient(app, base_url=f"http://{host}").get("/health").status_code == 200, host
    for host in ("192.168.1.21:8000", "evil.example:8000"):
        assert SignedInClient(app, base_url=f"http://{host}").get("/health").status_code == 400, host


def test_main_wildcard_no_allow_host(bundle, tmp_path, monkeypatch):
    app = _serve_via_main(monkeypatch, bundle, tmp_path, ["--host", "0.0.0.0"])
    assert SignedInClient(app, base_url="http://192.168.1.20:8000").get("/health").status_code == 400


@pytest.mark.parametrize("bad", ["*", "*.example.com", "::1", "fe80::1"])
def test_main_refuses_wild_allow_host(monkeypatch, bad):
    run_calls = []
    monkeypatch.setattr("loom.api.__main__.uvicorn.run", lambda *a, **k: run_calls.append(1))
    with pytest.raises(SystemExit):
        api_main(["ignored-bundle-path", "--allow-host", bad])
    assert run_calls == []


def test_main_viewer_path_not_dir(tmp_path, monkeypatch):
    # A bad `--viewer` path is refused at
    # startup with a reason, never silently skipped (which would serve a
    # headless API with no indication the flag was even noticed).
    run_calls = []
    monkeypatch.setattr("loom.api.__main__.uvicorn.run", lambda *a, **k: run_calls.append(1))
    with pytest.raises(SystemExit):
        api_main(["ignored-bundle-path", "--viewer", str(tmp_path / "does-not-exist")])
    assert run_calls == []


def test_main_viewer_flag_serves(bundle, tmp_path, monkeypatch):
    # The opt-in's other side: a real `--viewer <dir>` on the real `main()`
    # path reaches `create_app`'s `viewer_dir` and the route exists.
    app = _serve_via_main(monkeypatch, bundle, tmp_path, ["--viewer", str(_VIEWER_DIR)])
    assert SignedInClient(app, base_url="http://127.0.0.1:8000").get("/viewer/").status_code == 200


def test_main_no_viewer_flag_no_route(bundle, tmp_path, monkeypatch):
    app = _serve_via_main(monkeypatch, bundle, tmp_path, [])
    assert SignedInClient(app, base_url="http://127.0.0.1:8000").get("/viewer/").status_code == 404

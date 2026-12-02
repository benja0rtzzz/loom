"""Guard for the security model page, `docs/instructions/security-model.md`.

The section makes claims about the agent API's shape that are only honest
while the code keeps them true: `python -m loom.api` binds loopback unless
`--host` says otherwise, and an approve/reject body carries nothing: the actor is the
caller its bearer token names. If either changes, the page is now wrong — these
fail so the page is revisited in the same change.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

import loom.api.__main__ as api_main
from loom.api.commands import AddObservationsRequest
from loom.api.lifecycle import ReleaseRequest

SECURITY = Path(__file__).resolve().parent.parent / "docs" / "instructions" / "security-model.md"


def _security_section() -> str:
    return SECURITY.read_text()


def test_api_binds_page_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    served: dict[str, object] = {}
    monkeypatch.setattr(api_main, "load_bundle", lambda path: SimpleNamespace(name="agent"))
    monkeypatch.setattr(api_main, "PendingStorage", lambda bundle, **kw: _Closable())
    monkeypatch.setattr(api_main, "create_app", lambda bundle, storage, **kw: object())
    monkeypatch.setattr(api_main.uvicorn, "run", lambda app, **kw: served.update(kw))

    assert api_main.main(["bundle.yaml"]) == 0
    assert served["host"] == "127.0.0.1"
    assert "binds `127.0.0.1` by default" in _security_section()

    api_main.main(["bundle.yaml", "--host", "0.0.0.0"])
    assert served["host"] == "0.0.0.0"
    assert "`--host` overrides it" in _security_section()

    served.clear()
    api_main.main(["bundle.yaml", "--host", "0.0.0.0", "--allow-host", "192.168.1.20"])
    assert served["host"] == "0.0.0.0"
    assert "--host 0.0.0.0 --allow-host 192.168.1.20" in _security_section()


def test_release_body_client_actor() -> None:
    # The approve/reject body carries nothing: the actor is the caller its bearer token names
    # (`api/tokens.py`), so a body that names one is refused, never taken. Growing the body
    # means re-reading the section.
    assert ReleaseRequest.model_fields == {}
    with pytest.raises(ValidationError):
        ReleaseRequest.model_validate({"actor": {"id": "me", "kind": "human", "authenticated": True}})
    section = _security_section()
    assert "bearer token" in section and "`401`" in section  # every caller holds one, and a request without it is refused
    assert "the body carries no `actor`" in section and "the caller its token names" in section  # the actor is that caller
    assert "no authentication" not in section and "client-asserted" not in section
    assert "one holding a token Loom issued can release" in section  # the gate is no boundary for a token holder only


def test_add_body_carries_no_actor() -> None:
    # The page says anything that reaches the port can add observations, spending extraction calls
    # within `limits`: the body is the adapter and its records, so no actor or credential rides on
    # it. Growing it means re-reading the section.
    assert set(AddObservationsRequest.model_fields) == {"adapter", "records"}
    section = _security_section()
    assert "`POST /observations`" in section and "extraction calls" in section


class _Closable:
    def close(self) -> None:
        pass

"""`loom_finance.actions.write_alert` — the finance demo's `write_budget_alert`
capability needs a real, importable `handler` so it reaches `validated`
instead of failing `Registry.validate()` before the human gate is ever
consulted. It declares `workspace: true` (ADR 0008 §1): Loom
hands the handler its own folder and the model fills only `message`.

Covers: a well-formed write into the workspace; never overwriting an existing
alert; `Registry` resolution (and the `workspace=` signature check) against the
exact capability `bundle.finance.yaml` declares; the schema the model sees
carrying `message` alone. The full loop (gate hold, approval, the file landing
in the workspace) is `test_finance_demo_e2e.py`'s.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from loom.config import load_bundle
from loom.contracts.action import ActionProposal
from loom.safety.registry import Registry
from loom_finance.actions import ALERT_FILENAME, AlertAlreadyExists, write_alert

from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_BUNDLE_PATH = Path(__file__).resolve().parent / "bundles" / "bundle.finance.yaml"


# --- unit tests: the function itself, no bundle/registry involved --------------


def test_writes_message_into_the_workspace(tmp_path):
    result = write_alert(message="over budget", workspace=tmp_path)

    target = tmp_path / ALERT_FILENAME
    assert target.read_text() == "over budget"
    assert result == {"path": str(target), "bytes_written": len(b"over budget")}


def test_refuses_overwrite_existing_alert(tmp_path):
    write_alert(message="first", workspace=tmp_path)

    with pytest.raises(AlertAlreadyExists):
        write_alert(message="second", workspace=tmp_path)

    assert (tmp_path / ALERT_FILENAME).read_text() == "first"  # untouched


def test_handler_takes_no_model_path(tmp_path):
    # The retired `alert_file` param is gone for good: a handler that still took it
    # would be one more place for the model's own path to land.
    with pytest.raises(TypeError):
        write_alert(alert_file="/etc/passwd", message="x", workspace=tmp_path)  # type: ignore[call-arg]
    assert list(tmp_path.iterdir()) == []


# --- through the exact demo capability bundle.finance.yaml declares ------------


def _finance_bundle():
    return load_bundle(str(_BUNDLE_PATH))


def test_demo_capability_workspace():
    (cap,) = _finance_bundle().capabilities

    assert cap.method == "write_budget_alert"
    assert cap.workspace is True
    # What the prompt shows (`core/loop.py` prints `params_schema`): no path, no `workspace`.
    assert set(cap.params_schema["properties"]) == {"message"}
    assert cap.params_schema["required"] == ["message"]


def test_handler_resolves_via_registry():
    # `Registry` also checks, at build, that the handler accepts `workspace=`.
    registry = Registry(_finance_bundle())

    assert registry.handler("write_budget_alert") is write_alert
    assert registry.workspace_methods == {"write_budget_alert"}
    ok = registry.validate(
        ActionProposal(method="write_budget_alert", params={"message": "over budget"}, rationale="r")
    )
    assert ok.ok, ok.errors


@pytest.mark.parametrize("stray", ["alert_file", "workspace"])
def test_proposed_path_refused_at_gate(stray):
    # The model used to be asked for `alert_file`; one that still sends it (or invents a
    # `workspace`) is refused, never passed through to the handler call.
    registry = Registry(_finance_bundle())

    result = registry.validate(
        ActionProposal(
            method="write_budget_alert",
            params={"message": "m", stray: "/tmp/demo-budget-alert.txt"},
            rationale="r",
        )
    )

    assert result.ok is False
    assert any(stray in e for e in result.errors)

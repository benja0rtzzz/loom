"""The policy IR: compiled, stamped, shared with the other engine, and tighten-only (goal #17).

The coding capability is `code`, built here from the native coder's own bundle file, which is
left unchanged. The corpus is the one both engines (this Python one and loom-code's TypeScript
one) must hold to a single verdict.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from loom.contracts.bundle import Bundle, ToolRule
from loom.delegated.ir import IR_VERSION, canonical_bundle_json, compile_ir, tighten_only
from loom.delegated.verdict import verdict

_ROOT = Path(__file__).resolve().parent.parent
_NATIVE_CODER = _ROOT / "tests" / "bundles" / "bundle.native-coder.yaml"
_CORPUS = _ROOT / "tests" / "fixtures" / "delegated" / "policy_corpus.json"

_LEASE = {"id": "00000000-0000-4000-8000-000000000001", "epoch": 2, "expires_at": "2026-12-09T00:00:00Z"}
_LOOM = {"url": "http://127.0.0.1:8765", "adapter": "code", "token_env": "LOOM_CODE_TOKEN"}
_NOW = "2026-12-08T12:00:00Z"

_GUARD = 'matches(input.command, "^git (commit|push)")'


def _coding_bundle(tools: dict[str, list[dict[str, Any]]] | None) -> Bundle:
    """The native coder's bundle with a `code` capability carrying `tools`."""
    data = yaml.safe_load(_NATIVE_CODER.read_text())
    code = {
        "method": "code",
        "risk": "mutating",
        "approval": "auto",
        "workspace": True,
        "params_schema": {"type": "object", "properties": {"task": {"type": "string"}}, "required": ["task"]},
    }
    if tools is not None:
        code["tools"] = tools
    data["capabilities"] = [*data["capabilities"], code]
    return Bundle.model_validate(data)


def _guard_rules() -> dict[str, list[dict[str, Any]]]:
    return {"bash": [{"when": _GUARD, "then": "deny", "reason": "no commit or push by a coder"}]}


def test_ir_stamps_revision_and_hash() -> None:
    bundle = _coding_bundle(_guard_rules())
    ir = compile_ir(bundle, "code", lease=_LEASE, loom=_LOOM)

    assert ir["ir_version"] == IR_VERSION == 1
    assert bundle.revision, "the bundle must carry its derived revision"
    assert ir["bundle"]["name"] == "native-coder"
    assert ir["bundle"]["revision"] == bundle.revision
    expected = "sha256:" + hashlib.sha256(
        json.dumps(bundle.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert ir["bundle"]["hash"] == expected
    assert canonical_bundle_json(bundle).encode() == json.dumps(
        bundle.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
    ).encode()
    assert ir["capability"] == {"method": "code", "approval": "auto"}
    assert ir["tools"] == {"bash": [{"when": _GUARD, "then": "deny", "reason": "no commit or push by a coder"}]}
    assert ir["lease"] == _LEASE and ir["loom"] == _LOOM

    other = compile_ir(_coding_bundle(None), "code", lease=_LEASE, loom=_LOOM)
    assert other["bundle"]["hash"] != ir["bundle"]["hash"], "a different bundle is a different hash"
    assert other["tools"] == {}


def test_compiled_ir_matches_python_verdicts() -> None:
    cases = json.loads(_CORPUS.read_text())
    assert len(cases) >= 25
    assert len({c["name"] for c in cases}) == len(cases), "corpus case names must be unique"
    for case in cases:
        got = verdict(case["ir"], case["call"], case["now"], case["current_epoch"])
        assert got["verdict"] == case["expect"]["verdict"], case["name"]

    # The same verdict from an IR compiled from a bundle, not hand-written.
    ir = compile_ir(_coding_bundle(_guard_rules()), "code", lease=_LEASE, loom=_LOOM)
    call = {"tool": "bash", "input": {"command": "git push"}, "agent": {"name": "c", "depth": 0}, "workspace": "/w"}
    assert verdict(ir, call, _NOW, 2)["verdict"] == "deny"
    call["input"] = {"command": "ls"}
    assert verdict(ir, call, _NOW, 2)["verdict"] == "auto"


def test_inner_rules_only_tighten() -> None:
    # `auto` is not a verdict a rule may give: it would loosen the capability.
    with pytest.raises(ValueError, match="auto"):
        ToolRule.model_validate({"when": "true", "then": "auto", "reason": "loosen"})
    with pytest.raises(ValueError, match="auto"):
        _coding_bundle({"bash": [{"when": "true", "then": "auto", "reason": "loosen"}]})

    # A rule's `when` is checked at load against the four names it binds.
    with pytest.raises(ValueError, match="secret"):
        ToolRule.model_validate({"when": "secret == 1", "then": "deny", "reason": "x"})
    with pytest.raises(ValueError):
        ToolRule.model_validate({"when": "true", "then": "deny", "reason": ""})

    # A child keeps every parent rule and may add its own; dropping one is refused.
    parent = _coding_bundle(_guard_rules()).capabilities[-1].tools
    stricter = {**parent, "write_file": [ToolRule(when="workspace == ''", then="human", reason="x")]}
    tighten_only(parent, parent)
    tighten_only(parent, stricter)
    with pytest.raises(ValueError, match="drops 1 parent rule"):
        tighten_only(parent, {})
    with pytest.raises(ValueError, match="'bash'"):
        tighten_only(parent, {"bash": []})

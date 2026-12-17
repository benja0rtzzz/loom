"""The policy IR: compiled, stamped, shared with the other engine, and tighten-only (ADR 0016).

The coding capability is `code`, built here from the coder fixture's bundle file, which is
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

from loom.config import load_bundle
from loom.contracts.bundle import Bundle, ToolRule
from loom.core.compose import ChildBundleInvalid
from loom.delegated.ir import IR_VERSION, canonical_bundle_json, compile_ir, tighten_only, tool_rules_of
from loom.delegated.children import ChildRefused
from loom.delegated.verdict import verdict

_ROOT = Path(__file__).resolve().parent.parent
_CODER = _ROOT / "tests" / "bundles" / "bundle.coder-base.yaml"
_CORPUS = _ROOT / "tests" / "fixtures" / "delegated" / "policy_corpus.json"

_LEASE = {"id": "00000000-0000-4000-8000-000000000001", "epoch": 2, "expires_at": "2026-12-09T00:00:00Z"}
_LOOM = {"url": "http://127.0.0.1:8765", "adapter": "code", "token_env": "LOOM_CODE_TOKEN"}
_NOW = "2026-12-08T12:00:00Z"

_GUARD = 'matches(input.command, "^git (commit|push)")'


def _coding_bundle(tools: dict[str, list[dict[str, Any]]] | None) -> Bundle:
    """The coder fixture's bundle with a `code` capability carrying `tools`."""
    data = yaml.safe_load(_CODER.read_text())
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


def _code_rule(when: str) -> dict[str, list[dict[str, Any]]]:
    return {"bash": [{"when": when, "then": "deny", "reason": "corpus rule"}]}


def _guard_rules() -> dict[str, list[dict[str, Any]]]:
    return {"bash": [{"when": _GUARD, "then": "deny", "reason": "no commit or push by a coder"}]}


def test_ir_stamps_revision_and_hash() -> None:
    bundle = _coding_bundle(_guard_rules())
    ir = compile_ir(bundle, "code", lease=_LEASE, loom=_LOOM)

    assert ir["ir_version"] == IR_VERSION == 1
    assert bundle.revision, "the bundle must carry its derived revision"
    assert ir["bundle"]["name"] == "coder"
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


def test_most_severe_rule_wins() -> None:
    """Every rule that fires counts and the most severe verdict wins, whatever the list order (ADR 0016)."""
    rules = [
        {"when": 'matches(input.command, "^git")', "then": "parent", "reason": "ask"},
        {"when": 'matches(input.command, "^git push")', "then": "deny", "reason": "no push"},
        {"when": 'matches(input.command, "^git")', "then": "human", "reason": "human"},
    ]
    push = {"tool": "bash", "input": {"command": "git push"}, "agent": {"name": "c", "depth": 0}, "workspace": "/w"}
    status = {**push, "input": {"command": "git status"}}
    for ordering in (rules, list(reversed(rules))):
        ir = compile_ir(_coding_bundle({"bash": ordering}), "code", lease=_LEASE, loom=_LOOM)
        assert verdict(ir, push, _NOW, 2) == {"verdict": "deny", "reason": "no push"}
        assert verdict(ir, status, _NOW, 2) == {"verdict": "human", "reason": "human"}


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


def _family(folder: Path, parent_tools: dict[str, list[dict[str, Any]]] | None, child_tools: dict[str, list[dict[str, Any]]] | None) -> Path:
    """A parent bundle file that declares one child file beside it, each with a `code` capability."""

    def coding(tools: dict[str, list[dict[str, Any]]] | None) -> dict[str, Any]:
        cap: dict[str, Any] = {"method": "code", "risk": "mutating", "approval": "auto", "workspace": True,
                               "params_schema": {"type": "object", "properties": {"task": {"type": "string"}}}}
        if tools is not None:
            cap["tools"] = tools
        return cap

    child = yaml.safe_load(_CODER.read_text())
    child["name"] = "child-coder"
    child["capabilities"] = [*child["capabilities"], coding(child_tools)]
    (folder / "child.yaml").write_text(yaml.safe_dump(child))

    parent = yaml.safe_load(_CODER.read_text())
    parent["name"] = "parent-coder"
    parent["capabilities"] = [*parent["capabilities"], coding(parent_tools)]
    parent["agents"] = {"max_depth": 1, "max_children": 1, "children": {"helper": {"kind": "bundle", "bundle": "child.yaml"}}}
    path = folder / "parent.yaml"
    path.write_text(yaml.safe_dump(parent))
    return path


def test_child_loosening_refused_at_load(tmp_path: Path) -> None:
    # The load path (load_bundle -> dry_spawn) refuses a child that drops a parent's rule.
    loosened = _family(tmp_path, _guard_rules(), {})
    with pytest.raises(ChildBundleInvalid, match="loosens the parent") as refused:
        load_bundle(loosened)
    assert "'bash'" in str(refused.value)

    # A child that keeps the parent's rule and adds its own loads.
    (tmp_path / "ok").mkdir()
    tighter = {**_guard_rules(), "write_file": [{"when": "true", "then": "human", "reason": "ask"}]}
    kept = load_bundle(_family(tmp_path / "ok", _guard_rules(), tighter))
    assert set(kept.agents.children) == {"helper"}


def test_child_rules_reach_compiled_ir(tmp_path: Path) -> None:
    # The child's own rule and its approval floor are compiled in beside the parent's, and judge the child's call.
    parent = _family(tmp_path, _guard_rules(), {**_guard_rules(), "read_file": [{"when": "true", "then": "deny", "reason": "no reads"}]})
    child_file = tmp_path / "child.yaml"
    child = yaml.safe_load(child_file.read_text())
    for cap in child["capabilities"]:
        if cap["method"] == "code":
            cap["approval"] = "human"
    child_file.write_text(yaml.safe_dump(child))

    ir = compile_ir(load_bundle(parent), "code", lease=_LEASE, loom=_LOOM, base_dir=tmp_path)

    helper = ir["children"]["agents"]["helper"]
    assert helper["approval"] == "human"
    assert "read_file" in helper["tools"]
    read = {"tool": "read_file", "input": {}, "agent": {"name": "helper", "depth": 1}, "workspace": "/w"}
    assert verdict(ir, read, _NOW, 2)["verdict"] == "deny"
    assert verdict(ir, {**read, "agent": {"name": "parent-coder", "depth": 0}}, _NOW, 2)["verdict"] == "auto"


def test_child_folder_needed_for_ir(tmp_path: Path) -> None:
    parent = _family(tmp_path, _guard_rules(), _guard_rules())
    with pytest.raises(ValueError, match="folder"):
        compile_ir(load_bundle(parent), "code", lease=_LEASE, loom=_LOOM)


@pytest.mark.parametrize(("field", "value"), [("extra_condition", "true"), ("persistence", "persistent")])
def test_unhonored_child_refused_at_load(tmp_path: Path, field: str, value: str) -> None:
    # A field the runtime cannot honor is refused when the parent loads, with the message a run's start gave (ADR 0016 §7).
    path = _family(tmp_path, _guard_rules(), _guard_rules())
    data = yaml.safe_load(path.read_text())
    data["agents"]["children"]["helper"][field] = value
    path.write_text(yaml.safe_dump(data))
    with pytest.raises(ChildRefused, match=f"field {field!r} cannot be honored") as refused:
        load_bundle(path)
    assert refused.value.alias == "helper"


def test_method_matches_is_refused() -> None:
    """Only the global `matches(x, re)` is RE2 in both engines: the method form is refused where the IR compiles and the children load."""
    bundle = _coding_bundle(_code_rule('input.command.matches("^git")'))
    with pytest.raises(ValueError, match=r"matches\(x, re\)"):
        compile_ir(bundle, "code", lease=_LEASE, loom=_LOOM)
    with pytest.raises(ValueError, match="matches"):
        tool_rules_of(bundle)
    compile_ir(_coding_bundle(_code_rule('matches(input.command, "^git")')), "code", lease=_LEASE, loom=_LOOM)


@pytest.mark.parametrize(
    "when",
    [
        r'input.command == "a\*"',
        r'input.command == "\q"',
        r'input.command == "\x4"',
        r'input.command == "\u12"',
        r'input.command == "\09"',
    ],
)
def test_invalid_string_escape_is_refused(when: str) -> None:
    """CEL defines the escapes in a non-raw string; any other backslash form is refused where the IR compiles."""
    with pytest.raises(ValueError, match="escape"):
        compile_ir(_coding_bundle(_code_rule(when)), "code", lease=_LEASE, loom=_LOOM)


def test_valid_string_escapes_compile() -> None:
    """Every escape CEL defines compiles, and a raw string takes any text."""
    for when in [
        r'input.command == "a\tb\n\\\"\x41\101é\U0001F600"',
        r"input.command == 'a\'b\?'",
        r'matches(input.command, r"^git\s")',
        r'input.command == r"\*"',
    ]:
        compile_ir(_coding_bundle(_code_rule(when)), "code", lease=_LEASE, loom=_LOOM)

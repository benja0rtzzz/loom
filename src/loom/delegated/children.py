"""Translate a bundle's `agents:` entry into the policy IR `children` block (ADR 0016 §7).

A child the runtime can honor becomes a background sub-agent of the delegated task; a field it
cannot honor (`extra_condition`, `persistence: persistent`) refuses the whole bundle at load with
:class:`ChildRefused`, naming the field. Restriction-only: a child's tool rules are the parent's
plus its own, and its approval floor is the stricter of the parent's (`ChildRef.approval`, `deny`)
and its own. `max_depth`, `max_children`, `instructions` and `ttl` carry over; `kind`, `bundle`,
`revision` and `on_parent_exit` are not carried, since a child always ends with its parent.
tests/test_child_translation.py holds each field's case.

The delegated method is the bundle's single capability method, or the `method` keyword when the
bundle declares more than one (ADR 0016 §1). A rule's `then` is `deny`, `parent` or `human`.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..contracts.duration import parse_duration
from ..errors import LoomError

_TIGHTEN = frozenset({"deny", "parent", "human"})
# Stricter-than order of approval floors (contracts/action.py ApprovalMode, `auto` < `parent` < `human` < `deny`).
_RANK = {"parent": 1, "human": 2, "deny": 3}


class ChildRefused(LoomError):
    """A child field the runtime cannot honor. Raised at load, naming the alias and field."""

    def __init__(self, alias: str, field: str, reason: str) -> None:
        self.alias = alias
        self.field = field
        super().__init__(f"child {alias!r} refused: field {field!r} cannot be honored by the runtime: {reason}")


def _rule_dict(rule: Any) -> dict[str, Any]:
    return rule.model_dump() if hasattr(rule, "model_dump") else dict(rule)


def _tool_rules(rules: Mapping[str, Any] | None, *, alias: str | None) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for tool, tool_rules in (rules or {}).items():
        dumped = [_rule_dict(r) for r in tool_rules]
        for r in dumped:
            if r.get("then") not in _TIGHTEN:
                if alias is None:
                    raise ValueError(f"tool {tool!r} rule then={r.get('then')!r}: a rule can only tighten")
                raise ChildRefused(alias, "tools", f"tool {tool!r} rule then={r.get('then')!r} would loosen the parent")
        out[tool] = dumped
    return out


def _parent_tool_rules(bundle: Any) -> dict[str, list[dict[str, Any]]]:
    merged: dict[str, list[dict[str, Any]]] = {}
    for capability in bundle.capabilities:
        for tool, rules in _tool_rules(getattr(capability, "tools", None), alias=None).items():
            merged.setdefault(tool, []).extend(rules)
    return merged


def _grown(parent: dict[str, list[dict[str, Any]]], own: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    tools = {tool: list(rules) for tool, rules in parent.items()}
    for tool, rules in own.items():
        tools.setdefault(tool, []).extend(rules)
    return tools


def _delegated_method(bundle: Any, method: str | None) -> str:
    if method is not None:
        return method
    methods = [c.method for c in bundle.capabilities]
    if len(methods) != 1:
        raise ValueError(f"the bundle declares {len(methods)} capabilities: name the delegated method")
    return methods[0]


def _floor(child: Any, method: str, child_floor: str | None) -> str | None:
    """The stricter of the parent's floor on `method` and the child's own (`None` = no floor)."""
    if method in child.deny:
        return "deny"
    parent_floor = child.approval.get(method)
    candidates = [f.value if hasattr(f, "value") else f for f in (parent_floor, child_floor) if f is not None]
    candidates = [f for f in candidates if f in _RANK]
    return max(candidates, key=_RANK.__getitem__) if candidates else None


def _refusals(alias: str, child: Any) -> None:
    if child.extra_condition is not None:
        raise ChildRefused(alias, "extra_condition", "it is AND-composed with a capability condition the IR does not carry")
    if child.persistence.value == "persistent":
        raise ChildRefused(alias, "persistence", "the runtime keeps no child folder to reopen by tag")


def refuse_unhonored(bundle: Any) -> None:
    """Refuse, at load, every child field the runtime cannot honor (ADR 0016 §7): the same :class:`ChildRefused`
    `translate_children` raises when a run starts, raised when the parent loads instead (`core.compose`). Only a bundle
    that delegates a capability translates its children into a runtime, so only it is checked here."""
    if not any(getattr(capability, "tools", None) is not None for capability in bundle.capabilities):
        return
    for alias, child in bundle.agents.children.items():
        _refusals(alias, child)


def translate_children(
    bundle: Any,
    *,
    method: str | None = None,
    child_rules: Mapping[str, Mapping[str, list[Any]]] | None = None,
    child_approval: Mapping[str, str | None] | None = None,
) -> dict[str, Any]:
    """The IR `children` block for `bundle`'s `agents:` entry (ADR 0016 §7).

    `method` is the delegated capability's method (defaults to the bundle's only capability).
    `child_rules` maps an alias to the child's own tool rules, and `child_approval` maps an alias
    to the child's own approval floor for `method`; both live in the child's bundle, so the caller
    that loaded the child passes them. Raises :class:`ChildRefused` for a child field the runtime
    cannot honor.
    """
    agents = bundle.agents
    delegated = _delegated_method(bundle, method)
    parent = _parent_tool_rules(bundle)
    own_rules = child_rules or {}
    own_floors = child_approval or {}
    children: dict[str, Any] = {}
    for alias, child in agents.children.items():
        _refusals(alias, child)
        tools = _grown(parent, _tool_rules(own_rules.get(alias), alias=alias))
        children[alias] = {
            "description": f"Loom child {alias!r} from {child.bundle}",
            "tools": tools,
            "background": True,
            "ttl_seconds": None if child.ttl is None else int(parse_duration(child.ttl).total_seconds()),
            "approval": _floor(child, delegated, own_floors.get(alias)),
            "instructions": list(child.instructions),
            "max_depth": max(agents.max_depth - 1, 0),
        }
    return {"max_depth": agents.max_depth, "max_children": agents.max_children, "agents": children}

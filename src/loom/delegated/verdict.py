"""The verdict over one tool call against a policy IR (ADR 0016, the wire's one function).

Both engines implement this: this one, and loom-code's TypeScript one, which must return the
same verdict for every case in `tests/fixtures/delegated/policy_corpus.json`. Fail closed: a
lease that cannot be read, a rule that cannot be evaluated, or a rule whose `then` is not one
of the three verdicts all deny.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import celpy
from celpy import json_to_cel

from .ir import SPAWN_ALIAS_FIELD, SPAWN_TOOL

# Most severe first: a deny outranks a human, which outranks a parent. Ties keep list order.
_SEVERITY = {"deny": 3, "human": 2, "parent": 1}

_ENV = celpy.Environment()


def _instant(value: Any) -> datetime:
    moment = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise ValueError(f"timestamp {value!r} has no zone")
    return moment


def _fires(when: str, call: dict[str, Any]) -> bool:
    program = _ENV.program(_ENV.compile(when))
    result = program.evaluate(
        {
            "tool": json_to_cel(call["tool"]),
            "input": json_to_cel(call["input"]),
            "agent": json_to_cel(call["agent"]),
            "workspace": json_to_cel(call["workspace"]),
        }
    )
    if not isinstance(result, celpy.celtypes.BoolType):
        raise TypeError(f"`when` is {type(result).__name__}, not a bool")
    return bool(result)


def _out(verdict: str, reason: str) -> dict[str, str]:
    return {"verdict": verdict, "reason": reason}


def _spawn_floor(ir: dict[str, Any], call: dict[str, Any]) -> tuple[str, str] | None:
    """The floor a spawn of a declared child carries (ADR 0016 §7), or None when `call` is no spawn.

    A spawn is denied when the delegated method is denied, when its alias is not declared in
    `children.agents`, or when the child would sit deeper than `children.max_depth`; otherwise the
    child's `approval` (`deny`, `human`, `parent`, or none) is its floor.
    """
    if call["tool"] != SPAWN_TOOL:
        return None
    try:
        children = ir["children"]
        alias = call["input"][SPAWN_ALIAS_FIELD]
        generation = call["agent"]["depth"] + 1
        if ir["capability"]["approval"] == "deny":
            return ("deny", "the delegated method is denied")
        if generation > children["max_depth"]:
            return ("deny", f"spawn would be generation {generation}, past children.max_depth")
        child = children["agents"][alias]
        approval = child["approval"]
    except (KeyError, TypeError) as error:
        return ("deny", f"spawn unreadable or undeclared: {error}")
    if approval is None or approval == "auto":
        return None
    if approval not in _SEVERITY:
        return ("deny", f"child {alias!r} approval {approval!r} is not a floor")
    return (approval, f"child {alias!r} approval floor")


def _child_table(ir: dict[str, Any], call: dict[str, Any]) -> dict[str, list[dict[str, Any]]] | None:
    """The tool table a declared child's call is judged by too (its own rules, the parent's among them, ADR 0016 §7),
    or None when the call is not a declared child's. The name is the child's alias, as the runtime names a child's agent."""
    name = (call.get("agent") or {}).get("name")
    agents = (ir.get("children") or {}).get("agents") or {}
    if not isinstance(name, str) or name not in agents:
        return None
    table = agents[name].get("tools")
    if not isinstance(table, dict):
        raise TypeError(f"child {name!r} tool table is not a mapping")
    return table


def _judge_table(
    table: dict[str, list[dict[str, Any]]], call: dict[str, Any], floor: tuple[str, str] | None
) -> tuple[str, str] | None:
    """The most severe verdict `table`'s rules for the call's tool give, over `floor`; None when none fires."""
    fired = floor
    for rule in table.get(call["tool"], []):
        try:
            if rule["then"] not in _SEVERITY:
                raise ValueError(f"then {rule['then']!r} is not a verdict")
            if not _fires(rule["when"], call):
                continue
            candidate = (rule["then"], rule["reason"])
        except Exception as error:  # any failure to evaluate a rule fails closed
            candidate = ("deny", f"rule error: {error}")
        if fired is None or _SEVERITY[candidate[0]] > _SEVERITY[fired[0]]:
            fired = candidate
    return fired


def verdict(ir: dict[str, Any], call: dict[str, Any], now: Any, current_epoch: int) -> dict[str, str]:
    """`{"verdict": auto|parent|human|deny, "reason"}` for `call` under `ir` at `now`.

    A declared child's call is judged by the parent's rules and by the child's own table, the stricter verdict
    standing; a tie keeps the parent's (the same rule loom-code's governor applies, `judge`)."""
    lease = ir["lease"]
    try:
        expired = _instant(now) >= _instant(lease["expires_at"])
        revoked = lease["epoch"] < current_epoch
    except (KeyError, TypeError, ValueError) as error:
        return _out("deny", f"lease unreadable: {error}")
    if expired:
        return _out("deny", "lease expired")
    if revoked:
        return _out("deny", "epoch revoked")

    floor = _spawn_floor(ir, call)
    try:
        child = _child_table(ir, call)
    except TypeError as error:
        return _out("deny", f"child table unreadable: {error}")
    fired = _judge_table(ir.get("tools", {}), call, floor)
    if child is not None:
        own = _judge_table(child, call, floor)
        if own is not None and (fired is None or _SEVERITY[own[0]] > _SEVERITY[fired[0]]):
            fired = own

    if fired is None:
        return _out("auto", "no rule fires")
    return _out(fired[0], fired[1])

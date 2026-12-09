"""The verdict over one tool call against a policy IR (goal #17, the wire's one function).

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


def verdict(ir: dict[str, Any], call: dict[str, Any], now: Any, current_epoch: int) -> dict[str, str]:
    """`{"verdict": auto|parent|human|deny, "reason"}` for `call` under `ir` at `now`."""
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

    fired: tuple[str, str] | None = None
    for rule in ir.get("tools", {}).get(call["tool"], []):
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

    if fired is None:
        return _out("auto", "no rule fires")
    return _out(fired[0], fired[1])

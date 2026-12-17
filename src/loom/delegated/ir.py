"""Compile a bundle's coding capability into the policy IR (ADR 0016).

Loom compiles the policy and stays the reference: the IR is what a delegated runtime
enforces, stamped with the bundle's revision and the hash of its canonical JSON, so a
stale IR can be told from the bundle it came from. A tool rule only tightens: a child's
rules are the parent's plus its own, never fewer (`tighten_only`).

The children block is `translate_children`'s output over each child's own file (`core.compose.compose_child`),
so a child's tool rules and approval floor reach the policy; a child field the runtime cannot honor is refused.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from lark import Tree

from ..contracts.bundle import Bundle, ToolRule
from ..contracts.cel import compile_cel

IR_VERSION = 1

# The escapes CEL defines in a non-raw string literal (`\\ \' \" \` \? \a \b \f \n \r \t \v`), and the
# forms with a fixed digit count: `\xHH`, `\uHHHH`, `\UHHHHHHHH`, and octal `\ooo`.
_SIMPLE_ESCAPES = frozenset("\\'\"`?abfnrtv")
_DIGITS = {"x": 2, "u": 4, "U": 8}
_OCTAL = frozenset("01234567")
_QUOTES = frozenset("'\"")
_PREFIXES = frozenset({"r", "b", "rb", "br"})

# A spawn is a call to the runtime's subagent tool; it names the child by the alias in
# `children.agents`, under `agent` (the shape OpenCode's subagent tool uses).
SPAWN_TOOL = "subagent"
SPAWN_ALIAS_FIELD = "agent"


def canonical_bundle_json(bundle: Bundle) -> str:
    """The bundle as sorted, compact JSON: the text its `hash` is taken over."""
    return json.dumps(bundle.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))


def _scan_string(expr: str, start: int, raw: bool) -> tuple[int, str | None]:
    """The index after the string literal opened at `start`, and the first escape it spells that CEL does not
    define (None when all are valid). A raw string takes any text; its escaped quote does not end it."""
    quote = expr[start]
    delim = quote * 3 if expr.startswith(quote * 3, start) else quote
    i = start + len(delim)
    while i < len(expr):
        if expr.startswith(delim, i):
            return i + len(delim), None
        if expr[i] != "\\":
            i += 1
        elif raw:
            i += 2
        elif expr[i + 1 : i + 2] in _SIMPLE_ESCAPES:
            i += 2
        elif expr[i + 1 : i + 2] in _DIGITS:
            width = _DIGITS[expr[i + 1]]
            digits = expr[i + 2 : i + 2 + width]
            if len(digits) != width or not all(c in "0123456789abcdefABCDEF" for c in digits):
                return i, f"escape \\{expr[i + 1]} needs {width} hex digits"
            i += 2 + width
        elif expr[i + 1 : i + 2] in _OCTAL:
            digits = expr[i + 1 : i + 4]
            if len(digits) != 3 or not all(c in _OCTAL for c in digits):
                return i, "an octal escape needs three octal digits"
            i += 4
        else:
            return i, f"escape \\{expr[i + 1 : i + 2]} is not a CEL escape"
    return len(expr), None


def _string_escape_error(expr: str) -> str | None:
    """The first string-literal escape in `expr` that CEL does not define, or None."""
    i = 0
    while i < len(expr):
        ch = expr[i]
        if ch in _QUOTES:
            i, error = _scan_string(expr, i, raw=False)
        elif ch.isalpha() or ch == "_":
            j = i
            while j < len(expr) and (expr[j].isalnum() or expr[j] == "_"):
                j += 1
            word = expr[i:j].lower()
            if j < len(expr) and expr[j] in _QUOTES and word in _PREFIXES:
                i, error = _scan_string(expr, j, raw="r" in word)
            else:
                i, error = j, None
        else:
            i, error = i + 1, None
        if error is not None:
            return error
    return None


def _method_matches(node: object) -> bool:
    """True when the parsed CEL calls `matches` in the method form `x.matches(re)`: only the global
    `matches(x, re)` is RE2 in both engines (the TypeScript one reads the method as something else)."""
    if not isinstance(node, Tree):
        return False
    if node.data == "member_dot_arg" and len(node.children) == 3 and str(node.children[1]) == "matches":
        return True
    return any(_method_matches(child) for child in node.children)


def refuse_engine_divergence(rule: ToolRule) -> None:
    """Refuse a tool rule whose `when` the two engines would read differently (ADR 0016): the method form of
    `matches`, or a string escape CEL does not define. Raises `ValueError` naming the rule's `when`."""
    if _method_matches(compile_cel(rule.when)):
        raise ValueError(
            f"tool rule {rule.when!r} calls matches() as a method: write matches(x, re), the one form both engines read as RE2"
        )
    error = _string_escape_error(rule.when)
    if error is not None:
        raise ValueError(f"tool rule {rule.when!r} has {error}: CEL defines no such escape")


def _tools(tools: Mapping[str, list[ToolRule]] | None) -> dict[str, list[dict[str, Any]]]:
    for rules in (tools or {}).values():
        for rule in rules:
            refuse_engine_divergence(rule)
    return {
        tool: [rule.model_dump(mode="json") for rule in rules]
        for tool, rules in (tools or {}).items()
    }


def _children(bundle: Bundle, method: str, base_dir: Path | None) -> dict[str, Any]:
    """The `children` block with each child's own tool rules and approval floor for `method`, as the child's file
    composes them (`core.compose.compose_child`): a child's table is the parent's rules plus its own (ADR 0016 §7)."""
    from ..core.compose import compose_child  # lazy: core imports this module
    from .children import translate_children

    if bundle.agents.children and base_dir is None:
        raise ValueError(f"bundle {bundle.name!r} declares children: name the folder their bundle files sit in")
    rules: dict[str, dict[str, list[ToolRule]]] = {}
    floors: dict[str, str | None] = {}
    for alias, ref in bundle.agents.children.items():
        own = compose_child(alias, ref, base_dir).own  # base_dir is set whenever a child is declared (above)
        rules[alias] = tool_rules_of(own)
        floors[alias] = next((c.approval.value for c in own.capabilities if c.method == method), None)
    return translate_children(bundle, method=method, child_rules=rules, child_approval=floors)


def tool_rules_of(bundle: Bundle) -> dict[str, list[ToolRule]]:
    """A bundle's tool rules merged over its capabilities, the view `translate_children` and
    the load-time `tighten_only` both compare (a tool's rules keep their capability order)."""
    merged: dict[str, list[ToolRule]] = {}
    for capability in bundle.capabilities:
        for tool, rules in (capability.tools or {}).items():
            for rule in rules:
                refuse_engine_divergence(rule)
            merged.setdefault(tool, []).extend(rules)
    return merged


def tighten_only(parent: Mapping[str, list[ToolRule]] | None, child: Mapping[str, list[ToolRule]] | None) -> None:
    """Refuse a child whose tool rules drop any of the parent's (ADR 0016: tighten-only).

    Raises `ValueError` naming the tool and how many parent rules the child dropped. A child
    may add rules; the child's effective rules are the parent's plus its own.
    """
    for tool, parent_rules in (parent or {}).items():
        child_rules = (child or {}).get(tool, [])
        dropped = [rule for rule in parent_rules if rule not in child_rules]
        if dropped:
            raise ValueError(
                f"child drops {len(dropped)} parent rule(s) on tool {tool!r}: a child's tool "
                "rules must contain the parent's"
            )


def compile_ir(
    bundle: Bundle, method: str, *, lease: dict[str, Any], loom: dict[str, Any], base_dir: Path | None = None
) -> dict[str, Any]:
    """The policy IR for the capability `method` of `bundle`.

    `lease` is `{"id", "epoch", "expires_at"}`, `loom` is `{"url", "adapter", "token_env"}`;
    both are the runtime's to hold and are copied as given. `base_dir` is the folder of the bundle's
    own file: a declared child resolves beside it, and its rules and floor are compiled in.
    """
    capability = next((c for c in bundle.capabilities if c.method == method), None)
    if capability is None:
        raise ValueError(f"bundle {bundle.name!r} declares no capability {method!r}")
    canonical = canonical_bundle_json(bundle)
    return {
        "ir_version": IR_VERSION,
        "bundle": {
            "name": bundle.name,
            "revision": bundle.revision,
            "hash": "sha256:" + hashlib.sha256(canonical.encode()).hexdigest(),
        },
        "capability": {"method": capability.method, "approval": capability.approval.value},
        "tools": _tools(capability.tools),
        "children": _children(bundle, method, base_dir),
        "budget": {
            "max_calls": bundle.limits.max_calls,
            "max_tokens": bundle.limits.max_tokens,
        },
        "lease": dict(lease),
        "loom": dict(loom),
        "inference": {"provider": bundle.inference.provider, "model": bundle.inference.model},
    }

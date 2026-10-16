"""``compute_margin`` — the distance from a measure's value to an objective's
threshold.

Pure, and deliberately narrow: `condition` must be exactly one `m.<name> OP
literal` comparison, `OP` one of ``<``,``<=``,``>``,``>=`` — anything else
(``==``/``!=``, a compound `&&`/`||`, arithmetic, two measures, a non-numeric
literal) returns ``None``. The result is `threshold - value`; it is never
normalized per `OP`'s direction, so the caller still needs `OP` to know which
sign passes.

Its own tiny walk over the already-parsed CEL tree, not a second
`safety/evaluator.py`-style evaluator — never binds or evaluates the
condition, only recognizes one shape. Reuses `contracts.cel.compile_cel` for
parsing but duplicates its private `_root_ident`'s minimal root-walk rather
than importing it (out of this unit's scope to touch).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from lark import Token, Tree

from ..contracts.cel import compile_cel
from ..util.cel_lock import CEL_COMPILE_LOCK

_COMPARISON_OPS = frozenset({"relation_lt", "relation_le", "relation_gt", "relation_ge"})
_NUMERIC_LITERAL_TYPES = frozenset({"INT_LIT", "UINT_LIT", "FLOAT_LIT"})


def _strip(node: Tree | Token) -> Tree | Token:
    """Descend through every single-child wrapper rule — CEL's
    precedence-climbing chain (`relation -> addition -> multiplication ->
    unary -> member -> primary -> ...`) collapses a bare operand down to its
    simplest node this way; a real binary/unary operator always leaves more
    than one child behind, which stops the descent."""
    while isinstance(node, Tree) and len(node.children) == 1:
        node = node.children[0]
    return node


def _root_is_m(node: Tree | Token) -> bool:
    # Deliberately not `_strip(node)` first: that descends straight through
    # a single-child `ident` to its bare `Token`, past the very node this
    # walk needs to inspect -- same reason `contracts.cel._root_ident` does
    # its own descent by hand instead of a generic single-child unwrap.
    while isinstance(node, Tree):
        if node.data == "ident" and node.children:
            return str(node.children[0]) == "m"
        if len(node.children) == 1:
            node = node.children[0]
            continue
        return False
    return False


def _operand(node: Tree | Token) -> tuple[str, str | float] | None:
    """One relation operand, stripped to its simplest form: ``("measure",
    name)`` for a bare ``m.<name>``, ``("literal", value)`` for a bare
    numeric literal, or ``None`` for anything else — an arithmetic
    expression, a second measure, `m["x"]` index form, a string/bool/null
    literal."""
    node = _strip(node)
    if isinstance(node, Token):
        if node.type == "FLOAT_LIT":
            try:
                return ("literal", float(str(node)))
            except ValueError:
                return None
        if node.type in ("INT_LIT", "UINT_LIT"):
            text = str(node)[:-1] if node.type == "UINT_LIT" else str(node)
            try:
                return ("literal", float(int(text, 0)))
            except ValueError:
                return None
        return None
    if isinstance(node, Tree) and node.data == "member_dot" and len(node.children) == 2:
        receiver, name = node.children
        if _root_is_m(receiver):
            return ("measure", str(name))
    return None


def compute_margin(condition: str, measures: Mapping[str, Any]) -> float | None:
    """``threshold - value`` when ``condition`` is exactly one ``m.<name> OP
    literal`` / ``literal OP m.<name>`` comparison (``OP`` one of ``<``,
    ``<=``, ``>``, ``>=``) and the measure it names is present in
    ``measures`` with a numeric (non-bool) value; ``None`` otherwise —
    including when the named measure is absent (it had no data, or the
    caller never included it) or its value isn't numeric (a `group_by`
    map, a string, ...). ``measures`` is plain JSON-safe values, never the
    `NO_DATA` sentinel — a caller passes only the measures it already knows
    are concrete.
    """
    # Every runtime compile site takes `CEL_COMPILE_LOCK` around `.compile()`
    # (`util/cel_lock.py` module docstring) --
    # `compile_cel` itself does not take it, so this call site must. Without the
    # lock this races every other module's `celpy.Environment().compile()` on the
    # shared class-level Lark parser (ADR 0003 §8).
    with CEL_COMPILE_LOCK:
        tree = compile_cel(condition)
    node = _strip(tree)
    if not (isinstance(node, Tree) and node.data == "relation" and len(node.children) == 2):
        return None
    op_node, right = node.children
    if not (
        isinstance(op_node, Tree) and op_node.data in _COMPARISON_OPS and len(op_node.children) == 1
    ):
        return None
    left = _operand(op_node.children[0])
    right_operand = _operand(right)
    if left is None or right_operand is None:
        return None
    if {left[0], right_operand[0]} != {"measure", "literal"}:
        return None
    literal = left[1] if left[0] == "literal" else right_operand[1]
    name = left[1] if left[0] == "measure" else right_operand[1]
    value = measures.get(name)  # type: ignore[arg-type]
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(literal) - float(value)

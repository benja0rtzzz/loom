"""Partial CEL→SQL narrowing compiler — allowed to say "I don't know".

**SQL narrows, CEL decides** (ADR 0004, decided — do not relitigate):
celpy (`loom.storage.rollup.row_matches`) always renders the final verdict on
every row that comes back; a fragment is emitted here only when it is provably
a *superset* of the CEL's own verdict — every row CEL would accept is
guaranteed to satisfy the SQL. A shape this compiler cannot prove falls
through (`None`, no narrowing) to a wider scan, never a wrong number — see
`_compile` for which shapes are supported and why each is a valid superset.

The measure ``window`` and calendar ``period`` are not compiled here: each is a
`MeasureSpec` property over the ``timestamp`` column, not part of the row CEL at
all, so the measures engine applies them directly.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

import celpy
from lark import Token, Tree

from ..contracts.cel import refuse_matches_if_unavailable
from ..util.cel_lock import CEL_COMPILE_LOCK

# The row-activation columns `row_matches` binds (rollup.py) that are also real,
# indexed columns on the observations table. `fields` is handled via generated
# columns; nothing else in the activation is pushable.
_PUSHABLE_COLUMNS = frozenset({"type", "source", "id"})

_INT_RE = re.compile(r"-?\d+")
_FLOAT_RE = re.compile(r"-?\d+\.\d+(?:[eE][+-]?\d+)?")

_ENV = celpy.Environment()


@dataclass(frozen=True)
class SqlNarrowing:
    """A WHERE fragment (with ``?`` placeholders) + its bound params."""

    where: str
    params: tuple[object, ...]


def _unwrap(node: object) -> object:
    """Descend the precedence-climbing chain of single-child wrapper rules to the
    first structurally interesting node (same trick as `contracts.cel._root_ident`)."""
    while (
        isinstance(node, Tree)
        and len(node.children) == 1
        and node.data not in ("literal", "member_dot", "ident")
    ):
        node = node.children[0]
    return node


def _column_ref(node: object, generated_columns: Mapping[str, str]) -> str | None:
    """Resolve a side of a comparison to a quoted SQL column, or None.

    Accepts a bare pushable ident (``type``/``source``/``id``) or a static
    ``fields.<path>`` chain whose path has a generated column.
    """
    node = _unwrap(node)
    if isinstance(node, Tree) and node.data == "ident" and node.children:
        name = str(node.children[0])
        return f'"{name}"' if name in _PUSHABLE_COLUMNS else None
    # member_dot chain: walk down to the root ident, collecting attribute names.
    attrs: list[str] = []
    while isinstance(node, Tree) and node.data == "member_dot" and len(node.children) == 2:
        attrs.append(str(node.children[1]))
        node = _unwrap(node.children[0])
    if isinstance(node, Tree) and node.data == "ident" and node.children and attrs:
        if str(node.children[0]) == "fields":
            path = ".".join(reversed(attrs))
            col = generated_columns.get(path)
            return f'"{col}"' if col else None
    return None


def _literal(node: object) -> tuple[object] | None:
    """Resolve a side to a bindable literal value, or None.

    Returns a 1-tuple so a legitimate None/False value can't be confused with
    "not a literal". Conservative on purpose: any string literal with an escape,
    prefix, or triple quote falls through rather than risk mis-decoding.
    """
    node = _unwrap(node)
    if not (isinstance(node, Tree) and node.data == "literal" and node.children):
        return None
    tok = node.children[0]
    if not isinstance(tok, Token):
        return None
    s = str(tok)
    if s in ("true", "false"):
        return (s == "true",)
    if _FLOAT_RE.fullmatch(s):
        return (float(s),)
    if _INT_RE.fullmatch(s):
        return (int(s),)
    if len(s) >= 2 and s[0] in "'\"" and s[-1] == s[0]:
        if "\\" in s or s.startswith(("'''", '"""')):
            return None
        return (s[1:-1],)
    return None  # null, bytes, r"..."-prefixed, uint suffix, ... — not worth the risk


def _comparison(
    op_rule: str, left: object, right: object, generated_columns: Mapping[str, str]
) -> SqlNarrowing | None:
    op = "=" if op_rule == "relation_eq" else "!="
    for col_side, lit_side in ((left, right), (right, left)):
        col = _column_ref(col_side, generated_columns)
        lit = _literal(lit_side)
        if col is not None and lit is not None:
            return SqlNarrowing(f"{col} {op} ?", (lit[0],))
    return None


def _compile(node: object, generated_columns: Mapping[str, str]) -> SqlNarrowing | None:
    if not isinstance(node, Tree):
        return None
    if node.data == "conditionaland" and len(node.children) == 2:
        left = _compile(node.children[0], generated_columns)
        right = _compile(node.children[1], generated_columns)
        if left and right:
            return SqlNarrowing(f"({left.where} AND {right.where})", left.params + right.params)
        return left or right  # dropping an un-compilable conjunct only widens
    if node.data == "conditionalor" and len(node.children) == 2:
        left = _compile(node.children[0], generated_columns)
        right = _compile(node.children[1], generated_columns)
        if left and right:
            return SqlNarrowing(f"({left.where} OR {right.where})", left.params + right.params)
        return None  # dropping an OR branch would NARROW — forbidden
    if node.data == "relation" and len(node.children) == 2:
        # celpy's grammar parks the operator as `relation(<op>(left), right)`.
        op_node, right = node.children
        if (
            isinstance(op_node, Tree)
            and op_node.data in ("relation_eq", "relation_ne")
            and len(op_node.children) == 1
        ):
            return _comparison(op_node.data, op_node.children[0], right, generated_columns)
        return None  # <, <=, >, >=, in — ordering/membership are not pushed in v0
    if len(node.children) == 1:
        return _compile(node.children[0], generated_columns)
    return None  # unary_not, macros, arithmetic, ternary, ... — fall through


def narrow(expr: str | None, generated_columns: Mapping[str, str] | None = None) -> SqlNarrowing | None:
    """Compile a measure ``filter``/``of`` CEL into a narrowing WHERE fragment.

    ``None`` means "I don't know" — the caller scans the (time-windowed) log and
    lets celpy decide every row. Never treat the fragment as the verdict.
    """
    if expr is None:
        return None
    # Only `.compile()` needs the process-wide lock (util/cel_lock.py)
    # — the tree-walk in `_compile` below touches no celpy-shared state.
    with CEL_COMPILE_LOCK:
        ast = _ENV.compile(expr)
    # This compile bypasses `contracts/cel.py::compile_cel` (its own
    # `Environment`), so it calls the shared `matches()`-availability check
    # directly (ADR 0012 §2) rather than skip it — see that function's docstring
    # for why every compile site calls it explicitly.
    refuse_matches_if_unavailable(ast, expr)
    return _compile(ast, generated_columns or {})

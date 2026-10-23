"""CEL frontend used at config-load time — the "compile before run" check.

The full evaluator + activation context live with the safety pipeline (ADR 0003);
this is only the parser-side concern the *schema* needs: pull the measure references
out of a condition so the loader can prove every ``m.<name>`` resolves to a declared
measure. One parser, shared with the future evaluator.
"""

from __future__ import annotations

from collections.abc import Collection

import celpy
from celpy.celparser import CELParseError
from celpy.evaluation import Activation
from lark import Token, Tree


def _re2_importable() -> bool:
    """Whether `re2` (google-re2, the only implementation CEL's `matches()` has)
    can be imported here. Checked by *importability*, never by platform name
    (ADR 0012 §2) -- any host missing the compiled extension gets the same
    refusal, iOS or not.
    """
    try:
        import re2  # noqa: F401
    except ImportError:
        return False
    return True


def _calls_matches(node: object) -> bool:
    """True if the parsed CEL tree calls `matches(...)` anywhere, in either
    grammar spelling: the method form `<recv>.matches(x)` (`member_dot_arg`:
    receiver, IDENT, args) and the free-function form `matches(a, b)`
    (`ident_arg`: IDENT, args -- no receiver). Bounced (Craft 5/10): the
    method-only check let `matches("abc", "a.c")` compile clean with re2
    hidden, then raise `CELEvalError` at runtime -- the load-then-crash the
    DoD forbids. No receiver/root scoping is needed for either shape: any
    occurrence means the expression needs `re2` to evaluate."""
    if not isinstance(node, Tree):
        return False
    if (
        node.data == "member_dot_arg"
        and len(node.children) == 3
        and str(node.children[1]) == "matches"
    ):
        return True
    if (
        node.data in ("ident_arg", "dot_ident_arg")
        and len(node.children) >= 1
        and str(node.children[0]) == "matches"
    ):
        return True
    return any(_calls_matches(child) for child in node.children)


def refuse_matches_if_unavailable(tree: Tree, expr: str) -> None:
    """Raise ``ValueError`` when `expr` calls CEL's `matches()` and `re2` isn't
    importable here (ADR 0012 §2).

    Every CEL string load-validates through `compile_cel` (directly, or via
    `measure_refs` below) below, which calls this -- so bundle load (every
    Objective/Capability condition, `extra_condition`, `NotifyRule.when`,
    measure `filter`/`of`) and the three runtime evaluators that re-parse the
    same condition before evaluating it (safety/evaluator.py, safety/gate.py,
    safety/notify.py, all via their own `measure_refs()` call) get the refusal
    for free. Two runtime compile sites never call `measure_refs`/`compile_cel`
    at all -- storage/rollup.py and safety/pushdown.py compile a measure's
    `filter`/`of` CEL directly against their own `Environment` for the row-level
    predicate/pushdown paths -- so they call this function directly, right after
    their own `.compile()`. There is no single function already on 100% of
    `.compile()` call sites (six independent `Environment`s across the module),
    so the check itself lives in exactly one place and every site calls it,
    rather than reimplementing it six times.
    """
    if _calls_matches(tree) and not _re2_importable():
        raise ValueError(
            f"CEL expression {expr!r} calls matches(), which needs google-re2 -- "
            "not installed here"
        )


def compile_cel(expr: str) -> Tree:
    """Parse + syntax-check a CEL string; raises ``ValueError`` on malformed input
    or on a `matches()` call this host can't run (re2 not importable)."""
    try:
        tree = celpy.Environment().compile(expr)
    except CELParseError as e:
        raise ValueError(f"invalid CEL expression {expr!r}: {e}") from e
    refuse_matches_if_unavailable(tree, expr)
    return tree


def _chain(node: object) -> tuple[tuple[str, ...], bool] | None:
    """`a.b.c` as `(("a", "b", "c"), absolute)` when `node` is a name followed only by `.field`
    selections, else None. Descends the precedence-climbing chain of single-child wrapper rules
    (expr -> conditionalor -> ... -> member -> primary -> ident); a node with several children is a
    real (sub-)expression, not a name, so it isn't statically resolvable. A leading dot (`.a`,
    `dot_ident`) names the same top-level name as `a`, except that no macro loop variable shadows
    it (`absolute`)."""
    names: list[str] = []
    while isinstance(node, Tree):
        if node.data == "member_dot" and len(node.children) == 2:
            names.append(str(node.children[1]))
            node = node.children[0]
        elif node.data in ("ident", "dot_ident") and node.children:
            names.append(str(node.children[0]))
            return tuple(reversed(names)), node.data == "dot_ident"
        elif len(node.children) == 1:
            node = node.children[0]
        else:
            return None
    return None


def _root_ident(node: object) -> str | None:
    """The name of a bare name (`a` or `.a`), else None."""
    chain = _chain(node)
    return chain[0][0] if chain is not None and len(chain[0]) == 1 else None


# CEL macros that rebind their first arg as a loop variable over the receiver's
# elements: `<recv>.<macro>(var, body...)`. `has(...)` takes no receiver and binds
# nothing, so it's not in this set.
_BINDING_MACROS = {"all", "exists", "exists_one", "map", "filter"}


def _macro(node: Tree) -> tuple[object, str | None, list[object]] | None:
    """`(receiver, loop variable, body expressions)` of a binding-macro call, else None.
    The receiver is evaluated in the *current* (unshadowed) scope; only the bodies see
    the loop var."""
    if node.data == "member_dot_arg" and len(node.children) == 3:
        receiver, macro_name, exprlist = node.children
        if str(macro_name) in _BINDING_MACROS and isinstance(exprlist, Tree):
            return receiver, _root_ident(exprlist.children[0]), exprlist.children[1:]
    return None


def _walk(node: object, path: tuple[str, ...], bound: frozenset[str], refs: set[str]) -> None:
    if not isinstance(node, Tree):
        return
    if (macro := _macro(node)) is not None:
        # A bundle-level `m` stays the measures namespace right up until the macro's
        # own argument list.
        receiver, loop_var, bodies = macro
        _walk(receiver, path, bound, refs)
        body_bound = bound | {loop_var} if loop_var else bound
        for body in bodies:
            _walk(body, path, body_bound, refs)
        return
    if node.data in ("member_dot", "member_index") and node.children:
        chain = _chain(node.children[0])
        if chain is not None and chain[0] == path and (chain[1] or path[0] not in bound):
            if node.data == "member_dot":
                refs.add(str(node.children[1]))
            else:
                for tok in node.children[1].scan_values(lambda v: isinstance(v, Token)):
                    s = str(tok)
                    if s[:1] in ("'", '"'):
                        refs.add(s.strip("'\""))
    for child in node.children:
        _walk(child, path, bound, refs)


def path_refs(expr: str, path: tuple[str, ...]) -> set[str]:
    """Static names accessed directly off `path` (`("action", "params")` reads `action.params.x`
    and `action.params["x"]`), by the rules of `measure_refs`: a dynamic index is skipped, a
    macro loop variable that rebinds the path's root shadows it, and a leading dot (`.m.x`) is
    the same name as `m.x`."""
    refs: set[str] = set()
    _walk(compile_cel(expr), path, frozenset(), refs)
    return refs


def measure_refs(expr: str, root: str = "m") -> set[str]:
    """Static names accessed off ``root`` — both ``m.foo`` and ``m["foo"]``.

    Dynamic index access (``m[somevar]``) is unresolvable and intentionally skipped;
    only statically-knowable references are checked at load. A CEL macro that rebinds
    ``root`` as its own loop variable — e.g. ``[...].exists(m, m.status=='active')``,
    also ``.map``/``.filter``/``.all``/``.exists_one`` — shadows it for the macro body,
    so those inner accesses are correctly excluded (they read the loop item, not the
    ``root`` namespace). A grouped-measure quantifier like ``m.x.all(k, m.x[k] <= 0.9)``
    still resolves the outer ``m.x``; the inner index ``m.x[k]`` is a compound (non-bare)
    receiver already skipped above, and the macro var ``k`` is excluded regardless.
    """
    return path_refs(expr, (root,))


# Everything celpy resolves with no activation: its type names (`int`, `string`, ...), its
# functions and methods (`size`, `startsWith`, ...) and the `has`/`dyn` forms it handles
# itself. Read off celpy, never restated, so a celpy upgrade moves it.
_FUNCTIONS = {n: f for n, f in Activation().functions.items() if n[:1].isalpha()}
_BUILTINS = frozenset(_FUNCTIONS) | {"has", "dyn"}
_TYPE_NAMES = frozenset(n for n, f in _FUNCTIONS.items() if isinstance(f, type))


def _sole(node: object, data: str) -> Tree | None:
    """The `data` node a chain of single-child wrapper rules leads to, else None."""
    while isinstance(node, Tree):
        if node.data == data:
            return node
        if len(node.children) != 1:
            return None
        node = node.children[0]
    return None


def _is_type_comparison(node: Tree, bound: frozenset[str]) -> Tree | None:
    """For `type(x) == int` (or `!=`, either way round): the side that is the `type(...)` call.
    A type name such as `int` or `timestamp` is a value only there; anywhere else a bare one
    is a variable the bundle forgot to bind (`timestamp > 1` on a row compares a type)."""
    # celpy parses `a == b` as `relation(relation_eq(a), b)`: the operator wraps its left operand.
    if node.data != "relation" or len(node.children) != 2:
        return None
    marker, right = node.children
    if not (isinstance(marker, Tree) and marker.data in ("relation_eq", "relation_ne") and len(marker.children) == 1):
        return None
    left = marker.children[0]
    for typed, other in ((left, right), (right, left)):
        call = _sole(other, "ident_arg")
        if (
            call is not None
            and str(call.children[0]) == "type"
            and (name := _root_ident(typed)) in _TYPE_NAMES
            and name not in bound
        ):
            return other
    return None


def _names(node: object, bound: frozenset[str], variables: set[str], calls: set[str]) -> None:
    if not isinstance(node, Tree):
        return
    if (macro := _macro(node)) is not None:
        receiver, loop_var, bodies = macro
        _names(receiver, bound, variables, calls)
        for body in bodies:
            _names(body, bound | {loop_var} if loop_var else bound, variables, calls)
        return
    if (call_side := _is_type_comparison(node, bound)) is not None:
        _names(call_side, bound, variables, calls)
        return
    if node.data in ("ident", "dot_ident") and node.children:
        if node.data == "dot_ident" or str(node.children[0]) not in bound:
            variables.add(str(node.children[0]))
        return
    if node.data in ("ident_arg", "dot_ident_arg") and node.children:
        calls.add(str(node.children[0]))
    elif node.data == "member_dot_arg" and len(node.children) >= 2:
        calls.add(str(node.children[1]))
    for child in node.children:
        _names(child, bound, variables, calls)


def unbound_names(expr: str, bound: Collection[str]) -> list[str]:
    """What `expr` reads that an evaluator binding exactly `bound` could not fill, sorted:
    a variable outside `bound` (a macro's loop variable aside, and a type name compared with
    `type(...)`), spelled bare, or a function or method celpy does not have, spelled `name()`. The load-time half of the pair whose
    runtime half is the evaluator's own activation (`contracts/bindings.py` holds both
    sides' names), so a reference no activation fills is refused at load rather than
    raised on the first cycle."""
    variables: set[str] = set()
    calls: set[str] = set()
    _names(compile_cel(expr), frozenset(), variables, calls)
    return sorted(
        (variables - set(bound)) | {f"{c}()" for c in calls - _BUILTINS - _BINDING_MACROS}
    )

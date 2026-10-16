"""CEL frontend used at config-load time — the "compile before run" check.

The full evaluator + activation context live with the safety pipeline (ADR 0003);
this is only the parser-side concern the *schema* needs: pull the measure references
out of a condition so the loader can prove every ``m.<name>`` resolves to a declared
measure. One parser, shared with the future evaluator.
"""

from __future__ import annotations

import celpy
from celpy.celparser import CELParseError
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
        node.data == "ident_arg"
        and len(node.children) == 2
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


def _root_ident(node: object) -> str | None:
    # Descend the precedence-climbing chain of single-child wrapper rules (expr ->
    # conditionalor -> ... -> member -> primary -> ident) to a bare ident's name. Any
    # node with more than one child means the subtree is a real (sub-)expression, not a
    # bare identifier, so it isn't statically resolvable and we give up (return None).
    while isinstance(node, Tree):
        if node.data == "ident" and node.children:
            return str(node.children[0])
        if len(node.children) == 1:
            node = node.children[0]
            continue
        return None
    return None


# CEL macros that rebind their first arg as a loop variable over the receiver's
# elements: `<recv>.<macro>(var, body...)`. `has(...)` takes no receiver and binds
# nothing, so it's not in this set.
_BINDING_MACROS = {"all", "exists", "exists_one", "map", "filter"}


def _walk(node: object, root: str, bound: frozenset[str], refs: set[str]) -> None:
    if not isinstance(node, Tree):
        return
    if node.data == "member_dot_arg" and len(node.children) == 3:
        receiver, macro_name, exprlist = node.children
        if str(macro_name) in _BINDING_MACROS and isinstance(exprlist, Tree):
            # The receiver is evaluated in the *current* (unshadowed) scope; only the
            # macro body sees the loop var bound — so a bundle-level `m` stays the
            # measures namespace right up until the macro's own argument list.
            _walk(receiver, root, bound, refs)
            loop_var = _root_ident(exprlist.children[0])
            body_bound = bound | {loop_var} if loop_var else bound
            for body in exprlist.children[1:]:
                _walk(body, root, body_bound, refs)
            return
    if root not in bound:
        if node.data == "member_dot":
            if _root_ident(node.children[0]) == root:
                refs.add(str(node.children[1]))
        elif node.data == "member_index":
            if _root_ident(node.children[0]) == root:
                for tok in node.children[1].scan_values(lambda v: isinstance(v, Token)):
                    s = str(tok)
                    if s[:1] in ("'", '"'):
                        refs.add(s.strip("'\""))
    for child in node.children:
        _walk(child, root, bound, refs)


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
    refs: set[str] = set()
    _walk(compile_cel(expr), root, frozenset(), refs)
    return refs

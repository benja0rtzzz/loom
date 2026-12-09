"""What each place a bundle writes an expression binds: the one table.

An expression a bundle carries is read by one evaluator that fills a fixed set of names
(an activation). The evaluator builds its activation from the entry here and the load
check reads the same entry, so the names the schema allows and the names the runtime
fills are one list: a name outside it is refused at load, and an evaluator that binds
one more or one fewer raises on its first call (ADR 0007 §7: what loads runs). The
vocabulary of each entry is ADR 0003 §2 (capability conditions), ADR 0004 (measures),
ADR 0010 §6 (notifications).
"""

from __future__ import annotations

import re
import string
from dataclasses import dataclass
from typing import Any

import celpy

from .cel import unbound_names


@dataclass(frozen=True)
class Binding:
    """One evaluation site and the names its evaluator fills."""

    site: str
    names: frozenset[str]

    def refuse_unbound(self, expr: str) -> None:
        """Load check: raise `ValueError` naming everything `expr` reads that this site's
        evaluator does not fill. Raises `ValueError` on malformed CEL too."""
        unbound = unbound_names(expr, self.names)
        if unbound:
            raise ValueError(
                f"{self.site} {expr!r} reads {unbound}, which its evaluator does not "
                f"bind (it binds {sorted(self.names)})"
            )

    def refuse_unbound_template(self, template: str) -> list[str]:
        """Load check for a `str.format` template: raise `ValueError` for malformed syntax (an
        unbalanced brace), a conversion or format spec (`template_fields`), or a replacement field
        rooted in a name this site does not fill (`{}`, `{0}`, `{status.x}`). Returns every
        field the template fills, for a caller that holds them to more."""
        try:
            fields = template_fields(template)
        except ValueError as e:
            raise ValueError(f"{self.site} {template!r} is not a valid template: {e}") from e
        unbound = sorted({f for f in fields if template_root(f) not in self.names})
        if unbound:
            raise ValueError(
                f"{self.site} {template!r} fills {unbound}, which its renderer does not "
                f"bind (it binds {sorted(self.names)})"
            )
        return fields

    def values(self, **values: Any) -> dict[str, Any]:
        """The evaluator's side: `values` for exactly this site's names, nothing more or
        less (`AssertionError` otherwise: the evaluator and the table drifted)."""
        assert values.keys() == self.names, (
            f"{self.site} binds {sorted(self.names)}, the evaluator gave {sorted(values)}"
        )
        return values

    def activation(self, **values: Any) -> dict[str, Any]:
        """`values`, checked as above, converted for celpy's `evaluate()`."""
        return {name: celpy.json_to_cel(v) for name, v in self.values(**values).items()}


def template_fields(template: str) -> list[str]:
    """Every replacement field of a `str.format` template, the one reader of the grammar (the
    renderer, the load check and the cycle's "does this rule read the output" test share it).
    `ValueError` for malformed syntax, and for a `!conversion` or `:format spec`: what a spec can
    format depends on the type of the value (`{out.count:d}` on an integer field emitted as 3.0
    raises mid-cycle), so a field fills plain."""
    fields: list[str] = []
    for _, field, spec, conversion in string.Formatter().parse(template):
        if field is None:
            continue
        if spec or conversion:
            raise ValueError(
                f"{{{field}}} carries a conversion or format spec; a field fills plain, "
                "as its value's own text"
            )
        fields.append(field)
    return fields


def template_root(field: str) -> str:
    """The name a replacement field starts from: `out` in `out.level` and `out.list[0]`."""
    return re.split(r"[.\[]", field, maxsplit=1)[0]


# A capability condition: the measures (ADR 0004), the engine-supplied `Principal`
# (`actor.*`, never model-sourced), and the proposal being gated (`ActionProposal`:
# `method`, `params`, `rationale`). No `state`, no `now`.
CAPABILITY_CONDITION = Binding("capability condition", frozenset({"m", "actor", "action"}))

# A capability's tool rule `when` (the delegated coding capability, goal #17): the tool being
# called, its input, the calling agent (`name`, `depth`) and the workspace it works in.
TOOL_RULE_WHEN = Binding("tool rule `when`", frozenset({"tool", "input", "agent", "workspace"}))

# An objective condition: the measures alone. No `state`, no `now` (ADR 0003 §9).
OBJECTIVE_CONDITION = Binding("objective condition", frozenset({"m"}))

# A notification trigger: the measures, and the cycle's validated output (`out.*`).
NOTIFICATION_WHEN = Binding("notification `when`", frozenset({"m", "out"}))

# A notification `message` is a `str.format` template, not CEL: it fills `{out.<field>}`.
NOTIFICATION_MESSAGE = Binding("notification `message`", frozenset({"out"}))

# A measure's `filter` and `of`, and the observation API's filter: one stored row (ADR
# 0004 §4). `fields` is the parsed JSON, `unextracted` the field -> reason map of a held
# field (ADR 0001 §8). The other envelope columns (`timestamp`, `tags`, `ingested_at`...)
# are not bound: a window is `window`/`period`, never a row predicate.
MEASURE_ROW = Binding(
    "measure filter", frozenset({"type", "source", "id", "fields", "unextracted"})
)

# The columns of an observation row a measure's `field` or `group_by` may name directly
# (the rest is `fields.<path>`).
MEASURE_COLUMNS = frozenset(
    {"source", "id", "type", "timestamp", "ingested_at", "timestamp_imputed", "raw_ref", "tags"}
)

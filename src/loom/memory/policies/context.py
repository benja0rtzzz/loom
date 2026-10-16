"""Context assembly (the read half) for `tiered` and `rolling_window` memory
(DESIGN.md §7's "assembler is a single swappable component,
bounded by `token_budget`"). The hot window reads `query_observations`; the
`tiered` cold tier reads `rollup_state` -- the statistics compaction already
persists (ADR 0004), rendered with their sample sizes, which `m.<name>`'s
merged value drops. No new aggregation. Hot keeps the budget first, cold fills
what is left (`_cold_lines`).

An omitted `memory:` is the schema's declared default (`TieredMemory`) and
assembles exactly like an explicit one. `summary_buffer`/`entity` and
`retrieval` are refused at load until built; `embed_cold: true`
is refused until built. The warm tier has no schema field and is not built.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence

from ...contracts.bundle import Aggregation, Bundle, RollingWindowMemory, TieredMemory
from ...storage.backend import StorageBackend
from ...storage.rollup import RollupState

__all__ = ["assemble"]

_SELECT = ["timestamp", "source", "type", "fields"]

COLD_HEADER = (
    "Compacted history (cold tier: statistics of observations rolled out of the log, "
    "already folded into m.<name>):"
)
COLD_TRUNCATED = "- (further aggregates omitted: token_budget)"


def _estimate_tokens(text: str) -> int:
    """Chars/4 -- the standard rough English-text ratio. No tokenizer
    dependency for a coarse budget check; not a billing figure."""
    return max(1, len(text) // 4)


def _observation_line(row: Mapping[str, object]) -> str:
    """One observation, readable one-liner -- the projection `Envelope`'s own
    docstring names as the context layer's job ("Readable one-liners are
    projected on demand at the context layer, not frozen here")."""
    return f"- [{row['timestamp']}] {row['type']} ({row['source']}): {row['fields']}"


def _within_budget(lines: Sequence[str], token_budget: int) -> list[str]:
    """Keep lines in order until the running estimate would exceed
    `token_budget` -- the policy's `hot`/`window` count is the other,
    independent bound, already applied via the caller's `limit=`."""
    kept: list[str] = []
    used = 0
    for line in lines:
        cost = _estimate_tokens(line)
        if used + cost > token_budget:
            break
        kept.append(line)
        used += cost
    return kept


def _num(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else repr(value)


def _state_text(state: RollupState, aggregation: Aggregation) -> str | None:
    """One statistic as text labeled by what the row stores, or `None` when it
    holds no value the measures engine would read as data (ADR 0004: empty
    stays no_data) -- a zero-sample sum/avg or a zero-denominator ratio must
    not render as a fabricated 0."""
    base = state.preserve.removesuffix("_per_group")
    n1, n2 = state.value_num, state.value_num2
    if base == "running_count":
        return f"count={_num(n1)}" if n1 else None
    if base in ("running_sum", "running_avg"):
        if not n2:
            return None
        if base == "running_sum":
            return f"sum={_num(n1)} over {_num(n2)} value(s)"
        return f"avg={_num(n1 / n2)} over {_num(n2)} value(s)"
    if base in ("running_min", "running_max"):
        return None if n1 is None else f"{base.removeprefix('running_')}={_num(n1)}"
    if base == "running_ratio":
        return f"ratio={_num(n1 / n2)} ({_num(n1)}/{_num(n2)})" if n2 else None
    if base == "last_value":
        label = aggregation.value if aggregation in (Aggregation.latest, Aggregation.earliest) else "selected"
        value = json.loads(state.value_text) if state.value_text is not None else None
        return f"{label}={value!r} at {state.value_ts}"
    return None


def _cold_lines(bundle: Bundle, storage: StorageBackend, token_budget: int) -> list[str]:
    """The cold block within what the hot tier left of `token_budget`.

    Declared degradation: hot keeps its lines first, so adding
    the cold tier never removes a hot line. Cold fills the remainder in measure
    declaration order, whole lines only; when any aggregate is cut, a trailing
    marker says so; when not even the header plus one aggregate fits, the block
    is omitted entirely -- never a header over nothing. Only measures whose
    rollup plan preserves something (all-time scope) are read: a windowed
    measure's stale state is not what `m.<name>` folds in either."""
    if token_budget <= 0:
        return []
    plan = storage.describe_rollup(bundle.measures)
    names = [mp.measure for mp in plan.measures if mp.preserve != "none"]
    if not names:
        return []
    # Every line costs >= 1 token, so more than `token_budget` rows never fit
    # beside the header; a full read may have left rows behind -> marked cut.
    states = storage.rollup_state(names, limit=token_budget)
    body: list[str] = []
    for state in states:
        spec = bundle.measures[state.measure]
        text = _state_text(state, spec.aggregation)
        if text is None:
            continue
        group = f" [group {state.group_key}]" if spec.group_by is not None else ""
        body.append(f"- m.{state.measure}{group}: {text}")
    if not body:
        return []
    kept = _within_budget([COLD_HEADER, *body], token_budget)
    if len(kept) == len(body) + 1 and len(states) < token_budget:
        return kept
    kept = _within_budget([COLD_HEADER, *body], token_budget - _estimate_tokens(COLD_TRUNCATED))
    return [*kept, COLD_TRUNCATED] if len(kept) >= 2 else []


def assemble(bundle: Bundle, storage: StorageBackend) -> list[str] | None:
    """The policy-selected memory block for this cycle's prompt, or `None`
    when there is nothing to add: the policy isn't one this unit builds, or
    neither tier has anything to select within its bounds. Reads the
    defaulted value, never `model_fields_set` -- an omitted `memory:` is the
    declared `TieredMemory` default and is honored as such."""
    policy = bundle.memory
    if isinstance(policy, TieredMemory):
        limit = policy.hot
    elif isinstance(policy, RollingWindowMemory):
        limit = policy.window
    else:
        return None

    hot: list[str] = []
    if limit > 0:
        page = storage.query_observations(select=_SELECT, limit=limit)
        hot = _within_budget([_observation_line(row) for row in page.rows], policy.token_budget)
    if not isinstance(policy, TieredMemory):
        return hot or None

    separator = [""] if hot else []
    used = sum(_estimate_tokens(line) for line in [*hot, *separator])
    cold = _cold_lines(bundle, storage, policy.token_budget - used)
    lines = [*hot, *separator, *cold] if cold else hot
    return lines or None

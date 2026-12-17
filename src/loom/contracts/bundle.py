"""Bundle — the configuration seam.

A bundle turns the same engine into a domain-specialized agent. No domain logic
lives in code; it lives here. The config module loads and validates bundles with
schema + versioning so upgrades don't silently break existing ones.

See DESIGN.md §11.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import string
import warnings
from datetime import timedelta
from enum import Enum
from typing import Annotated, Any, Literal, Protocol, runtime_checkable
from urllib.parse import urlsplit

import httpx
import jsonschema
from pydantic import (
    BaseModel,
    ByteSize,
    ConfigDict,
    Field,
    PositiveInt,
    StringConstraints,
    field_validator,
    model_validator,
)

from ..audit.ledger import (
    GEN_AI_REQUEST_MODEL,
    GEN_AI_RESPONSE_MODEL,
    GEN_AI_USAGE_INPUT_TOKENS,
    GEN_AI_USAGE_OUTPUT_TOKENS,
    CheckpointStage,
    LedgerOutcome,
)
from . import process_probe
from .action import ApprovalMode, Principal, RiskTier
from .adapter import _PATH_SEGMENT_RE, _VAULT_REF_RE, AdapterConfig, _zone_problem
from .bindings import (
    CAPABILITY_CONDITION,
    MEASURE_COLUMNS,
    MEASURE_ROW,
    NOTIFICATION_MESSAGE,
    NOTIFICATION_WHEN,
    OBJECTIVE_CONDITION,
    TOOL_RULE_WHEN,
)
from .cel import compile_cel, measure_refs, path_refs
from .duration import Duration, parse_duration

# Measure names are accessed as `m.<name>` in CEL, so they must be bare identifiers.
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# The `schema_version` spellings this runtime reads (ADR 0002): exactly these, newest last.
# A breaking change adds the next major here with its converter; it never edits a member.
SCHEMA_VERSIONS = ("v1",)


# A role name (a caller's `Principal.roles` entry) and a vault namespace or channel name: short
# strings with no whitespace; a namespace and a channel name use the vault's own charset.
_Role = Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=r"^\S+$")]
_VaultName = Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")]


def _dupes(items: list[str]) -> list[str]:
    """Sorted, de-duplicated list of values that occur more than once in ``items``."""
    seen: set[str] = set()
    dup: set[str] = set()
    for x in items:
        (dup if x in seen else seen).add(x)
    return sorted(dup)


class UnusedMeasureWarning(UserWarning):
    """A measure is declared but never referenced by an objective or condition. Advisory
    only — the measure is still computed (it may be there for monitoring/display); we
    surface it and let the user decide, not reject it."""


class Locality(str, Enum):
    """Where a resource runs or lives, declared and checked at load: `inference.location`
    must agree with its provider and `storage.location` with the backend. It is a
    declaration refused when it is wrong, not a runtime filter on what leaves the machine.
    """

    local = "local"  # on this machine: refused for a provider not known to run here ('local', 'mlx' are)
    remote = "remote"  # off this machine: refused for 'local' and 'mlx', and for storage (no remote backend)


@runtime_checkable
class HostTransport(Protocol):
    """Structural self-declaration a host-supplied inference transport
    carries to name itself to `run_cycle` (ADR 0012 §4 "declare what the host
    supplies"). No base class needed -- `inference/transport.py`'s
    `ChatTransport` is out of this contract's reach, so a host's own
    subclass merely sets `locality`; `isinstance(obj, HostTransport)`
    checks for it structurally. Reuses `Locality` rather than a new type,
    so it compares directly against `InferenceConfig.location`.
    """

    locality: Locality


class Objective(BaseModel):
    """One named goal condition. Two intents share the same CEL shape but differ in
    *lifecycle* — a distinction only the author knows, so it is declared, never inferred:

    - **invariant** (default) — a state to *maintain* (``spend <= 2000``). Never
      terminates; drives the agent perpetually; never suggested for pruning.
    - **terminal** (``terminal=True``) — an achievement to *reach once* (``debt <= 0``).
      Once stably met it resolves to ``met`` and is retired from the active reasoning
      context (kept in config + still reported) so a done goal cannot confuse the model.

    ``deadline`` (terminal only) is a horizon *relative to activation*; the engine pins a
    stable absolute UTC deadline the first time it sees the objective (keyed by
    ``condition``) so an unrelated re-revision cannot reset the clock. Past the deadline
    unmet, the objective resolves to ``expired`` (a reported failure, not a silent retire).
    ``deadline`` is a :class:`~loom.contracts.duration.Duration` on the wire — a relative
    horizon, not a calendar-exact date (see that module's docstring for why a duration is
    anchor-free); the engine is what turns it into the absolute UTC datetime above.
    See DESIGN.md §5.
    """

    model_config = ConfigDict(extra="forbid")

    condition: str = Field(
        description="CEL over `m` alone (the measures, `m.<name>`), the single source of "
        "truth for any threshold: true is `pass`, false `fail`, and a measure with no data "
        "yet makes it `no_data`, never `fail`. Refused at load: any other name (`now`, "
        "`state`) and any undeclared measure. A condition that evaluates to a non-boolean "
        "fails the cycle."
    )
    terminal: bool = Field(
        default=False,
        description="True: a reach-once achievement, `met` after it passes on every "
        "evaluation across at least `goal.evaluate_every` (one passing cycle never counts) "
        "and then retired from the model's context. False (default): an invariant kept "
        "forever.",
    )
    deadline: Duration | None = Field(
        default=None,
        description="Terminal only (refused on an invariant): the horizon after the "
        "objective's activation at which, still not passing, it becomes `expired`. The "
        "engine pins the absolute time once under this `condition`, so a longer deadline in "
        "a later revision does not move it, and a changed condition starts a new clock.",
    )

    @model_validator(mode="after")
    def _deadline_requires_terminal(self) -> Objective:
        if self.deadline is not None and not self.terminal:
            raise ValueError(
                "deadline is only meaningful for a terminal objective; set terminal: true "
                "(an invariant goal is maintained forever, it has no expiry)"
            )
        return self


class ObjectiveSpec(BaseModel):
    """The declared goal: named, deterministic conditions the agent reasons toward.
    Pairs with a runtime ``ObjectiveStatus`` (evaluated each cycle, pinned into context
    exempt from the memory budget, exposed on the agent API) — *spec* is what a human
    declares, *status* is what the engine computes.

    Each value is either a bare **CEL string** (shorthand for an *invariant* objective —
    the common case, zero extra ceremony) or a full :class:`Objective` (``condition`` +
    ``terminal`` + ``deadline``). CEL is over the measures (``m``) alone, checked at load
    against ``contracts/bindings.py`` (ADR 0003). The label keys it for
    logs/rendering and is named after its measure when 1:1. The threshold lives *only* in
    the CEL, never duplicated in prose, so it cannot drift. Qualitative intent is not a
    goal; it lives in ``BehaviorSpec.principles``.

    Lifecycle: an agent parks in a terminal ``served`` state only when nothing ``active``
    remains — i.e. every objective is terminal-and-resolved (``met``/``expired``). Any
    invariant objective keeps it running. See DESIGN.md §5.
    """

    model_config = ConfigDict(extra="forbid")

    objectives: dict[str, str | Objective] = Field(
        min_length=1,
        description="label -> CEL string (invariant shorthand) OR an Objective "
        "{condition, terminal, deadline}; at least one. The condition is the single source "
        "of truth.",
    )
    evaluate_every: Duration = Field(
        default="1d",
        description="The heartbeat's cadence. Loom never schedules itself (DESIGN.md §5): "
        "`python -m loom.config --launchd` renders it as the heartbeat plist's "
        "StartInterval, and it is also the stability window a terminal objective must "
        "pass across to become `met`.",
    )

    def resolved(self) -> dict[str, Objective]:
        """Normalize the shorthand: a bare CEL string is an invariant Objective. The
        canonical view for the engine and the load-time reference check; the raw field
        keeps the author's shorthand for round-trip fidelity."""
        return {
            label: v if isinstance(v, Objective) else Objective(condition=v)
            for label, v in self.objectives.items()
        }


class Aggregation(str, Enum):
    """How rows in the window collapse to the scalar bound at ``m.<name>``.

    Two classes, distinguished by whether row *order* matters:

    - **Order-independent reductions** (``count``/``sum``/``avg``/``min``/``max``/
      ``ratio``) — fold a multiset of values; which row contributed the value is
      irrelevant. ``min``/``max`` are the extreme of ``field``'s own *values*.
    - **Order-dependent selections** (``latest``/``earliest``) — pick the *row* with
      the max/min **observation timestamp** (the envelope's canonical ``ts``) and
      return that row's ``field``. Not the same as ``max``/``min``: those compare
      ``field``'s values, this compares *when the row arrived*. The order key is
      fixed (always the envelope ts, never a config knob); ties break by insertion
      order (rowid). With ``group_by`` this is last-value-per-group — "current
      state per entity" — the shape that motivates having it at all.
    """

    count = "count"  # rows matching `filter`
    sum = "sum"  # of `field`; only numbers count (a boolean is 1/0, a string or absent value is skipped)
    avg = "avg"  # mean of `field`'s numeric values
    min = "min"  # smallest numeric `field` value
    max = "max"  # largest numeric `field` value
    ratio = "ratio"  # count(filter) / count(of); not limited to rows `of` matches, so it can exceed 1
    latest = "latest"  # field of the row with max envelope ts; order-dependent
    earliest = "earliest"  # field of the row with min envelope ts; order-dependent


_AGG_NEEDS_FIELD = {
    Aggregation.sum,
    Aggregation.avg,
    Aggregation.min,
    Aggregation.max,
    Aggregation.latest,
    Aggregation.earliest,
}


class Period(str, Enum):
    """A calendar-aligned measure window (ADR 0004): the *current* day, ISO week or
    month, from its start in the bundle's `timezone` up to now. Not a rolling
    horizon -- `window: 1d` is the last 24 hours, `period: day` is since local
    midnight -- so the two never share a spelling. Closed on purpose (ADR 0007):
    a fiscal calendar or a week-start setting waits for a consumer to define it."""

    day = "day"  # local midnight
    week = "week"  # Monday 00:00 (ISO 8601)
    month = "month"  # the 1st at 00:00


# The longest a calendar period can reach back from `now`, as a retention floor: its
# widest wall-clock length plus a day of slack for a clock change inside it (a DST
# shift lengthens a period by up to its size; no change the tz database records since
# 1970 is as large as a day). Over-keeping a day of raw rows costs nothing; rolling up
# one a live period measure still reads would silently under-count it (ADR 0004).
_PERIOD_LENGTH = {
    Period.day: timedelta(days=1),
    Period.week: timedelta(days=7),
    Period.month: timedelta(days=31),
}
_PERIOD_SLACK = timedelta(days=1)

# MeasureSpec.max_groups default, reused by its own field and the "set without group_by"
# guard below (compare-to-default rather than fields_set, so a dump/reload round-trip —
# which always re-serializes every field explicitly — doesn't itself trip the guard).
_MAX_GROUPS_DEFAULT = 1000


class MeasureSpec(BaseModel):
    """A named aggregate over the agent's **observation log**, recomputed each cycle and
    bound into the CEL namespace ``m.<name>`` that objectives and capability conditions
    read. Always scoped to this agent's own namespace (Loom is a tenant); the adapter
    that produced a row is a filterable ``source`` column, so a multi-adapter agent
    narrows with ``filter: "source == '...'"``.

    The human declares the counting rule; the engine runs it as SQL — an optional
    ``window`` (a rolling horizon) or ``period`` (the current calendar day/week/month in
    the bundle's ``timezone``) bounds the scan (omit both for an all-time aggregate over
    the whole log) and ``filter`` pushes down (``json_extract`` over the envelope's ``fields``).
    SQL aggregates the set; CEL then reasons over the resulting scalar.
    Measures are flat: a ``filter`` may not reference ``m.*`` (no composition — combine
    measures in the objective CEL instead).

    ``aggregation`` splits into order-independent reductions (fold a multiset; see
    :class:`Aggregation`) and order-dependent selections (``latest``/``earliest`` — pick
    the row by envelope ts and return its ``field``). Both classes compose the same way
    with ``window``/``offset``/``group_by``/``default`` — no aggregation-specific
    exception beyond needing ``field``. The runtime (measures engine, Chunk 3) computes
    ``latest``/``earliest`` with a window function ordered by the envelope's canonical
    ``ts`` column; that ordering is not expressible here because it isn't configurable.

    (Measures read only the observation log — the world the agent senses. Operational
    records live elsewhere: cost/rate caps in ``Limits``, the SFT/training dataset in the audit
    subsystem — not in goal-defining measures.)

    Adding a measure is a *query* over already-retained sufficient statistics, not a
    migration (CLAUDE.md "persist sufficient statistics"). See DESIGN.md §8.
    """

    model_config = ConfigDict(extra="forbid")

    aggregation: Aggregation = Field(
        description="How the matching rows in the window collapse to the value bound at "
        "`m.<name>` (a {group -> value} map with `group_by`). `sum`, `avg`, `min`, `max`, "
        "`latest` and `earliest` need `field`, `count` and `ratio` refuse it, and `ratio` "
        "needs `filter`."
    )
    field: str | None = Field(
        default=None,
        description="What to aggregate or select: a column of the observation row (one of "
        f"{', '.join(sorted(MEASURE_COLUMNS))}) or 'fields.<path>' into the extracted values; "
        "any other name, or an empty path segment ('fields.a..b'), is refused at load. "
        "Required for sum/avg/min/max/latest/earliest, "
        "refused for count/ratio. sum/avg/min/max take numbers only (a boolean is 1/0; a "
        "string, null or absent value contributes nothing); latest/earliest return any value.",
    )
    filter: str | None = Field(
        default=None,
        description="Optional CEL over one observation row, which binds `type`, `source` (the "
        "adapter name, or '<adapter>.<stream>' for a stream), `id`, `fields` (the extracted "
        "values) and `unextracted` (field -> reason for a field held back). Any other name "
        "(`timestamp`, `tags`, `ingested_at`, `m`) is refused at load; a row the expression "
        "cannot be evaluated on (a missing field, a type mismatch) does not match. For "
        "`ratio` this is the numerator predicate.",
    )
    of: str | None = Field(
        default=None,
        description="`ratio` only (refused otherwise): the denominator predicate, over the "
        "same names as `filter`; unset counts every row in the window. The numerator is "
        "not limited to the rows this matches, so the ratio can exceed 1.",
    )
    window: Duration | None = Field(
        default=None,
        description="Rolling lookback over which the aggregate is computed — a property of the "
        "measure, not the objective. Omit (null) for an all-time aggregate over the "
        "agent's entire log (no time bound). Raw rows older than the longest window plus "
        "offset of any measure roll up (`storage.retention.raw_window`).",
    )
    period: Period | None = Field(
        default=None,
        description="Calendar-aligned window: the current `day`, ISO `week` (Monday start) or "
        "`month`, from its start in the bundle's `timezone` up to now (e.g. `day` = since "
        "local midnight; a rolling `1d` window is the last 24 hours). Exclusive with "
        "'window'; needs a top-level `timezone`; 'offset' is not valid with it.",
    )
    offset: Duration | None = Field(
        default=None,
        description="Shift the window back by this much before aggregating, so m.<name> "
        "binds a *prior* period's value (an objective then compares current vs prior — "
        "trend). Requires 'window'; shifting an all-time aggregate back is meaningless.",
    )
    group_by: str | list[str] | None = Field(
        default=None,
        description="Column(s)/'fields.<path>' to bucket the aggregate by (names as for "
        "`field`); at least one, and a string and a one-item list give the same keys. A key "
        "is the value when "
        "one column holds a string, else a JSON array of the columns' values "
        '(`["a", 1]`). When set, m.<name> binds to a MAP {group_key -> scalar} instead of '
        "a bare scalar; "
        "objectives/conditions quantify over it with a CEL macro "
        "(`m.x.all(k, m.x[k] <= 0.9)` / `.exists(...)`) — the key lets a notification "
        "or action name the offending group. Paired with 'latest'/'earliest' this is "
        "last-value-per-group — current state per tracked entity.",
    )
    max_groups: int = Field(
        default=_MAX_GROUPS_DEFAULT,
        gt=0,
        description="Cardinality cap on distinct group_by keys, rolled-up groups included. "
        "More raises and fails the cycle, never truncates. Refused without 'group_by'.",
    )
    default: float | None = Field(
        default=None,
        description="Value when the window is empty / denominator is 0. Unset -> the measure "
        "is `no_data`, and an objective referencing it reports `no_data`, never `failed`. "
        "With `group_by` an empty window is an empty map and `default` fills only a group "
        "whose own aggregate is empty.",
    )

    @model_validator(mode="after")
    def _check(self) -> MeasureSpec:
        if self.aggregation in _AGG_NEEDS_FIELD and not self.field:
            raise ValueError(f"aggregation '{self.aggregation.value}' requires 'field'")
        if self.aggregation not in _AGG_NEEDS_FIELD and self.field is not None:
            raise ValueError(
                f"'field' is not valid for aggregation '{self.aggregation.value}' "
                "(count/ratio have no field to aggregate)"
            )
        if self.aggregation is Aggregation.ratio and not self.filter:
            raise ValueError("aggregation 'ratio' requires 'filter' (the numerator predicate)")
        if self.of is not None and self.aggregation is not Aggregation.ratio:
            raise ValueError("'of' (denominator) is only valid for aggregation 'ratio'")
        if self.period is not None and self.window is not None:
            raise ValueError(
                "'period' and 'window' are mutually exclusive: window is a rolling horizon "
                "back from now (1d = the last 24 hours), period is the current calendar "
                "day/week/month (day = since local midnight) -- pick one"
            )
        if self.period is not None and self.offset is not None:
            # A refused combination, not a contradiction: "the previous month" is a real
            # want that v1 does not build, so say so rather than let the shape guess.
            raise ValueError(
                "'offset' is not valid with 'period' yet: comparing against the previous "
                "day/week/month is not built (a rolling 'window' with an 'offset' shifts "
                "back by a fixed length instead) -- remove offset"
            )
        if self.offset is not None and self.window is None:
            raise ValueError(
                "'offset' requires 'window' (shifting an all-time/unbounded aggregate "
                "back is meaningless)"
            )
        if self.group_by == []:
            raise ValueError("'group_by' names no column: leave it out, or name at least one")
        if self.group_by is None and self.max_groups != _MAX_GROUPS_DEFAULT:
            raise ValueError("'max_groups' is only valid with 'group_by' (nothing to cap without groups)")
        # Syntax-check predicates and forbid composition: a row filter may not read m.*.
        for label, expr in (("filter", self.filter), ("of", self.of)):
            if expr is not None and measure_refs(expr):
                raise ValueError(
                    f"measure '{label}' must not reference m.* (measures don't compose; "
                    "combine them in the objective/condition CEL instead)"
                )
            if expr is not None:
                MEASURE_ROW.refuse_unbound(expr)
        for label, ref in [("field", self.field)] + [("group_by", g) for g in self.group_refs()]:
            if ref is None:
                continue
            if ref.startswith("fields."):
                if "" in ref.removeprefix("fields.").split("."):
                    raise ValueError(
                        f"measure '{label}' {ref!r} has an empty path segment: "
                        "'fields.<name>[.<name>...]' names each level of the extracted values"
                    )
            elif ref not in MEASURE_COLUMNS:
                raise ValueError(
                    f"measure '{label}' {ref!r} is neither 'fields.<path>' nor a column of the "
                    f"observation row ({', '.join(sorted(MEASURE_COLUMNS))})"
                )
        return self

    def group_refs(self) -> list[str]:
        """`group_by` as a list, whichever spelling it was written in: the one place that
        says a string and a one-item list are the same grouping."""
        if self.group_by is None:
            return []
        return self.group_by if isinstance(self.group_by, list) else [self.group_by]

    def reach(self) -> timedelta | None:
        """The farthest back from `now` this measure can read, or None for an all-time
        aggregate -- the ONE place that says which measures are bounded (the engine's
        rollup merge, `describe_rollup`) and how far (the `raw_window` floor, the
        store's derived retention). A rolling window reaches `window + offset`; a
        calendar period reaches at most its own length plus a day of slack (ADR 0004)."""
        if self.period is not None:
            return _PERIOD_LENGTH[self.period] + _PERIOD_SLACK
        if self.window is None:
            return None
        return parse_duration(self.window) + (
            parse_duration(self.offset) if self.offset else timedelta(0)
        )


class BehaviorSpec(BaseModel):
    """How the agent carries itself — *soft steering only*.

    Hard rules are NOT prose: they live in `capabilities` (risk / approval /
    params_schema / condition). The length caps here are a deliberate forcing
    function against dumping unenforceable rules into prose, which also wrecks a
    small on-device model's context budget. See DESIGN.md §11.
    """

    model_config = ConfigDict(extra="forbid")

    directive: Annotated[str, StringConstraints(max_length=300)] = Field(
        description="One-line 'who you are / what you do', the first line of the system "
        "message; at most 300 characters, on purpose."
    )
    principles: list[Annotated[str, StringConstraints(max_length=240)]] = Field(
        default_factory=list,
        max_length=25,
        description="Bounded soft values/heuristics the agent holds (not hard rules), one "
        "system-message line each: at most 25, each at most 240 characters. A parent's "
        "`agents.children.<name>.instructions` are appended to a child's. Imperative task "
        "steps are the engine's job and live in the core prompt, not here.",
    )
    personality: Annotated[str, StringConstraints(max_length=480)] | None = Field(
        default=None,
        description="Optional tone / voice, one system-message line after the directive; "
        "at most 480 characters.",
    )


class StructuredOutputMode(str, Enum):
    """How structured output is generated, mapped per provider. Validation is
    mandatory regardless of method — this only reduces retries. See DESIGN.md §5.
    """

    grammar = "grammar"  # local: constrained decoding (XGrammar/GBNF); refused at load, unbuilt
    native = "native"  # cloud: provider structured-output / tool-calling; refused at load, unbuilt
    prompt_fallback = "prompt_fallback"  # universal: prompt -> parse -> validate -> retry


class SessionMode(str, Enum):
    """Whether a coding-agent model keeps one conversation across a bundle's cycles."""

    fresh = "fresh"  # every cycle is a stateless call
    keep = "keep"  # a cycle after the first resumes the agent's own last session; coding-agent providers only


# Providers that keep inference on this machine — the only ones `location: local`
# admits. An allowlist, not a remote denylist: an unknown provider must not pass as
# local (a denylist let `claude-cli`/`codex-cli` egress silently). A
# self-hosted server declares `provider: local` + its `endpoint`.
_KNOWN_LOCAL_PROVIDERS = frozenset({"local", "mlx"})

# Providers with no server to reach: `build_transport` (`inference/transport.py`,
# its `*_PROVIDER` constants) builds them from `model` alone, so an `endpoint` would
# validate and be dropped. The inference layer imports this contract, not the
# reverse; `tests/test_refusals.py` pins this set to those constants. `host` is a
# serverless provider too but is checked on its own in `_locality` below -- it has
# no counterpart constant in `inference/transport.py` (a host bundle never reaches
# `build_transport`, ADR 0012), so folding it in here would break that pin.
_SERVERLESS_PROVIDERS = frozenset({"codex-cli", "claude-cli", "mlx"})

# Providers whose transport is a CLI subprocess (`inference/codex.py`,
# `inference/claude.py`) -- distinct from `_SERVERLESS_PROVIDERS` (`mlx` is
# serverless but in-process, no subprocess). Gates the process-start probe below.
_PROCESS_PROVIDERS = frozenset({"codex-cli", "claude-cli"})

# Providers `build_transport` reaches at a well-known OpenAI-compatible URL when `endpoint` is
# unset (`inference/transport.py`'s `_DEFAULT_ENDPOINTS`, pinned to this set by
# `tests/test_bindings.py`). Any other HTTP provider, `local` included, states its endpoint.
_DEFAULT_ENDPOINT_PROVIDERS = frozenset({"anthropic", "openai", "openrouter"})

# The one provider `inference.prompt_cache` is read by (`inference/anthropic.py`); the name is
# spelled here, not imported, because the inference layer imports this contract.
_PROMPT_CACHE_PROVIDER = "anthropic"

# Providers whose CLI keeps a session a later call can resume -- the only ones
# `inference.session: keep` admits. `tests/test_session.py` pins this set to the two
# transports that declare `keeps_sessions`.
_SESSION_PROVIDERS = frozenset({"codex-cli", "claude-cli"})

# `inference.provider` value declaring that the host embedding Loom supplies the
# model and transport itself (ADR 0012 §4 "declare what the host supplies"); not a
# closed enum like the others above since `provider` itself never was one.
HOST_PROVIDER = "host"

# `Bundle.timezone` value declaring that the host supplies the zone every cycle
# (`run_cycle(timezone=...)`) -- the third "declare what the host supplies" (ADR 0012).
# Never a collision with an IANA name, so one string field holds both spellings.
HOST_TIMEZONE = "host"


def _checked_vault_ref(v: str | None) -> str | None:
    if v is not None and not _VAULT_REF_RE.fullmatch(v):
        raise ValueError(
            f"secret_ref {v!r} must be spelled 'vault://<namespace>/<name>' (letters, "
            "digits, '_' and '-' in each part)"
        )
    return v


class InferenceConfig(BaseModel):
    """Which model answers and how Loom reaches it: a subprocess, an in-process model, the
    embedding host's own transport, or an OpenAI-compatible HTTP server."""

    model_config = ConfigDict(extra="forbid")

    provider: str = Field(
        description="Which transport Loom builds: 'claude-cli' and 'codex-cli' run the "
        "coding-agent CLI as a subprocess, 'mlx' runs mlx-lm in process (Apple silicon), "
        "'host' means the host embedding Loom supplies the model and transport (ADR 0012), "
        "and 'anthropic' is Anthropic's Messages API; any other name is an OpenAI-compatible "
        "HTTP server at `endpoint`: 'anthropic', 'openai' and 'openrouter' have a default "
        "endpoint, every other name ('local' too) is refused at load without one."
    )
    model: str | None = Field(
        default=None,
        description="Required for every provider except 'host', where the host "
        "supplies the model; when given there anyway, it is only a ledger label "
        "(the request-model name `run_cycle` records), never resolved locally.",
    )
    endpoint: str | None = Field(
        default=None,
        description="Base URL, an http(s) URL with a host: OpenAI-compatible, or the Messages "
        "API for 'anthropic'. Required unless the provider has a default endpoint ('anthropic', "
        "'openai', 'openrouter'). With provider "
        "'local' its host must be loopback (localhost, 127.0.0.0/8, ::1). Refused for "
        "providers with no server ('codex-cli', 'claude-cli', 'mlx', 'host').",
    )
    location: Locality = Field(
        default=Locality.remote,
        description="Declared and checked at load against `provider`, not a runtime filter: "
        "'local' admits only the known-local providers ('local', 'mlx'), which cannot be "
        "'remote'. Under 'host' the host's own transport states this instead "
        "(`HostTransport.locality`) -- a disagreement is refused before any cycle, "
        "never trusted blind (ADR 0012).",
    )
    structured_output: StructuredOutputMode = Field(
        default=StructuredOutputMode.prompt_fallback,
        description="Generation method; mapped per provider. Only `prompt_fallback` "
        "has a runtime reader; the others are refused at load.",
    )
    session: SessionMode = Field(
        default=SessionMode.fresh,
        description="'fresh' makes every cycle a stateless call. 'keep' resumes the "
        "agent's own last session each cycle and sends it only what arrived since; "
        "only the coding-agent providers ('claude-cli', 'codex-cli') keep one, any "
        "other is refused at load, and so is one whose `audit.payloads` keeps no model text.",
    )
    prompt_cache: bool = Field(
        default=False,
        description="Anthropic prompt caching: the transport asks for the request prefix to be "
        "cached. Only provider 'anthropic' reads it; any other provider refuses it at load.",
    )
    secret_ref: str | None = Field(
        default=None,
        description="Vault pointer, `vault://<namespace>/<name>`, for the model's own "
        "credential; never inline. Resolved when the transport is built and on every call; "
        "an HTTP provider only (the CLI and in-process providers take no key).",
    )

    @field_validator("secret_ref")
    @classmethod
    def _secret_ref_is_a_vault_ref(cls, v: str | None) -> str | None:
        return _checked_vault_ref(v)

    @model_validator(mode="after")
    def _locality(self) -> InferenceConfig:
        if self.secret_ref is not None and (self.provider in _SERVERLESS_PROVIDERS or self.provider == HOST_PROVIDER):
            raise ValueError(
                f"inference.secret_ref {self.secret_ref!r} is not read by provider "
                f"'{self.provider}' -- it takes no key from Loom -- remove secret_ref"
            )
        if self.provider == HOST_PROVIDER:
            # The host states its own locality (ADR 0012); unlike every other
            # provider it is not pinned to one here -- `run_cycle` refuses a
            # disagreement against the actual host transport's own `locality`
            # before any cycle runs (this model never sees that live object).
            if self.endpoint is not None:
                raise ValueError(
                    f"inference.endpoint {self.endpoint!r} is not read by provider "
                    "'host' -- the host supplies its own transport, with no server "
                    "for Loom to reach -- remove endpoint"
                )
            return self
        if self.location is Locality.local and self.provider not in _KNOWN_LOCAL_PROVIDERS:
            raise ValueError(
                f"provider '{self.provider}' is not a known-local provider "
                f"({', '.join(sorted(_KNOWN_LOCAL_PROVIDERS))}); location must be 'remote'"
            )
        # Both known-local providers are local by construction: mlx runs in-process.
        if self.location is Locality.remote and self.provider in _KNOWN_LOCAL_PROVIDERS:
            raise ValueError(
                f"provider '{self.provider}' cannot be paired with location 'remote'"
            )
        # `local` is a data-egress guarantee: a LAN host is another machine.
        if self.provider == "local" and self.endpoint is not None and not _is_loopback(
            self.endpoint
        ):
            raise ValueError(
                f"endpoint {self.endpoint!r} is not a loopback host (localhost, "
                "127.0.0.0/8, ::1); location 'local' requires one — declare "
                "location 'remote' with a remote provider instead"
            )
        if self.provider in _SERVERLESS_PROVIDERS and self.endpoint is not None:
            raise ValueError(
                f"inference.endpoint {self.endpoint!r} is not read by provider "
                f"'{self.provider}' -- it runs as a subprocess or in-process, with no "
                "server to reach -- remove endpoint"
            )
        return self

    @model_validator(mode="after")
    def _model_required_unless_host(self) -> InferenceConfig:
        if self.provider != HOST_PROVIDER and not self.model:
            raise ValueError(
                "inference.model is required unless provider is 'host' (the host "
                "supplies the model there)"
            )
        return self

    @model_validator(mode="after")
    def _session_needs_a_coding_agent(self) -> InferenceConfig:
        if self.session is SessionMode.keep and self.provider not in _SESSION_PROVIDERS:
            raise ValueError(
                f"inference.session 'keep' needs a coding-agent provider "
                f"({', '.join(sorted(_SESSION_PROVIDERS))}), but provider {self.provider!r} keeps no "
                "session -- remove session, or choose one of those providers"
            )
        return self

    @model_validator(mode="after")
    def _prompt_cache_is_anthropic(self) -> InferenceConfig:
        if self.prompt_cache and self.provider != _PROMPT_CACHE_PROVIDER:
            raise ValueError(
                f"inference.prompt_cache is read by provider '{_PROMPT_CACHE_PROVIDER}' only, "
                f"not '{self.provider}' -- remove prompt_cache"
            )
        return self

    @model_validator(mode="after")
    def _cli_provider_needs_processes(self) -> InferenceConfig:
        # A CLI-subprocess provider validates and then crashes on this Python's
        # first real call (iOS, PEP 730) unless refused here instead
        # (process_probe.py explains the probe).
        if self.provider in _PROCESS_PROVIDERS and not process_probe.can_start_processes():
            raise ValueError(
                f"provider {self.provider!r} launches a CLI subprocess, but this "
                "Python can't start one -- refused at load instead of crashing on "
                "first use; choose a provider that doesn't need a subprocess"
            )
        return self

    @model_validator(mode="after")
    def _http_provider_has_an_endpoint(self) -> InferenceConfig:
        # Every provider but the serverless ones and 'host' is OpenAI-compatible HTTP, and
        # `build_transport` raises on one with nowhere to connect: refused here instead.
        if self.provider in _SERVERLESS_PROVIDERS or self.provider == HOST_PROVIDER:
            return self
        if self.endpoint is None and self.provider not in _DEFAULT_ENDPOINT_PROVIDERS:
            raise ValueError(
                f"provider {self.provider!r} has no default endpoint (only "
                f"{', '.join(sorted(_DEFAULT_ENDPOINT_PROVIDERS))} do) -- set "
                "inference.endpoint to its OpenAI-compatible base URL, e.g. "
                "'http://127.0.0.1:8080/v1' for a local server"
            )
        problem = None if self.endpoint is None else _http_url_problem(self.endpoint)
        if problem:
            raise ValueError(f"inference.endpoint {self.endpoint!r} {problem}")
        return self


def _http_url_problem(url: str) -> str | None:
    """Why `url` is no http(s) URL with a host, or None. Parsed with `httpx.URL`, the parser
    the HTTP transport and webhook delivery hand it to, so a pass here parses there too;
    httpx reads a plain string like "not a url" into an empty scheme rather than raising,
    so scheme and host are checked explicitly."""
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL as e:
        return f"is not a valid URL: {e}"
    if parsed.scheme not in ("http", "https") or not parsed.host:
        return "must be an http(s) URL with a host"
    return None


def _is_loopback(endpoint: str) -> bool:
    """True iff the endpoint URL's host is localhost, 127.0.0.0/8, or ::1. An
    unparseable or hostless URL is not loopback (fail closed)."""
    try:
        host = urlsplit(endpoint).hostname
    except ValueError:
        return False
    if host is None:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


# Memory policy = a *discriminated union* keyed on `policy`, not a free string + loose
# `options` dict. Each policy is its own model carrying ONLY the fields valid for it, so
# an invalid option (e.g. a search knob on a no-search policy) is unrepresentable, not a
# runtime check. The discriminator enforces the closed vocabulary. See DESIGN.md §7.
class _MemoryBase(BaseModel):
    """Shared across every policy: the budget of the memory block a cycle's prompt gets.
    Distinct from the storage byte cap (disk vs. context)."""

    # No `options` escape hatch: every knob is a declared field, so an unknown key is a
    # typo, not config — reject it rather than silently drop it.
    model_config = ConfigDict(extra="forbid")

    token_budget: int = Field(
        default=8000,
        ge=0,
        description="Cap, in estimated tokens (characters / 4), on the memory block of a "
        "cycle's prompt: the recent observations first, then for `tiered` the compacted "
        "aggregates in what is left. The system prompt, goal and measures are outside it. "
        "With `inference.session: keep` the same cap bounds the observations that arrived "
        "since the session's last reply. Zero leaves the block empty; a negative value is "
        "refused at load.",
    )


def _reserved_token_budget(policy: str) -> Any:
    """`token_budget` of a policy that is refused at load: declared like its siblings, as reserved."""
    return Field(
        default=8000,
        ge=0,
        description=f"Reserved: the `{policy}` policy is refused at load, so this is never read. "
        "Meant as the cap, in estimated tokens, on the memory block; a negative value is refused.",
    )


class TieredMemory(_MemoryBase):
    """Default. Layered fidelity: hot (recent observations, full) -> cold (aggregates).

    Hot is the last `hot` observations verbatim; cold is the rolled-up statistics of
    compacted history (all-time measures), filling what hot left of `token_budget`.
    No warm (summarized) tier: summarization is `summary_buffer`'s. Cold embeddings
    (`embed_cold`) are refused at load."""

    policy: Literal["tiered"] = Field(
        default="tiered",
        description="Selects this policy: the recent observations verbatim, then the "
        "compacted aggregates. The default when `memory:` is left out.",
    )
    hot: int = Field(
        default=20,
        ge=0,
        description="How many of the most recent observations the memory block shows "
        "verbatim, newest first, within `token_budget`. Zero shows none and the cold tier "
        "still renders; a negative value is refused at load.",
    )
    embed_cold: bool = Field(
        default=False,
        description="Reserved: `true` is refused at load, because no embedding index "
        "exists; `false` is the only live value.",
    )


class RollingWindowMemory(_MemoryBase):
    """Last N observations verbatim, time-ordered. No summarization, no search."""

    policy: Literal["rolling_window"] = Field(
        description="Selects this policy: the last `window` observations verbatim, with no "
        "compacted tier."
    )
    window: int = Field(
        default=50,
        ge=0,
        description="How many of the most recent observations the memory block shows "
        "verbatim, newest first, within `token_budget`: a count, not a duration. Zero shows "
        "none; a negative value is refused at load.",
    )


class SummaryBufferMemory(_MemoryBase):
    """Summary + recent verbatim — refused at load.

    A rolling summary of everything older, plus the last N verbatim."""

    policy: Literal["summary_buffer"] = Field(
        description="Selects this policy, which is refused at load: no summarizing memory "
        "exists."
    )
    token_budget: int = _reserved_token_budget("summary_buffer")
    recent: int = Field(
        default=20,
        description="Reserved: the `summary_buffer` policy is refused at load, so this is "
        "never read. Meant as the count of recent observations kept verbatim beside the "
        "summary.",
    )


class RetrievalMemory(_MemoryBase):
    """Semantic recall — refused at load.

    Semantic recall over the whole observation log — the only policy that would run a
    query, so the only one with search knobs. It would always use vectors, and no
    backend has a vector index."""

    policy: Literal["retrieval"] = Field(
        description="Selects this policy, which is refused at load: no semantic recall exists."
    )
    token_budget: int = _reserved_token_budget("retrieval")
    top_k: int = Field(
        default=12,
        description="Reserved: the `retrieval` policy is refused at load, so this is never "
        "read. Meant as the matches assembled into context.",
    )
    fetch_k: int = Field(
        default=40,
        description="Reserved: the `retrieval` policy is refused at load, so this is never "
        "read. Meant as the candidate pool fetched before the threshold and decay.",
    )
    score_threshold: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Reserved: the `retrieval` policy is refused at load, so this is never "
        "read. Meant to drop candidates below this cosine similarity.",
    )
    recency_half_life: Duration | None = Field(
        default=None,
        description="Reserved: the `retrieval` policy is refused at load, so this is never "
        "read. Meant as the half-life of an exponential time decay on scores; none would "
        "rank by similarity alone.",
    )
    hybrid: bool = Field(
        default=False,
        description="Reserved: the `retrieval` policy is refused at load, so this is never "
        "read. Meant to fuse vector similarity with keyword ranking.",
    )


class EntityMemory(_MemoryBase):
    """Per-entity running state — refused at load.

    Running state per tracked entity (episodic). Context = current state of the
    entities the cycle touches."""

    policy: Literal["entity"] = Field(
        description="Selects this policy, which is refused at load: no per-entity memory "
        "exists."
    )
    token_budget: int = _reserved_token_budget("entity")
    entity_key: str = Field(
        description="Reserved: the `entity` policy is refused at load, so this is never "
        "read. Meant to name what identifies the entity each observation belongs to."
    )
    max_entities: int = Field(
        default=1000,
        description="Reserved: the `entity` policy is refused at load, so this is never "
        "read. Meant as the cap on distinct tracked entities.",
    )


MemoryPolicyConfig = Annotated[
    TieredMemory | RollingWindowMemory | SummaryBufferMemory | RetrievalMemory | EntityMemory,
    Field(discriminator="policy"),
]


def _memory_uses_vectors(mem: MemoryPolicyConfig) -> bool:
    """Which policies need a vector index: retrieval always, tiered when its cold tier is
    embedded."""
    return isinstance(mem, RetrievalMemory) or (
        isinstance(mem, TieredMemory) and mem.embed_cold
    )


class StorageBackend(str, Enum):
    """The engine that holds the store: one local file per bundle. `sqlite` is the only
    one. See DESIGN.md §7.
    """

    sqlite = "sqlite"  # one SQLite file per bundle


# Backends with a vector index. sqlite is listed ahead of the sqlite-vec extension, which
# is not a dependency yet; `_refuse_unhonored` refuses the vector policies meanwhile.
_VECTOR_CAPABLE = {StorageBackend.sqlite}


class OnFull(str, Enum):
    """What the storage circuit breaker does when the store reaches `max_bytes`.

    Checked before each observation write. Only observations compact (roll up to
    sufficient statistics); the append-only audit log is archived to a cold file,
    never deleted (ADR 0013 §9). `grow`, and a `compact` that ends still over the cap,
    then stay quiet until the store grows another 10% of `max_bytes`; `block` refuses
    every observation write while over. See DESIGN.md §7."""

    compact = "compact"  # roll observations past raw_window (zero when it is neither set nor
    #   derivable) up to sufficient statistics; if still over, move settled audit rows
    #   (terminal proposals older than limits.window) to a gzip'd JSONL cold file beside
    #   the store + warn to export it; if still over, warn.
    block = "block"  # refuse every observation write while at or over the cap (raises StorageFull)
    grow = "grow"  # ignore the cap, keep writing, warn once per 10% of cap growth


class RetentionSpec(BaseModel):
    """How the tenant's footprint stays bounded — a fixed-size, downsample-old-data
    model (the RRDtool / TSDB tiered-retention pattern). Old full-resolution
    observations roll up into aggregates (the *sufficient statistics* a measure needs),
    so a standing/invariant goal runs indefinitely under a fixed cap. Distinct from
    `memory.token_budget` (context tokens, not disk bytes). See DESIGN.md §7.
    """

    model_config = ConfigDict(extra="forbid")

    max_bytes: ByteSize = Field(
        default=ByteSize(500_000_000),  # "500MB" — human forms accepted on input
        description="Size cap on this bundle's one SQLite store, counting the file and its "
        "write-ahead-log files. Workspace folders and the audit archive file sit outside "
        "it. Checked before each observation write; `on_full` says what happens at or over "
        "the cap. Accepts human sizes ('500MB').",
    )
    raw_window: Duration | None = Field(
        default=None,
        description="Keep full-resolution observations this long; beyond it they roll up "
        "to sufficient statistics (kept, bounded). None = derive from the longest "
        "`MeasureSpec.reach()` (a rolling window plus its offset, or a calendar period's "
        "length plus a day), so data a live measure still needs never rolls up; with no "
        "bounded measure, rows roll up only when an over-cap `compact` trips. A value "
        "shorter than the longest measure reach is refused at load.",
    )
    on_full: OnFull = Field(
        default=OnFull.compact,
        description="What happens when the store is at or over `max_bytes`: `compact` "
        "rolls observations up and archives settled audit rows, `block` refuses "
        "observation writes, `grow` keeps writing and warns.",
    )


class StorageConfig(BaseModel):
    """Pluggable persistence. Loom is a *tenant* (see CLAUDE.md conventions): it
    confines all DDL/DML to its own namespace and never touches objects it did not
    create. Storage owns its own version/migrations, separate from schema_version.
    Context: DESIGN.md §7.
    """

    model_config = ConfigDict(extra="forbid")

    backend: StorageBackend = Field(
        default=StorageBackend.sqlite,
        description="The engine that holds the store. `sqlite` is the only one: a single "
        "local file per bundle.",
    )
    location: Locality = Field(
        default=Locality.local,
        description="Where the store lives. Must be `local`: the only engine is an "
        "on-disk file, so `remote` is refused at load.",
    )
    secret_ref: str | None = Field(
        default=None,
        description="Refused at load when set: the only engine takes no credentials.",
    )
    retention: RetentionSpec = Field(
        default_factory=RetentionSpec,
        description="How the store's size stays bounded: the size cap, how long "
        "full-resolution observations are kept, and what happens at the cap.",
    )
    options: dict = Field(
        default_factory=dict,
        description="Engine settings. Only `path` is read: the store file's own path "
        "(`~` expanded), in place of `<name>.sqlite3` in the data folder. Any other key "
        "is refused at load.",
    )

    @model_validator(mode="after")
    def _consistency(self) -> StorageConfig:
        if self.backend is StorageBackend.sqlite and self.location is Locality.remote:
            raise ValueError("sqlite is a local backend; location must be 'local'")
        return self


class AuditPayloads(str, Enum):
    """How much of each audit-ledger row's LLM payload is kept (ADR 0013 §7 names the
    row shape this narrows). The `gen_ai.*` telemetry columns and checkpoint trail
    are unaffected either way -- only `model_output`/`context_ref` are gated. Each
    member is a curated middle, never "keep nothing": `lean` still keeps metadata +
    `gen_ai.*`, and `custom` still requires at least one column via `keep`."""

    full = "full"  # model_output and context_ref kept: what an export reads
    lean = "lean"  # model_output and context_ref dropped: no model text stored
    custom = "custom"  # the AuditColumn members named in AuditConfig.keep are kept, the rest dropped


class AuditColumn(str, Enum):
    """Closed vocabulary for the payload columns `AuditConfig.keep` may name --
    exactly the columns `full` gates today (see `AuditPayloads`). Pinned to these
    spelled members rather than derived from `AuditPayloads`, so `keep` does not
    silently widen if the payload vocabulary grows later; naming every current
    column in `keep` is legal, it just doesn't float the way `full` does."""

    model_output = "model_output"  # the proposal as the model emitted it ({method, params, rationale}); only a `proposed` row carries it
    context_ref = "context_ref"  # the id of the cycle that made the proposal: a reference, not the context text


class ErasureScope(str, Enum):
    """Scope of erasure in the audit ledger. Content-level only, never row-level.
    Per-surface keys (ADR 0008 §3) would determine which surfaces are erasable; none
    exist, so `surface` is refused at load and `none` is the only live value.
    """

    none = "none"  # erasure disabled; content preserved indefinitely
    surface = "surface"  # no per-surface key exists to erase with; it would also need payloads full|custom


def _keeps_model_output(payloads: AuditPayloads, keep: list[AuditColumn] | None) -> bool:
    """Whether this `payloads`/`keep` pair keeps `model_output` content at all --
    `full` always does, `custom` only when `keep` names it, `lean` never. Shared by
    `AuditConfig._transcripts_payloads_compat`, `Bundle._human_gate_needs_model_output`
    and `Bundle._session_needs_model_text` (CLAUDE.md "second call site -> helper") so the
    refusals can never drift apart on what "keeps model text" means."""
    return payloads is AuditPayloads.full or (
        payloads is AuditPayloads.custom and keep is not None and AuditColumn.model_output in keep
    )


class AuditConfig(BaseModel):
    """What the audit ledger keeps, not what it records. The checkpoint-stage trail
    and token-usage capture are never knobs here (ADR 0013 §7) -- a config that could
    silently drop the safety record must be unrepresentable. Erasure is content-level
    only (never row-level) and per-surface; no key exists, so only `none` loads
    (ADR 0008 §3).
    """

    model_config = ConfigDict(extra="forbid")

    payloads: AuditPayloads = Field(
        default=AuditPayloads.full,
        description="Which of the two payload columns each ledger row keeps: `model_output` "
        "(the proposal as the model emitted it, stored on its `proposed` row) and "
        "`context_ref` (the id of the cycle that made it). `full` keeps both; `lean` drops "
        "both and keeps stage, outcome, validation result, usage and cycle id; `custom` "
        "keeps exactly the columns named in `keep`. Refused at load: a `human` or `parent` "
        "capability, or `inference.session: keep`, with `model_output` dropped (a release "
        "reads the proposal back); an export row naming a dropped column.",
    )
    keep: list[AuditColumn] | None = Field(
        default=None,
        min_length=1,
        description="The payload columns kept under `custom`, at least one and none "
        "twice. Required with `custom` and refused with any other `payloads` (either "
        "alone is a load error).",
    )
    archive_after: Duration | None = Field(
        default=None,
        description="Reserved: refused at load when set, because nothing archives on a "
        "schedule. Rows stay hot, and `storage.retention.on_full: compact` archives settled "
        "ones only when the store is over its cap.",
    )
    erasure: ErasureScope = Field(
        default=ErasureScope.none,
        description="Scope of content erasure in the audit ledger. `none` (default) "
        "disables erasure and is the only live value; `surface` is refused at load until "
        "per-surface keys exist (it would also need payloads `full` or `custom`).",
    )
    transcripts: bool = Field(
        default=False,
        description="Keep each model-call attempt's exact prompt and answer text, "
        "queryable and keyed to its own `inferred` ledger row -- never loaded "
        "wholesale. Off by default: prompts are large and can hold personal data. "
        "`true` requires `payloads` to keep model text (`full`, or `custom` with "
        "`model_output` in `keep`) -- a load error otherwise.",
    )

    @model_validator(mode="after")
    def _custom_keep_pairing(self) -> AuditConfig:
        # payloads: custom <-> keep is a biconditional -- either alone is a load
        # error.
        if self.payloads is AuditPayloads.custom and self.keep is None:
            raise ValueError("payloads: custom requires 'keep' (at least one AuditColumn)")
        if self.keep is not None and self.payloads is not AuditPayloads.custom:
            raise ValueError("'keep' is only valid when payloads is 'custom'")
        if self.keep is not None:
            dup = _dupes([c.value for c in self.keep])
            if dup:
                raise ValueError(f"duplicate 'keep' member(s): {dup}")
        return self

    @model_validator(mode="after")
    def _erasure_payloads_compat(self) -> AuditConfig:
        # erasure: surface requires payloads that keep content. Lean stores no
        # payload text, so nothing is erasable; full and
        # custom (whose keep guarantees ≥1 column) are both legal.
        if self.erasure is ErasureScope.surface and self.payloads is AuditPayloads.lean:
            raise ValueError(
                "erasure: surface requires payloads 'full' or 'custom' (lean stores "
                "no erasable content)"
            )
        return self

    @model_validator(mode="after")
    def _transcripts_payloads_compat(self) -> AuditConfig:
        # transcripts: true requires payloads that keep model text -- `lean` is
        # documented as "for surfaces where storing model text is unwanted", so
        # pairing it (or a `custom` that discards model_output) with
        # transcripts: true is self-contradictory. Same cross-field pattern as
        # `_erasure_payloads_compat` above (ADR 0007 illegal-states-unspellable).
        if self.transcripts and not _keeps_model_output(self.payloads, self.keep):
            raise ValueError(
                "audit.transcripts: true requires payloads 'full', or 'custom' with "
                "'model_output' in keep (lean, or custom without model_output, keeps "
                "no model text to pair a transcript with)"
            )
        return self


class ExportFormat(str, Enum):
    """Closed vocabulary for an export projection's on-disk shape (ADR 0009 §2).
    A composition need this can't express grows the enum additively (the same
    deferred-work trigger used throughout this codebase), never opens it into
    a template language.
    """

    prompt_completion = "prompt_completion"  # one JSON object per line: {prompt, completion, meta}


class ExportColumn(str, Enum):
    """The audit-ledger columns an export row may name. Left out: the row id, the erasure
    key (reserved), `gen_ai.provider.name`,
    `gen_ai.client.operation.duration`, `gen_ai.conversation.id` and `cycle_id`
    (each export line carries the cycle id as `loom.cycle_id` in its `meta` anyway). The
    four `gen_ai.*` members are spelled with the ledger's own dotted column names,
    which `audit/ledger.py` defines, so there is no second source for that vocabulary.
    """

    timestamp = "timestamp"  # when the row was written (UTC, ISO 8601)
    proposal_id = "proposal_id"  # ties the rows of one proposal together; a model call has its own
    checkpoint_stage = "checkpoint_stage"  # the stage the row records
    context_ref = "context_ref"  # on a proposal's rows, the id of the cycle that made the proposal (a release keeps it): a reference, not text; empty on a model-call row and when the audit policy drops it
    model_output = "model_output"  # the proposal as the model emitted it ({method, params, rationale}); only a `proposed` row carries it
    validation_result = "validation_result"  # detail the stage recorded: validation errors, the handler's result or error, or who released it
    outcome = "outcome"  # how the row's step ended (LedgerOutcome): set on a failed, executed, parked or model-call row, empty on the rest
    token_usage = "token_usage"  # the provider's usage payload, on a model-call row
    gen_ai_request_model = GEN_AI_REQUEST_MODEL  # the model a call asked for, on a model-call row
    gen_ai_response_model = GEN_AI_RESPONSE_MODEL  # the model that answered, on a model-call row
    gen_ai_usage_input_tokens = GEN_AI_USAGE_INPUT_TOKENS  # prompt tokens the call used, on a model-call row
    gen_ai_usage_output_tokens = GEN_AI_USAGE_OUTPUT_TOKENS  # answer tokens the call used, on a model-call row


# The payload columns `AuditConfig.payloads` gates, expressed as `ExportColumn`
# members -- read off `AuditColumn`'s own spelled members (same two: model_output,
# context_ref) so the two vocabularies cannot drift apart rather than re-listing
# the pair a second time.
_PAYLOAD_EXPORT_COLUMNS = frozenset(ExportColumn(c.value) for c in AuditColumn)


class ExportWhere(BaseModel):
    """Row filter for one export projection (ADR 0009 §2). Each set field is an
    IN-filter; multiple set fields AND-compose. `min_length=1` makes an empty
    filter list unspellable -- it would be ambiguous between match-all and
    match-none, so "no filter on this field" is expressed by leaving it unset
    (`None`), never `[]`. Default (both unset) = no filter at all, i.e. every row.

    `objective` is deliberately absent: the ledger has no objective column yet;
    it joins additively once that capture exists.
    """

    model_config = ConfigDict(extra="forbid")

    checkpoint_stage: list[CheckpointStage] | None = Field(
        default=None,
        min_length=1,
        description="Keep only rows at these stages, none listed twice. Unset keeps every "
        "stage. Only a `proposed` row carries `model_output`.",
    )
    outcome: list[LedgerOutcome] | None = Field(
        default=None,
        min_length=1,
        description="Keep only rows with these outcomes, none listed twice. Unset keeps "
        "every row; a set filter drops the rows that carry no outcome, such as "
        "`proposed` rows.",
    )

    @field_validator("checkpoint_stage", "outcome")
    @classmethod
    def _no_dupes(cls, v: list[Any] | None, info: Any) -> list[Any] | None:
        if v is not None:
            dup = _dupes([item.value for item in v])
            if dup:
                raise ValueError(f"duplicate '{info.field_name}' member(s): {dup}")
        return v


class ExportRow(BaseModel):
    """Verbatim column mapping for one export projection (ADR 0009 §2) -- no
    templating, only an `ExportColumn` per output position. `prompt`/`completion`
    are the SFT pair; `meta` carries any additional columns alongside them
    (duplicates rejected). No column holds prompt text: `context_ref` is the proposing cycle's id.
    """

    model_config = ConfigDict(extra="forbid")

    prompt: ExportColumn = Field(
        description="The column written as each line's `prompt`, as stored text: a JSON "
        "column (`model_output`, `validation_result`, `token_usage`) as its JSON text, an "
        "empty one as null. Refused at load when it names a payload column the audit "
        "policy drops."
    )
    completion: ExportColumn = Field(
        description="The column written as each line's `completion`, in the same form as "
        "`prompt`. Refused at load when it names a payload column the audit policy drops."
    )
    meta: list[ExportColumn] = Field(
        default_factory=list,
        description="Further columns written under `meta`, by column name, as typed "
        "values (a JSON column stays an object). Each line's `meta` also carries six "
        "`loom.*` keys Loom always adds: bundle, revision, proposal id, projection, export "
        "time and cycle id. A column listed twice, or one the audit policy drops, is "
        "refused at load.",
    )

    @field_validator("meta")
    @classmethod
    def _no_dupes(cls, v: list[ExportColumn]) -> list[ExportColumn]:
        dup = _dupes([c.value for c in v])
        if dup:
            raise ValueError(f"duplicate 'meta' member(s): {dup}")
        return v


class ExportProjection(BaseModel):
    """One named SFT projection over the audit ledger (ADR 0009) -- to the audit
    ledger what a `MeasureSpec` is to the observation log: named, declarative,
    declared in the bundle, evaluated by core. `python -m loom.export <bundle> <name>`
    reads the ledger and writes the JSONL; nothing else runs a projection.
    """

    model_config = ConfigDict(extra="forbid")

    where: ExportWhere = Field(
        default_factory=ExportWhere, description="Row filter; default = no filter (every row)."
    )
    row: ExportRow = Field(
        description="Which ledger column each line's `prompt`, `completion` and `meta` read."
    )
    format: ExportFormat = Field(
        default=ExportFormat.prompt_completion,
        description="The shape of each exported line. `prompt_completion` (one JSON object "
        "per line: prompt, completion, meta) is the only one; the vocabulary grows "
        "additively (ADR 0009 §2).",
    )


class ToolThen(str, Enum):
    """What a tool rule does when its `when` is true. Each value tightens: there is no
    `auto`, so a rule cannot loosen the capability it sits in (ADR 0016)."""

    deny = "deny"  # refuses the call
    parent = "parent"  # parks the call for the parent agent to release
    human = "human"  # parks the call for a person to release


class ToolRule(BaseModel):
    """One tightening rule on a runtime tool of a delegated coding capability. The verdict
    over a call is the most severe rule that fires (deny, then human, then parent); a rule
    that cannot be evaluated denies the call (fail closed)."""

    model_config = ConfigDict(extra="forbid")

    when: str = Field(
        description="CEL over `tool` (the tool's name), `input` (the call's arguments), "
        "`agent` (`name`, `depth`) and `workspace` (the folder the agent works in). `matches(s, re)` "
        "uses RE2 syntax. Checked at load: a malformed expression, a name outside those four, or "
        "`matches()` on a host without `re2` refuses the bundle."
    )
    then: ToolThen = Field(
        description="`deny` refuses the call, `parent` parks it for the parent agent and `human` "
        "for a person. `auto` is refused at load: a rule tightens and never loosens."
    )
    reason: Annotated[str, StringConstraints(min_length=1)] = Field(
        description="Why the rule fires, shown to the agent and in the audit record. Required and "
        "non-empty."
    )

    @field_validator("then", mode="before")
    @classmethod
    def _never_auto(cls, v: object) -> object:
        if v == "auto":
            raise ValueError(
                "`then: auto` is refused: a tool rule only tightens the capability (it may say "
                "deny, parent or human)"
            )
        return v

    @field_validator("when")
    @classmethod
    def _when_is_checked_cel(cls, v: str) -> str:
        compile_cel(v)
        TOOL_RULE_WHEN.refuse_unbound(v)
        return v


class CapabilityAfter(str, Enum):
    """When a chat turn that picked an option running this capability ends (goal 19)."""

    answer = "answer"  # the model reads the result and answers the person; the default
    final = "final"  # the turn ends with the result and no model call follows; chat-only


class Capability(BaseModel):
    """A registered action — the agent-specific method surface. The model may
    *propose* it and a consumer may *invoke* it on-demand; either way it goes
    through validate -> approve -> execute (see DESIGN.md §6). Capabilities are
    *coded*, not one-size-fits-all built-ins (a 'notify' differs per device) —
    `handler` binds the declared method to its implementation.
    """

    model_config = ConfigDict(extra="forbid")

    method: str = Field(
        description="The capability's name: what the model proposes and the registry's key. "
        "Unique in the bundle; with `workspace: true` it also names the folder."
    )
    risk: RiskTier = Field(
        description="A load-time classification (ADR 0003 §1): `dangerous` may only be "
        "`human`- or `deny`-approved. No gate or executor reads it, and `read_only` and "
        "`mutating` differ in nothing but the label the definition view shows."
    )
    approval: ApprovalMode = Field(
        description="The floor the gate starts from: only `auto` runs without a person, "
        "`parent` and `human` park the proposal until someone releases it, `deny` refuses "
        "it. A false `condition` denies, and a measure with no data raises the mode to at "
        "least `human`, never below the floor. `human` and `parent` are refused at load "
        "where `audit.payloads` keeps no `model_output` (nothing could release it)."
    )
    params_schema: dict[str, Any] = Field(
        default_factory=dict,
        description="JSON Schema (Draft 2020-12; an invalid one is refused at load) for the "
        "proposal's `params`. The model is shown it, a proposal that breaks it is re-asked "
        "then refused, and its top-level `description` is the capability's description in "
        "the prompt. `workspace` (with `workspace: true`) and `parent` (unless declared) are "
        "Loom's own keywords and may not be proposed.",
    )
    returns: dict[str, Any] | None = Field(
        default=None,
        description="Optional JSON Schema (Draft 2020-12; an invalid one is refused at load) "
        "for the handler's result. The executor checks the result against it after the "
        "handler has run, so its effect has happened: a result that fails is recorded as "
        "`invalid_result`, not `success`. Shown in the definition view.",
    )
    condition: str | None = Field(
        default=None,
        description="Optional CEL over {m, actor, action}: the measures, the engine-supplied "
        "`Principal` (`actor.id`, `.kind`, `.roles`, `.authenticated`) and the proposal being "
        "gated (`action.method`, `.params`, `.rationale`). True leaves the `approval` floor, "
        "false denies, a measure with no data raises the mode to at least `human`. Refused "
        "at load: any other name (`now`, `state`), an undeclared measure, an `actor` field "
        "`Principal` lacks, and an `action.params.<x>` the `params_schema` does not list "
        "under `required` (the proposal may omit it, and the condition would halt the "
        "cycle). `action.params.*` is the model's own report, not authenticated. See "
        "docs/decisions/0003-cel-policy-conditions.md.",
    )
    handler: str | None = Field(
        default=None,
        description="'pkg.module:func' (a dotted attribute path may follow the colon) "
        "binding the method to its coded implementation, imported when the registry is "
        "built: a spec that does not resolve to a callable fails there. Absent, every "
        "proposal for the method is refused (\"no handler bound\"): v1 has no built-in "
        "registry.",
    )
    secret_ref: str | None = Field(
        default=None,
        description="Vault pointer for the handler's OWN outbound credential; never "
        "inline. Resolved on every call and given to the handler as the keyword "
        "`secret`; the handler must accept it, and `secret` is not a param.",
    )

    @field_validator("secret_ref")
    @classmethod
    def _secret_ref_is_a_vault_ref(cls, v: str | None) -> str | None:
        return _checked_vault_ref(v)
    workspace: bool = Field(
        default=False,
        description="True: Loom calls the handler with `workspace=<Path>`, a folder it "
        "creates for this method inside the store's own data folder "
        "(`<store folder>/workspaces/<bundle name>/<method>/`). The bundle names no path "
        "and the model never sees it, so it is not a param: a `workspace` key in "
        "`params_schema` is refused, and so is a method name that is not a plain name (the "
        "bundle's own name must always be one). The handler must accept `workspace=`, "
        "checked when the registry is built (ADR 0008 §1). In a run a harness drives over a "
        "folder it was given (a harness over a worker's worktree), every workspace "
        "method gets that one folder instead, and the model, which works in it, may see its "
        "path.",
    )
    reference: str | None = Field(
        default=None,
        description="Pointer to deep usage docs for this method (a path/URL, not the docs "
        "themselves) — loaded into context only when the capability is actively being "
        "considered. Progressive disclosure, the same move BehaviorSpec's length caps make "
        "for prose: keep the always-loaded bundle lean by keeping the bulk out of it. "
        "Refused at load until the core loop reads it.",
    )
    customer: str | None = Field(
        default=None,
        description="The name of the one property of `params_schema` that holds the customer "
        "the action is for; Loom, not the model, supplies it from the turn. Refused at load "
        "when it names no property, and on a bundle whose `kind` is 'goal'.",
    )
    after: CapabilityAfter = Field(
        default=CapabilityAfter.answer,
        description="When a chat turn that picked an option running this method ends: `answer` (the "
        "default) hands the result to the model, which then answers; `final` ends the turn with the "
        "result and no model call follows. Refused at load on a bundle whose `kind` is 'goal'.",
    )
    approvers: list[_Role] = Field(
        default_factory=list,
        description="The roles that may approve a proposal of this method that is held. "
        "Empty keeps the rule without it. Refused at load unless `approval` is 'human', "
        "since no other mode holds a proposal for a person.",
    )

    tools: dict[str, list[ToolRule]] | None = Field(
        default=None,
        description="Tightening rules for the runtime tools a delegated coding capability runs "
        "through: tool name -> rules. List only the tools a rule tightens: an unlisted tool "
        "follows the capability. Absent changes nothing. A child's rules are the parent's plus "
        "its own, and it may drop none.",
    )

    @field_validator("params_schema", "returns")
    @classmethod
    def _valid_json_schema(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        # A malformed schema would silently pass every params validation (or none) at
        # runtime; catching a bad schema at load time is much cheaper than at dispatch.
        if v is not None:
            try:
                jsonschema.Draft202012Validator.check_schema(v)
            except jsonschema.exceptions.SchemaError as e:
                raise ValueError(f"invalid JSON Schema: {e.message}") from e
        return v

    @model_validator(mode="after")
    def _approval_floor(self) -> Capability:
        # A dangerous action must never auto-execute; the tier bounds the approval.
        # `parent` is insufficient too — a supervising agent's sign-off
        # is still an agent, not a human, so the floor for `dangerous` stays
        # human|deny exactly as before ApprovalMode grew a third non-terminal tier.
        if self.risk is RiskTier.dangerous and self.approval in (
            ApprovalMode.auto,
            ApprovalMode.parent,
        ):
            raise ValueError(
                "a 'dangerous' capability may not be 'auto'- or 'parent'-approved; "
                "use 'human' or 'deny'"
            )
        return self

    @model_validator(mode="after")
    def _chat_fields_fit(self) -> Capability:
        if self.customer is not None:
            properties = self.params_schema.get("properties")
            if not isinstance(properties, dict) or self.customer not in properties:
                raise ValueError(
                    f"capability {self.method!r}: `customer` {self.customer!r} names no "
                    "property of its `params_schema`"
                )
        if self.approvers and self.approval is not ApprovalMode.human:
            raise ValueError(
                f"capability {self.method!r}: `approvers` is allowed only with `approval: "
                f"human` (this one is {self.approval.value!r}): no other mode holds a "
                "proposal for a person"
            )
        dupes = _dupes(self.approvers)
        if dupes:
            raise ValueError(f"capability {self.method!r}: `approvers` repeats {dupes}")
        return self

    @model_validator(mode="after")
    def _workspace_is_loom_supplied(self) -> Capability:
        # `workspace: true` makes `workspace` the keyword the executor passes the
        # handler, and the method name the folder's name. Both must be Loom's alone:
        # a `workspace` param would collide with the keyword (and the model would be
        # asked for a path it has no business choosing, ADR 0008 §1), and a method name like
        # `../x` would let a bundle point the folder anywhere, though the bundle is
        # meant to name no path at all.
        if not self.workspace:
            return self
        if not _PATH_SEGMENT_RE.fullmatch(self.method):
            raise ValueError(
                f"capability {self.method!r}: `workspace: true` names the folder after the "
                "method, so the method must be a plain name (letters, digits, '_', '-', '.', "
                "not starting with '.'), never a path"
            )
        properties = self.params_schema.get("properties")
        clashes = (isinstance(properties, dict) and "workspace" in properties) or (
            "workspace" in self.params_schema.get("required", [])
        )
        if clashes:
            raise ValueError(
                f"capability {self.method!r}: `workspace: true` makes `workspace` the keyword "
                "Loom passes the handler, so params_schema must not declare a `workspace` "
                "param (in properties or required) -- Loom supplies the folder, the model "
                "never does"
            )
        return self


class PerCustomerLimit(BaseModel):
    """A cap on how many turns one customer may take in a rolling span, in a bundle of `kind: chat`."""

    model_config = ConfigDict(extra="forbid")

    max_turns: int = Field(
        gt=0,
        description="Cap on the turns one customer takes in the trailing `window`. Reaching "
        "it refuses that customer's next turn until the window rolls on; every other "
        "customer is unaffected.",
    )
    window: Duration = Field(
        default="1h",
        description="The trailing span `max_turns` counts over; it rolls with the clock, so "
        "a tripped customer resumes once old turns leave it.",
    )


class Limits(BaseModel):
    """Safety circuit breaker only — not cost/billing management.

    Caps count per rolling ``window`` (not lifetime), so a tripped agent resumes next
    window rather than halting forever. v1 caps are ``max_calls`` and ``max_tokens``
    only — no ``max_cost``. A USD ceiling is honest only where the provider reports
    per-request cost as a captured statistic (e.g. OpenRouter's inline
    ``usage.cost``); there cost joins tokens as a sufficient statistic needing no
    price table. Where the provider doesn't report cost (raw OpenAI/Anthropic) or the
    runtime isn't billed per token (local MLX), there is no cost signal and
    ``max_tokens`` is the proxy. Loom will not maintain a price table, so ``max_cost``
    stays out of the schema until cost is captured as a provider-reported statistic.

    This cap is GLOBAL to the bundle, not per-method — e.g. a self-action rate-limit like
    "don't invoke the same capability more than 3x/day" is not expressible today. See
    docs/decisions/0004-measures-as-declarative-aggregates.md for the possible future
    per-method Limits this would need.
    """

    model_config = ConfigDict(extra="forbid")

    max_tokens: int | None = Field(
        default=None,
        gt=0,
        description="Cap on the tokens the model calls of the trailing `window` may use, "
        "prompt and answer together, as the provider reports them (a call that reports "
        "none adds nothing). Reaching it stops model calls until the window rolls on. "
        "Unset sets no token cap.",
    )
    max_calls: int | None = Field(
        default=None,
        gt=0,
        description="Cap on the model calls of the trailing `window`. Every attempt counts, "
        "a retry or a failed one included; a capability the model proposes does not. "
        "Reaching it stops model calls until the window rolls on. Unset sets no call cap.",
    )
    window: Duration = Field(
        default="1d",
        description="The trailing span `max_calls` and `max_tokens` count over; it rolls "
        "with the clock, so a tripped breaker resumes once old calls leave it. It also "
        "sets how recent a settled audit row must be to stay out of the cold archive.",
    )
    per_customer: PerCustomerLimit | None = Field(
        default=None,
        description="A turn cap per customer, beside the bundle-wide caps above. Unset sets "
        "none. Refused at load on a bundle whose `kind` is 'goal', which has no customers.",
    )


class Severity(str, Enum):
    """Semantic urgency — deliberately NOT a delivery target.

    Routing is per-rule (``NotificationRule.channels``), never severity-based: an
    ``info`` rule wanted on a phone would otherwise have to be relabelled ``critical``
    purely to reach it, which corrupts what the field means, and severity routing has
    no way to typo-check a destination at load. See ADR 0010.
    """

    info = "info"  # a label only: stored, printed and sent; nothing branches on it
    warning = "warning"  # the default
    critical = "critical"  # a label only, like `info`


class NotificationTransport(str, Enum):
    """Closed delivery-protocol vocabulary (ADR 0007: knobs are closed enums, grown
    additively). Exactly two members ship in core (ADR 0010) — a protocol, never a
    vendor: ``webhook`` is one POST that reaches any endpoint (WhatsApp, Slack,
    Discord, ntfy, a personal server), the same no-lock-in move
    ``inference/http.py`` already makes. Anything with its own operational surface
    (SMTP, SMS, push) is a vendor sink and waits for a separate sink contract.
    """

    stdout = "stdout"  # one line on the process's standard output; no `target`, no `secret_ref`
    webhook = "webhook"  # one HTTP POST of the notification as JSON to `target`


class NotificationChannel(BaseModel):
    """One named delivery destination a ``NotificationRule`` may route to.

    ``target``/``secret_ref`` are shape-constrained by ``transport`` (one
    cross-field validator, not three transport-specific models — a bundle author
    reads one field set for every channel; the correct-by-construction
    preference (ADR 0007 §1) is weighed against triplicating the shared fields,
    and the validator wins here). ``stdout`` has no
    destination or credential to carry; ``webhook`` requires ``target`` (the
    endpoint URL) and may carry ``secret_ref`` (a vault pointer, ADR 0008 — never an
    inline credential).
    """

    model_config = ConfigDict(extra="forbid")

    transport: NotificationTransport = Field(
        description="The delivery protocol: 'stdout' prints a line, 'webhook' POSTs the "
        "notification as JSON."
    )
    target: str | None = Field(
        default=None,
        description="Destination the transport delivers to (e.g. a webhook URL). "
        "Required for 'webhook'; forbidden for 'stdout'. For 'webhook' must be an "
        "http(s) URL with a host, parsed the same way delivery parses it (httpx.URL) "
        "so a load-time pass guarantees delivery can parse it too.",
    )
    secret_ref: str | None = Field(
        default=None,
        description="Vault pointer for a delivery credential; never inline. Resolved when "
        "the notification is delivered and sent as an `Authorization: Bearer` header on "
        "the POST, over whatever scheme `target` has. Forbidden for 'stdout' (nothing to "
        "authenticate).",
    )

    @model_validator(mode="after")
    def _shape_by_transport(self) -> NotificationChannel:
        if self.transport is NotificationTransport.stdout:
            if self.target is not None:
                raise ValueError(
                    "'stdout' channel must not set 'target' (there is no destination)"
                )
            if self.secret_ref is not None:
                raise ValueError(
                    "'stdout' channel must not set 'secret_ref' (there is no credential)"
                )
        elif self.transport is NotificationTransport.webhook:
            if not self.target:
                raise ValueError("'webhook' channel requires 'target' (the endpoint URL)")
            # Parsed as `deliver.py` parses it at send time (`_http_url_problem`), so a
            # load-time pass guarantees delivery can parse it too (correct by
            # construction, schema-gate ruling 2026-08-12).
            problem = _http_url_problem(self.target)
            if problem:
                raise ValueError(f"'webhook' channel 'target' {self.target!r} {problem} (ADR 0010)")
        return self


# The channel label a rule routes to when it names none — always present in
# `Bundle.notification_channels`' default, so a rule can never fire into the void
# (ADR 0010). A bundle that overrides notification_channels without this label AND
# leaves a rule's `channels` unset fails the same "unknown label" load check as a
# typo — see `Bundle._validate_and_derive`.
DEFAULT_NOTIFICATION_CHANNEL = "stdout"


class NotificationRule(BaseModel):
    """A code-disposed alert.

    The engine evaluates ``when`` (CEL over ``{m, out}``, ``contracts/bindings.py``) each
    cycle; if true it emits a normalized, delivery-agnostic notification object. **The model
    never decides to send** — so it can neither hallucinate a false alert nor forget a real
    one; it influences only through *validated* output fields the condition may read
    (e.g. a required ``out.severity``). ``cooldown`` debounces a standing condition so it
    can't spam.
    """

    model_config = ConfigDict(extra="forbid")

    when: str = Field(
        description="CEL over {m, out}: the measures and the cycle's validated output "
        "(`out.recommendation`, `out.rationale`, and each output field declared "
        "`required: true`). The deterministic trigger — code disposes, never the model. A "
        "measure with no data skips the rule that cycle, and so does a cycle with no model "
        "emission for a rule that reads `out`. Refused at load: any other name (`status`, "
        "`state`, `now`), an undeclared measure or output field, and an output field that is "
        "not required (the model may omit it, and the rule could not be evaluated)."
    )
    severity: Severity = Field(
        default=Severity.warning,
        description="A label carried to the stored notification, the stdout line and the "
        "webhook body; nothing routes or branches on it (ADR 0010 §4).",
    )
    message: str | None = Field(
        default=None,
        description="Text of the notification, a Python `str.format` template: only "
        "`{out.<field>}` fills (`recommendation`, `rationale` or a required output field), "
        "as its value's own text, and `{{` and `}}` are literal braces. An unbalanced "
        "brace, a `!conversion` or `:format spec` (what it can format depends on the "
        "value's type) or any other name is refused at load. None -> '<label>: <when>'.",
    )
    cooldown: Duration | None = Field(
        default=None,
        description="Minimum time between two firings of this rule: one within `cooldown` "
        "of the rule's last stored firing is dropped, whether or not the condition lapsed "
        "in between. A firing is stored before it is delivered (ADR 0010 §1), so the count "
        "holds across restarts. None -> may fire each cycle it holds.",
    )
    max_per_day: PositiveInt | None = Field(
        default=None,
        description="Most firings of this rule in any rolling 24 hours. Counts the rule's stored, "
        "non-suppressed firings in the 24 hours before this cycle; a firing over the cap is stored "
        "as suppressed and delivered to no channel. The count holds across restarts, as `cooldown` "
        "does (ADR 0010 §1). None -> no cap.",
    )
    channels: list[str] | None = Field(
        default=None,
        min_length=1,
        description="Channel labels (keys into Bundle.notification_channels) this rule "
        "delivers to when it fires; at least one, so a rule never fires into the void "
        "(ADR 0010 §5). None -> the default 'stdout' channel "
        "(DEFAULT_NOTIFICATION_CHANNEL). Every label named here, explicit or defaulted, "
        "must exist in notification_channels or the bundle fails to load (ADR 0010).",
    )

    def resolved_channels(self) -> list[str]:
        """The channel labels this rule routes to — its own `channels`, or the single
        default (stdout) when it names none. Used at both load-time validation
        (Bundle._validate_and_derive) and delivery time (safety/deliver.py) — the one
        spelling that keeps them in sync (ADR 0010)."""
        return list(self.channels) if self.channels is not None else [DEFAULT_NOTIFICATION_CHANNEL]


class ObservabilityConfig(BaseModel):
    """Representation-statistics capture (the LeJEPA research surface).

    OFF by default. Flipping ``stats`` on starts recording from that point *forward* — no
    backfill, since cycles already run un-instrumented can't be observed. Sampling and
    retention knobs do not exist.
    """

    model_config = ConfigDict(extra="forbid")

    stats: bool = Field(
        default=False,
        description="Embed each cycle's validated output (the recommendation, rationale and "
        "declared fields) and store the vector with running statistics in the store's "
        "stats table, for cycles from now on only. Nothing in Loom reads the rows back; "
        "they are queried from the store. Needs an embedder: the `loom[embeddings]` extra "
        "supplies one, and a host that passes its own to `run_cycle` needs no extra. With "
        "neither, the command-line and API loaders refuse the bundle at load, and a host's "
        "`run_cycle` refuses it before any model call.",
    )


class OutputFieldType(str, Enum):
    """Closed type vocabulary for a declared output field, spelled as `params_schema`
    spells JSON Schema types (`str`, `int`, `float`, `bool` and `list` are refused, naming
    the new spelling).

    Closed on purpose: every emission must be validatable and every ``out.<field>``
    selector in a notification rule checkable when the bundle loads. A JSON-Schema escape
    hatch would be unbounded — unvalidatable in practice and impossible to typo-guard — so
    we don't open one (same discipline as the memory-policy union).
    """

    string = "string"  # text
    integer = "integer"  # a whole number, written as 3 or 3.0; a boolean is not one
    number = "number"  # any number, a whole one included; a boolean is not one
    boolean = "boolean"  # true or false
    enum = "enum"  # text equal to one of the field's `values`
    array = "array"  # a list whose every element has the field's `item_type`
    date = "date"  # a calendar date as text, YYYY-MM-DD; a date with a time is invalid


# Refused spellings, each with the one that replaced it, so a refusal names what to write.
_OLD_OUTPUT_TYPE_NAMES = {
    "str": "string",
    "int": "integer",
    "float": "number",
    "bool": "boolean",
    "list": "array",
}


class OutputField(BaseModel):
    """One typed field the model must fill each cycle.

    ``description`` is the instruction the model reads for this field: it goes into the
    emission schema in the format instruction.
    """

    model_config = ConfigDict(extra="forbid")

    type: OutputFieldType = Field(
        description="The field's type: `string`, `integer`, `number`, `boolean`, `enum`, "
        "`array` or `date`. An emission whose value is another type is invalid and "
        "re-asked."
    )
    description: str = Field(
        description="The instruction the model reads for this field, sent as the field's "
        "`description` in the emission schema."
    )
    required: bool = Field(
        default=False,
        description="Whether the field must be present. A field that is present must "
        "match its type either way (null does not), and a key no field declares is "
        "invalid. An invalid emission is re-asked up to `max_retries` times, then the "
        "cycle ends errored and none of its proposals run.",
    )
    values: list[str] | None = Field(
        default=None,
        description="The allowed values of an `enum` field; required for `enum` and refused "
        "for any other type.",
    )
    item_type: OutputFieldType | None = Field(
        default=None,
        description="The element type of an `array` field, one of `string`, `integer`, "
        "`number`, `boolean` or `date` (not `array` or `enum`); required for `array` and "
        "refused for any other type.",
    )

    @field_validator("type", "item_type", mode="before")
    @classmethod
    def _refuse_old_spelling(cls, v: Any, info: Any) -> Any:
        new = _OLD_OUTPUT_TYPE_NAMES.get(v) if isinstance(v, str) else None
        if new is not None:
            raise ValueError(f"{info.field_name} {v!r} is spelled {new!r}, as in params_schema")
        return v

    @model_validator(mode="after")
    def _shape(self) -> OutputField:
        # enum <-> values and array <-> item_type are mutually entailed; anything else is a typo.
        if self.type is OutputFieldType.enum and not self.values:
            raise ValueError("an 'enum' output field needs 'values'")
        if self.type is not OutputFieldType.enum and self.values is not None:
            raise ValueError("'values' is only valid for an 'enum' output field")
        if self.type is OutputFieldType.array and self.item_type is None:
            raise ValueError("an 'array' output field needs 'item_type'")
        if self.type is not OutputFieldType.array and self.item_type is not None:
            raise ValueError("'item_type' is only valid for an 'array' output field")
        if self.item_type is OutputFieldType.array:
            raise ValueError("'array' of 'array' is not supported; flatten it")
        if self.item_type is OutputFieldType.enum:
            raise ValueError(
                "'array' of 'enum' is not supported (no way to declare per-item 'values'); "
                "use a plain item_type"
            )
        return self


# Always emitted, even with an empty output_schema: the agent's narrative is a first-class,
# projectable field in every bundle. Reserved — a declared field may not shadow these.
_BUILTIN_OUTPUT_FIELDS = ("recommendation", "rationale")

# The reserved `actor.*` CEL namespace (capability-condition context only, ADR 0003) is
# exactly Principal's own fields — read off the model, not restated, so the two can't drift.
_ACTOR_FIELDS = set(Principal.model_fields)


class OutputSchema(BaseModel):
    """The structured object the model must emit each cycle — the "code disposes" gate.

    This is only what the agent *concludes* (narrative + typed domain fields); it is **not**
    what the agent *does* — capability invocations travel a separate ``proposals`` channel
    governed by the registry (validate -> approve -> execute). Every emission is validated
    against this shape; an invalid one is re-asked up to ``max_retries`` and then the cycle
    is parked ``errored`` (logged, last-good state untouched) — never coerced or half-accepted.
    Declared fields are also the domain surface the observability stats sample over.
    """

    model_config = ConfigDict(extra="forbid")

    fields: dict[str, OutputField] = Field(
        default_factory=dict,
        description="Typed fields the model fills beside the built-in `recommendation` and "
        "`rationale`. The key is the field name, a bare identifier other than those two; "
        "a notification rule reads the value as `out.<name>`.",
    )
    max_retries: int = Field(
        default=2,
        ge=0,
        description="Re-asks of the model after an invalid emission, each carrying the "
        "validation errors; once they are spent the cycle ends errored and none of its "
        "proposals run. Every attempt counts toward `limits.max_calls`.",
    )

    @model_validator(mode="after")
    def _names(self) -> OutputSchema:
        clash = sorted(set(self.fields) & set(_BUILTIN_OUTPUT_FIELDS))
        if clash:
            raise ValueError(f"output field name(s) {clash} are reserved built-ins; choose another name")
        # Names must be bare identifiers so out.<name> selectors parse (same rule as measures).
        bad = sorted(n for n in self.fields if not _IDENT_RE.match(n))
        if bad:
            raise ValueError(f"output field name(s) must be bare identifiers: {bad}")
        return self


class OnParentExit(str, Enum):
    """What happens to a live child when its parent's own cycle ends. Reaping happens
    at cycle boundaries and spawn attempts, never on a timer; the engine holds the
    runtime behavior and this only declares the policy."""

    reap = "reap"  # the child is stopped when the parent's cycle ends, or at the next cycle start if a crash left it
    detach = "detach"  # the child is left running; `ttl` still stops it, and it is started again if it ended with the parent's process


class ChildPersistence(str, Enum):
    """Whether a child's own working state survives a reap; its audit record is
    archived on reap either way, never deleted (ADR 0013 §9). The state of a child
    lives in its own folder, named by its alias and then by the spawn's `tag` or, with
    no tag, by a fresh instance id."""

    ephemeral = "ephemeral"  # the child's folder is deleted after its audit record is archived
    persistent = "persistent"  # the folder is kept; a spawn that names the same tag reopens it, one without a tag starts a new folder


class ChildApproval(str, Enum):
    """A per-method approval floor a parent may impose on a child's own capability
    (`ChildRef.approval`); the child keeps its own approval for the method when that is
    stricter. `auto` is deliberately unrepresentable here — a parent-imposed override
    is a restriction, and the widest one may grant is `parent`, never a bypass of
    approval entirely. Excluding `auto` from the *type* (rather than validating it away
    from `ApprovalMode`) makes the worst-case widening structurally impossible to
    express.
    """

    parent = "parent"  # the proposal waits for a release, as under `human`; nothing routes it to the parent
    human = "human"  # the proposal waits for a person's release
    deny = "deny"  # the proposal is rejected


class ChildRef(BaseModel):
    """One child a parent bundle may spawn — parent-side policy only. The child's
    own bundle (referenced by `bundle`) stays the base truth for its goal,
    measures, capabilities, etc.; this model only carries the *restriction* the
    parent additionally imposes, never a second copy of the child's own config.

    `kind` is a discriminator with one value, `bundle`, which nothing reads: it is
    present from day one so a non-bundle child kind can be added without a breaking
    change.

    Validation split: this model checks shape only — identifiers, durations, CEL
    syntax, bounds, caps. Everything that needs the child's own bundle (the file
    loading, the `revision` pin matching, `deny`/`approval` keys naming a capability the
    child has, `extra_condition` and `instructions` leaving a valid bundle) is checked
    when the parent loads through `load_bundle`, which composes every declared child,
    and again at each spawn. Monotonicity — a delta may tighten, never widen — is the
    invariant throughout: `deny` only adds restrictions, `approval` cannot express
    `auto`, and `extra_condition` is AND-composed with the child capability's own
    condition (AND can only tighten), all by construction, not by a runtime check.
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal["bundle"] = Field(
        default="bundle",
        description="The kind of child. `bundle` is the only one, and nothing reads it: "
        "it is reserved so another kind can be added later.",
    )
    bundle: str = Field(
        description="Path of the child's own bundle file, resolved beside the parent's "
        "file; a path that leaves that folder is refused. The file is loaded and composed "
        "when the parent loads and again at each spawn, so a child that does not load, "
        "or does not stay valid under this entry's restrictions, refuses the parent."
    )
    revision: str | None = Field(
        default=None,
        description="Optional pin: must equal the child bundle's derived `revision`, "
        "checked when the parent loads and at each spawn. A child whose file changed "
        "since is refused.",
    )
    deny: list[str] = Field(
        default_factory=list,
        description="Capability methods removed from the child's registry. Each must be "
        "a method the child declares, checked when the parent loads and at each spawn.",
    )
    approval: dict[str, ChildApproval] = Field(
        default_factory=dict,
        description="method -> approval floor for that capability of the child: the "
        "stricter of this and the child's own approval applies. Each key must be a "
        "method the child declares. `auto` cannot be spelled.",
    )
    extra_condition: str | None = Field(
        default=None,
        description="CEL, joined with AND to the condition of every capability the child "
        "keeps, those without one included, so it can only tighten. Its syntax is checked "
        "here; its `m.<name>` references resolve against the child's own measures when "
        "the parent loads and at each spawn.",
    )
    instructions: list[Annotated[str, StringConstraints(max_length=240)]] = Field(
        default_factory=list,
        max_length=25,
        description="Lines appended to the child's own `behavior.principles` at spawn: "
        "steering only, never a hard rule. At most 25 of at most 240 characters, and the "
        "child's own principles count toward the same 25.",
    )
    ttl: Duration | None = Field(
        default=None,
        description="How long after its spawn the child may live. A child past it is "
        "stopped at the next cycle boundary or spawn attempt, not by a timer. None sets "
        "no limit.",
    )
    on_parent_exit: OnParentExit = Field(
        default=OnParentExit.reap,
        description="What happens to this child when the parent's own cycle ends: "
        "`reap` stops it, `detach` leaves it running.",
    )
    persistence: ChildPersistence = Field(
        default=ChildPersistence.ephemeral,
        description="Whether the child's own working state survives a reap: `ephemeral` "
        "deletes it after the audit record is archived, `persistent` keeps it, and a "
        "spawn that names the same `tag` reopens it. The audit record is archived on reap "
        "either way, never deleted.",
    )

    @model_validator(mode="after")
    def _extra_condition_syntax(self) -> ChildRef:
        # Parent-load-time is syntax-only (see class docstring): the child's own
        # measures/actor fields aren't known here, so we can't run the usual
        # "compile before load" reference check — only prove the CEL parses.
        if self.extra_condition is not None:
            compile_cel(self.extra_condition)
        return self


class AgentsSpec(BaseModel):
    """The `agents:` entry — parent-side child policy only. Depth
    and width are the tree-shape caps: `max_depth` bounds subtree generations
    below this bundle (the engine min-composes it down the lineage: `remaining =
    min(parent_remaining - 1, own_max_depth)`); `max_children`
    bounds concurrent live children. `children` is alias -> `ChildRef`; the alias
    is a bare identifier (so it can be referenced elsewhere, e.g. instance
    namespacing/tags) and is collision-safe by dict construction — no separate
    duplicate check needed, unlike the list-shaped `adapters`/`capabilities`.
    """

    model_config = ConfigDict(extra="forbid")

    max_depth: int = Field(
        default=1,
        ge=1,
        description="Generations of children this bundle may start below itself: 1 "
        "allows children but no grandchildren. The engine min-composes it down the "
        "lineage: remaining = min(parent_remaining - 1, own_max_depth).",
    )
    max_children: int = Field(
        default=1,
        ge=1,
        description="Most children of this bundle that may be live at once; a spawn past "
        "it is refused until one is reaped.",
    )
    children: dict[str, ChildRef] = Field(
        default_factory=dict,
        description="alias -> ChildRef: the children this bundle may spawn, and no "
        "others. The alias is a bare identifier.",
    )

    @model_validator(mode="after")
    def _alias_identifiers(self) -> AgentsSpec:
        bad = sorted(a for a in self.children if not _IDENT_RE.match(a))
        if bad:
            raise ValueError(f"child alias(es) must be bare identifiers: {bad}")
        return self


class Schedule(BaseModel):
    """The timer of a bundle that has no goal (a goal's timer is `goal.evaluate_every`)."""

    model_config = ConfigDict(extra="forbid")

    every: Duration = Field(
        description="How often the timer runs a cycle: the same Duration grammar as "
        "`goal.evaluate_every`."
    )


class BundleKind(str, Enum):
    goal = "goal"  # reasons toward its `goal`, re-evaluated on a timer; the default
    chat = "chat"  # serves customers turn by turn on its `channels`; has no `goal`


class ChatChannel(BaseModel):
    """One way a customer reaches a bundle of `kind: chat`: a name and the identity the
    customer is known by on it."""

    model_config = ConfigDict(extra="forbid")

    name: _VaultName = Field(
        description="The channel's label, unique in `channels`: letters, digits, '_' and '-'."
    )
    identity: Annotated[str, StringConstraints(min_length=1, max_length=120)] = Field(
        description="How a customer is named on this channel (a phone number, a handle): a "
        "short string, up to 120 characters."
    )


class Conversations(BaseModel):
    """How long a chat conversation lives; both timers are off unless set."""

    model_config = ConfigDict(extra="forbid")

    idle_close: Duration | None = Field(
        default=None,
        description="After this long without a turn a conversation closes, and the customer's "
        "next turn opens a new one. Unset never closes one. Refused at load on a bundle whose "
        "`kind` is 'goal'.",
    )
    delete_after: Duration | None = Field(
        default=None,
        description="After this long a closed conversation's text is deleted; its audit rows "
        "stay. Unset never deletes. Refused at load on a bundle whose `kind` is 'goal'.",
    )


class Handoff(BaseModel):
    """Who may take a chat conversation over from the model."""

    model_config = ConfigDict(extra="forbid")

    operators: list[_Role] = Field(
        default_factory=list,
        description="The roles that may take a conversation over and hand it back. Empty "
        "means nobody may. Refused at load on a bundle whose `kind` is 'goal'.",
    )


class ChoiceOption(BaseModel):
    """One option a chat turn may offer the person: a bare identifier the model chooses by, and the
    label a client shows. The model never writes a label (ADR 0007 §1: it chooses among declared ids)."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(
        description="The option's bare identifier (letters, digits, '_'), unique within `choices`. The model "
        "answers with this id and nothing else."
    )
    label: Annotated[str, StringConstraints(min_length=1)] = Field(
        description="What a client shows for the option: a non-empty string."
    )
    capability: str | None = Field(
        default=None,
        description="The method a pick of this option runs: a method the bundle declares in "
        "`capabilities`, or `request_human` (Loom's own: it hands the conversation to a person, "
        "and needs `handoff.operators`). Loom fills `request_human`'s reason with the option's "
        "label, so it takes no `params`. Unset, a pick only records the id.",
    )
    params: dict[str, Any] = Field(
        default_factory=dict,
        description="The fixed parameters the pick's capability runs with. Refused at load unless "
        "they validate against that capability's `params_schema` (its `customer` property is Loom's "
        "to fill, so it is left out of `required` and may not be set here). Needs `capability`; "
        "empty for `request_human`.",
    )
    expires_after: Duration | None = Field(
        default=None,
        description="How long after the option was offered a pick still runs its capability, as a "
        "Duration counted from the turn that offered it. Unset, a pick never expires. Counts only "
        "for an option with `capability`.",
    )

    @model_validator(mode="after")
    def _params_need_a_capability(self) -> ChoiceOption:
        if self.params and self.capability is None:
            raise ValueError(f"choice option {self.id!r}: `params` need a `capability`")
        if self.params and self.capability == "request_human":
            raise ValueError(
                f"choice option {self.id!r}: capability 'request_human' takes no `params` "
                "(Loom fills its reason with the label)"
            )
        return self

    @field_validator("id")
    @classmethod
    def _id_is_identifier(cls, v: str) -> str:
        if not _IDENT_RE.match(v):
            raise ValueError(f"choice id {v!r} must be a bare identifier (letters, digits, '_')")
        return v

    @field_validator("label")
    @classmethod
    def _label_has_text(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("choice label must not be blank")
        return v


class Choices(BaseModel):
    """The options a chat turn may offer, declared once; the model chooses among them per turn."""

    model_config = ConfigDict(extra="forbid")

    max_per_turn: int = Field(
        ge=1,
        description="The most option ids one turn may choose; a positive integer.",
    )
    options: list[ChoiceOption] = Field(
        min_length=1,
        description="The declared options, in the order a client offers them; at least one. Ids are unique.",
    )

    @model_validator(mode="after")
    def _ids_are_unique(self) -> Choices:
        repeated = _dupes([o.id for o in self.options])
        if repeated:
            raise ValueError(f"`choices.options` repeats the id(s) {repeated}")
        return self


class Secrets(BaseModel):
    """The vault namespaces a bundle may read."""

    model_config = ConfigDict(extra="forbid")

    namespaces: list[_VaultName] = Field(
        default_factory=list,
        description="The `<namespace>` part of every `vault://<namespace>/<name>` the bundle "
        "names (inference, capabilities, notification channels, storage, adapter auth). A "
        "reference to any other namespace is refused at load; none declared means none read.",
    )


class Bundle(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(
        description="Stable agent identity; keys memory, audit, the hub. A plain name "
        "(letters, digits, '_', '-', '.', not starting with '.'), never a path: it names "
        "the store file and the workspace folder."
    )
    schema_version: str = Field(
        description="Which Bundle contract this file targets (ADR 0002). Required on every "
        "bundle (apiVersion-style) and exactly one of the versions this runtime reads "
        "(today 'v1'). `Bundle` itself refuses any other spelling as not a version this "
        "runtime reads, an older-looking 'v0' included. The loader (`load_bundle`) first "
        "says which kind of wrong it is: a newer major is refused with 'upgrade Loom', "
        "rather than misread, and the rest as unrecognized."
    )
    kind: BundleKind = Field(
        default=BundleKind.goal,
        description="'goal' reasons toward `goal` and needs one; 'chat' serves customers turn "
        "by turn on its `channels`, needs at least one, and refuses `goal` and every field "
        "only a goal reads. The chat-only fields (`channels`, `choices`, `conversations`, "
        "`limits.per_customer`, `handoff`, a capability's `customer`) are refused on 'goal'.",
    )
    channels: list[ChatChannel] = Field(
        default_factory=list,
        description="The ways customers reach a 'chat' bundle; names are unique and there is "
        "at least one. Refused at load on a bundle whose `kind` is 'goal'.",
    )
    choices: Choices | None = Field(
        default=None,
        description="The options a chat turn may offer the person, declared once: `max_per_turn` ids at most "
        "per turn, chosen among `options`. Unset offers none. Refused at load on a bundle whose `kind` is 'goal'.",
    )
    conversations: Conversations = Field(
        default_factory=Conversations,
        description="How long a chat conversation lives: `idle_close` and `delete_after`, both "
        "off by default.",
    )
    handoff: Handoff = Field(
        default_factory=Handoff,
        description="Who may take a chat conversation over from the model.",
    )
    secrets: Secrets = Field(
        default_factory=Secrets,
        description="The vault namespaces the bundle may read; a `secret_ref` into any other is "
        "refused at load.",
    )
    goal: ObjectiveSpec | None = Field(
        default=None,
        description="The named conditions the agent reasons toward, and how often they are "
        "re-evaluated. Required when `kind` is 'goal'; refused when it is 'chat', whose agent has "
        "no heartbeat unless it declares `schedule`, whose timer runs a cycle that pulls and "
        "notifies and never asks the model. Otherwise it runs only when a consumer drives it, "
        "by a chat turn or on demand.",
    )
    schedule: Schedule | None = Field(
        default=None,
        description="A timer for a 'chat' bundle: a cycle runs every `every`, pulling the "
        "adapters and evaluating notifications with their cooldown; it never asks the model. "
        "`python -m loom.config --launchd` renders its launchd plist from it. Refused on a "
        "bundle with a goal, whose timer is `goal.evaluate_every`.",
    )
    measures: dict[str, MeasureSpec] = Field(
        default_factory=dict,
        description="name -> aggregate over Loom's own logs; the name keys m.<name> and is a "
        "bare identifier. Every m.* referenced by an objective, capability condition or "
        "notification trigger must resolve here; a measure nothing reads is computed anyway "
        "and warned about.",
    )
    timezone: str | None = Field(
        default=None,
        description="The IANA zone name ('America/Mexico_City', spelled as the tz database "
        "spells it, so the same bundle loads on every OS) a measure's calendar `period` "
        "is read in, or 'host': the host embedding Loom passes the zone to `run_cycle` every "
        "cycle, and a cycle with none (or one for a bundle that does not declare 'host') is "
        "refused before it runs (ADR 0012); `python -m loom.core` and `python -m loom.api` "
        "have no host and refuse 'host' at load. Required when any measure uses `period`; "
        "there is no silent UTC default, since a UTC day is not the person's day.",
    )
    behavior: BehaviorSpec = Field(
        description="The system message's soft steering: a directive, optional principles "
        "and a personality, each length-capped."
    )
    adapters: list[AdapterConfig] = Field(
        default_factory=list,
        description="The sources observations are read from each cycle, in order; names are "
        "unique.",
    )
    memory: MemoryPolicyConfig = Field(
        default_factory=TieredMemory,
        description="How recent observations are assembled into the model's context each "
        "cycle, chosen by `policy` (default 'tiered').",
    )
    storage: StorageConfig = Field(
        default_factory=StorageConfig,
        description="Where this agent's observation log and audit ledger live and how its "
        "footprint stays bounded (a local SQLite file).",
    )
    audit: AuditConfig = Field(
        default_factory=AuditConfig,
        description="What the audit ledger keeps of each proposal's model text.",
    )
    export: dict[str, ExportProjection] = Field(
        default_factory=dict,
        description="name -> ExportProjection over the audit ledger (ADR 0009); dict-keyed "
        "so a duplicate projection name is unspellable (same idiom as child aliases). "
        "Declaring one here runs nothing -- the exporter engine "
        "(`src/loom/export/engine.py`) reads it by name.",
    )
    capabilities: list[Capability] = Field(
        default_factory=list,
        description="The actions the model may propose, each gated and executed through "
        "validate -> approve -> execute; methods are unique.",
    )
    inference: InferenceConfig = Field(description="Which model answers each cycle and how it is reached.")
    limits: Limits = Field(
        default_factory=Limits,
        description="The safety circuit breaker on model calls and tokens per rolling window.",
    )
    output_schema: OutputSchema = Field(
        default_factory=OutputSchema,
        description="Shape the model must emit each cycle (validated; 'code disposes'). "
        "Built-in recommendation/rationale plus optional typed domain fields.",
    )
    notifications: dict[str, NotificationRule] = Field(
        default_factory=dict,
        description="label -> code-disposed alert rule; the label is the routable semantic "
        "identity. A fired rule emits a delivery-agnostic notification object "
        "{rule, severity, text, ts, context}; the engine persists then delivers it to the "
        "rule's channels (ADR 0010) — see notification_channels.",
    )
    notification_channels: dict[str, NotificationChannel] = Field(
        default_factory=lambda: {DEFAULT_NOTIFICATION_CHANNEL: {"transport": "stdout"}},
        validate_default=True,
        description="label -> delivery channel. Dict-keyed so a duplicate label is "
        "unspellable (same idiom as export projections/child aliases). Defaults to one "
        "'stdout' channel so a notification rule can never fire into the void (ADR 0010); "
        "a bundle that sets this without a 'stdout' label must name channels on every rule.",
    )
    observability: ObservabilityConfig = Field(
        default_factory=ObservabilityConfig,
        description="Opt-in representation statistics recorded per cycle.",
    )
    agents: AgentsSpec = Field(
        default_factory=AgentsSpec,
        description="Parent-side policy for child agents this bundle may spawn "
        "(depth/width caps + alias -> ChildRef). The child's own bundle stays the "
        "base truth for its goal/measures/capabilities; this is restriction only.",
    )
    revision: str = Field(
        default="",
        description="System-derived content hash; never set by the user. A value other "
        "than the derived hash is refused at load.",
    )

    @field_validator("schema_version")
    @classmethod
    def _schema_version_is_known(cls, v: str) -> str:
        if v not in SCHEMA_VERSIONS:
            raise ValueError(
                f"schema_version {v!r} is not a version this runtime reads "
                f"({', '.join(SCHEMA_VERSIONS)}); ADR 0002"
            )
        return v

    @model_validator(mode="after")
    def _kind_fits_its_fields(self) -> Bundle:
        kind = self.kind.value
        if self.kind is BundleKind.goal:
            if self.goal is None:
                raise ValueError(
                    "kind 'goal' needs `goal`: a bundle that serves customers instead is "
                    "`kind: chat`"
                )
            chat_only = {
                "channels": bool(self.channels),
                "conversations.idle_close": self.conversations.idle_close is not None,
                "conversations.delete_after": self.conversations.delete_after is not None,
                "limits.per_customer": self.limits.per_customer is not None,
                "handoff.operators": bool(self.handoff.operators),
                "choices": self.choices is not None,
            }
            for cap in self.capabilities:
                chat_only[f"capability {cap.method!r} customer"] = cap.customer is not None
                chat_only[f"capability {cap.method!r} after 'final'"] = cap.after is CapabilityAfter.final
            set_here = [name for name, is_set in chat_only.items() if is_set]
            if set_here:
                raise ValueError(
                    f"kind {kind!r} refuses {set_here}: they belong to a bundle of `kind: chat`"
                )
            return self
        if self.goal is not None:
            raise ValueError(
                f"kind {kind!r} refuses `goal`: a chat bundle reasons per turn and has no "
                "objectives to evaluate (its timer is `schedule`)"
            )
        if not self.channels:
            raise ValueError(f"kind {kind!r} needs at least one entry in `channels`")
        dupes = _dupes([c.name for c in self.channels])
        if dupes:
            raise ValueError(f"kind {kind!r}: `channels` repeats the name(s) {dupes}")
        for field, values in (
            ("handoff.operators", self.handoff.operators),
            ("secrets.namespaces", self.secrets.namespaces),
        ):
            repeated = _dupes(values)
            if repeated:
                raise ValueError(f"kind {kind!r}: `{field}` repeats {repeated}")
        return self

    @model_validator(mode="after")
    def _request_human_is_loom_s(self) -> Bundle:
        # `request_human` is Loom's own action on a chat bundle with `handoff.operators` (`core.handoff`): a
        # bundle's capability of that name would shadow it, so the name is not the bundle's to declare.
        if any(c.method == "request_human" for c in self.capabilities):
            raise ValueError("capability 'request_human' is Loom's own built-in name: choose another method name")
        return self

    @model_validator(mode="after")
    def _choice_options_fit_their_capabilities(self) -> Bundle:
        # A pick runs its option's capability before any model call (goal 19), so the name and the fixed
        # params must hold at load: a declared method (or `request_human`, which needs `handoff.operators`),
        # and params that validate against its params_schema, with the customer property left to Loom.
        if self.choices is None:
            return self
        declared = {c.method: c for c in self.capabilities}
        for opt in self.choices.options:
            if opt.capability is None:
                continue
            if opt.capability == "request_human":
                if not self.handoff.operators:
                    raise ValueError(
                        f"choice option {opt.id!r}: capability 'request_human' needs `handoff.operators`"
                    )
                continue
            cap = declared.get(opt.capability)
            if cap is None:
                raise ValueError(
                    f"choice option {opt.id!r}: capability {opt.capability!r} is not declared in `capabilities`"
                )
            schema = cap.params_schema
            if cap.customer is not None:
                if cap.customer in opt.params:
                    raise ValueError(
                        f"choice option {opt.id!r}: params set {cap.customer!r}, the customer property "
                        "Loom fills from the turn"
                    )
                schema = {**schema, "required": [n for n in schema.get("required", []) if n != cap.customer]}
            error = next(iter(jsonschema.Draft202012Validator(schema).iter_errors(opt.params)), None)
            if error is not None:
                raise ValueError(
                    f"choice option {opt.id!r}: params do not validate against capability {cap.method!r}: "
                    f"{error.message}"
                )
        return self

    @model_validator(mode="after")
    def _one_timer(self) -> Bundle:
        if self.goal is not None and self.schedule is not None:
            raise ValueError(
                "`goal` and `schedule` are both set: a bundle with a goal is timed by "
                "`goal.evaluate_every`, and `schedule` is the timer of a bundle with no goal; "
                "one bundle never has two timers"
            )
        return self

    @model_validator(mode="after")
    def _validate_and_derive(self) -> Bundle:
        # Semantic-recall policies need a vector index; non-vector policies don't. The
        # need is read off the typed policy.
        if _memory_uses_vectors(self.memory) and self.storage.backend not in _VECTOR_CAPABLE:
            raise ValueError(
                f"this memory policy needs semantic recall (vectors), but backend "
                f"'{self.storage.backend.value}' has none — choose a vector-capable "
                f"backend or drop embeddings/retrieval."
            )
        # Retention floor: an explicit raw_window must not roll up full-resolution data a
        # live measure still scans. (When None it is *derived* from this max at runtime, so
        # the guard only bites an explicit under-specification.) The floor is the longest
        # measure *reach* (`MeasureSpec.reach`: window + offset, or a period's longest
        # span) -- the same reach `_stated_raw_window` derives. All-time measures need
        # only sufficient statistics, which survive rollup, so they don't raise it.
        raw_window = self.storage.retention.raw_window
        if raw_window is not None:
            reaching = [m for m in self.measures.values() if m.reach() is not None]
            if reaching:
                widest = max(reaching, key=lambda m: m.reach())
                longest = widest.reach()
                if parse_duration(raw_window) < longest:
                    how = "a period's longest span plus a day" if widest.period else "window + offset"
                    raise ValueError(
                        f"storage.retention.raw_window ({raw_window}) is shorter than the "
                        f"longest measure reach, {how} ({longest}); it would roll "
                        f"up rows a live measure still needs. Raise raw_window or leave it "
                        f"unset to derive it."
                    )
        # Uniqueness: measures/notifications are dict-keyed (collision-safe by
        # construction); adapters and capabilities are lists with no such guard, so a
        # copy-pasted entry silently shadows the original at runtime unless caught here.
        dup_adapters = _dupes([a.name for a in self.adapters])
        if dup_adapters:
            raise ValueError(f"duplicate adapter name(s): {dup_adapters}")
        # A name is a file name (a Singer tap's bookmark): on a case-insensitive volume two names
        # that differ only by case would share one file, so the bundle must not load on one OS only.
        folded = _dupes([a.name.casefold() for a in self.adapters])
        if folded:
            names = sorted(a.name for a in self.adapters if a.name.casefold() in folded)
            raise ValueError(
                f"adapter names {names} differ only by case: on a case-insensitive volume they "
                "share one bookmark file (ADR 0012: the same bundle, the same answer on every OS) "
                "-- rename one"
            )
        dup_caps = _dupes([c.method for c in self.capabilities])
        if dup_caps:
            raise ValueError(f"duplicate capability method(s): {dup_caps}")
        # Integrity: every m.* a CEL touches must resolve to a declared measure. This is
        # the "compile before load" check — a dangling m.foo is a broken bundle, caught
        # here, not at runtime. (The label keying an objective is a free identifier; only
        # the m.* references are constraints.)
        for mname in self.measures:
            if not _IDENT_RE.match(mname):
                raise ValueError(
                    f"measure name '{mname}' must be a valid identifier (it is read as m.{mname})"
                )
        referenced: set[str] = set()
        for obj in (self.goal.resolved() if self.goal is not None else {}).values():
            OBJECTIVE_CONDITION.refuse_unbound(obj.condition)
            referenced |= measure_refs(obj.condition)
        for cap in self.capabilities:
            if cap.condition:
                CAPABILITY_CONDITION.refuse_unbound(cap.condition)
                referenced |= measure_refs(cap.condition)
                # A condition's actor.* refs must resolve to a Principal field — the same
                # "compile before load" discipline as m.*/out.* (see out.* check below).
                bad_actor = measure_refs(cap.condition, root="actor") - _ACTOR_FIELDS
                if bad_actor:
                    raise ValueError(
                        f"capability '{cap.method}' condition references actor.* field(s) "
                        f"{sorted(bad_actor)} not in Principal ({sorted(_ACTOR_FIELDS)})"
                    )
        # A notification trigger is CEL too: its names are `NOTIFICATION_WHEN`'s, its m.* refs
        # must resolve like any other, and its out.* refs are held to the output the
        # model must fill: the built-ins and the fields declared `required` (an optional
        # field the model omits would fail the rule on that cycle). A `message` template
        # is held to the same fields.
        allowed_out_refs = set(_BUILTIN_OUTPUT_FIELDS) | set(self.output_schema.fields)
        always_out = set(_BUILTIN_OUTPUT_FIELDS) | {
            n for n, f in self.output_schema.fields.items() if f.required
        }
        for label, rule in self.notifications.items():
            NOTIFICATION_WHEN.refuse_unbound(rule.when)
            referenced |= measure_refs(rule.when)
            out_refs = measure_refs(rule.when, root="out")
            bad_out = out_refs - allowed_out_refs
            if bad_out:
                raise ValueError(
                    f"notification '{label}' references out.* field(s) {sorted(bad_out)} not "
                    f"in the built-ins {_BUILTIN_OUTPUT_FIELDS} or output_schema.fields "
                    f"({sorted(self.output_schema.fields)})"
                )
            if out_refs - always_out:
                raise ValueError(
                    f"notification '{label}' reads out.* field(s) {sorted(out_refs - always_out)}, "
                    "which the model may omit: declare them `required: true` in "
                    "output_schema.fields, or the rule fails on a cycle without them"
                )
            if rule.message is not None:
                for field in NOTIFICATION_MESSAGE.refuse_unbound_template(rule.message):
                    name = field.removeprefix("out.")
                    if name == field or name not in always_out:
                        raise ValueError(
                            f"notification '{label}' message {rule.message!r} fills {{{field}}}, "
                            f"but a template fills only out.<field> for one of "
                            f"{sorted(always_out)} (the built-ins and the `required` output fields)"
                        )
            # Every channel label a rule routes to -- named explicitly or defaulted --
            # must exist, checked at load, never at delivery time (ADR 0010 DoD). An
            # unset `channels` still names DEFAULT_NOTIFICATION_CHANNEL, so a bundle
            # that overrides notification_channels without a 'stdout' entry and leaves
            # a rule's channels unset fails here too -- "fire into the void" stays
            # unrepresentable rather than a silent no-op at delivery.
            wanted_channels = rule.resolved_channels()
            missing_channels = sorted(set(wanted_channels) - set(self.notification_channels))
            if missing_channels:
                raise ValueError(
                    f"notification '{label}' names channel(s) not declared in "
                    f"notification_channels: {missing_channels} "
                    f"(declared: {sorted(self.notification_channels)})"
                )
        dangling = referenced - set(self.measures)
        if dangling:
            raise ValueError(
                f"objectives/conditions reference undeclared measures: {sorted(dangling)} "
                f"(declared: {sorted(self.measures)})"
            )
        # A condition on `action.params.<x>` is evaluated on the model's proposal: a param the
        # proposal may omit would raise there and halt the cycle, so only a param the
        # `params_schema` requires (validated before the gate) may be read.
        for cap in self.capabilities:
            required = cap.params_schema.get("required", [])
            optional = path_refs(cap.condition, ("action", "params")) - set(required) if cap.condition else set()
            if optional:
                raise ValueError(
                    f"capability '{cap.method}' condition reads action.params.* field(s) "
                    f"{sorted(optional)}, which the model may omit: list them under `required` in "
                    "params_schema, or the condition fails on a proposal without them"
                )
        # The reverse is advisory, not an error: a declared measure no objective/condition
        # reads is still computed (e.g. for display), but is often a config smell.
        unused = set(self.measures) - referenced
        if unused:
            warnings.warn(
                f"measures declared but never referenced by an objective or condition: "
                f"{sorted(unused)} — still computed; remove if unintended.",
                UnusedMeasureWarning,
                stacklevel=2,
            )
        # revision = content hash, recomputed every load. A user value that differs
        # would be silently overwritten, so it is refused; one equal to the hash is
        # what a JSON round-trip of a loaded bundle carries, and stands as-is.
        payload = self.model_dump(mode="json", exclude={"revision"})
        blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(blob.encode()).hexdigest()[:16]
        if self.revision and self.revision != digest:
            raise ValueError(
                f"revision {self.revision!r} is system-derived (the content hash, here "
                f"{digest!r}) and never set by the user -- remove it"
            )
        object.__setattr__(self, "revision", digest)
        return self

    @model_validator(mode="after")
    def _measure_fields_declared(self) -> Bundle:
        # Catalog values are the field vocabulary: a `fields.<name>` measure
        # field or group_by must name a top-level field some adapter's catalog entry
        # declares, so a typo (`fields.amout`) is refused here rather than aggregating
        # or bucketing nulls. The vocabulary is complete only when there is an
        # adapter and every adapter declares a catalog -- a catalog-less one could
        # supply any field -- so otherwise nothing is checked. An entry with an empty
        # field map still counts as declared: it declares no fields. Column refs and
        # CEL filter/of are out of scope.
        if not self.adapters or not all(a.catalog for a in self.adapters):
            return self
        declared = {
            name
            for adapter in self.adapters
            for schema in adapter.catalog.values()
            for name in schema
        }
        undeclared = []
        for mname, measure in self.measures.items():
            refs = [("field", measure.field)] + [("group_by", ref) for ref in measure.group_refs()]
            for key, ref in refs:
                if ref is None or not ref.startswith("fields."):
                    continue
                top = ref.removeprefix("fields.").split(".")[0]
                if top not in declared:
                    undeclared.append(f"measure {mname!r} {key} {ref!r} ({top!r})")
        if undeclared:
            raise ValueError(
                "measure fields name no field declared in any adapter catalog: "
                + "; ".join(undeclared)
                + f" (declared: {sorted(declared)})"
            )
        return self

    @model_validator(mode="after")
    def _export_payload_columns(self) -> Bundle:
        # Unexportable data is unreferenceable (ADR 0009 §3) -- needs `audit` +
        # `export` together, so this lives on Bundle, not ExportProjection.
        # `full` gates nothing; `lean` gates every payload
        # column; `custom` gates down to exactly `audit.keep`.
        if self.audit.payloads is AuditPayloads.full:
            return self
        kept = (
            frozenset(ExportColumn(c.value) for c in self.audit.keep)
            if self.audit.keep
            else frozenset()
        )
        for name, projection in self.export.items():
            row = projection.row
            referenced = {row.prompt, row.completion, *row.meta} & _PAYLOAD_EXPORT_COLUMNS
            if not referenced:
                continue
            if self.audit.payloads is AuditPayloads.lean:
                raise ValueError(
                    f"export projection '{name}' references payload column(s) "
                    f"{sorted(c.value for c in referenced)}, but audit.payloads is "
                    "'lean' (no payload text is stored)"
                )
            not_kept = referenced - kept
            if not_kept:
                raise ValueError(
                    f"export projection '{name}' references payload column(s) "
                    f"{sorted(c.value for c in not_kept)} not in audit.keep "
                    f"({sorted(c.value for c in kept)}) under audit.payloads: custom"
                )
        return self

    @model_validator(mode="after")
    def _human_gate_needs_model_output(self) -> Bundle:
        # A releasable proposal is unspellable if nothing could ever release it
        # (ADR 0007 §1, ADR 0003 §7). `method`/
        # `params` are stored exactly once, in `model_output` on the `proposed`
        # row (`executor.py:64-69`) -- the only record a release could read
        # back. `lean` never keeps it; `custom` keeps it only when `keep`
        # names it. `parent` is included alongside `human`: it takes the same
        # pending-forever path today (its own sign-off routing is unbuilt,
        # ADR 0003), so it would be just as unreleasable.
        if _keeps_model_output(self.audit.payloads, self.audit.keep):
            return self
        non_auto = (ApprovalMode.human, ApprovalMode.parent)
        offenders = sorted(c.method for c in self.capabilities if c.approval in non_auto)
        if offenders:
            raise ValueError(
                f"capabilities {offenders} have approval in "
                f"{sorted(m.value for m in non_auto)}, but audit.payloads is "
                f"{self.audit.payloads.value!r} and discards model_output -- "
                "method/params are stored exactly once, in model_output on the "
                "proposed ledger row, so a proposal from these capabilities "
                "could never be released (approved/rejected) once parked at "
                "the gate; use audit.payloads: full, or 'custom' with "
                "model_output in keep"
            )
        return self

    @model_validator(mode="after")
    def _session_needs_model_text(self) -> Bundle:
        # A kept session is a conversation the coding agent's CLI stores in its own folder, outside
        # Loom's retention and erasure, so it is refused where the payload policy says no model text
        # is kept -- as ADR 0013 §8 refuses a transcript there, by the same predicate.
        if self.inference.session is SessionMode.keep and not _keeps_model_output(self.audit.payloads, self.audit.keep):
            raise ValueError(
                f"inference.session 'keep' needs audit.payloads 'full', or 'custom' with 'model_output' in keep, "
                f"but audit.payloads is {self.audit.payloads.value!r} and keeps no model text -- the coding agent "
                "stores the conversation outside Loom's retention and erasure; use session: fresh or keep the model text"
            )
        return self

    @model_validator(mode="after")
    def _name_is_a_plain_path_segment(self) -> Bundle:
        # The name is a file name already (`<data folder>/<name>.sqlite3`, the store) and,
        # for a `workspace: true` capability, a folder name too (`<store folder>/workspaces/
        # <name>/<method>/`, ADR 0008 §1). A bundle never points Loom at a path, so a name like
        # `../x` or `a/b` is refused for every bundle, not only those that use a workspace.
        if not _PATH_SEGMENT_RE.fullmatch(self.name):
            raise ValueError(
                f"bundle name {self.name!r} must be a plain name (letters, digits, '_', '-', "
                "'.', not starting with '.'), never a path: it names the store file "
                "and, for a `workspace: true` capability, the workspace folder"
            )
        return self

    @model_validator(mode="after")
    def _timezone_names_a_zone_when_a_period_needs_one(self) -> Bundle:
        # A calendar `period` is read in one zone (ADR 0004), and nothing defaults it:
        # UTC midnight is not the person's midnight, so a bundle that cannot say which
        # zone is refused rather than guessed. 'host' defers the name to each cycle
        # (`safety/zone.py::validate_host_timezone`); a name is checked here against the
        # same tz database, in its canonical spelling only, as `source_timezone` is (an
        # empty database is an environment fact `config/preflight.py` reports, not a
        # bundle error -- `_zone_problem`).
        zone = self.timezone
        problem = None if zone is None or zone == HOST_TIMEZONE else _zone_problem(zone)
        if problem:
            raise ValueError(
                f"timezone {zone!r} {problem}: set a zone key such as "
                f"'America/Mexico_City', or '{HOST_TIMEZONE}' to have the host supply it "
                "each cycle"
            )
        periodic = sorted(n for n, m in self.measures.items() if m.period is not None)
        if periodic and zone is None:
            raise ValueError(
                f"measure(s) {periodic} use `period` but the bundle declares no `timezone`: "
                f"a period is read in one zone and none is assumed -- set timezone to an "
                f"IANA name such as 'America/Mexico_City', or '{HOST_TIMEZONE}' to have the "
                "host supply it each cycle"
            )
        return self

    @model_validator(mode="after")
    def _refuse_unhonored(self) -> Bundle:
        # A field validates only if the runtime honors it (ADR 0007 §7). When a
        # feature ships, deleting its line here is the whole un-refusal.
        refused: list[str] = []
        if isinstance(self.memory, SummaryBufferMemory | EntityMemory):
            refused.append(
                f"memory.policy {self.memory.policy!r} has no runtime reader yet"
            )
        if isinstance(self.memory, RetrievalMemory):
            refused.append("memory.policy 'retrieval' has no runtime reader yet")
        if isinstance(self.memory, TieredMemory) and self.memory.embed_cold:
            refused.append("memory.embed_cold: true has no runtime reader yet")
        if self.audit.archive_after is not None:
            refused.append("audit.archive_after has no runtime reader yet")
        if self.audit.erasure is not ErasureScope.none:
            refused.append(
                f"audit.erasure {self.audit.erasure.value!r} has no runtime reader yet"
            )
        for cap in self.capabilities:
            unread = [f for f in ("reference",) if getattr(cap, f) is not None]
            if unread:
                refused.append(
                    f"capability {cap.method!r} {'/'.join(unread)} has no runtime "
                    "reader yet"
                )
        if self.storage.secret_ref is not None:
            refused.append("storage.secret_ref has no runtime reader yet")
        # Only `path` is read (`storage/sqlite_backend.py`); any other key is inert.
        unread_opts = sorted(set(self.storage.options) - {"path"})
        if unread_opts:
            refused.append(f"storage.options {unread_opts} has no runtime reader yet")
        if self.inference.structured_output is not StructuredOutputMode.prompt_fallback:
            refused.append(
                f"inference.structured_output {self.inference.structured_output.value!r} "
                "has no runtime reader yet"
            )
        if refused:
            raise ValueError(
                "refused at load -- declared but not honored by the runtime: "
                + "; ".join(refused)
            )
        return self

    @model_validator(mode="after")
    def _secret_namespaces_are_declared(self) -> Bundle:
        # A bundle reads only the namespaces it declares (goal 12's rule): every vault
        # pointer the bundle names is checked here, wherever it sits.
        refs: dict[str, str | None] = {
            "inference.secret_ref": self.inference.secret_ref,
            "storage.secret_ref": self.storage.secret_ref,
        }
        for cap in self.capabilities:
            refs[f"capability {cap.method!r} secret_ref"] = cap.secret_ref
        for label, channel in self.notification_channels.items():
            refs[f"notification_channels.{label}.secret_ref"] = channel.secret_ref
        for adapter in self.adapters:
            refs[f"adapter {adapter.name!r} auth.secret_ref"] = adapter.auth.secret_ref
        declared = set(self.secrets.namespaces)
        from ..secrets import namespace_for  # lazy: the secrets package imports contracts

        if namespace_for(self.name) in declared:
            raise ValueError(
                f"`secrets.namespaces` lists {namespace_for(self.name)!r}, the namespace of this "
                "agent's API caller tokens; a handler must never be handed token records"
            )
        stray = [
            f"{field} {ref!r}"
            for field, ref in refs.items()
            if ref is not None and ref.removeprefix("vault://").split("/", 1)[0] not in declared
        ]
        if stray:
            raise ValueError(
                f"kind {self.kind.value!r}: {'; '.join(stray)} uses a namespace not listed "
                f"in `secrets.namespaces` ({sorted(declared)}); declare it there"
            )
        return self

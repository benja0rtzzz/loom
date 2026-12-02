"""Bundle loading — the config seam's front door.

A bundle is authored in YAML (comments + readability matter for a human-owned surface
carrying CEL and thresholds) but JSON is accepted too; both are the same mapping once
parsed, validated by the Pydantic models in ``contracts/`` — one ``model_validate``
path, no format lock-in (open protocols at every seam).

``describe_agent`` renders an illustrative *definition* of an agent (what it is set up
to pursue) — not a runtime outcome; there is no engine yet. Useful while the schema is
still being built entry-by-entry.

    python -m loom.config docs/bundle.finance.yaml
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from ..contracts.adapter import Transport
from ..contracts.bundle import HOST_PROVIDER, HOST_TIMEZONE, SCHEMA_VERSIONS, Bundle
from ..errors import BundleInvalid
from ..inference.embeddings import embeddings_importable


def load_config(path: str | Path) -> dict[str, Any]:
    """Parse a bundle file (``.yaml``/``.yml`` or ``.json``) into a mapping."""
    p = Path(path)
    text = p.read_text()
    if p.suffix in (".yaml", ".yml"):
        return yaml.safe_load(text)
    if p.suffix == ".json":
        return json.loads(text)
    raise ValueError(f"unsupported config format: {p.suffix!r} (use .yaml, .yml, or .json)")


def _longer_number(digits: str, other: str) -> bool:
    """Whether the decimal number `digits` is greater than `other`, without `int()`."""
    digits, other = digits.lstrip("0") or "0", other.lstrip("0") or "0"
    return (len(digits), digits) > (len(other), other)


def _check_schema_version(data: dict[str, Any]) -> None:
    """Refuse a schema_version this runtime does not read, saying which kind of wrong it is.

    Per ADR 0002: a newer-than-runtime bundle is rejected with "upgrade Loom". The versions
    this runtime reads are exactly `SCHEMA_VERSIONS` (`Bundle` refuses any other spelling
    too); anything else, `v0` and `v-1` included, is unrecognized, never read as an older
    version. A missing schema_version is left for Pydantic to catch as a required field.

    Raises:
        BundleInvalid: if schema_version is present but newer or unrecognized.
    """
    if "schema_version" not in data:
        return

    found = data["schema_version"]
    if found in SCHEMA_VERSIONS:
        return

    # "v<digits>" past the newest known major is a later Loom's bundle; the rest is no version.
    # Compared as digit strings: int() refuses a very long one (Python's digit limit).
    match = re.fullmatch(r"v(\d+)", found) if isinstance(found, str) else None
    if match and _longer_number(match.group(1), SCHEMA_VERSIONS[-1][1:]):
        raise BundleInvalid(
            f"bundle schema_version {found!r} is newer than runtime supports ({SCHEMA_VERSIONS[-1]!r}). "
            "Upgrade Loom to load this bundle. See ADR 0002 for versioning policy."
        )
    raise BundleInvalid(
        f"bundle schema_version is unrecognized: found {found!r}, "
        f"runtime supports {', '.join(SCHEMA_VERSIONS)}. "
        "See ADR 0002 for versioning policy."
    )


def _refuse_host(bundle: Bundle, path: str | Path) -> None:
    """The CLI entry points (``python -m loom.core``, ``python -m loom.api``)
    never pass ``allow_host=True`` (ADR 0012: they have no host to supply what
    a ``host`` declaration promises) — refused here, unconditionally for
    them, rather than left for `run_cycle` to discover with no
    transport/adapters to check against. A host application passes
    ``allow_host=True`` instead of bypassing this seam, so it keeps every
    other check here (`_check_schema_version` foremost, ADR 0002) and wires
    `run_cycle` itself, which is where a *real* host's transport/adapters are
    checked against the declaration.
    """
    offenders = []
    if bundle.inference.provider == HOST_PROVIDER:
        offenders.append("inference.provider 'host'")
    host_adapters = sorted(a.name for a in bundle.adapters if a.transport is Transport.host)
    if host_adapters:
        offenders.append(f"adapter(s) {host_adapters} declaring transport 'host'")
    if bundle.timezone == HOST_TIMEZONE:
        offenders.append("timezone 'host'")
    if offenders:
        raise BundleInvalid(
            f"bundle at {path} declares {' and '.join(offenders)}, but this loader "
            "has no host to supply them (ADR 0012) -- python -m loom.core/loom.api "
            "never run embedded; a host application calls load_bundle(path, "
            "allow_host=True) and wires run_cycle itself"
        )


def _refuse_stats_without_embeddings(bundle: Bundle, path: str | Path) -> None:
    """`observability.stats: true` needs an embedder, and a loader with no host
    has no `embedder=` to pass (ADR 0012 §2 "refuse where a capability is
    missing"), so the `loom[embeddings]` extra must be importable here --
    refused at load rather than mid-cycle after a model call is spent. A host
    (``allow_host=True``) is checked by `core/loop.py::_validate_stats_embedder`
    against the `embedder` it actually passes to `run_cycle`."""
    if bundle.observability.stats and not embeddings_importable():
        raise BundleInvalid(
            f"bundle at {path} declares observability.stats: true, but the "
            "`loom[embeddings]` extra is not installed here and this loader has "
            "no host to pass an `embedder=` (ADR 0012) -- install "
            "`loom[embeddings]`, or a host application calls load_bundle(path, "
            "allow_host=True) and passes embedder= to run_cycle"
        )


def load_bundle(path: str | Path, *, allow_host: bool = False, check_children: bool = True) -> Bundle:
    """Parse + validate a bundle file, translating pydantic's ``ValidationError``
    into :class:`~loom.errors.BundleInvalid` — the one seam where config invalidity
    surfaces for callers (the Agent API foremost) that only want to catch
    :class:`~loom.errors.LoomError`. The original ``ValidationError`` survives as
    ``__cause__`` for anyone who needs the field-level detail.

    ``allow_host`` lets a host application load a bundle declaring ``host``
    parts through this same seam — schema-version check included — instead of
    bypassing it (bypassing ``Bundle.model_validate`` directly would also skip
    ``_check_schema_version``, ADR 0002, a protection a host must not lose).
    The CLI entry points never pass it, so they keep refusing unconditionally
    (``_refuse_host``), and also refuse ``stats: true`` where the embeddings
    extra is missing (``_refuse_stats_without_embeddings``). Tests that want
    the raw ``ValidationError`` with no host/schema-version pre-checks at all
    still call ``Bundle.model_validate(load_config(path))`` directly — this
    wrap is for the loader seam only, not a replacement for that path.

    A bundle that declares ``agents.children`` is dry-spawned here (``core.compose.dry_spawn``,
    DESIGN.md §5): each child must load from beside ``path``, match its ``revision`` pin and
    compose under the parent's restrictions, or the parent is refused with
    ``ChildBundleInvalid``, so every entry point that loads a bundle refuses one that could not
    spawn what it declares. ``check_children=False`` is for dry-spawn's own loading of a
    child, which walks the lineage to the depth it allows itself."""
    data = load_config(path)
    _check_schema_version(data)
    try:
        bundle = Bundle.model_validate(data)
    except ValidationError as e:
        raise BundleInvalid(f"bundle at {path} failed validation: {e}") from e
    if not allow_host:
        _refuse_host(bundle, path)
        _refuse_stats_without_embeddings(bundle, path)
    if check_children and bundle.agents.children:
        from ..core.compose import dry_spawn  # lazy: core imports this module

        dry_spawn(bundle, Path(path).resolve().parent, bundle.agents.max_depth)
    return bundle


def _measure_line(name: str, m: dict[str, Any]) -> str:
    field = m.get("field")
    head = f"{m['aggregation']}({field})" if field else f"{m['aggregation']}()"
    parts = [head]
    if m.get("filter"):
        parts.append(f"where {m['filter']}")
    if m.get("of"):
        parts.append(f"÷ {m['of']}")
    if m.get("period"):
        parts.append(f"calendar {m['period']}")
    else:
        parts.append(f"window {m['window']}" if m.get("window") else "all-time")
    if m.get("default") is not None:
        parts.append(f"default={m['default']}")
    return f"  • {name} = " + "  ·  ".join(parts)


def _objective_condition(value: str | dict[str, Any]) -> str:
    """An objective value is either a bare CEL string (invariant shorthand) or a full
    Objective mapping — {condition, terminal, deadline} — same duality as
    ``ObjectiveSpec.objectives`` / ``Objective`` in contracts/bundle.py."""
    return value if isinstance(value, str) else value["condition"]


def describe_agent(data: dict[str, Any]) -> str:
    """A human-readable outline of an agent's *definition* (goal/measures/behavior).

    Takes the raw, not-yet-validated mapping ``load_config`` returns (a human-authored
    file is the boundary here — CLAUDE.md "tolerate at the boundary, assert in the
    interior") and reads it with ``.get()``/defaults throughout, deliberately: this
    function stays useful for rendering a bundle mid-review, before every schema entry
    is gate-reviewed (see CLAUDE.md's `tests/test_examples.py` note). The CLI
    (``config/__main__.py``) validates via ``load_bundle`` *before* calling this, so an
    invalid bundle never reaches it there — direct callers (tests, exploratory use)
    may still pass an unvalidated mapping on purpose.
    """
    lines = [f"{data.get('name', '?')}  (schema {data.get('schema_version', '?')})"]

    goal = data.get("goal")
    if goal is None:
        every = (data.get("schedule") or {}).get("every")
        if every:
            lines.append(f"\ngoal: none (no goal; a cycle runs every {every} by schedule, never asking the model)")
        else:
            lines.append("\ngoal: none (no heartbeat; runs only when driven by a chat turn or on demand)")
    else:
        lines.append(f"\ngoal — re-evaluated every {goal.get('evaluate_every', '?')}:")
    objectives = (goal or {}).get("objectives") or {}
    for label, cel in objectives.items():
        lines.append(f"  • {label}: {_objective_condition(cel)}")

    referenced = {
        ref for cel in objectives.values() for ref in _measure_refs(_objective_condition(cel))
    }
    if data.get("timezone"):
        lines.append(f"\ntimezone: {data['timezone']}")
    lines.append("\nmeasures:")
    for name, m in (data.get("measures") or {}).items():
        flag = "" if name in referenced else "   (unreferenced)"
        lines.append(_measure_line(name, m) + flag)

    behavior = data.get("behavior") or {}
    if behavior.get("directive"):
        lines.append(f"\nbehavior: {behavior['directive']}")
    return "\n".join(lines)


def _measure_refs(cel: str) -> set[str]:
    # Lazy import so simple rendering doesn't pull the CEL stack until needed.
    from ..contracts.cel import measure_refs

    return measure_refs(cel)

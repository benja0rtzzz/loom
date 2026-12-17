"""Composing a child's bundle from its own file and its parent's restrictions (DESIGN.md §5).

`compose_child` is the whole of a spawn but the start: it loads the child's bundle from
beside the parent's file, holds it to the `revision` pin, proves every `deny` and `approval`
key names a capability the child has, and applies the parent's `ChildRef` to its registry
once: `deny` removes methods, `approval` raises a floor, `extra_condition` is AND-composed
into every condition and `instructions` join its principles. Each operation can only tighten
(ADR 0007 §2): a floor is the stricter of the two, so a parent asking `parent` of a method
the child already gates on `human` leaves it `human`. The child is never handed a looser
registry than the one this returns. `dry_spawn` runs it for every declared child (and theirs,
to the depth the lineage allows) when a parent loads, so a bundle that could not spawn its
children is refused before its first cycle, not at its first spawn.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from ..config import load_bundle
from ..contracts.action import ApprovalMode
from ..contracts.bundle import Bundle, ChildRef
from ..delegated.children import refuse_unhonored
from ..delegated.ir import tighten_only, tool_rules_of
from ..errors import BundleInvalid

__all__ = ["MAX_LINEAGE_DEPTH", "ChildBundleInvalid", "Composed", "compose_child", "dry_spawn", "place_store"]

# How many generations of children a parent is proved against at load: far past any real tree
# (`agents.max_depth` defaults to 1), and well inside Python's recursion limit.
MAX_LINEAGE_DEPTH = 32

_RANK = list(ApprovalMode).index


class ChildBundleInvalid(BundleInvalid):
    """A child a parent declares cannot be spawned: its bundle does not load, its pin does
    not match, a restriction names a capability it lacks, or the restricted bundle is invalid."""


@dataclass(frozen=True)
class Composed:
    """One child after the parent's restrictions: `own` as its file defines it, `data` the
    composed bundle in wire form (no revision yet, no store placed) and `bundle` that data
    validated, which is what the child's registry will be."""

    alias: str
    ref: ChildRef
    path: Path
    own: Bundle
    data: dict[str, Any]
    bundle: Bundle


def compose_child(alias: str, ref: ChildRef, base_dir: Path) -> Composed:
    """`ref`'s child as it would spawn, or `ChildBundleInvalid` saying why it cannot. `base_dir`
    is the folder of the parent's own file: a child resolves beside it and never outside."""
    root = base_dir.resolve()
    path = (root / ref.bundle).resolve()
    if not path.is_relative_to(root):
        raise ChildBundleInvalid(
            f"child {alias!r} bundle {ref.bundle!r} leaves the folder it resolves beside ({root})"
        )
    try:
        own = load_bundle(path, check_children=False)  # dry_spawn walks the lineage itself, to its depth
    except Exception as exc:  # a child's file is a trust boundary: whatever it does, it is not a bundle
        raise ChildBundleInvalid(f"child {alias!r} bundle {ref.bundle!r} does not load: {exc}") from exc
    if ref.revision is not None and own.revision != ref.revision:
        raise ChildBundleInvalid(
            f"child {alias!r} is pinned to revision {ref.revision!r} but {ref.bundle!r} is {own.revision!r}"
        )
    methods = {cap.method for cap in own.capabilities}
    missing = sorted((set(ref.deny) | set(ref.approval)) - methods)
    if missing:
        raise ChildBundleInvalid(
            f"child {alias!r} restricts capabilities {missing} that {ref.bundle!r} does not declare "
            f"(it declares {sorted(methods)})"
        )

    data = own.model_dump(mode="json")
    data.pop("revision")  # derived anew from the composed content
    capabilities = []
    for cap in data["capabilities"]:
        if cap["method"] in ref.deny:
            continue
        floor = ref.approval.get(cap["method"])
        if floor is not None:
            cap["approval"] = max(ApprovalMode(cap["approval"]), ApprovalMode(floor.value), key=_RANK).value
        if ref.extra_condition is not None:
            own_condition = cap.get("condition")
            cap["condition"] = (
                f"({own_condition}) && ({ref.extra_condition})" if own_condition else ref.extra_condition
            )
        capabilities.append(cap)
    data["capabilities"] = capabilities
    data["behavior"]["principles"] = [*data["behavior"]["principles"], *ref.instructions]
    try:
        composed = Bundle.model_validate(data)
    except ValidationError as exc:
        raise ChildBundleInvalid(f"child {alias!r} is not a valid bundle under the parent's restrictions: {exc}") from exc
    return Composed(alias=alias, ref=ref, path=path, own=own, data=data, bundle=composed)


def place_store(composed: Composed, store_path: Path) -> Bundle:
    """The composed bundle with its store at `store_path`: one store per spawned instance, so
    two instances of one child never share a file (the bundle's own `storage.options` path,
    the only key anything reads, is replaced)."""
    data = {**composed.data, "storage": {**composed.data["storage"], "options": {"path": str(store_path)}}}
    return Bundle.model_validate(data)


def dry_spawn(bundle: Bundle, base_dir: Path, remaining: int) -> None:
    """Compose every child `bundle` declares, and theirs while `remaining` generations allow a
    spawn below them, raising `ChildBundleInvalid` for the first that cannot spawn. Spawns
    nothing and writes nothing. `remaining` is `core.children`'s depth for `bundle`.

    Each (bundle file, generations left) is walked once, however many aliases or parents reach
    it, so a wide tree costs its files and not width to the power of depth. A lineage deeper than
    `MAX_LINEAGE_DEPTH` is refused saying so (two bundles naming each other under a large
    `agents.max_depth` are that), not left to fail on Python's recursion limit."""
    _walk(bundle, base_dir, remaining, root=bundle.name, generation=1, seen=set())


def _walk(
    bundle: Bundle, base_dir: Path, remaining: int, *, root: str, generation: int, seen: set[tuple[Path, int]]
) -> None:
    refuse_unhonored(bundle)  # a field the runtime cannot honor is refused at load, not at a run's start (ADR 0016 §7)
    if remaining < 1:
        return
    for alias, ref in bundle.agents.children.items():
        if generation > MAX_LINEAGE_DEPTH:
            raise ChildBundleInvalid(
                f"child {alias!r} of {bundle.name!r} would be generation {generation} below {root!r}, but a parent "
                f"is proved against at most {MAX_LINEAGE_DEPTH} generations of children (bundles that name each "
                "other with a large agents.max_depth reach this): lower agents.max_depth"
            )
        composed = compose_child(alias, ref, base_dir)
        try:  # a child's tool rules are the parent's plus its own, never fewer (ADR 0016)
            tighten_only(tool_rules_of(bundle), tool_rules_of(composed.own))
        except ValueError as exc:
            raise ChildBundleInvalid(f"child {alias!r} of {bundle.name!r} loosens the parent: {exc}") from exc
        below = min(remaining - 1, composed.bundle.agents.max_depth)
        if (composed.path, below) not in seen:
            seen.add((composed.path, below))
            _walk(composed.bundle, composed.path.parent, below, root=root, generation=generation + 1, seen=seen)

"""`build_generation_schema`'s native references: every ref it creates is
released exactly once except the one it returns, nested schemas hang off the
root, and a failure part-way leaves nothing held. A stand-in for the native
library counts creates and releases, so none of it needs a build, a device or
a model. (Whether the builder's own refcounts keep a released child alive is
the native round-trip's job: `test_schema_mapping.py`.)
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any

import pytest

from loom_apple_fm._schema import build_generation_schema

_NESTED = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "enum": ["a", "b"]},
        "owner": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "steps": {
                        "type": "array",
                        "items": {"type": "object", "properties": {"t": {"type": "string"}}},
                    }
                },
            },
        },
    },
    "required": ["title"],
}


class _Boom(Exception):
    pass


@dataclass
class _Native:
    """Hands out refs and records what was done with them. `fail_at` makes the
    n-th `FMGenerationSchemaAddProperty` raise."""

    fail_at: int | None = None
    created: list[int] = field(default_factory=list)
    schemas: list[int] = field(default_factory=list)
    released: list[int] = field(default_factory=list)
    registered: list[tuple[int, int]] = field(default_factory=list)  # (root, child)
    attached: list[tuple[int, int]] = field(default_factory=list)  # (schema, property)
    _next: int = 100

    def __post_init__(self) -> None:
        self.raw = self

    def _new(self) -> int:
        self._next += 1
        self.created.append(self._next)
        return self._next

    def FMGenerationSchemaCreate(self, name, description) -> int:
        ref = self._new()
        self.schemas.append(ref)
        return ref

    def FMGenerationSchemaPropertyCreate(self, name, description, type_name, optional) -> int:
        return self._new()

    def FMGenerationSchemaPropertyAddAnyOfGuide(self, prop, choices, count, wrapped) -> None:
        pass

    def FMGenerationSchemaAddProperty(self, schema, prop) -> None:
        if self.fail_at is not None and len(self.attached) + 1 == self.fail_at:
            raise _Boom
        self.attached.append((schema, prop))

    def FMGenerationSchemaAddReferenceSchema(self, root, child) -> None:
        self.registered.append((root, child))

    def FMRelease(self, ref) -> None:
        self.released.append(ref)


def test_all_refs_released_but_the_root():
    native = _Native()

    ref = build_generation_schema(native, _NESTED, name="Root")

    assert ref is not None and ref in native.created
    assert native.released.count(ref) == 0
    assert Counter(native.released) == Counter(r for r in native.created if r != ref)
    # 4 schemas (root, owner, item, step) and their 6 properties
    assert len(native.created) == 10


def test_children_registered_on_the_root():
    # `buildSchema` reads `dependencies` from the root's own list only.
    native = _Native()

    ref = build_generation_schema(native, _NESTED, name="Root")

    assert len(native.registered) == 3  # owner, each item, each step
    assert {root for root, _ in native.registered} == {ref}
    children = [child for _, child in native.registered]
    assert len(set(children)) == 3 and ref not in children
    assert set(children) <= set(native.schemas)


def test_properties_hang_off_own_schema():
    native = _Native()

    ref = build_generation_schema(native, _NESTED, name="Root")

    owners = Counter(schema for schema, _ in native.attached)
    assert owners[ref] == 3  # title, owner, items
    assert set(owners) == set(native.schemas)  # nested schemas hold theirs too


def test_not_clean_creates_nothing():
    native = _Native()

    assert build_generation_schema(native, {"type": "array"}, name="Root") is None
    assert native.created == [] and native.released == []


@pytest.mark.parametrize("fail_at", [1, 3, 5, 6])  # the 6 properties
def test_failure_part_way_releases_all(fail_at):
    native = _Native(fail_at=fail_at)

    with pytest.raises(_Boom):
        build_generation_schema(native, _NESTED, name="Root")

    # The root is released too: nobody got it back to release.
    assert Counter(native.released) == Counter(native.created)


def test_no_state_between_builds():
    native: Any = _Native()
    first = build_generation_schema(native, _NESTED, name="Root")
    second = build_generation_schema(native, _NESTED, name="Root")

    assert first != second
    assert Counter(native.released) == Counter(r for r in native.created if r not in (first, second))
    assert {root for root, _ in native.registered} == {first, second}

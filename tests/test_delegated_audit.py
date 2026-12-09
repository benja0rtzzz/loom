"""The loom-code audit outbox replayed into observations (goal #17): each tool call's `before` and
`after` line is one record of a push adapter whose natural key is the line's `key`, so a replay of
the whole file after a crash adds no observation. The adapter sets `on_conflict: ignore` (the first
stored line wins). Tests run the real gate, loop step and SQLite store over the finance bundle,
with `POST /observations` stood in by `Commands.add_observations`; the second read is through a
connection of its own, as another process would read it.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from loom.contracts import (
    AdapterConfig, FieldSource, IdentitySpec, IdentityStrategy, IngestSpec, NormalizeMode,
    NormalizeSpec, OnConflict, TriggerMode, TriggerSpec,
)
from loom.delegated.outbox import OutboxCorrupt, replay
from loom.util.time import now_utc

from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .test_core_commands import commands_over, finance_bundle
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

_SESSION = "s1"
_ADAPTER = "loom-code"


def _outbox_adapter(key: str = "$.key") -> AdapterConfig:
    return AdapterConfig(
        name=_ADAPTER,
        trigger=TriggerSpec(mode=TriggerMode.push),
        normalize=NormalizeSpec(
            mode=NormalizeMode.declarative, type="tool_call", timestamp_from="$.at",
            identity=IdentitySpec(strategy=IdentityStrategy.natural_key, key=[key]),
            fields={"key": FieldSource(path="$.key"), "tool": FieldSource(path="$.tool")},
        ),
        catalog={"tool_call": {"key": "string", "tool": "string"}},
        ingest=IngestSpec(on_conflict=OnConflict.ignore),
    )


def _rig(tmp_path: Path, key: str = "$.key"):
    bundle = finance_bundle(tmp_path / "inbox")
    bundle = bundle.model_copy(update={"adapters": [*bundle.adapters, _outbox_adapter(key)]})
    return commands_over(bundle, tmp_path / "store", None)


def _line(call: str, phase: str, tool: str = "bash") -> dict[str, Any]:
    stamp = now_utc().strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"key": f"{_SESSION}:{call}:{phase}", "type": "tool_call", "tool": tool, "at": stamp}


def _calls(*calls: str) -> list[dict[str, Any]]:
    """Each call's `before` then its `after`, the order loom-code writes them."""
    return [line for call in calls for line in (_line(call, "before"), _line(call, "after"))]


def _write(path: Path, lines: list[dict[str, Any]], tail: str = "") -> Path:
    path.write_text("".join(json.dumps(line) + "\n" for line in lines) + tail)
    return path


def _poster(commands):
    def post(record: dict[str, Any]) -> None:
        result = asyncio.run(commands.add_observations(_ADAPTER, [record]))
        assert [o.status for o in result.records] == ["stored"], result

    return post


def _stored_keys(storage) -> list[str]:
    rows = storage.query_observations(select=["fields.key"], filter=f"source == '{_ADAPTER}'", limit=1000).rows
    return sorted(row["fields.key"] for row in rows)


def test_outbox_replay_is_idempotent(tmp_path):
    # Fails if the store keeps a row per posted line rather than per key: a replay of the whole
    # outbox after a crash would then double every call it already recorded.
    commands, storage = _rig(tmp_path)
    outbox = _write(tmp_path / "outbox.jsonl", _calls("c1", "c2"))

    first = replay(outbox, _poster(commands))
    once = _stored_keys(storage)
    second = replay(outbox, _poster(commands))

    assert (first.posted, second.posted) == (4, 4)
    assert len(once) == 4 and _stored_keys(storage) == once
    assert once == sorted(line["key"] for line in _calls("c1", "c2"))


def test_torn_last_line_is_skipped(tmp_path):
    # Fails if a cut-short last line is posted (or refuses the whole outbox): the crash
    # happened mid-write, so every complete line before it is still recorded in full.
    commands, storage = _rig(tmp_path)
    outbox = _write(tmp_path / "outbox.jsonl", _calls("c1"), tail='{"key": "s1:c2:bef')

    result = replay(outbox, _poster(commands))

    assert result.torn and result.posted == 2
    assert _stored_keys(storage) == [f"{_SESSION}:c1:after", f"{_SESSION}:c1:before"]


def test_malformed_middle_line_is_refused_before_anything_posts(tmp_path):
    # Fails if a damaged line in the middle is skipped, or the records after it are posted
    # without the refusal: the replay names the line and posts nothing, so no prefix of a damaged
    # file is ever read as the whole run.
    commands, storage = _rig(tmp_path)
    good = _calls("c1")
    outbox = tmp_path / "outbox.jsonl"
    outbox.write_text(
        json.dumps(good[0]) + "\n" + "{not json\n" + json.dumps(good[1]) + "\n"
    )
    posted: list[dict[str, Any]] = []

    with pytest.raises(OutboxCorrupt, match="outbox line 2"):
        replay(outbox, posted.append)

    assert posted == []
    assert _stored_keys(storage) == []


def test_every_after_has_a_before(tmp_path):
    # Fails if an `after` is replayed without its `before`: the before line is written first, so
    # an after with no earlier before means the file was not written in the order the record needs.
    commands, storage = _rig(tmp_path)
    orphan = _write(tmp_path / "orphan.jsonl", [_line("c9", "after")])
    posted: list[dict[str, Any]] = []

    with pytest.raises(OutboxCorrupt, match="has no earlier 'before' line"):
        replay(orphan, posted.append)
    assert posted == []

    ordered = _write(tmp_path / "ordered.jsonl", _calls("c1", "c2"))
    replay(ordered, _poster(commands))
    keys = _stored_keys(storage)
    assert all(f"{_SESSION}:{c}:before" in keys for c in ("c1", "c2"))
    assert len(keys) == 4

"""The filesystem-poll connector — first concrete ``Adapter``.

Covers the connector in isolation (options validation, raw-record shape, glob/
recursive behavior, skip-on-bad-file) and the full DoD end to end: drop a
markdown file on disk -> `FilesystemPollAdapter.fetch()` -> `NormalizeGate` ->
`SqliteStorageBackend.write_envelope` -> the row is readable back out.
"""

from __future__ import annotations


import pytest

from loom.adapters import FilesystemPollAdapter, GateRejection
from loom.adapters.gate import content_id
from loom.contracts import (
    AdapterConfig,
    AuthSpec,
    AuthType,
    Bundle,
    FieldSource,
    IdentitySpec,
    IdentityStrategy,
    IngestSpec,
    NormalizeMode,
    NormalizeSpec,
    OnConflict,
    SkippedRecord,
    StreamSpec,
    TriggerMode,
    TriggerSpec,
)
from loom.storage import SqliteStorageBackend

from .support import make_bundle
from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)


def _adapter_config(tmp_path, *, normalize: NormalizeSpec, **overrides) -> AdapterConfig:
    kwargs = dict(
        name="notes",
        trigger=TriggerSpec(mode=TriggerMode.poll),
        normalize=normalize,
        options={"path": str(tmp_path)},
    )
    kwargs.update(overrides)
    return AdapterConfig(**kwargs)


async def _collect(adapter: FilesystemPollAdapter) -> list:
    return [env async for env in adapter.fetch()]


# --- construction ---------------------------------------------------------------


def test_requires_options_path(tmp_path):
    config = _adapter_config(tmp_path, normalize=NormalizeSpec(mode=NormalizeMode.passthrough, type="note"))
    config.options.clear()
    with pytest.raises(ValueError, match="options.path"):
        FilesystemPollAdapter(config)


def test_rejects_any_non_none_auth(tmp_path):
    # Refused at load too; the unvalidated copy reaches the constructor's own check.
    config = _adapter_config(
        tmp_path, normalize=NormalizeSpec(mode=NormalizeMode.passthrough, type="note")
    ).model_copy(update={"auth": AuthSpec(type=AuthType.api_token, secret_ref="vault://x/token")})
    with pytest.raises(ValueError, match="no auth"):
        FilesystemPollAdapter(config)


def test_unknown_format_rejected(tmp_path):
    # Refused at load too; the unvalidated copy reaches the constructor's own check.
    config = _adapter_config(
        tmp_path, normalize=NormalizeSpec(mode=NormalizeMode.passthrough, type="note")
    ).model_copy(update={"options": {"path": str(tmp_path), "format": "yaml"}})
    with pytest.raises(ValueError, match="format"):
        FilesystemPollAdapter(config)


# --- discover / healthcheck ------------------------------------------------------


async def test_healthcheck_dir_vs_missing(tmp_path):
    config = _adapter_config(tmp_path, normalize=NormalizeSpec(mode=NormalizeMode.passthrough, type="note"))
    adapter = FilesystemPollAdapter(config)
    assert await adapter.healthcheck() is True

    missing = _adapter_config(
        tmp_path / "does-not-exist",
        normalize=NormalizeSpec(mode=NormalizeMode.passthrough, type="note"),
    )
    assert await FilesystemPollAdapter(missing).healthcheck() is False


async def test_discover_declared_catalog(tmp_path):
    config = _adapter_config(
        tmp_path,
        normalize=NormalizeSpec(mode=NormalizeMode.passthrough, type="note"),
        catalog={"note": {"content": "string"}},
    )
    adapter = FilesystemPollAdapter(config)
    assert await adapter.discover() == {"note": {"content": "string"}}


# --- fetch: raw record shape + glob behavior --------------------------------------


async def test_fetch_one_envelope_per_file(tmp_path):
    (tmp_path / "a.md").write_text("# A\nhello", encoding="utf-8")
    (tmp_path / "b.md").write_text("# B\nworld", encoding="utf-8")
    (tmp_path / "ignored.txt").write_text("not markdown", encoding="utf-8")

    config = _adapter_config(
        tmp_path,
        normalize=NormalizeSpec(
            mode=NormalizeMode.declarative,
            type="note",
            fields={
                "path": FieldSource(path="$.path"),
                "name": FieldSource(path="$.name"),
                "content": FieldSource(path="$.content"),
            },
        ),
    )
    envelopes = await _collect(FilesystemPollAdapter(config))
    assert {e.fields["name"] for e in envelopes} == {"a.md", "b.md"}
    assert all(e.type == "note" for e in envelopes)
    assert all(e.source == "notes" for e in envelopes)
    by_name = {e.fields["name"]: e for e in envelopes}
    assert by_name["a.md"].fields["content"] == "# A\nhello"


async def test_fetch_custom_pattern_recursive(tmp_path):
    (tmp_path / "top.md").write_text("top", encoding="utf-8")
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "deep.md").write_text("deep", encoding="utf-8")

    flat = _adapter_config(tmp_path, normalize=NormalizeSpec(mode=NormalizeMode.passthrough, type="note"))
    flat_names = {e.fields["name"] for e in await _collect(FilesystemPollAdapter(flat))}
    assert flat_names == {"top.md"}

    recursive = _adapter_config(
        tmp_path,
        normalize=NormalizeSpec(mode=NormalizeMode.passthrough, type="note"),
        options={"path": str(tmp_path), "recursive": True},
    )
    recursive_names = {e.fields["name"] for e in await _collect(FilesystemPollAdapter(recursive))}
    assert recursive_names == {"top.md", "deep.md"}


async def test_pattern_selects_the_files(tmp_path):
    for name in ("a.md", "b.txt", "c.json"):
        (tmp_path / name).write_text(name, encoding="utf-8")
    normalize = NormalizeSpec(mode=NormalizeMode.passthrough, type="note")

    async def names(**options) -> set:
        config = _adapter_config(tmp_path, normalize=normalize, options={"path": str(tmp_path), **options})
        return {e.fields["name"] for e in await _collect(FilesystemPollAdapter(config))}

    assert await names() == {"a.md"}  # the default glob
    assert await names(pattern="*.txt") == {"b.txt"}
    assert await names(pattern="*.[tj]*") == {"b.txt", "c.json"}


async def test_fetch_skips_gate_rejected(tmp_path):
    # A type_from expression that resolves to nothing rejects at the gate; one bad
    # file must not stop the rest of the poll cycle from landing.
    (tmp_path / "good.md").write_text("ok", encoding="utf-8")
    config = _adapter_config(
        tmp_path,
        normalize=NormalizeSpec(mode=NormalizeMode.passthrough, type_from="$.nonexistent_field"),
    )
    adapter = FilesystemPollAdapter(config)
    envelopes = await _collect(adapter)
    assert envelopes == []  # rejected, not raised


async def test_fetch_empty_dir_yields_nothing(tmp_path):
    config = _adapter_config(tmp_path, normalize=NormalizeSpec(mode=NormalizeMode.passthrough, type="note"))
    assert await _collect(FilesystemPollAdapter(config)) == []


async def test_fetch_skips_unreadable_file(tmp_path, monkeypatch):
    (tmp_path / "broken.md").write_text("data", encoding="utf-8")
    config = _adapter_config(tmp_path, normalize=NormalizeSpec(mode=NormalizeMode.passthrough, type="note"))
    adapter = FilesystemPollAdapter(config)

    def _boom(self, *a, **k):
        raise OSError("permission denied")

    monkeypatch.setattr("pathlib.Path.read_text", _boom)
    assert await _collect(adapter) == []


# --- fetch: format=json ------------------------------------------------------------


async def test_format_json_data_for_jsonpath(tmp_path):
    (tmp_path / "msg.json").write_text('{"to": "alice", "body": "hi"}', encoding="utf-8")

    config = _adapter_config(
        tmp_path,
        normalize=NormalizeSpec(
            mode=NormalizeMode.declarative,
            type="note",
            fields={
                "to": FieldSource(path="$.data.to"),
                "body": FieldSource(path="$.data.body"),
            },
        ),
        options={"path": str(tmp_path), "pattern": "*.json", "format": "json"},
    )
    envelopes = await _collect(FilesystemPollAdapter(config))
    assert len(envelopes) == 1
    assert envelopes[0].fields["to"] == "alice"
    assert envelopes[0].fields["body"] == "hi"


async def test_format_json_keeps_raw_content(tmp_path):
    raw = '{"to": "alice"}'
    (tmp_path / "msg.json").write_text(raw, encoding="utf-8")

    config = _adapter_config(
        tmp_path,
        normalize=NormalizeSpec(
            mode=NormalizeMode.declarative,
            type="note",
            fields={"raw": FieldSource(path="$.content"), "to": FieldSource(path="$.data.to")},
        ),
        options={"path": str(tmp_path), "pattern": "*.json", "format": "json"},
    )
    envelopes = await _collect(FilesystemPollAdapter(config))
    assert len(envelopes) == 1
    assert envelopes[0].fields["raw"] == raw
    assert envelopes[0].fields["to"] == "alice"


async def test_format_json_skips_unparseable(tmp_path):
    (tmp_path / "bad.json").write_text("{not valid json", encoding="utf-8")
    (tmp_path / "good.json").write_text('{"to": "bob"}', encoding="utf-8")

    config = _adapter_config(
        tmp_path,
        normalize=NormalizeSpec(
            mode=NormalizeMode.declarative,
            type="note",
            fields={"to": FieldSource(path="$.data.to")},
        ),
        options={"path": str(tmp_path), "pattern": "*.json", "format": "json"},
    )
    envelopes = await _collect(FilesystemPollAdapter(config))
    assert len(envelopes) == 1
    assert envelopes[0].fields["to"] == "bob"


async def test_default_text_no_data(tmp_path):
    # format defaults to "text"; a bundle referencing $.data on a text-format
    # adapter should see the path unresolved (the gate's "unresolved path is
    # absent, not null" convention — gate.py `_build`), not a parsed structure.
    (tmp_path / "a.md").write_text("plain text, not json", encoding="utf-8")
    config = _adapter_config(
        tmp_path,
        normalize=NormalizeSpec(
            mode=NormalizeMode.declarative,
            type="note",
            fields={"data_field": FieldSource(path="$.data.anything")},
        ),
    )
    envelopes = await _collect(FilesystemPollAdapter(config))
    assert len(envelopes) == 1
    assert "data_field" not in envelopes[0].fields


# --- streams (ADR 0001 §7): a native adapter routes by options.stream_from -------------


def _stream_normalize(type_: str, id_field: str, extra_field: str) -> NormalizeSpec:
    return NormalizeSpec(
        mode=NormalizeMode.declarative,
        type=type_,
        timestamp_from="$.data.ts",
        identity=IdentitySpec(strategy=IdentityStrategy.natural_key, key=["$.data.id"]),
        fields={extra_field: FieldSource(path=f"$.data.{extra_field}")},
    )


def _write_json(tmp_path, name: str, payload: dict) -> None:
    import json

    (tmp_path / name).write_text(json.dumps(payload), encoding="utf-8")


def test_requires_stream_from(tmp_path):
    # Mirrors the contract's own requirement (`AdapterConfig._constructor_parity`):
    # the unvalidated copy still reaches the constructor's own guard.
    config = _adapter_config(
        tmp_path,
        normalize=NormalizeSpec(mode=NormalizeMode.passthrough, type="note"),
    ).model_copy(
        update={
            "normalize": None,
            "streams": {"a": StreamSpec(normalize=NormalizeSpec(mode="passthrough", type="a"))},
        }
    )
    with pytest.raises(ValueError, match="options.stream_from"):
        FilesystemPollAdapter(config)


async def test_two_kind_fixture_routes_streams(tmp_path):
    # One shared raw id across both kinds proves the identity spaces stay apart:
    # both land, neither overwrites the other, because `source` differs.
    _write_json(tmp_path, "r1.json", {"kind": "review", "id": "shared-1", "ts": "2026-07-01T00:00:00Z", "ease": 3})
    _write_json(tmp_path, "r2.json", {"kind": "review", "id": "r2", "ts": "2026-07-02T00:00:00Z", "ease": 4})
    _write_json(tmp_path, "d1.json", {"kind": "deck", "id": "shared-1", "ts": "2026-07-01T00:00:00Z", "name": "Japanese"})

    config = _adapter_config(
        tmp_path,
        normalize=None,
        options={"path": str(tmp_path), "pattern": "*.json", "format": "json", "stream_from": "$.data.kind"},
        streams={
            "review": StreamSpec(normalize=_stream_normalize("review", "id", "ease")),
            "deck": StreamSpec(normalize=_stream_normalize("deck", "id", "name")),
        },
    )
    envelopes = await _collect(FilesystemPollAdapter(config))
    assert len(envelopes) == 3
    assert {e.source for e in envelopes} == {"notes.review", "notes.deck"}

    reviews = {e.id: e for e in envelopes if e.source == "notes.review"}
    decks = {e.id: e for e in envelopes if e.source == "notes.deck"}
    assert len(reviews) == 2
    assert len(decks) == 1
    # The shared raw id ("shared-1") hashes to the SAME derived id in both
    # streams (identity is a pure function of the natural key) -- proving the
    # two envelopes only stay apart because `source` differs, never `id` alone.
    shared_id = next(iter(decks))
    assert shared_id in reviews
    assert reviews[shared_id].fields["ease"] == 3
    assert decks[shared_id].fields["name"] == "Japanese"


async def test_undeclared_stream_from_skipped(tmp_path):
    _write_json(tmp_path, "r1.json", {"kind": "review", "id": "r1", "ts": "2026-07-01T00:00:00Z", "ease": 3})
    _write_json(tmp_path, "j1.json", {"kind": "junk", "id": "j1", "ts": "2026-07-01T00:00:00Z"})

    config = _adapter_config(
        tmp_path,
        normalize=None,
        options={"path": str(tmp_path), "pattern": "*.json", "format": "json", "stream_from": "$.data.kind"},
        streams={"review": StreamSpec(normalize=_stream_normalize("review", "id", "ease"))},
    )
    adapter = FilesystemPollAdapter(config)
    items = [item async for item in adapter.fetch()]
    skipped = [item for item in items if isinstance(item, SkippedRecord)]
    envelopes = [item for item in items if not isinstance(item, SkippedRecord)]
    assert len(envelopes) == 1
    assert len(skipped) == 1
    # The id is the default-identity content hash of the raw record the adapter built.
    junk = adapter._read_record(tmp_path / "j1.json")
    assert skipped[0] == SkippedRecord(stream="junk", record_id=content_id(junk))


# --- end-to-end DoD: a dropped markdown file becomes an envelope in SQLite -------


def _bundle(adapters: list[AdapterConfig]) -> Bundle:
    return make_bundle("filesystem-dod-test", adapters=adapters)


async def test_dropped_markdown_to_sqlite(tmp_path):
    notes_dir = tmp_path / "notes"
    notes_dir.mkdir()
    db_dir = tmp_path / "db"

    normalize = NormalizeSpec(
        mode=NormalizeMode.declarative,
        type="note",
        timestamp_from="$.mtime",
        identity=IdentitySpec(strategy=IdentityStrategy.natural_key, key=["$.path"]),
        fields={
            "title": FieldSource(path="$.stem"),
            "body": FieldSource(path="$.content"),
        },
    )
    config = AdapterConfig(
        name="notes",
        trigger=TriggerSpec(mode=TriggerMode.poll),
        normalize=normalize,
        options={"path": str(notes_dir)},
        catalog={"note": {"title": "string", "body": "string"}},
    )
    bundle = _bundle([config])
    backend = SqliteStorageBackend(bundle, base_dir=db_dir)
    try:
        # Drop a markdown file.
        (notes_dir / "grocery-list.md").write_text("# Groceries\n- eggs\n- milk", encoding="utf-8")

        adapter = FilesystemPollAdapter(config)
        envelopes = await _collect(adapter)
        assert len(envelopes) == 1
        envelope = envelopes[0]

        backend.write_envelope(envelope, on_conflict=OnConflict.update)

        landed = backend.get_envelope(envelope.source, envelope.id)
        assert landed is not None
        assert landed.type == "note"
        assert landed.fields["title"] == "grocery-list"
        assert landed.fields["body"] == "# Groceries\n- eggs\n- milk"
    finally:
        backend.close()

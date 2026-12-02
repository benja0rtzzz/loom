"""The Singer transport launcher — subprocess spawn + SCHEMA/RECORD/
STATE consumption feeding the normalize gate.

A real reference tap is untracked by design (gitignored) and absent from
every worktree, so this file ships its own tiny offline Singer-protocol tap
(`_write_fixture_tap`, `_write_multi_stream_tap`) as its fixtures — a
subprocess, same as the real thing, just source-agnostic.

Covers the adapter in isolation (construction validation, subprocess launch,
STATE round-trip, subprocess/gate-rejection tolerance, secret-ref auth
injection + resolution-failure tolerance), `iter_singer_records`'s
own documented contract (regression coverage), and the full DoD end to end: a
bundle declaring `transport: singer` is constructable by `core.__main__` and a
full `run_cycle` consumes its tap's records into storage.
"""

from __future__ import annotations

import asyncio
import json
import stat
import sys
from pathlib import Path
from textwrap import dedent

import pytest

from loom.adapters import GateRejection, SingerAdapter, iter_singer_records
from loom.contracts import (
    AdapterConfig,
    AuthSpec,
    AuthType,
    Bundle,
    FieldSource,
    IdentitySpec,
    IdentityStrategy,
    NormalizeMode,
    NormalizeSpec,
    OnConflict,
    SkippedRecord,
    StreamSpec,
    Transport,
    TriggerMode,
    TriggerSpec,
)
from loom.adapters.gate import content_id
from loom.core.__main__ import _build_adapters, _run
from loom.core.loop import run_cycle
from loom.contracts.action import Principal, PrincipalKind
from loom.inference import ChatTransport, Completion, Message
from loom.safety.executor import Executor
from loom.safety.registry import Registry
from loom.secrets import FileSecretBackend
from loom.storage import SkipRecord, SqliteStorageBackend

from .support import make_bundle
from .parse_cache import parsed_once  # noqa: F401  (a fixture)
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)
from .cheap_spawns import spawn_without_fork  # noqa: F401  (a fixture)

# --- the fixture tap ---------------------------------------------------------------

_FIXTURE_TAP_SRC = dedent(
    """
    import argparse, json, sys

    RECORDS = [
        {"id": "1", "ts": "2026-07-01T00:00:00Z", "name": "alpha"},
        {"id": "2", "ts": "2026-07-02T00:00:00Z", "name": "beta"},
        {"id": "3", "ts": "2026-07-03T00:00:00Z", "name": "gamma"},
    ]

    def main():
        parser = argparse.ArgumentParser()
        parser.add_argument("--state")
        parser.add_argument("--fail", action="store_true")
        args = parser.parse_args()

        last_id = None
        if args.state:
            try:
                with open(args.state) as f:
                    last_id = json.load(f).get("last_id")
            except FileNotFoundError:
                pass

        print(json.dumps({"type": "SCHEMA", "stream": "widgets", "schema": {}, "key_properties": ["id"]}))
        emitted = None
        for rec in RECORDS:
            if last_id is not None and rec["id"] <= last_id:
                continue
            print(json.dumps({"type": "RECORD", "stream": "widgets", "record": rec}))
            emitted = rec["id"]
        if emitted is not None:
            print(json.dumps({"type": "STATE", "value": {"last_id": emitted}}))
        if args.fail:
            sys.exit(1)

    if __name__ == "__main__":
        main()
    """
)


def _write_fixture_tap(tmp_path: Path) -> list[str]:
    script = tmp_path / "fixture_tap.py"
    script.write_text(_FIXTURE_TAP_SRC, encoding="utf-8")
    return [sys.executable, str(script)]


# A three-stream fixture tap for the streams tests below: one run prints
# RECORDs tagged with three different `stream` names, mirroring the Anki tutor
# case (reviews/decks/leeches). "shared-1" is deliberately the
# raw id of one record in BOTH "reviews" and "decks" -- the gate hashes it to
# the SAME derived `Envelope.id` in each (identity is a pure function of the
# natural key), so the two rows can only stay apart in storage because their
# `source` ("<adapter>.<stream>") differs, proving the per-stream id spaces
# are genuinely independent rather than accidentally not colliding.
_MULTI_STREAM_TAP_SRC = dedent(
    """
    import json

    STREAMS = {
        "reviews": [
            {"id": "shared-1", "ts": "2026-07-01T00:00:00Z", "ease": 3},
            {"id": "r2", "ts": "2026-07-02T00:00:00Z", "ease": 4},
        ],
        "decks": [
            {"id": "shared-1", "ts": "2026-07-01T00:00:00Z", "name": "Japanese"},
        ],
        "leeches": [
            {"id": "l1", "ts": "2026-07-03T00:00:00Z", "card": "Kanji 9"},
        ],
    }

    def main():
        for stream, records in STREAMS.items():
            print(json.dumps({"type": "SCHEMA", "stream": stream, "schema": {}, "key_properties": ["id"]}))
            for rec in records:
                print(json.dumps({"type": "RECORD", "stream": stream, "record": rec}))

    if __name__ == "__main__":
        main()
    """
)


def _write_multi_stream_tap(tmp_path: Path) -> list[str]:
    script = tmp_path / "multi_stream_tap.py"
    script.write_text(_MULTI_STREAM_TAP_SRC, encoding="utf-8")
    return [sys.executable, str(script)]


def _stream_normalize(type_: str, extra_field: str) -> NormalizeSpec:
    return NormalizeSpec(
        mode=NormalizeMode.declarative,
        type=type_,
        timestamp_from="$.ts",
        identity=IdentitySpec(strategy=IdentityStrategy.natural_key, key=["$.id"]),
        fields={extra_field: FieldSource(path=f"$.{extra_field}")},
    )


# A second, dedicated fixture tap for the auth-injection tests below: it never
# touches the Singer stdout channel at all, only copies whatever it finds at
# --config to a side file the test reads directly -- proving the subprocess
# received the credential file without entangling that proof with SCHEMA/
# RECORD parsing. Real singer-sdk taps read --config the same way.
_CONFIG_PROBE_TAP_SRC = dedent(
    """
    import argparse, shutil

    def main():
        parser = argparse.ArgumentParser()
        parser.add_argument("--state")
        parser.add_argument("--config")
        parser.add_argument("--sink", required=True)
        args = parser.parse_args()
        if args.config:
            shutil.copyfile(args.config, args.sink)
        else:
            open(args.sink, "w").close()

    if __name__ == "__main__":
        main()
    """
)


def _write_config_probe_tap(tmp_path: Path, sink: Path) -> list[str]:
    script = tmp_path / "config_probe_tap.py"
    script.write_text(_CONFIG_PROBE_TAP_SRC, encoding="utf-8")
    return [sys.executable, str(script), "--sink", str(sink)]


def _adapter_config(command: list[str], *, normalize: NormalizeSpec, **overrides) -> AdapterConfig:
    kwargs = dict(
        name="widgets",
        transport=Transport.singer,
        trigger=TriggerSpec(mode=TriggerMode.poll),
        normalize=normalize,
        options={"command": command},
    )
    kwargs.update(overrides)
    return AdapterConfig(**kwargs)


def _declarative_normalize() -> NormalizeSpec:
    return NormalizeSpec(
        mode=NormalizeMode.declarative,
        type="widget",
        timestamp_from="$.ts",
        identity=IdentitySpec(strategy=IdentityStrategy.natural_key, key=["$.id"]),
        fields={"name": FieldSource(path="$.name")},
    )


async def _collect(adapter: SingerAdapter) -> list:
    return [env async for env in adapter.fetch()]


# --- construction -------------------------------------------------------------


def test_requires_singer_transport(tmp_path):
    # `native` + options.command is refused at load, so the constructor's
    # own guard is reached only by a config that skipped validation.
    config = _adapter_config(
        _write_fixture_tap(tmp_path), normalize=_declarative_normalize()
    ).model_copy(update={"transport": Transport.native})
    with pytest.raises(ValueError, match="requires transport 'singer'"):
        SingerAdapter(config)


def test_requires_options_command(tmp_path):
    config = _adapter_config(_write_fixture_tap(tmp_path), normalize=_declarative_normalize())
    config.options.clear()
    with pytest.raises(ValueError, match="options.command"):
        SingerAdapter(config)


def test_options_command_nonempty_list(tmp_path):
    config = _adapter_config(_write_fixture_tap(tmp_path), normalize=_declarative_normalize())
    config.options["command"] = "not-a-list"
    with pytest.raises(ValueError, match="options.command"):
        SingerAdapter(config)


# --- iter_singer_records: pre-existing contract, regression only (it had zero
# tracked test coverage before this unit) -------------------------------------


def test_iter_singer_records_skips_blank():
    lines = [
        "",
        "   ",
        json.dumps({"type": "SCHEMA", "stream": "s", "schema": {}}),
        json.dumps({"type": "RECORD", "stream": "s", "record": {"a": 1}}),
        json.dumps({"type": "STATE", "value": {"bookmark": 1}}),
    ]
    assert list(iter_singer_records(lines)) == [{"a": 1}]


def test_iter_singer_records_non_msg():
    lines = [json.dumps(42), json.dumps([1, 2]), json.dumps({"no_type": True})]
    assert list(iter_singer_records(lines)) == []


def test_iter_singer_records_bad_json():
    with pytest.raises(json.JSONDecodeError):
        list(iter_singer_records(["not json at all {"]))


def test_iter_singer_records_no_object():
    lines = [json.dumps({"type": "RECORD", "stream": "s", "record": "not-an-object"})]
    with pytest.raises(ValueError, match="RECORD message without an object 'record'"):
        list(iter_singer_records(lines))


def test_iter_singer_records_by_stream():
    lines = [
        json.dumps({"type": "RECORD", "stream": "a", "record": {"v": 1}}),
        json.dumps({"type": "RECORD", "stream": "b", "record": {"v": 2}}),
    ]
    assert list(iter_singer_records(lines, stream="b")) == [{"v": 2}]


# --- discover / healthcheck ----------------------------------------------------


async def test_discover_declared_catalog(tmp_path):
    config = _adapter_config(
        _write_fixture_tap(tmp_path), normalize=_declarative_normalize(), catalog={"widget": {"name": "string"}}
    )
    adapter = SingerAdapter(config, state_dir=tmp_path / "state")
    assert await adapter.discover() == {"widget": {"name": "string"}}


async def test_healthcheck_real_vs_bogus(tmp_path):
    config = _adapter_config(_write_fixture_tap(tmp_path), normalize=_declarative_normalize())
    assert await SingerAdapter(config, state_dir=tmp_path / "state").healthcheck() is True

    config.options["command"] = ["/no/such/binary-xyz"]
    assert await SingerAdapter(config, state_dir=tmp_path / "state").healthcheck() is False


# --- fetch: subprocess launch -> gate -> Envelope -------------------------------


async def test_fetch_launches_tap_yields_gated(tmp_path):
    config = _adapter_config(_write_fixture_tap(tmp_path), normalize=_declarative_normalize())
    adapter = SingerAdapter(config, state_dir=tmp_path / "state")

    envelopes = await _collect(adapter)

    assert [e.fields["name"] for e in envelopes] == ["alpha", "beta", "gamma"]
    assert len({e.id for e in envelopes}) == 3  # natural_key ids are distinct
    assert all(e.type == "widget" for e in envelopes)
    assert all(e.source == "widgets" for e in envelopes)


async def test_state_persists_fetch_resumes(tmp_path):
    config = _adapter_config(_write_fixture_tap(tmp_path), normalize=_declarative_normalize())
    state_dir = tmp_path / "state"
    adapter = SingerAdapter(config, state_dir=state_dir)

    first = await _collect(adapter)
    assert len(first) == 3

    state_path = state_dir / "widgets.json"
    assert state_path.is_file()
    assert json.loads(state_path.read_text()) == {"last_id": "3"}

    # A second adapter instance (as a fresh cycle would construct) reads the same
    # state file and hands it back to the tap via --state; the fixture tap skips
    # everything up to and including last_id, so nothing new comes back and the
    # state file is left untouched (the fixture only emits STATE when it emits a
    # RECORD).
    second = await _collect(SingerAdapter(config, state_dir=state_dir))
    assert second == []
    assert json.loads(state_path.read_text()) == {"last_id": "3"}


async def test_state_path_option_is_the_bookmark(tmp_path):
    bookmark = tmp_path / "elsewhere" / "bookmark.json"
    command = _write_fixture_tap(tmp_path)
    config = _adapter_config(
        command, normalize=_declarative_normalize(), options={"command": command, "state_path": str(bookmark)}
    )
    state_dir = tmp_path / "state"

    assert len(await _collect(SingerAdapter(config, state_dir=state_dir))) == 3
    assert json.loads(bookmark.read_text()) == {"last_id": "3"}  # the option names the file...
    assert not state_dir.exists()  # ...and the adapter's default one is not written
    assert await _collect(SingerAdapter(config, state_dir=state_dir)) == []  # the tap resumes from it


async def test_stream_option_keeps_one_stream(tmp_path):
    command = _write_multi_stream_tap(tmp_path)

    def decks(**options):
        return _adapter_config(
            command, normalize=_stream_normalize("deck", "name"), options={"command": command, **options}
        )

    everything = await _collect(SingerAdapter(decks(), state_dir=tmp_path / "state"))
    only_decks = await _collect(SingerAdapter(decks(stream="decks"), state_dir=tmp_path / "state"))
    assert len(everything) == 4  # every RECORD of the tap
    assert [e.fields["name"] for e in only_decks] == ["Japanese"]


# --- subprocess failure is a trust boundary: tolerate + log, never crash --------


async def test_launch_failure_tolerated(tmp_path, caplog):
    config = _adapter_config(["/no/such/binary-xyz"], normalize=_declarative_normalize())
    adapter = SingerAdapter(config, state_dir=tmp_path / "state")

    with caplog.at_level("WARNING"):
        envelopes = await _collect(adapter)

    assert envelopes == []
    assert "failed to launch" in caplog.text


async def test_nonzero_exit_partial_output(tmp_path, caplog):
    command = _write_fixture_tap(tmp_path) + ["--fail"]
    config = _adapter_config(command, normalize=_declarative_normalize())
    adapter = SingerAdapter(config, state_dir=tmp_path / "state")

    with caplog.at_level("WARNING"):
        envelopes = await _collect(adapter)

    # The fixture tap prints all 3 records, THEN exits 1 -- partial cycle beats none.
    assert len(envelopes) == 3
    assert "exited" in caplog.text
    # ... and the STATE it emitted before dying is still honored.
    state_path = tmp_path / "state" / "widgets.json"
    assert json.loads(state_path.read_text()) == {"last_id": "3"}


async def test_gate_rejection_logged_skipped(tmp_path, caplog):
    # A per-record type (`$.name`: alpha/beta/gamma) outside the catalog makes every
    # record gate-rejected -- the Watch clause ("a tap emitting invalid envelopes must
    # be refused by the gate, not patched around") means this must log-and-skip,
    # never raise. A literal off-catalog type is refused at load instead.
    normalize = NormalizeSpec(
        mode=NormalizeMode.declarative,
        type_from="$.name",
        timestamp_from="$.ts",
        identity=IdentitySpec(strategy=IdentityStrategy.natural_key, key=["$.id"]),
        fields={"name": FieldSource(path="$.name")},
    )
    config = _adapter_config(
        _write_fixture_tap(tmp_path), normalize=normalize, catalog={"widget": {"name": "string"}}
    )
    adapter = SingerAdapter(config, state_dir=tmp_path / "state")

    with caplog.at_level("WARNING"):
        envelopes = await _collect(adapter)

    assert envelopes == []
    assert "rejected by the gate" in caplog.text


# --- streams (ADR 0001 §7): routed by the RECORD's own `stream`, undeclared ones skipped -


async def test_fetch_routes_by_singer_stream(tmp_path):
    config = _adapter_config(
        _write_multi_stream_tap(tmp_path),
        normalize=None,
        streams={
            "reviews": StreamSpec(normalize=_stream_normalize("review", "ease")),
            "decks": StreamSpec(normalize=_stream_normalize("deck", "name")),
            # "leeches" deliberately undeclared -- proves the skip-and-count path.
        },
    )
    adapter = SingerAdapter(config, state_dir=tmp_path / "state")

    items = [item async for item in adapter.fetch()]
    envelopes = [item for item in items if not isinstance(item, SkippedRecord)]
    skipped = [item for item in items if isinstance(item, SkippedRecord)]

    assert {e.source for e in envelopes} == {"widgets.reviews", "widgets.decks"}
    assert all(e.type in ("review", "deck") for e in envelopes)
    # The skipped record's id is the content hash the gate would have given it
    # under the default identity, over the very record the tap emitted.
    leech = {"id": "l1", "ts": "2026-07-03T00:00:00Z", "card": "Kanji 9"}
    assert skipped == [SkippedRecord(stream="leeches", record_id=content_id(leech))]


async def test_non_string_singer_stream_skipped(tmp_path):
    script = tmp_path / "odd_stream_tap.py"
    script.write_text(dedent(
        """
        import json
        for stream in (5, ["reviews"], None):
            print(json.dumps({"type": "RECORD", "stream": stream,
                              "record": {"id": "x", "ts": "2026-07-03T00:00:00Z"}}))
        """
    ), encoding="utf-8")
    config = _adapter_config(
        [sys.executable, str(script)],
        normalize=None,
        streams={"reviews": StreamSpec(normalize=_stream_normalize("review", "ease"))},
    )
    items = [item async for item in SingerAdapter(config, state_dir=tmp_path / "state").fetch()]
    assert items == [SkippedRecord(stream="", record_id=items[0].record_id)] * 3


def test_streams_only_gate_names_fix(tmp_path):
    from loom.adapters.gate import NormalizeGate

    config = _adapter_config(
        ["tap"], normalize=None,
        streams={"reviews": StreamSpec(normalize=_stream_normalize("review", "ease"))},
    )
    with pytest.raises(ValueError, match="one gate per stream"):
        NormalizeGate(config)


# --- auth: secret_ref resolves and reaches the launched adapter as an
# ephemeral --config file, never via argv or an env var --
# the canary regression a Watch clause demands.


async def test_fetch_secret_via_ephemeral_file(tmp_path, monkeypatch, caplog):
    monkeypatch.chdir(tmp_path)  # scopes the default FileSecretBackend to tmp_path/.loom/secrets
    canary = '{"oauth_credentials": {"refresh_token": "CANARY-s3cr3t-6f2a91"}}'
    FileSecretBackend().put("vault://canary/token", canary)

    sink = tmp_path / "sink.json"
    config = _adapter_config(
        _write_config_probe_tap(tmp_path, sink),
        normalize=_declarative_normalize(),
        auth=AuthSpec(type=AuthType.api_token, secret_ref="vault://canary/token"),
    )
    adapter = SingerAdapter(config, state_dir=tmp_path / "state")

    with caplog.at_level("DEBUG"):
        envelopes = await _collect(adapter)

    assert envelopes == []
    # Reached the launched adapter (the DoD): the subprocess read the exact
    # nested-JSON credential material Loom wrote to its --config file --
    # this is exactly the shape env-var delivery cannot carry: singer-sdk
    # flattens nested structures passed via env var, so only a config *file*
    # preserves it intact.
    assert sink.read_text() == canary
    # Non-leakage (the Watch clause): never in Loom's own logs...
    assert canary not in caplog.text
    # ...and never in the STATE file this adapter itself persists to disk.
    state_path = tmp_path / "state" / "widgets.json"
    assert not state_path.exists() or canary not in state_path.read_text()


async def test_fetch_config_0600_deleted_after(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    FileSecretBackend().put("vault://canary/token", "s3cr3t-value")

    config = _adapter_config(
        _write_fixture_tap(tmp_path),
        normalize=_declarative_normalize(),
        auth=AuthSpec(type=AuthType.api_token, secret_ref="vault://canary/token"),
    )
    adapter = SingerAdapter(config, state_dir=tmp_path / "state")

    captured: dict = {}
    real_exec = asyncio.create_subprocess_exec

    async def _spy(*args, **kwargs):
        # Stat the file HERE, while it still exists (it's created before
        # launch and deleted in fetch()'s `finally` right after the
        # subprocess exits) -- that's the only window it's observable in.
        config_path = Path(args[args.index("--config") + 1])
        captured["path"] = config_path
        captured["mode"] = stat.S_IMODE(config_path.stat().st_mode)
        return await real_exec(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _spy)

    await _collect(adapter)

    assert captured["mode"] == 0o600
    assert not captured["path"].exists()  # deleted once the subprocess exited


async def test_fetch_degrades_unresolvable_secret(tmp_path, monkeypatch, caplog):
    monkeypatch.chdir(tmp_path)  # empty tmp_path -- nothing seeded, so the ref cannot resolve
    config = _adapter_config(
        _write_fixture_tap(tmp_path),
        normalize=_declarative_normalize(),
        auth=AuthSpec(type=AuthType.api_token, secret_ref="vault://missing/ref"),
    )
    adapter = SingerAdapter(config, state_dir=tmp_path / "state")

    with caplog.at_level("WARNING"):
        envelopes = await _collect(adapter)

    # Degrades this adapter only (empty result, no exception past fetch()) --
    # never the whole cycle.
    # No subprocess launch is attempted at all in this path.
    assert envelopes == []
    assert "secret resolution failed" in caplog.text
    assert "vault://missing/ref" in caplog.text


async def test_fetch_auth_none_no_config_flag(tmp_path):
    # Existing behavior for the common case must be unaffected: no
    # auth declared -> no --config argv, same as every other test in this file.
    config = _adapter_config(_write_fixture_tap(tmp_path), normalize=_declarative_normalize())
    assert config.auth.type is AuthType.none
    adapter = SingerAdapter(config, state_dir=tmp_path / "state")

    envelopes = await _collect(adapter)

    assert [e.fields["name"] for e in envelopes] == ["alpha", "beta", "gamma"]


# --- DoD: a bundle declaring transport: singer runs one full cycle end to end --


def _bundle(adapters: list[AdapterConfig], name: str = "singer-dod-test") -> Bundle:
    return make_bundle(name, adapters=adapters)


def test_build_adapters_builds_all(tmp_path, capsys, monkeypatch):
    # A commandless singer adapter never reaches here to be skipped: it is refused
    # at load (tests/test_refusals.py), so every declared adapter builds.
    monkeypatch.chdir(tmp_path)
    first = _adapter_config(_write_fixture_tap(tmp_path), normalize=_declarative_normalize())
    second = _adapter_config(
        _write_fixture_tap(tmp_path), normalize=_declarative_normalize(), name="second"
    )

    adapters = _build_adapters(_bundle([first, second]))

    assert [a.config.name for a in adapters] == ["widgets", "second"]
    assert all(isinstance(a, SingerAdapter) for a in adapters)
    assert capsys.readouterr().err == ""


async def test_full_cycle_singer_to_storage(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = _adapter_config(
        _write_fixture_tap(tmp_path),
        normalize=_declarative_normalize(),
        catalog={"widget": {"name": "string"}},
    )
    bundle = _bundle([config])
    adapters = _build_adapters(bundle)
    assert len(adapters) == 1

    storage = SqliteStorageBackend(bundle, base_dir=tmp_path / "db")
    registry = Registry(bundle)
    executor = Executor(registry, storage)
    actor = Principal(id="test-actor", kind=PrincipalKind.schedule)
    try:
        result = await run_cycle(bundle, storage, registry, executor, actor=actor, adapters=adapters)
        assert result.consumed == 3

        page = storage.query_observations(select=["fields.name"], filter="type == 'widget'", limit=10)
        assert {row["fields.name"] for row in page.rows} == {"alpha", "beta", "gamma"}
    finally:
        storage.close()


class _StubTransport(ChatTransport):
    """Never reached — the bundle's objectives are always-true, so `run_cycle`
    never reasons. Matches `test_core_main.py`'s own stub, not restated from it
    (that file predates this one and isn't importable from here without a
    package cycle)."""

    async def probe(self) -> None:
        pass

    async def complete(self, messages, *, temperature=None, max_tokens=None) -> Completion:
        raise AssertionError("a noop-goal bundle should never need to reason")


async def test_run_m_core_singer_end_to_end(tmp_path, monkeypatch):
    """The literal `python -m loom.core <bundle>` DoD path: `_run` (the CLI
    entry point's async body) wires `_build_adapters` + `run_cycle` together —
    exercised directly, same convention `test_core_main.py` already uses for
    this exact function (a probe-stub swap, not a real subprocess), since a
    real `build_transport(bundle.inference)` would try to construct a real
    local-model transport this test has no business depending on."""
    monkeypatch.chdir(tmp_path)
    config = _adapter_config(
        _write_fixture_tap(tmp_path),
        normalize=_declarative_normalize(),
        catalog={"widget": {"name": "string"}},
    )
    bundle = _bundle([config], name="singer-run-dod-test")
    monkeypatch.setattr("loom.core.__main__.load_bundle", lambda path: bundle)
    monkeypatch.setattr("loom.core.__main__.build_transport", lambda cfg, **_: _StubTransport())

    code = await _run("unused-bundle-path.yaml")

    assert code == 0


# --- DoD: one adapter, three streams, one fetch -- each stream's own ------
# identity space, an undeclared stream counted not lost.


async def test_three_stream_tap_launches_once(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = _adapter_config(
        _write_multi_stream_tap(tmp_path),
        normalize=None,
        name="anki",
        streams={
            "reviews": StreamSpec(normalize=_stream_normalize("review", "ease")),
            "decks": StreamSpec(normalize=_stream_normalize("deck", "name")),
            "leeches": StreamSpec(normalize=_stream_normalize("leech", "card")),
        },
        catalog={
            "review": {"ease": "number"},
            "deck": {"name": "string"},
            "leech": {"card": "string"},
        },
    )
    bundle = _bundle([config], name="anki-streams-dod-test")
    adapters = _build_adapters(bundle)
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path / "db")
    registry = Registry(bundle)
    executor = Executor(registry, storage)
    actor = Principal(id="test-actor", kind=PrincipalKind.schedule)

    launches = 0
    real_exec = asyncio.create_subprocess_exec

    async def _counting_exec(*args, **kwargs):
        nonlocal launches
        launches += 1
        return await real_exec(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _counting_exec)

    try:
        result = await run_cycle(bundle, storage, registry, executor, actor=actor, adapters=adapters)

        assert launches == 1  # one fetch, one subprocess -- never one per stream
        assert result.consumed == 4  # 2 reviews + 1 deck + 1 leech
        assert result.skips == []

        reviews = storage.query_observations(
            select=["source", "id", "fields.ease"], filter="type == 'review'", limit=10
        ).rows
        decks = storage.query_observations(
            select=["source", "id", "fields.name"], filter="type == 'deck'", limit=10
        ).rows
        leeches = storage.query_observations(
            select=["source", "id", "fields.card"], filter="type == 'leech'", limit=10
        ).rows

        assert {r["source"] for r in reviews} == {"anki.reviews"}
        assert {r["source"] for r in decks} == {"anki.decks"}
        assert {r["source"] for r in leeches} == {"anki.leeches"}
        assert len(reviews) == 2
        assert len(decks) == 1
        assert len(leeches) == 1

        # "shared-1" hashes to the same derived id in both "reviews" and
        # "decks" (identity is a pure function of the natural key) -- the two
        # rows only stay apart in storage because `source` differs, never
        # `id` alone, proving the per-stream identity spaces are independent.
        shared_ids = {r["id"] for r in reviews} & {r["id"] for r in decks}
        assert len(shared_ids) == 1
        shared_id = next(iter(shared_ids))
        assert next(r for r in reviews if r["id"] == shared_id)["fields.ease"] == 3
        assert next(r for r in decks if r["id"] == shared_id)["fields.name"] == "Japanese"
    finally:
        storage.close()


async def test_full_cycle_counts_undeclared_skip(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = _adapter_config(
        _write_multi_stream_tap(tmp_path),
        normalize=None,
        name="anki",
        streams={
            "reviews": StreamSpec(normalize=_stream_normalize("review", "ease")),
            "decks": StreamSpec(normalize=_stream_normalize("deck", "name")),
            # "leeches" deliberately undeclared.
        },
        catalog={"review": {"ease": "number"}, "deck": {"name": "string"}},
    )
    bundle = _bundle([config], name="anki-skip-dod-test")
    adapters = _build_adapters(bundle)
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path / "db")
    registry = Registry(bundle)
    executor = Executor(registry, storage)
    actor = Principal(id="test-actor", kind=PrincipalKind.schedule)
    try:
        result = await run_cycle(bundle, storage, registry, executor, actor=actor, adapters=adapters)
        assert result.consumed == 3  # 2 reviews + 1 deck
        # The undeclared leech record is counted, never lost: in the result, and
        # durably under this cycle (skips are stored, not only returned).
        leech = {"id": "l1", "ts": "2026-07-03T00:00:00Z", "card": "Kanji 9"}
        expected = SkipRecord(adapter="anki", stream="leeches", count=1, first_record_id=content_id(leech))
        assert result.skips == [expected]
        [record] = storage.query_cycle_records()
        assert storage.query_skips(record.cycle_id) == [expected]
    finally:
        storage.close()

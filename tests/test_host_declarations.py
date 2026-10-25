"""`inference.provider: host` / adapter `transport: host` (ADR 0012 §4):
a host application embedding Loom supplies its own model and adapters, and
every mismatch between what the bundle declares and what is actually wired
in is refused before any cycle runs — never trusted blind.

Three layers, each with its own tests: the static schema (`contracts/`:
model optional, endpoint refused, locality unpinned, process-probe refusals
for subprocess-needing declarations), `run_cycle`'s dynamic wiring check
(`core/loop.py::_validate_host_wiring`, against the actual transport/adapters
a caller gives it), and the CLI loader's unconditional refusal
(`config/loader.py::_refuse_host`, since `python -m loom.core`/`loom.api`
never have a host to supply anything). `observability.stats` without the
embeddings extra is the same refusal (ADR 0012 §2): `_refuse_stats_without_embeddings`.
"""

from __future__ import annotations

import sys

import pytest
from pydantic import ValidationError

from loom.config import load_bundle
from loom.config.__main__ import main as config_main
from loom.config.preflight import _probe_model
from loom.contracts import (
    AdapterConfig,
    AuthSpec,
    AuthType,
    Bundle,
    HOST_PROVIDER,
    HostTransport,
    InferenceConfig,
    Locality,
    NormalizeMode,
    NormalizeSpec,
    ObjectiveSpec,
    Transport,
    TriggerMode,
    TriggerSpec,
)
from loom.contracts import process_probe
from loom.core.__main__ import _build_adapter
from loom.core.loop import _validate_host_wiring, run_cycle
from loom.errors import BundleInvalid
from loom.inference import ChatTransport, Completion
from loom.safety.executor import Executor
from loom.safety.registry import Registry
from loom.storage import SqliteStorageBackend
from loom.contracts.action import Principal, PrincipalKind

from .support import make_bundle
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)


def _bundle(**overrides) -> Bundle:
    host = InferenceConfig(provider=HOST_PROVIDER, location=Locality.local)
    return make_bundle(
        "host-test", directive="a terse test agent", **{"inference": host, **overrides}
    )


def _host_adapter(name: str = "feed", **overrides) -> AdapterConfig:
    kwargs = dict(
        name=name,
        transport=Transport.host,
        trigger=TriggerSpec(mode=TriggerMode.poll),
        normalize=NormalizeSpec(mode=NormalizeMode.envelope),
        catalog={"note": {"text": "string"}},
    )
    kwargs.update(overrides)
    return AdapterConfig(**kwargs)


class _HostFake(ChatTransport):
    """A minimal stand-in for a host's own `ChatTransport` subclass: the only
    ceremony it carries is the `locality` attribute `HostTransport` checks
    for structurally — no base class in `contracts/` required."""

    def __init__(self, locality: Locality, model: str | None = None) -> None:
        self.locality = locality
        self._model = model

    async def complete(self, messages, *, temperature=None, max_tokens=None) -> Completion:
        return Completion(text='{"recommendation": "x", "rationale": "y"}', model=self._model)


class _PlainFake(ChatTransport):
    """An ordinary transport that never declares `locality` — never mistaken
    for a host transport, however it's wired."""

    async def complete(self, messages, *, temperature=None, max_tokens=None) -> Completion:
        return Completion(text="{}")


# --- contracts/bundle.py: InferenceConfig -----------------------------------------


def test_host_provider_admits_no_model():
    bundle = _bundle()
    assert bundle.inference.model is None


def test_host_provider_keeps_model_label():
    bundle = _bundle(inference=InferenceConfig(provider=HOST_PROVIDER, model="on-device-7b"))
    assert bundle.inference.model == "on-device-7b"


def test_model_required_other_providers():
    with pytest.raises(ValidationError, match="inference.model is required unless"):
        InferenceConfig(provider="openai", location=Locality.remote)


def test_endpoint_refused_host_provider():
    with pytest.raises(ValidationError, match="provider 'host'"):
        InferenceConfig(provider=HOST_PROVIDER, location=Locality.local, endpoint="http://x/v1")


@pytest.mark.parametrize("location", [Locality.local, Locality.remote])
def test_host_provider_either_locality(location):
    # Unlike every other provider, 'host' isn't pinned to one locality here —
    # the host's own transport states it; `run_cycle` checks the real object.
    InferenceConfig(provider=HOST_PROVIDER, location=location)


def test_non_host_providers_pinned_local():
    # Never weaken desktop behavior (ADR 0012): the pre-existing local/mlx
    # pinning for every other provider must survive the host-branch rewrite.
    with pytest.raises(ValidationError, match="is not a known-local provider"):
        InferenceConfig(provider="openai", model="m", location=Locality.local)
    with pytest.raises(ValidationError, match="cannot be paired with location 'remote'"):
        InferenceConfig(provider="mlx", model="m", location=Locality.remote)


# --- contracts/process_probe.py: subprocess-needing declarations ------------------


def test_cli_provider_refused_no_spawn(monkeypatch):
    monkeypatch.setattr(process_probe, "can_start_processes", lambda: False)
    with pytest.raises(ValidationError, match="can't start one"):
        InferenceConfig(provider="codex-cli", model="gpt", location=Locality.remote)


def test_cli_provider_loads_can_spawn(monkeypatch):
    monkeypatch.setattr(process_probe, "can_start_processes", lambda: True)
    InferenceConfig(provider="codex-cli", model="gpt", location=Locality.remote)


def test_singer_refused_no_spawn(monkeypatch):
    monkeypatch.setattr(process_probe, "can_start_processes", lambda: False)
    with pytest.raises(ValidationError, match="can't start one"):
        AdapterConfig(
            name="tap",
            transport=Transport.singer,
            trigger=TriggerSpec(mode=TriggerMode.poll),
            normalize=NormalizeSpec(type="note"),
            options={"command": ["tap-x"]},
        )


def test_singer_loads_can_spawn(monkeypatch):
    monkeypatch.setattr(process_probe, "can_start_processes", lambda: True)
    AdapterConfig(
        name="tap",
        transport=Transport.singer,
        trigger=TriggerSpec(mode=TriggerMode.poll),
        normalize=NormalizeSpec(type="note"),
        options={"command": ["tap-x"]},
    )


def test_can_start_processes_no_effects(monkeypatch):
    # Never spawn anything to answer this --
    # an embedded host's `sys.executable` can be its own binary, and a slow
    # machine must never turn a capability probe into a crash. A spawning
    # implementation would still pass every other test here; this one exists
    # specifically to catch a regression back to spawning.
    import subprocess as _subprocess

    def _boom(*a, **k):
        raise AssertionError("can_start_processes() spawned a process")

    monkeypatch.setattr(_subprocess, "run", _boom)
    monkeypatch.setattr(_subprocess, "Popen", _boom)
    process_probe.can_start_processes()  # must not raise


def test_fork_exec_attribute_exists():
    # `can_start_processes` reads this CPython-internal flag directly
    # (process_probe.py's own docstring explains why); `getattr(..., True)`
    # fail-opens if it's ever renamed or removed, which would silently claim
    # every Python can start processes -- this fails loudly instead.
    import subprocess as _subprocess

    assert hasattr(_subprocess, "_can_fork_exec"), (
        "CPython renamed or removed subprocess._can_fork_exec -- "
        "process_probe.can_start_processes()'s getattr(..., True) default "
        "would now silently answer True on every platform, iOS included"
    )


def test_can_start_reads_cpython_flag():
    import subprocess as _subprocess

    assert process_probe.can_start_processes() is _subprocess._can_fork_exec


# --- contracts/adapter.py: Transport.host -----------------------------------------


def test_host_adapter_loads_with_no_options():
    _host_adapter()


def test_host_adapter_refuses_any_option():
    with pytest.raises(ValidationError, match="not read by transport 'host'"):
        _host_adapter(options={"path": "/tmp/x"})


def test_host_adapter_refuses_a_credential():
    # The host supplies the running adapter and its own auth; Loom reads none.
    with pytest.raises(ValidationError, match="transport 'host' reads no credential"):
        _host_adapter(auth=AuthSpec(type=AuthType.api_token, secret_ref="vault://a/b"))


# --- core/loop.py: run_cycle's dynamic wiring check -------------------------------


def test_run_cycle_provider_no_transport():
    bundle = _bundle()
    with pytest.raises(ValueError, match="no host-supplied transport was given"):
        _validate_host_wiring(bundle, None, [])
    with pytest.raises(ValueError, match="no host-supplied transport was given"):
        _validate_host_wiring(bundle, _PlainFake(), [])


def test_run_cycle_transport_no_provider():
    bundle = _bundle(inference=InferenceConfig(provider="local", model="m", endpoint="http://127.0.0.1:8080/v1", location=Locality.local))
    with pytest.raises(ValueError, match="not 'host'"):
        _validate_host_wiring(bundle, _HostFake(Locality.local), [])


def test_run_cycle_locality_refused():
    bundle = _bundle()  # location: local
    with pytest.raises(ValueError, match="disagrees with"):
        _validate_host_wiring(bundle, _HostFake(Locality.remote), [])


def test_run_cycle_unsupplied_refused():
    bundle = _bundle(adapters=[_host_adapter("feed")])
    with pytest.raises(ValueError, match="no matching host-supplied adapter"):
        _validate_host_wiring(bundle, _HostFake(Locality.local), [])


def test_run_cycle_undeclared_refused():
    bundle = _bundle()  # no adapters declared

    class _FakeAdapter:
        def __init__(self, name):
            self.config = _host_adapter(name)

    with pytest.raises(ValueError, match="no matching 'host' declaration"):
        _validate_host_wiring(bundle, _HostFake(Locality.local), [_FakeAdapter("feed")])


def test_run_cycle_consistent_host_wiring():
    bundle = _bundle()
    _validate_host_wiring(bundle, _HostFake(Locality.local), [])  # does not raise


def test_run_cycle_non_host_bundle(tmp_path):
    # Never weaken desktop behavior: a bundle that declares nothing about
    # 'host' must pass this check untouched, transport given or not.
    bundle = _bundle(inference=InferenceConfig(provider="local", model="m", endpoint="http://127.0.0.1:8080/v1", location=Locality.local))
    _validate_host_wiring(bundle, None, [])
    _validate_host_wiring(bundle, _PlainFake(), [])


async def test_run_cycle_host_transport_runs(tmp_path):
    # DoD: "its ledger row names the host as provider" -- via the dedicated
    # gen_ai.provider.name column (ADR 0013 §3), never by
    # overloading gen_ai.request.model with a non-model sentinel.
    from loom.contracts import Aggregation, MeasureSpec

    bundle = _bundle(
        goal=ObjectiveSpec(objectives={"off": "m.count == 1"}),
        measures={"count": MeasureSpec(aggregation=Aggregation.count, default=0)},
    )
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    registry = Registry(bundle)
    executor = Executor(registry, storage, audit=bundle.audit)
    actor = Principal(id="host-test", kind=PrincipalKind.schedule)

    result = await run_cycle(
        bundle, storage, registry, executor, actor=actor, transport=_HostFake(Locality.local)
    )
    assert result.reasoned is True

    rows = storage._conn.execute(
        'SELECT "gen_ai.request.model", "gen_ai.provider.name" FROM audit_ledger'
    ).fetchall()
    assert rows and all(r[0] is None for r in rows)  # no label given: null, never "host"
    assert all(r[1] == "host" for r in rows)


async def test_run_cycle_records_host_label(tmp_path):
    from loom.contracts import Aggregation, MeasureSpec

    bundle = _bundle(
        goal=ObjectiveSpec(objectives={"off": "m.count == 1"}),
        measures={"count": MeasureSpec(aggregation=Aggregation.count, default=0)},
        inference=InferenceConfig(provider=HOST_PROVIDER, location=Locality.local, model="on-device-7b"),
    )
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    registry = Registry(bundle)
    executor = Executor(registry, storage, audit=bundle.audit)
    actor = Principal(id="host-test", kind=PrincipalKind.schedule)

    await run_cycle(
        bundle, storage, registry, executor, actor=actor, transport=_HostFake(Locality.local)
    )

    rows = storage._conn.execute(
        'SELECT "gen_ai.request.model", "gen_ai.provider.name" FROM audit_ledger'
    ).fetchall()
    assert rows and all(r[0] == "on-device-7b" for r in rows)
    assert all(r[1] == "host" for r in rows)


async def test_run_cycle_records_provider_name(tmp_path):
    # Never host-specific: the governor's bounce made this a general
    # sufficient statistic (ADR 0013 §3), not conditioned on provider=='host'.
    from loom.contracts import Aggregation, MeasureSpec

    bundle = _bundle(
        inference=InferenceConfig(provider="openai", model="gpt-4o", location=Locality.remote),
        goal=ObjectiveSpec(objectives={"off": "m.count == 1"}),
        measures={"count": MeasureSpec(aggregation=Aggregation.count, default=0)},
    )
    storage = SqliteStorageBackend(bundle, base_dir=tmp_path)
    registry = Registry(bundle)
    executor = Executor(registry, storage, audit=bundle.audit)
    actor = Principal(id="plain-test", kind=PrincipalKind.schedule)

    await run_cycle(bundle, storage, registry, executor, actor=actor, transport=_PlainFake())

    rows = storage._conn.execute(
        'SELECT "gen_ai.request.model", "gen_ai.provider.name" FROM audit_ledger'
    ).fetchall()
    assert rows and all(r[0] == "gpt-4o" and r[1] == "openai" for r in rows)


# --- config/loader.py: allow_host=True, never a load_bundle bypass ---------------


def _write(tmp_path, text: str):
    path = tmp_path / "bundle.yaml"
    path.write_text(text)
    return path


_HOST_PROVIDER_YAML = """
name: host-cli-test
schema_version: v1
goal:
  objectives:
    noop: "1 == 1"
behavior:
  directive: test
inference:
  provider: host
  location: local
"""

_HOST_ADAPTER_YAML = """
name: host-cli-adapter-test
schema_version: v1
goal:
  objectives:
    noop: "1 == 1"
behavior:
  directive: test
inference:
  provider: local
  model: m
  endpoint: http://127.0.0.1:8080/v1
  location: local
adapters:
  - name: feed
    transport: host
    trigger: {mode: poll}
    normalize: {mode: envelope}
    catalog: {note: {text: string}}
"""

_HOST_PROVIDER_NEWER_SCHEMA_YAML = """
name: host-cli-newer-schema-test
schema_version: v2
goal:
  objectives:
    noop: "1 == 1"
behavior:
  directive: test
inference:
  provider: host
  location: local
"""


def test_load_bundle_host_provider_refused(tmp_path):
    path = _write(tmp_path, _HOST_PROVIDER_YAML)
    with pytest.raises(BundleInvalid, match="inference.provider 'host'"):
        load_bundle(path)
    # The documented path for a host application: the same seam, not a bypass.
    load_bundle(path, allow_host=True)


def test_load_bundle_host_adapter_refused(tmp_path):
    path = _write(tmp_path, _HOST_ADAPTER_YAML)
    with pytest.raises(BundleInvalid, match="declaring transport 'host'"):
        load_bundle(path)
    load_bundle(path, allow_host=True)


def test_allow_host_never_skips_version(tmp_path):
    # Bypassing load_bundle for Bundle.model_validate(load_config(path))
    # directly would also skip `_check_schema_version` (ADR 0002) -- a
    # protection a host must not lose. allow_host=True must still refuse a
    # too-new schema_version through this same seam.
    path = _write(tmp_path, _HOST_PROVIDER_NEWER_SCHEMA_YAML)
    with pytest.raises(BundleInvalid, match="schema_version"):
        load_bundle(path, allow_host=True)


_STATS_YAML = """
name: stats-cli-test
schema_version: v1
goal:
  objectives:
    noop: "1 == 1"
behavior:
  directive: test
inference:
  provider: local
  model: m
  endpoint: http://127.0.0.1:8080/v1
  location: local
observability:
  stats: true
"""


def test_load_stats_extra_missing_refused(tmp_path, monkeypatch):
    path = _write(tmp_path, _STATS_YAML)
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)  # the extra is not installed

    with pytest.raises(BundleInvalid) as refused:
        load_bundle(path)

    assert "loom[embeddings]" in str(refused.value)
    assert "embedder=" in str(refused.value)
    # A host brings its own embedder to `run_cycle`, which checks it there.
    load_bundle(path, allow_host=True)


def test_load_stats_extra_present_loads(tmp_path, monkeypatch):
    path = _write(tmp_path, _STATS_YAML)
    monkeypatch.setitem(sys.modules, "sentence_transformers", object())  # importable here

    assert load_bundle(path).observability.stats is True


def test_load_no_stats_never_asks_extra(tmp_path, monkeypatch):
    path = _write(tmp_path, _STATS_YAML.replace("stats: true", "stats: false"))
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)

    assert load_bundle(path).observability.stats is False


def test_config_cli_stats_extra_refused(tmp_path, monkeypatch, capsys):
    path = _write(tmp_path, _STATS_YAML)
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)

    assert config_main([str(path)]) == 1
    out = capsys.readouterr()
    assert out.out == ""  # no description of a bundle this host cannot run
    assert "loom[embeddings]" in out.err


# --- core/__main__.py: the adapter build path -------------------------------------


def test_build_adapter_refuses_host():
    # `load_bundle` already refuses a host bundle before this is ever reached
    # (ADR 0012); this is defense in depth against a crafted AdapterConfig
    # reaching it some other way — the CLI has nothing to construct for it.
    bundle = _bundle(inference=InferenceConfig(provider="local", model="m", endpoint="http://127.0.0.1:8080/v1", location=Locality.local))
    with pytest.raises(ValueError, match="no CLI-constructible adapter"):
        _build_adapter(_host_adapter(), bundle)


# --- config/preflight.py: the model probe skips a host bundle ---------------------


def test_preflight_skips_host_no_model():
    result = _probe_model(_bundle())
    assert result.ok is True

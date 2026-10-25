"""Preflight probes — every DoD-named failure
mode (missing `mlx` extra, wrong platform, unresolvable model, missing
watched adapter path) probes and reports precisely, and multiple simultaneous
failures collect into one pass rather than stopping at the first.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from loom.config import preflight
from loom.config.__main__ import main as cli_main
from loom.config.preflight import PreflightReport, ProbeResult, run_preflight
from loom.contracts import (
    AdapterConfig,
    Bundle,
    InferenceConfig,
    Locality,
    NormalizeSpec,
    StreamSpec,
    StructuredOutputMode,
    Transport,
    TriggerMode,
    TriggerSpec,
)

from .support import make_bundle
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)


def _bundle(**overrides) -> Bundle:
    return make_bundle("preflight-test", **overrides)


def _fs_adapter(name: str, path: str, **options) -> AdapterConfig:
    return AdapterConfig(
        name=name,
        trigger=TriggerSpec(mode=TriggerMode.poll),
        normalize=NormalizeSpec(type="note"),
        options={"path": path, **options},
    )


# --- PreflightReport / ProbeResult plumbing -------------------------------------


def test_report_ok_true_when_no_results():
    assert PreflightReport(results=[]).ok is True
    assert preflight.PreflightReport(results=[]).render() == "preflight: no probes applicable to this bundle"


def test_report_ok_false_on_failure():
    report = PreflightReport(
        results=[
            ProbeResult(name="a", ok=True, detail="fine"),
            ProbeResult(name="b", ok=False, detail="broken", remediation="fix it"),
        ]
    )
    assert report.ok is False
    assert report.failures == [ProbeResult(name="b", ok=False, detail="broken", remediation="fix it")]


def test_render_failures_remediation():
    report = PreflightReport(
        results=[
            ProbeResult(name="a", ok=True, detail="fine"),
            ProbeResult(name="b", ok=False, detail="broken", remediation="run the fix"),
        ]
    )
    out = report.render()
    assert "1 failing / 2 total" in out
    assert "[PASS] a: fine" in out
    assert "[FAIL] b: broken" in out
    assert "remediation: run the fix" in out


# --- model resolvability (checklist point 4) ------------------------------------


def test_model_id_syntactically_valid_passes():
    bundle = _bundle(inference=InferenceConfig(
        provider="local", model="foundation-models:on-device", endpoint="http://127.0.0.1:8080/v1", location=Locality.local,
        structured_output=StructuredOutputMode.prompt_fallback,
    ))
    report = run_preflight(bundle)
    (result,) = [r for r in report.results if r.name == "model:resolvable"]
    assert result.ok is True


def test_model_id_whitespace_fails():
    bundle = _bundle(inference=InferenceConfig(
        provider="local", model="not a valid id", endpoint="http://127.0.0.1:8080/v1", location=Locality.local,
        structured_output=StructuredOutputMode.prompt_fallback,
    ))
    result = preflight._probe_model(bundle)
    assert result.ok is False
    assert "not syntactically valid" in result.detail
    assert result.remediation is not None


def test_model_path_absent_fails():
    bundle = _bundle(inference=InferenceConfig(
        provider="local", model="/nonexistent/path/to/a/model", endpoint="http://127.0.0.1:8080/v1", location=Locality.local,
        structured_output=StructuredOutputMode.prompt_fallback,
    ))
    result = preflight._probe_model(bundle)
    assert result.ok is False
    assert "does not exist" in result.detail
    assert result.remediation is not None


def test_model_path_missing_files(tmp_path):
    model_dir = tmp_path / "not-a-model"
    model_dir.mkdir()
    (model_dir / "readme.txt").write_text("nothing here")
    bundle = _bundle(inference=InferenceConfig(
        provider="local", model=str(model_dir), endpoint="http://127.0.0.1:8080/v1", location=Locality.local,
        structured_output=StructuredOutputMode.prompt_fallback,
    ))
    result = preflight._probe_model(bundle)
    assert result.ok is False
    assert "does not look like a model directory" in result.detail


def test_model_path_complete_passes(tmp_path):
    model_dir = tmp_path / "real-model"
    model_dir.mkdir()
    (model_dir / "config.json").write_text("{}")
    (model_dir / "weights.safetensors").write_bytes(b"\x00")
    bundle = _bundle(inference=InferenceConfig(
        provider="local", model=str(model_dir), endpoint="http://127.0.0.1:8080/v1", location=Locality.local,
        structured_output=StructuredOutputMode.prompt_fallback,
    ))
    result = preflight._probe_model(bundle)
    assert result.ok is True


# --- provider importability + platform (checklist points 2 + 3) ----------------


def test_unknown_provider_no_probes():
    # "local" (this bundle's provider) is not in _PROVIDER_EXTRAS -> no extra
    # to materialize, so run_preflight emits only the (always-present) model probe.
    bundle = _bundle()
    report = run_preflight(bundle)
    assert [r.name for r in report.results] == ["model:resolvable"]


def test_mlx_importability_absent_fails(monkeypatch):
    monkeypatch.setattr(preflight, "_can_import", lambda name: False)
    bundle = _bundle(inference=InferenceConfig(
        provider="mlx", model="mlx-community/some-model", location=Locality.local,
        structured_output=StructuredOutputMode.prompt_fallback,
    ))
    results = preflight._probe_provider(bundle)
    (importable,) = [r for r in results if r.name == "importable:mlx"]
    assert importable.ok is False
    assert importable.remediation == "uv sync --extra mlx"  # verbatim


def test_mlx_importability_present_passes(monkeypatch):
    monkeypatch.setattr(preflight, "_can_import", lambda name: True)
    bundle = _bundle(inference=InferenceConfig(
        provider="mlx", model="mlx-community/some-model", location=Locality.local,
        structured_output=StructuredOutputMode.prompt_fallback,
    ))
    results = preflight._probe_provider(bundle)
    (importable,) = [r for r in results if r.name == "importable:mlx"]
    assert importable.ok is True
    assert importable.remediation is None


def test_can_import_real_machinery():
    # No monkeypatch here -- exercises the real primitive both directions.
    assert preflight._can_import("json") is True
    assert preflight._can_import("this_module_does_not_exist_xyz") is False


def test_mlx_platform_off_apple_fails(monkeypatch):
    monkeypatch.setattr(preflight.platform, "system", lambda: "Linux")
    monkeypatch.setattr(preflight.platform, "machine", lambda: "x86_64")
    bundle = _bundle(inference=InferenceConfig(
        provider="mlx", model="mlx-community/some-model", location=Locality.local,
        structured_output=StructuredOutputMode.prompt_fallback,
    ))
    results = preflight._probe_provider(bundle)
    (plat,) = [r for r in results if r.name == "platform:mlx"]
    assert plat.ok is False
    assert "Darwin/arm64" in plat.remediation


def test_mlx_platform_on_apple_passes(monkeypatch):
    monkeypatch.setattr(preflight.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(preflight.platform, "machine", lambda: "arm64")
    bundle = _bundle(inference=InferenceConfig(
        provider="mlx", model="mlx-community/some-model", location=Locality.local,
        structured_output=StructuredOutputMode.prompt_fallback,
    ))
    results = preflight._probe_provider(bundle)
    (plat,) = [r for r in results if r.name == "platform:mlx"]
    assert plat.ok is True
    assert plat.remediation is None


# --- adapter preconditions (checklist point 5, declared-static half) -----------


def test_adapter_no_options_path_no_probe():
    # A native adapter without options.path is refused at load; a singer
    # adapter never declares one, so it is the case with nothing static to probe.
    bundle = _bundle(adapters=[
        AdapterConfig(
            name="noopts",
            transport=Transport.singer,
            trigger=TriggerSpec(mode=TriggerMode.poll),
            normalize=NormalizeSpec(type="note"),
            options={"command": ["tap-notes"]},
        )
    ])
    report = run_preflight(bundle)
    assert [r for r in report.results if r.name.startswith("adapter:")] == []


def test_adapter_watched_path_missing(tmp_path):
    missing = tmp_path / "does-not-exist"
    bundle = _bundle(adapters=[_fs_adapter("inbox", str(missing))])
    results = preflight._probe_adapters(bundle)
    (result,) = results
    assert result.ok is False
    assert "does not exist" in result.detail
    assert result.remediation is not None


def test_adapter_watched_path_readable(tmp_path):
    watched = tmp_path / "inbox"
    watched.mkdir()
    bundle = _bundle(adapters=[_fs_adapter("inbox", str(watched))])
    results = preflight._probe_adapters(bundle)
    (result,) = results
    assert result.ok is True


def test_adapter_watched_unreadable_fails(tmp_path, monkeypatch):
    watched = tmp_path / "inbox"
    watched.mkdir()
    resolved = watched.resolve()

    real_access = preflight.os.access

    def fake_access(path, mode):
        if preflight.Path(path).resolve() == resolved.resolve():
            return False
        return real_access(path, mode)

    monkeypatch.setattr(preflight.os, "access", fake_access)
    bundle = _bundle(adapters=[_fs_adapter("inbox", str(watched))])
    results = preflight._probe_adapters(bundle)
    (result,) = results
    assert result.ok is False
    assert "not readable" in result.detail


# --- the tz database a source_timezone needs -----------------------------


def _zoned_adapter(tmp_path, key: str) -> AdapterConfig:
    return AdapterConfig(
        name="inbox",
        trigger=TriggerSpec(mode=TriggerMode.poll),
        normalize=NormalizeSpec(type="note", timestamp_from="$.mtime", source_timezone=key),
        options={"path": str(tmp_path)},
    )


def test_source_timezone_probe_resolves(tmp_path):
    bundle = _bundle(adapters=[_zoned_adapter(tmp_path, "America/Mexico_City")])
    (result,) = preflight._probe_timezones(bundle)
    assert (result.name, result.ok) == ("adapter:inbox:source_timezone", True)


def test_adapter_no_source_timezone(tmp_path):
    bundle = _bundle(adapters=[_fs_adapter("inbox", str(tmp_path))])
    assert preflight._probe_timezones(bundle) == []


def test_streams_only_adapter_timezones(tmp_path):
    # A streams-only adapter has no top-level `normalize`, so the probe
    # reads each stream's own recipe (and names it like the stored source).
    # Fails if the probe reads `adapter.normalize` (an AttributeError on None).
    zoned = NormalizeSpec(type="note", timestamp_from="$.ts", source_timezone="America/Mexico_City")
    adapter = AdapterConfig(
        name="inbox",
        trigger=TriggerSpec(mode=TriggerMode.poll),
        streams={
            "dated": StreamSpec(normalize=zoned),
            "plain": StreamSpec(normalize=NormalizeSpec(type="note")),
        },
        options={"path": str(tmp_path), "stream_from": "$.kind"},
    )
    (result,) = preflight._probe_timezones(_bundle(adapters=[adapter]))
    assert (result.name, result.ok) == ("adapter:inbox.dated:source_timezone", True)


@pytest.mark.parametrize("key", ["America/Mexico_City", "Not/AZone", "europe/paris"])
def test_no_tzdata_source_zone(tmp_path, no_tz_database, key):
    # A missing database is an environment fact: with no zone loadable the loader
    # cannot tell a typo (or a wrong-case spelling) from a good key, so it refuses
    # none of them; the probe reports it.
    bundle = _bundle(adapters=[_zoned_adapter(tmp_path, key)])  # loads: not refused
    (result,) = [r for r in run_preflight(bundle).failures if r.name.endswith("source_timezone")]
    assert "no IANA tz database" in result.detail
    assert result.remediation == "install one: the OS tzdata package, or `uv pip install tzdata`"


# --- the tz database a bundle's own `timezone` needs -------------------------------------------------------


def test_bundle_timezone_probe_resolves():
    (result,) = preflight._probe_timezones(_bundle(timezone="America/Mexico_City"))
    assert (result.name, result.ok) == ("bundle:timezone", True)


@pytest.mark.parametrize("bundle_kwargs", [{}, {"timezone": "host"}])
def test_no_bundle_timezone_no_probe(bundle_kwargs):
    # `host` names no zone to resolve here; the host's own is checked every cycle.
    assert preflight._probe_timezones(_bundle(**bundle_kwargs)) == []


def test_no_tzdata_bundle_zone(no_tz_database):
    # Like `source_timezone`: with no database the loader cannot tell a typo from a
    # good key, so a calendar period's zone loads, and the probe says why it won't run.
    bundle = _bundle(timezone="America/Mexico_City")  # loads: not refused
    (result,) = [r for r in run_preflight(bundle).failures if r.name == "bundle:timezone"]
    assert "no IANA tz database" in result.detail
    assert result.remediation == "install one: the OS tzdata package, or `uv pip install tzdata`"


# --- multiple simultaneous failures ---------------------------------------------


def test_multiple_failures_one_pass(tmp_path, monkeypatch):
    monkeypatch.setattr(preflight, "_can_import", lambda name: False)
    monkeypatch.setattr(preflight.platform, "system", lambda: "Linux")
    monkeypatch.setattr(preflight.platform, "machine", lambda: "x86_64")
    missing_adapter_path = tmp_path / "nope"

    bundle = _bundle(
        inference=InferenceConfig(
            provider="mlx", model="/no/such/model/dir", location=Locality.local,
            structured_output=StructuredOutputMode.prompt_fallback,
        ),
        adapters=[_fs_adapter("inbox", str(missing_adapter_path))],
    )
    report = run_preflight(bundle)

    assert report.ok is False
    failing_names = {r.name for r in report.failures}
    # Every DoD-named failure mode present at once, not just the first found.
    assert failing_names == {
        "importable:mlx",
        "platform:mlx",
        "model:resolvable",
        "adapter:inbox:path",
    }


# --- `python -m loom.config --doctor` CLI wiring --------------------------------

_VALID_BUNDLE = "tests/bundles/bundle.fleet.yaml"  # provider: local -> no provider probes


def test_cli_doctor_clean_exits_zero(capsys):
    exit_code = cli_main(["--doctor", _VALID_BUNDLE])
    out = capsys.readouterr()
    assert exit_code == 0
    assert "preflight:" in out.out
    assert "model:resolvable" in out.out


def test_cli_doctor_failing_exits_nonzero(tmp_path, capsys):
    original = Path(_VALID_BUNDLE).read_text()
    mutated = original.replace(
        'model: "foundation-models:on-device"', 'model: "/no/such/model"'
    )
    assert mutated != original  # guard: the replacement actually matched something
    bad = tmp_path / "bad-model.yaml"
    bad.write_text(mutated)
    exit_code = cli_main(["--doctor", str(bad)])
    out = capsys.readouterr()
    assert exit_code != 0
    assert "FAIL" in out.out
    assert "model:resolvable" in out.out


def test_cli_doctor_still_reports_invalid(tmp_path, capsys):
    bad = tmp_path / "bad.yaml"
    bad.write_text("name: bad-bundle\n")  # missing schema_version -> fails Bundle validation
    exit_code = cli_main(["--doctor", str(bad)])
    out = capsys.readouterr()
    assert exit_code != 0
    assert out.out == ""  # no preflight report for a bundle that never validated
    assert "schema_version" in out.err

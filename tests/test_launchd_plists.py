"""Validates the sample launchd property lists under `deploy/launchd/`
(the ratified principle that process aliveness belongs to the OS —
Loom ships a sample, never installs one). Two layers:

- Structural checks via stdlib `plistlib` (always runs, no OS dependency):
  each sample decodes, and the two decided shapes hold — a `KeepAlive`
  sample for the long-running API surface, a `StartInterval` sample for the
  on-demand heartbeat, `uv run --offline` posture in both.
- `plutil -lint` (macOS's own plist validator) as the DoD's authoritative
  check. `plutil` is macOS-only; skip-if-absent (boundary tolerance) per
  the unit's Watch note, never a hard dependency for the suite elsewhere.

Nothing here writes to `~/Library/LaunchAgents`, calls `launchctl`, or
otherwise registers a service — `plutil -lint` (a read) is the whole
runtime contact, matching the unit's decided scope.
"""

from __future__ import annotations

import plistlib
import re
import shutil
import subprocess
from pathlib import Path

import pytest

_LAUNCHD_DIR = Path(__file__).resolve().parent.parent / "deploy" / "launchd"
_README = _LAUNCHD_DIR / "README.md"
_SAMPLES = sorted(_LAUNCHD_DIR.glob("*.plist"))
_API_SAMPLE = _LAUNCHD_DIR / "com.loom.api.plist"
_CORE_SAMPLE = _LAUNCHD_DIR / "com.loom.core.plist"

_PLUTIL = shutil.which("plutil")


def test_two_samples_keepalive_interval():
    """Ruling: TWO samples, not one — a long-running KeepAlive
    surface and an on-demand StartInterval surface."""
    assert _SAMPLES == [_API_SAMPLE, _CORE_SAMPLE]


@pytest.mark.parametrize("sample", _SAMPLES, ids=lambda p: p.name)
def test_sample_decodes_as_a_plist(sample):
    with sample.open("rb") as f:
        plistlib.load(f)  # raises on malformed XML/plist


@pytest.mark.parametrize("sample", _SAMPLES, ids=lambda p: p.name)
def test_sample_runs_uv_offline(sample):
    """Decided: the `uv run --offline` posture carries into the service
    definitions."""
    with sample.open("rb") as f:
        data = plistlib.load(f)
    args = data["ProgramArguments"]
    assert "run" in args and "--offline" in args, args
    assert args.index("--offline") > args.index("run")


@pytest.mark.parametrize("sample", _SAMPLES, ids=lambda p: p.name)
def test_sample_logs_under_loom_logs_dir(sample):
    with sample.open("rb") as f:
        data = plistlib.load(f)
    assert data["StandardOutPath"].endswith(".log")
    assert "Library/Logs/loom/" in data["StandardOutPath"]
    assert "Library/Logs/loom/" in data["StandardErrorPath"]


def test_api_sample_keepalive_throttle():
    with _API_SAMPLE.open("rb") as f:
        data = plistlib.load(f)
    assert "loom.api" in data["ProgramArguments"]
    assert data["KeepAlive"] == {"SuccessfulExit": False}
    assert isinstance(data["ThrottleInterval"], int) and data["ThrottleInterval"] > 0
    assert "StartInterval" not in data


def test_core_sample_interval_no_keepalive():
    with _CORE_SAMPLE.open("rb") as f:
        data = plistlib.load(f)
    assert "loom.core" in data["ProgramArguments"]
    assert isinstance(data["StartInterval"], int) and data["StartInterval"] > 0
    assert "KeepAlive" not in data


@pytest.mark.parametrize("sample", _SAMPLES, ids=lambda p: p.name)
def test_placeholders_documented(sample):
    """Every `__NAME__` token in a sample must be named in the README's
    placeholder table, so an installer never has to guess what to fill in."""
    text = sample.read_text()
    placeholders = set(re.findall(r"__[A-Z_]+__", text))
    assert placeholders, "expected at least one __PLACEHOLDER__ token"
    readme_text = _README.read_text()
    missing = {p for p in placeholders if p not in readme_text}
    assert not missing, f"placeholders undocumented in README: {missing}"


def test_readme_install_manual_only():
    text = _README.read_text().lower()
    assert "manual" in text
    assert "never" in text
    assert "launchctl" in text  # names the actual install mechanism


@pytest.mark.skipif(_PLUTIL is None, reason="plutil not on PATH (macOS-only validator)")
@pytest.mark.parametrize("sample", _SAMPLES, ids=lambda p: p.name)
def test_sample_lints_clean(sample):
    result = subprocess.run(
        [_PLUTIL, "-lint", str(sample)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(_PLUTIL is None, reason="plutil not on PATH (macOS-only validator)")
def test_lint_catches_malformed_plist(tmp_path):
    """Breaks-when-broken check for `test_sample_lints_clean` itself: if
    `plutil -lint` can't fail on genuinely malformed input, the clean-lint
    assertions above would be passing for the wrong reason."""
    broken = tmp_path / "broken.plist"
    broken.write_text('<?xml version="1.0"?><plist version="1.0"><dict><key>Label</key>\n')
    result = subprocess.run(
        [_PLUTIL, "-lint", str(broken)], capture_output=True, text=True
    )
    assert result.returncode != 0


# --- StartInterval rendered from the bundle's goal.evaluate_every ------------

_FINANCE = Path(__file__).resolve().parent / "bundles" / "bundle.finance.yaml"


def _render(bundle_path: Path, capsys) -> tuple[dict, str]:
    from loom.config.__main__ import main

    assert main(["--launchd", str(bundle_path)]) == 0
    out = capsys.readouterr().out
    return plistlib.loads(out.encode()), out


def test_finance_render_interval_matches(capsys):
    """DoD: the finance bundle renders StartInterval == evaluate_every in seconds."""
    from loom.config import load_bundle
    from loom.contracts.duration import parse_duration

    every = load_bundle(_FINANCE).goal.evaluate_every
    data, _ = _render(_FINANCE, capsys)
    assert data["StartInterval"] == parse_duration(every).total_seconds()
    assert data["ProgramArguments"][-1] == str(_FINANCE.resolve())
    assert "loom.core" in data["ProgramArguments"]


def test_render_follows_every_not_sample(tmp_path, capsys):
    """Breaks-when-broken: finance's 5m equals the sample's 300s, so a renderer that
    ignored the field would pass the DoD test above. A cadence the sample never
    carries must come through (3m; each adapter interval moves with it, since
    `Bundle._refuse_unhonored` requires them equal)."""
    import yaml

    raw = yaml.safe_load(_FINANCE.read_text())
    raw["goal"]["evaluate_every"] = "3m"
    for adapter in raw["adapters"]:
        adapter["trigger"]["interval"] = "3m"
    bundle = tmp_path / "bundle.yaml"
    bundle.write_text(yaml.safe_dump(raw))
    data, out = _render(bundle, capsys)
    assert data["StartInterval"] == 180
    assert "StartInterval = goal.evaluate_every (3m) = 180s" in out


@pytest.mark.skipif(_PLUTIL is None, reason="plutil not on PATH (macOS-only validator)")
def test_rendered_plist_lints_clean(tmp_path, capsys):
    _, out = _render(_FINANCE, capsys)
    rendered = tmp_path / "com.loom.core.plist"
    rendered.write_text(out)
    result = subprocess.run([_PLUTIL, "-lint", str(rendered)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_render_refuses_no_start_interval(tmp_path):
    """A template the renderer can't fill must raise, never emit the stale cadence."""
    from loom.config import load_bundle
    from loom.config.launchd import render_core_plist

    template = tmp_path / "t.plist"
    template.write_text(_CORE_SAMPLE.read_text().replace("StartInterval", "Nope"))
    with pytest.raises(ValueError, match="StartInterval"):
        render_core_plist(load_bundle(_FINANCE), _FINANCE, template=template)


def test_doctor_and_launchd_are_exclusive(capsys):
    from loom.config.__main__ import main

    assert main(["--doctor", "--launchd", str(_FINANCE)]) == 2

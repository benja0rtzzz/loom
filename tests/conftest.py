"""Shared test configuration: Hypothesis profiles + a suite-runtime budget +
the embeddings extra every test sees as present (`_embeddings_extra_present`) +
git that reads no host config and skips macOS's xcrun stub (`_git_without_host_config`, `_git_without_the_xcrun_stub`) +
a `gh` that refuses (`gh_shim`: no test reaches the real tracker).

The default `loom` profile is derandomized — examples are a pure function of
each test's code, so runs are reproducible. Trade-off: the same examples repeat
forever; run the randomized `explore` profile (400 examples/test) after writing
or changing a strategy: `HYPOTHESIS_PROFILE=explore uv run --offline pytest -q <path>`.

The runtime budgets are `tests/budget.py`'s four hooks, loaded here: a run that
spends more CPU seconds than a group's budget fails (the product tests and the
`tooling`-marked ones each have their own); a busy machine does not, and a full
session takes a machine-wide lock first. `tests/tooling.py`'s two hooks fail a test
that runs a file in `scripts/` or `.githooks/` as a process without the marker.
"""

from __future__ import annotations

import os
import resource
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest
from hypothesis import HealthCheck, settings

from loom.inference.embeddings import embeddings_importable

from .budget import (  # noqa: F401  (the budgets and the suite lock)
    pytest_collection_finish,
    pytest_runtest_protocol,
    pytest_sessionfinish,
    pytest_sessionstart,
)
from .tooling import pytest_runtest_setup, pytest_runtest_teardown  # noqa: F401  (the marker gate)
from .support import GIT_REPO_VARS, suite_git_config

_FD_BUDGET = 256
# Pinned, never inherited: a macOS login shell defaults to 256 while some
# harnesses raise it past a million, so a descriptor-accumulating fixture is
# invisible to whoever holds the generous shell and fatal to everyone else.
# Inheriting made suite greenness a property of the runner, not the commit.
_soft, _hard = resource.getrlimit(resource.RLIMIT_NOFILE)
resource.setrlimit(resource.RLIMIT_NOFILE, (min(_FD_BUDGET, _hard), _hard))

settings.register_profile(
    "loom",
    derandomize=True,
    deadline=None,
    max_examples=60,
    suppress_health_check=[HealthCheck.too_slow],
)
settings.register_profile(
    "explore",
    deadline=None,
    max_examples=400,
    suppress_health_check=[HealthCheck.too_slow],
)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "loom"))


@pytest.fixture(autouse=True, scope="session")
def _git_without_host_config(tmp_path_factory):
    """Every git the suite runs, sandboxes and templates included, reads no
    host or system config (a host's `commit.gpgsign`, `core.hooksPath` or
    `init.defaultBranch` would leak into them; the suite's own is above) and no
    repository a git hook running the suite exported. Session scope, so it is
    set before any module-scoped template is built."""
    patch = pytest.MonkeyPatch()
    patch.setenv("GIT_CONFIG_GLOBAL", str(suite_git_config(tmp_path_factory.mktemp("git"))))
    patch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in GIT_REPO_VARS:
        patch.delenv(name, raising=False)
    yield
    patch.undo()


def _git_behind_the_xcrun_stub() -> Path | None:
    """The real git binary, where the git on PATH is macOS's `/usr/bin/git`: a stub that asks `xcrun` for the
    real one and execs it on every call. None elsewhere, and None unless that binary answers `--version` and
    `--exec-path` as the stub does (a git that finds its helpers elsewhere is not the host's git)."""
    if sys.platform != "darwin" or shutil.which("git") != "/usr/bin/git":
        return None

    def ask(git, flag):
        done = subprocess.run([str(git), flag], capture_output=True, text=True, timeout=30)
        return done.stdout if done.returncode == 0 else None

    try:
        found = subprocess.run(["xcrun", "--find", "git"], capture_output=True, text=True, timeout=30)
        real = Path(found.stdout.strip())
        if found.returncode != 0 or not real.is_file() or real == Path("/usr/bin/git"):
            return None
        for flag in ("--version", "--exec-path"):
            answer = ask(real, flag)
            if answer is None or answer != ask("/usr/bin/git", flag):
                return None
    except (OSError, subprocess.SubprocessError):
        return None
    return real


@pytest.fixture(autouse=True, scope="session")
def _git_without_the_xcrun_stub(tmp_path_factory):
    """Every git the suite runs, the doors' and the hooks' included, is the real binary rather than macOS's stub,
    which starts a second process on every call: the tooling group makes thousands of them, and the stub doubles
    what each costs in CPU. A symlink to the real binary leads PATH for the session; it is the host's own git, so
    no test proves anything different. Where git is not that stub, PATH is left alone."""
    real = _git_behind_the_xcrun_stub()
    if real is None:
        yield
        return
    shim_dir = tmp_path_factory.mktemp("git-bin")
    (shim_dir / "git").symlink_to(real)
    patch = pytest.MonkeyPatch()
    patch.setenv("PATH", f"{shim_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    yield
    patch.undo()


@pytest.fixture(autouse=True)
def _embeddings_extra_present(monkeypatch):
    """Every test sees a host that has the `loom[embeddings]` extra, whether
    or not this machine installed it (ADR 0012 §2: `load_bundle` and `run_cycle`
    refuse `stats: true` where it is missing, and several example bundles
    declare it). A stub with no `SentenceTransformer` stands in, so a real
    model load stays impossible. A test of the refusal sets
    `sys.modules["sentence_transformers"] = None` itself."""
    if not embeddings_importable():
        monkeypatch.setitem(
            sys.modules, "sentence_transformers", types.ModuleType("sentence_transformers")
        )


_GH_SHIM = """#!/bin/sh
printf 'gh %s\\n' "$*" >> "${LOOM_TEST_GH_LOG:-/dev/null}"
echo "gh: a test reached the real tracker; hand the code under test a stub through GH" >&2
exit 97
"""
# Even a gh found by absolute path holds no credential: GH_TOKEN outranks the keyring.
_NO_TOKEN = "loom-tests-hold-no-token"


class GhShim:
    """What the refusing `gh` was asked: one `gh <args>` line per call."""

    def __init__(self, log):
        self.log = log

    # Plain `open`, never `Path.read_text`: some tests patch that, and this reads at teardown.
    def calls(self) -> list[str]:
        with open(self.log, encoding="utf-8") as f:
            return f.read().splitlines()

    def clear(self) -> None:
        with open(self.log, "w", encoding="utf-8"):
            pass


@pytest.fixture(scope="session")
def _gh_shim_dir(tmp_path_factory):
    shim_dir = tmp_path_factory.mktemp("gh-shim")
    shim = shim_dir / "gh"
    shim.write_text(_GH_SHIM)
    shim.chmod(0o755)
    return shim_dir


@pytest.fixture(autouse=True)
def gh_shim(_gh_shim_dir, monkeypatch):
    """No test reaches the real tracker (the issue and PR doors are tested against a
    stub handed in through `GH`): a bare `gh` is a shim that refuses with exit 97 and
    logs the call, `GH` is unset so no inherited path is used, and a call fails the
    test at teardown even when the test expected the failure. The tracker
    contract is mechanical, so its tests cannot write to it either."""
    log = _gh_shim_dir / "calls.log"
    shim = GhShim(log)
    shim.clear()
    monkeypatch.setenv("PATH", f"{_gh_shim_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("LOOM_TEST_GH_LOG", str(log))
    monkeypatch.delenv("GH", raising=False)
    for var in ("GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.setenv(var, _NO_TOKEN)
    yield shim
    reached = shim.calls()
    assert not reached, f"a test reached the real tracker through gh: {reached}"


@pytest.fixture
def no_tz_database(monkeypatch):
    """This process as a host with no IANA tz database: an empty TZPATH and no
    importable `tzdata` package (the stdlib's two sources), with the zone cache
    cleared so an already-loaded zone cannot answer (`test_preflight`; the host
    zone, `test_calendar_periods`)."""
    import zoneinfo

    for name in {"tzdata", *(m for m in sys.modules if m.startswith("tzdata."))}:
        monkeypatch.setitem(sys.modules, name, None)
    saved = zoneinfo.TZPATH
    zoneinfo.reset_tzpath(to=[])
    zoneinfo.ZoneInfo.clear_cache()
    assert not zoneinfo.available_timezones()
    yield
    zoneinfo.reset_tzpath(to=saved)
    zoneinfo.ZoneInfo.clear_cache()

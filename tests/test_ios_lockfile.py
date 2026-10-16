"""Lock-level resolution (ADR 0012 §1): the lock-level test fails if the desktop
loses the server or a speed-up, or if the iOS resolution gains a compiled
server-only package or re2.

`uv tree --frozen --offline --python-platform <target> --package <root>` asks
uv to evaluate `uv.lock`'s own environment markers for a given platform -- the
same marker evaluation `uv sync` would perform there -- without an iOS
toolchain or network access. The roots are what an iOS host installs: the core
and the connector members built for one. The lock also holds members an iOS host
does not install (the kits, the examples, the suite), so the whole lock is not
the iOS resolution. Each printed line's package name is compared whole, never as
a substring (`google-re2` is not inside `httpcore2`).
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent

# One representative desktop target -- what every contributor and CI actually
# run on. iOS has no single `sys_platform` value split by architecture; uv
# names all three real targets (device, and both simulator arches), and the
# fork's own marker is a bare `sys_platform == 'ios'` shared by all three, so
# each is its own assertion rather than one taken as representative.
_DESKTOP_PLATFORM = "aarch64-apple-darwin"
_IOS_PLATFORMS = ["arm64-apple-ios", "arm64-apple-ios-simulator", "x86_64-apple-ios-simulator"]

# The server (`fastapi`, `uvicorn`), `uvicorn[standard]`'s three compiled
# speed-ups, and CEL's `matches()` engine -- every package ADR 0012 §1 makes
# conditional on `sys_platform != 'ios'` (pyproject.toml, the cel-python fork).
_IOS_EXCLUDED = ["fastapi", "uvicorn", "uvloop", "httptools", "watchfiles", "google-re2"]


# What an iOS host installs from this lock: the core and the members built for a
# host that runs no subprocess or server (connectors/CLAUDE.md).
_IOS_ROOTS = ["loom", "loom-adapter-gmail", "loom-apple-fm"]
# A tree line: drawing characters, the name, its extras (`uvicorn[standard]`), version.
_TREE_LINE = re.compile(r"^[\s\u2502\u251c\u2514\u2500]*(?P<name>[^\s\[]+)(?:\[[^\]]*\])? v\S+")


def _resolves(platform: str, package: str) -> bool:
    uv = shutil.which("uv")
    assert uv is not None, "uv must be on PATH to check the lock's per-platform resolution"
    roots = [arg for root in _IOS_ROOTS for arg in ("--package", root)]
    result = subprocess.run(
        [uv, "tree", "--frozen", "--offline", "--python-platform", platform, *roots],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, (platform, package, result.stderr)
    names = {m["name"] for m in map(_TREE_LINE.match, result.stdout.splitlines()) if m}
    assert set(_IOS_ROOTS) <= names, f"a root is missing from the tree: {result.stdout[:400]}"
    return package in names


@pytest.mark.parametrize("package", _IOS_EXCLUDED)
def test_desktop_resolution_keeps_server(package):
    assert _resolves(_DESKTOP_PLATFORM, package), (
        f"{package!r} dropped out of the {_DESKTOP_PLATFORM} resolution -- the iOS "
        "marker in pyproject.toml/uv.lock must not have widened past 'ios'"
    )


@pytest.mark.parametrize("platform", _IOS_PLATFORMS)
@pytest.mark.parametrize("package", _IOS_EXCLUDED)
def test_ios_resolution_no_compiled(platform, package):
    assert not _resolves(platform, package), (
        f"{package!r} is present in the {platform} resolution -- the iOS marker (ADR 0012 §1) "
        "must exclude every compiled server-only package and google-re2"
    )

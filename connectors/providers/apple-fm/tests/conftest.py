"""Shared fixture: the macOS build of the native library, when one exists.

`native/build.sh macos` clones+pins `apple/python-apple-fm-sdk` on its
first run, which needs network -- the suite stays offline (CLAUDE.md
"--offline always") by skipping, with the exact remediation command,
rather than building it itself. Run the command once per machine; the
build is then cached and every test here that depends on it stops
skipping.
"""

from __future__ import annotations

from pathlib import Path

import pytest

_NATIVE_DIR = Path(__file__).resolve().parents[1] / "native"
_DEFAULT_FRAMEWORK_BINARY = (
    _NATIVE_DIR
    / ".build-cache"
    / "derived-data-macos"
    / "Build"
    / "Products"
    / "Debug"
    / "PackageFrameworks"
    / "FoundationModelsC.framework"
    / "FoundationModelsC"
)


@pytest.fixture()
def built_library_path() -> Path:
    if not _DEFAULT_FRAMEWORK_BINARY.is_file():
        pytest.skip(
            "no macOS build of the native library yet -- run: "
            f"{_NATIVE_DIR}/build.sh macos"
        )
    return _DEFAULT_FRAMEWORK_BINARY


@pytest.fixture()
def built_library(built_library_path: Path, monkeypatch: pytest.MonkeyPatch):
    """`dlopen`s the real build via the env-var override -- `_bindings.py`'s
    own documented escape hatch for exactly this case. Nothing calling a
    bound symbol here ever reaches `SystemLanguageModel`/
    `LanguageModelSession` (maintainer ruling: the model runs only on the
    paired iPhone); see each test for which symbols it touches.
    """
    monkeypatch.setenv("LOOM_APPLE_FM_LIBRARY_PATH", str(built_library_path))
    from loom_apple_fm._bindings import FoundationModelsLibrary

    return FoundationModelsLibrary.load()

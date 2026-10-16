"""`native/build.sh` restamps every build from Apple's own product name
("FoundationModels", which collides with iOS's system framework in
install name, module name, and App Store validation) to
"FoundationModelsC". Pins that on
the Mac build: skips via `conftest.py`'s `built_library_path` fixture
when no macOS build exists yet (run `native/build.sh macos`).
"""

from __future__ import annotations

import subprocess
from pathlib import Path


def test_framework_is_not_foundation_models(built_library_path: Path):
    assert built_library_path.parent.name == "FoundationModelsC.framework"
    assert built_library_path.name == "FoundationModelsC"


def test_install_name_differs_from_system(built_library_path: Path):
    output = subprocess.run(
        ["otool", "-D", str(built_library_path)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "FoundationModelsC.framework" in output
    assert "/FoundationModels.framework/" not in output

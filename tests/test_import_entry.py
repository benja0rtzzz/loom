"""Each entry point imports cleanly in a fresh interpreter. The module-scope cycle
`api.tokens` -> `delegated.escalation` -> `safety` -> `release` -> `escalation` broke
`python -m loom.api.tokens` while the in-process suite still passed (its modules were
already loaded in a different order), so every entry is checked in its own process."""

from __future__ import annotations

import subprocess
import sys

import pytest


@pytest.mark.parametrize("module", ["loom.api.tokens", "loom.api", "loom.safety", "loom.delegated.escalation"])
def test_entry_imports_fresh(module):
    result = subprocess.run(
        [sys.executable, "-c", f"import {module}"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr

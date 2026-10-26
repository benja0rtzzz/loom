"""Harnesses: Claude Code, Codex and Loom itself as agents that edit files in a workspace.

:mod:`.types` is the type they share; :mod:`.claude_code` and :mod:`.codex` are
separate implementations that import neither each other nor anything of this
package beyond the type, and :mod:`.native` drives a bundle's own cycles
(:mod:`loom.core.run`) in their place. Nothing under ``loom.core`` calls a harness.
"""

from .claude_code import ClaudeCodeHarness
from .codex import CodexHarness
from .native import NativeHarness
from .types import (
    Harness,
    HarnessError,
    HarnessResult,
    HarnessRun,
    HarnessRunFailed,
    HarnessUnavailable,
    HarnessUsage,
)

__all__ = [
    "ClaudeCodeHarness",
    "CodexHarness",
    "Harness",
    "HarnessError",
    "HarnessResult",
    "HarnessRun",
    "HarnessRunFailed",
    "HarnessUnavailable",
    "HarnessUsage",
    "NativeHarness",
]

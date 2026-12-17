"""Harnesses: Claude Code, Codex and OpenCode as agents that edit files in a workspace.

:mod:`.types` is the type they share; :mod:`.claude_code`, :mod:`.codex` and :mod:`.opencode` are
separate implementations that import neither each other nor anything of this
package beyond the type. Nothing under ``loom.core`` calls a harness.
"""

from .claude_code import ClaudeCodeHarness
from .codex import CodexHarness
from .opencode import OpenCodeHarness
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
    "OpenCodeHarness",
]

"""Harnesses: Claude Code and Codex as agents that edit files in a workspace.

:mod:`.types` is the type both share; :mod:`.claude_code` and :mod:`.codex` are
separate implementations that import neither each other nor anything of this
package beyond the type. Nothing under ``loom.core`` calls them yet.
"""

from .claude_code import ClaudeCodeHarness
from .codex import CodexHarness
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
]
